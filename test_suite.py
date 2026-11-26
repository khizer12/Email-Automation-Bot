"""Comprehensive automated test suite for PyMail Automator."""

import csv
import os
from pathlib import Path
import queue
import sys
import tempfile
import time
import tkinter as tk
import unittest
from unittest.mock import patch

from src.database import DatabaseManager
from src.engine import CampaignRunner
from src.gui import EmailAutomationApp
from src.local_smtp import LocalSMTPTestServer
from src.mailer import build_email_message, classify_smtp_error, test_smtp_connection
from src.models import AutomationSettings, CampaignConfig, Recipient, SMTPConfig
from src.validators import (
    extract_placeholders,
    html_to_plain_text,
    is_valid_email,
    load_recipients_from_csv,
    parse_scheduled_time,
    render_template,
)


def _has_display() -> bool:
    """Return True if a Tk display is available (i.e., GUI tests can run)."""
    try:
        root = tk.Tk()
        root.withdraw()
        root.destroy()
        return True
    except tk.TclError:
        return False


DISPLAY_AVAILABLE = _has_display()


class ValidatorTests(unittest.TestCase):
    def test_email_validation(self) -> None:
        self.assertTrue(is_valid_email("alice@example.com"))
        self.assertTrue(is_valid_email("first.last+tag@sub.domain.co.uk"))
        self.assertFalse(is_valid_email(""))
        self.assertFalse(is_valid_email("missing-at.com"))
        self.assertFalse(is_valid_email("bad@domain"))
        self.assertFalse(is_valid_email("spaces in@example.com"))

    def test_template_rendering_and_placeholders(self) -> None:
        tpl = "Hello {{name}} from {{company}} ({{name}})"
        self.assertEqual(extract_placeholders(tpl), ["name", "company"])
        rendered = render_template(tpl, {"Name": "Alice", "company": "Northstar"})
        self.assertEqual(rendered, "Hello Alice from Northstar (Alice)")
        self.assertEqual(render_template("Hi {{missing}}", {}, default="Guest"), "Hi Guest")

    def test_html_to_plain_text(self) -> None:
        html_src = "<html><body><h2>Hello</h2><p>Welcome <b>Alice</b>!</p></body></html>"
        text = html_to_plain_text(html_src)
        self.assertIn("Hello", text)
        self.assertIn("Welcome", text)
        self.assertIn("Alice", text)

    def test_csv_loader_dedup_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            csv_file = Path(tmpdir) / "list.csv"
            csv_file.write_text(
                "\ufeffemail,name,company\n"
                "a@example.com,Alice,Acme\n"
                "A@example.com,Alice Dup,Acme\n"
                "bad-email,Bob,Beta\n",
                encoding="utf-8",
            )
            recipients, cols, dupes = load_recipients_from_csv(str(csv_file))
            self.assertEqual(cols, ["email", "name", "company"])
            self.assertEqual(dupes, 1)
            self.assertEqual(len(recipients), 2)
            self.assertTrue(recipients[0].valid)
            self.assertFalse(recipients[1].valid)

    def test_csv_loader_semicolon_delimiter(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            csv_file = Path(tmpdir) / "list_semicolon.csv"
            csv_file.write_text(
                "email;name;company\n"
                "a@example.com;Alice;Acme\n"
                "b@example.com;Bob;Beta\n",
                encoding="utf-8",
            )
            recipients, cols, dupes = load_recipients_from_csv(str(csv_file))
            self.assertEqual(dupes, 0)
            self.assertEqual(len(recipients), 2)
            self.assertEqual(cols, ["email", "name", "company"])
            self.assertTrue(all(r.valid for r in recipients))

    def test_schedule_parser(self) -> None:
        self.assertIsNone(parse_scheduled_time(""))
        dt = parse_scheduled_time("2026-12-01 09:30")
        self.assertEqual(
            (dt.year, dt.month, dt.day, dt.hour, dt.minute), (2026, 12, 1, 9, 30)
        )
        with self.assertRaises(ValueError):
            parse_scheduled_time("12/01/2026")


class ErrorClassificationTests(unittest.TestCase):
    def test_classify_smtp_error(self) -> None:
        import smtplib

        # Permanent
        self.assertEqual(
            classify_smtp_error(smtplib.SMTPAuthenticationError(535, b"bad creds")),
            "permanent",
        )
        self.assertEqual(
            classify_smtp_error(smtplib.SMTPSenderRefused(553, b"nope", "a@b")),
            "permanent",
        )
        self.assertEqual(
            classify_smtp_error(smtplib.SMTPRecipientsRefused({"x@y": (550, b"unknown")})),
            "permanent",
        )
        # Transient
        self.assertEqual(
            classify_smtp_error(smtplib.SMTPRecipientsRefused({"x@y": (450, b"try later")})),
            "transient",
        )
        self.assertEqual(
            classify_smtp_error(smtplib.SMTPDataError(451, b"local error")),
            "transient",
        )
        self.assertEqual(
            classify_smtp_error(ConnectionResetError("reset")),
            "transient",
        )


class DatabaseTests(unittest.TestCase):
    def test_campaign_logging_stats_and_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = DatabaseManager(str(Path(tmpdir) / "test.db"))
            cid = db.create_campaign("Launch", "Hello {{name}}", 3, dry_run=False)

            from src.models import SendResult

            db.log_delivery(
                cid,
                SendResult(
                    "Launch", "a@example.com", "Hello A", "SENT", 1,
                    variables={"name": "A", "email": "a@example.com"},
                ),
            )
            db.log_delivery(
                cid,
                SendResult(
                    "Launch", "b@example.com", "Hello B", "SENT", 2,
                    variables={"name": "B", "email": "b@example.com"},
                ),
            )
            db.log_delivery(
                cid,
                SendResult(
                    "Launch", "c@example.com", "Hello C", "FAILED", 3, "Timeout",
                    variables={"name": "C", "email": "c@example.com"},
                ),
            )
            db.complete_campaign(cid, sent_count=2, failed_count=1, status="COMPLETED")

            stats = db.get_summary_stats()
            self.assertEqual(stats["total_campaigns"], 1)
            self.assertEqual(stats["total_sent"], 2)
            self.assertEqual(stats["total_failed"], 1)
            self.assertEqual(stats["success_rate"], 66.7)
            self.assertEqual(db.get_failed_emails(), ["c@example.com"])

            # Failure retry list must preserve variables
            retry_list = db.get_failed_recipients_for_retry()
            self.assertEqual(len(retry_list), 1)
            self.assertEqual(retry_list[0].email, "c@example.com")
            self.assertEqual(retry_list[0].variables.get("name"), "C")

            # Pagination support
            self.assertEqual(db.count_logs(), 3)
            self.assertEqual(len(db.get_logs(limit=2)), 2)
            self.assertEqual(len(db.get_logs(limit=2, offset=2)), 1)

            out_csv = Path(tmpdir) / "export.csv"
            count = db.export_logs_csv(str(out_csv), status_filter="FAILED")
            self.assertEqual(count, 1)
            with out_csv.open("r", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["recipient_email"], "c@example.com")


class MailerAndEngineTests(unittest.TestCase):
    def test_local_smtp_and_campaign_execution(self) -> None:
        server = LocalSMTPTestServer(host="127.0.0.1", port=0)
        port = server.start()
        try:
            smtp_cfg = SMTPConfig(
                host="127.0.0.1",
                port=port,
                security="NONE",
                username="tester",
                password="secret",
                sender_name="Test Bot",
                sender_email="bot@example.com",
            )
            ok, msg = test_smtp_connection(smtp_cfg)
            self.assertTrue(ok, msg)

            with tempfile.TemporaryDirectory() as tmpdir:
                att_file = Path(tmpdir) / "notes.txt"
                att_file.write_text("Attachment content", encoding="utf-8")

                db = DatabaseManager(str(Path(tmpdir) / "camp.db"))
                ev_q: queue.Queue = queue.Queue()

                campaign = CampaignConfig(
                    name="Unit Test Campaign",
                    subject_template="Hi {{name}}",
                    body_template="<p>Welcome to <b>{{company}}</b></p>",
                    is_html=True,
                    attachments=[str(att_file)],
                    recipients=[
                        Recipient("u1@example.com", {"name": "Alice", "company": "Acme"}, True),
                        Recipient("u2@example.com", {"name": "Bob", "company": "Beta"}, True),
                        Recipient("bad-addr", {"name": "Bad"}, False, "Invalid"),
                    ],
                    automation=AutomationSettings(
                        delay_seconds=0.0,
                        batch_size=10,
                        batch_pause_seconds=0.0,
                        max_retries=1,
                        dry_run=False,
                    ),
                )

                runner = CampaignRunner(smtp_cfg, campaign, db, ev_q)
                runner.start()
                deadline = time.time() + 10.0
                while runner.is_running and time.time() < deadline:
                    time.sleep(0.05)

                inbox = server.get_inbox()
                self.assertEqual(len(inbox), 2)
                self.assertEqual(inbox[0].subject, "Hi Alice")
                self.assertEqual(inbox[0].attachments, ["notes.txt"])
                self.assertEqual(inbox[1].subject, "Hi Bob")

                stats = db.get_summary_stats()
                self.assertEqual(stats["total_sent"], 2)
                self.assertEqual(stats["total_failed"], 0)
        finally:
            server.stop()

    def test_dry_run_and_retry_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = DatabaseManager(str(Path(tmpdir) / "dry.db"))
            ev_q: queue.Queue = queue.Queue()
            campaign = CampaignConfig(
                name="Dry Campaign",
                subject_template="Test {{name}}",
                body_template="Body for {{name}}",
                is_html=False,
                recipients=[Recipient("a@example.com", {"name": "Alice"}, True)],
                automation=AutomationSettings(delay_seconds=0.0, dry_run=True),
            )
            runner = CampaignRunner(SMTPConfig(), campaign, db, ev_q)
            runner.start()
            deadline = time.time() + 5.0
            while runner.is_running and time.time() < deadline:
                time.sleep(0.05)

            stats = db.get_summary_stats()
            self.assertEqual(stats["total_dry_run"], 1)
            self.assertEqual(stats["total_sent"], 0)

    def test_pause_resume_and_stop(self) -> None:
        server = LocalSMTPTestServer(host="127.0.0.1", port=0)
        port = server.start()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                db = DatabaseManager(str(Path(tmpdir) / "ctrl.db"))
                ev_q: queue.Queue = queue.Queue()
                smtp_cfg = SMTPConfig(
                    host="127.0.0.1", port=port, security="NONE",
                    sender_email="s@example.com",
                )
                recipients = [
                    Recipient(f"user{i}@example.com", {"name": f"U{i}"}, True)
                    for i in range(6)
                ]
                campaign = CampaignConfig(
                    name="Pause Stop Test",
                    subject_template="Hi {{name}}",
                    body_template="Msg {{name}}",
                    recipients=recipients,
                    automation=AutomationSettings(delay_seconds=0.3, dry_run=False),
                )
                runner = CampaignRunner(smtp_cfg, campaign, db, ev_q)
                runner.start()
                time.sleep(0.2)
                runner.pause()
                self.assertTrue(runner.is_paused)
                time.sleep(0.2)
                runner.resume()
                self.assertFalse(runner.is_paused)
                time.sleep(0.1)
                runner.stop()
                deadline = time.time() + 5.0
                while runner.is_running and time.time() < deadline:
                    time.sleep(0.05)
                self.assertFalse(runner.is_running)
                self.assertLess(len(server.get_inbox()), 6)
        finally:
            server.stop()

    def test_build_mime_missing_attachment_raises(self) -> None:
        with self.assertRaises(FileNotFoundError):
            build_email_message(
                sender_email="a@b.com",
                sender_name="A",
                recipient_email="c@d.com",
                subject="Subj",
                body="Body",
                attachments=["non_existent_file_12345.pdf"],
            )

    def test_build_mime_oversized_attachment_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            big = Path(tmpdir) / "big.bin"
            big.write_bytes(b"x" * 1024)
            with self.assertRaises(ValueError):
                build_email_message(
                    sender_email="a@b.com",
                    sender_name="A",
                    recipient_email="c@d.com",
                    subject="Subj",
                    body="Body",
                    attachments=[str(big)],
                    max_attachment_bytes=512,
                )


@unittest.skipUnless(DISPLAY_AVAILABLE, "GUI tests require a display")
class GUISmokeTests(unittest.TestCase):
    def test_gui_end_to_end_local_campaign(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = tk.Tk()
            root.withdraw()
            app = EmailAutomationApp(root, db_path=str(Path(tmpdir) / "gui.db"))
            try:
                # Start local server on an ephemeral free port
                app.var_local_port.set("0")
                app._toggle_local_server()
                self.assertTrue(app.local_server.is_running)

                # Load sample CSV & set instant delay
                app._load_sample_csv()
                self.assertEqual(len(app.recipients), 5)
                app.var_delay.set("0")
                app.var_dry_run.set(False)

                # Start campaign (mock confirmation dialog) and pump event loop
                with patch("src.gui.messagebox.askyesno", return_value=True):
                    app._start_campaign()

                deadline = time.time() + 10.0
                while app.runner is not None and app.runner.is_running and time.time() < deadline:
                    root.update()
                    time.sleep(0.03)

                for _ in range(5):
                    root.update()
                    time.sleep(0.02)

                # 4 valid + 1 invalid in sample_recipients.csv
                self.assertEqual(len(app.local_server.get_inbox()), 4)
                self.assertEqual(app.var_kpi_sent.get(), "4")
                self.assertEqual(len(app.tree_history.get_children()), 4)
            finally:
                app.on_closing()


if __name__ == "__main__":
    unittest.main(verbosity=2)