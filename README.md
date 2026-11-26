# PyMail Automator — SMTP Email Automation Studio

A desktop application for running personalized bulk email campaigns with:

- CSV recipient import (comma / semicolon / tab / pipe delimiters; UTF-8 or cp1252)
- `{{placeholder}}` template rendering for subject and body
- HTML email with automatic plain-text fallback
- MIME attachments (max 25 MB per file)
- Rate limiting (per-email delay + batch pause)
- Automatic retries on **transient** SMTP errors only (4xx, network)
- Scheduled campaign starts
- Pause / Resume / Stop controls
- Dry-run mode (validates MIME without sending)
- Built-in **local SMTP test server** for safe offline demos
- SQLite audit log with per-recipient variables preserved for retry
- KPI dashboard, searchable history, CSV export

## Quick start

```bash
# Requires Python 3.9+ (Tkinter included with most Python installers)
python main.py