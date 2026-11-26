"""Entry point for PyMail Automator — SMTP Email Automation Studio."""

import sys


def _enable_windows_dpi_awareness() -> None:
    if sys.platform.startswith("win"):
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass


def main() -> None:
    _enable_windows_dpi_awareness()
    from src.gui import launch_gui

    launch_gui()


if __name__ == "__main__":
    main()