"""Notifications: Telegram when configured, always a local log + desktop banner.

An alert that reaches nobody is not an alert: every message is appended to
``data/alerts.log`` and, on macOS, raised as a desktop notification, whether or not
Telegram is set up.
"""

from __future__ import annotations

import subprocess
import sys
from datetime import datetime

import httpx

from moi.config import DATA_DIR, get_settings
from moi.logging import get_logger

log = get_logger(__name__)

ALERT_LOG = DATA_DIR / "alerts.log"
_BANNER_SCRIPT = (
    'on run argv\ndisplay notification (item 1 of argv) with title "moi alert"\nend run'
)


def _local(text: str) -> None:
    """Append to the alert log and raise a desktop banner (best-effort)."""
    try:
        ALERT_LOG.parent.mkdir(exist_ok=True)
        with ALERT_LOG.open("a") as fh:
            fh.write(f"--- {datetime.now():%Y-%m-%d %H:%M}\n{text}\n")
    except OSError as exc:
        log.warning("alert_log_failed", error=type(exc).__name__)
    if sys.platform == "darwin":
        lines = text.splitlines()
        banner = (lines[1] if len(lines) > 1 else text).lstrip("• ")[:180]
        try:
            # The text is passed as an argument, never spliced into the script.
            subprocess.run(
                ["osascript", "-e", _BANNER_SCRIPT, "--", banner],
                check=False,
                timeout=10,
                capture_output=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("desktop_notify_failed", error=type(exc).__name__)


def send(text: str) -> bool:
    """Deliver an alert. Returns True when Telegram accepted it, False otherwise."""
    _local(text)
    s = get_settings()
    if not (s.telegram_bot_token and s.telegram_chat_id):
        log.warning("telegram_not_configured", note="alert kept in data/alerts.log only")
        return False
    try:
        resp = httpx.post(
            f"https://api.telegram.org/bot{s.telegram_bot_token}/sendMessage",
            json={"chat_id": s.telegram_chat_id, "text": text[:4000]},
            timeout=15,
        )
        resp.raise_for_status()
        return True
    except httpx.HTTPStatusError as exc:
        # Never log str(exc): the request URL embeds the bot token.
        log.warning("notify_failed", status=exc.response.status_code)
        return False
    except Exception as exc:
        log.warning("notify_failed", error=type(exc).__name__)
        return False
