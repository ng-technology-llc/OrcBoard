"""Logging utilities."""

from datetime import datetime


def _log_line(text):
    """One line in server.log (this process's stdout), dated like the server's own lines."""
    print(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {text}", flush=True)
