"""Notifications: Telegram when configured, always a local log and a desktop banner.

An alert that reaches nobody is not an alert. Every message is appended to
``data/alerts.log`` and, on macOS, raised as a desktop banner, whether or not Telegram
is set up. A Telegram message that could not be delivered (no network, Telegram down)
is kept in an outbox and sent by a later run, marked with the time it was meant for.

Levels say how loud a message is:

- ``sos``     needs the owner now: a stop, the drawdown ladder, an order in doubt, a
  job that stopped working. Always rings.
- ``warn``    needs the owner soon: a login, an approval, stale data.
- ``ok``      good news that closes something: orders placed, a job recovered.
- ``info``    routine: digests and summaries.
"""

from __future__ import annotations

import html as html_lib
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import duckdb

from moi.config import DATA_DIR
from moi.logging import get_logger
from moi.report import telegram

log = get_logger(__name__)

ALERT_LOG = DATA_DIR / "alerts.log"
OUTBOX = DATA_DIR / "outbox.jsonl"
OUTBOX_KEEP = timedelta(days=3)  # an undelivered message older than this is dropped
OUTBOX_MAX = 50
BANNERS = sys.platform == "darwin"  # desktop banners, macOS only
ICONS = {"sos": "🆘", "warn": "⚠️", "ok": "✅", "info": ""}
_BANNER_SCRIPT = (
    'on run argv\ndisplay notification (item 1 of argv) with title "moi alert"\nend run'
)
_TAG = re.compile(r"<[^>]+>")
_URL_QUERY = re.compile(r"(https?://[^\s?'\"<>]+)\?[^\s'\"<>]*")
_BOT_TOKEN = re.compile(r"bot\d+:[\w-]+")


def esc(value: object) -> str:
    """Escape a value for a Telegram HTML message."""
    return html_lib.escape(str(value), quote=False)


def _plain(text: str) -> str:
    return html_lib.unescape(_TAG.sub("", text))


def redact(text: str) -> str:
    """Drop what must not leave the machine by accident: URL query strings (API keys
    travel there, and error messages quote the URL) and bot tokens."""
    return _BOT_TOKEN.sub("bot<redacted>", _URL_QUERY.sub(r"\1?<redacted>", text))


def _local(text: str) -> None:
    """Append to the alert log and raise a desktop banner (best-effort)."""
    try:
        ALERT_LOG.parent.mkdir(exist_ok=True)
        with ALERT_LOG.open("a") as fh:
            fh.write(f"--- {datetime.now():%Y-%m-%d %H:%M}\n{text}\n")
    except OSError as exc:
        log.warning("alert_log_failed", error=type(exc).__name__)
    _banner(text)


def _banner(text: str) -> None:
    if BANNERS:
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


# --------------------------------------------------------------------------- #
# Outbox: Telegram messages that could not be delivered yet
# --------------------------------------------------------------------------- #
def _read_outbox() -> list[dict[str, object]]:
    try:
        lines = OUTBOX.read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _write_outbox(entries: list[dict[str, object]]) -> None:
    try:
        if not entries:
            OUTBOX.unlink(missing_ok=True)
            return
        OUTBOX.parent.mkdir(exist_ok=True)
        OUTBOX.write_text("".join(json.dumps(e) + "\n" for e in entries[-OUTBOX_MAX:]))
    except OSError as exc:
        log.warning("outbox_write_failed", error=type(exc).__name__)


def _queue(text: str, *, html: bool, silent: bool) -> None:
    entry: dict[str, object] = {
        "at": datetime.now().isoformat(timespec="minutes"),
        "text": text,
        "html": html,
        "silent": silent,
    }
    _write_outbox([*_read_outbox(), entry])


def flush_outbox() -> int:
    """Try to deliver what is waiting. Returns how many messages went out."""
    entries = _read_outbox()
    if not entries or not telegram.configured():
        return 0
    cutoff = datetime.now() - OUTBOX_KEEP
    sent = 0
    left: list[dict[str, object]] = []
    for i, entry in enumerate(entries):
        try:
            at = datetime.fromisoformat(str(entry["at"]))
            text = str(entry["text"])
        except (KeyError, ValueError):
            continue
        if at < cutoff:
            continue
        is_html = bool(entry.get("html"))
        note = f"(delayed, from {at:%a %H:%M})"
        try:
            telegram.send_message(f"{note}\n{text}", html=is_html, silent=bool(entry.get("silent")))
            sent += 1
        except RuntimeError as exc:
            log.warning("outbox_still_waiting", reason=str(exc), waiting=len(entries) - i)
            left = entries[i:]  # keep the order; try all of them again next time
            break
    _write_outbox(left)
    return sent


# --------------------------------------------------------------------------- #
# Sending
# --------------------------------------------------------------------------- #
def send(text: str, *, level: str = "info", html: bool = False, silent: bool = False) -> bool:
    """Deliver a message. Returns True when Telegram accepted it, False otherwise.

    ``html`` text must already be escaped (``esc``); the local log and the banner get
    the plain version.
    """
    icon = ICONS.get(level, "")
    body = redact(f"{icon} {text}" if icon else text)
    _local(_plain(body) if html else body)
    if not telegram.configured():
        log.warning("telegram_not_configured", note="alert kept in data/alerts.log only")
        return False
    flush_outbox()
    try:
        telegram.send_message(body, html=html, silent=silent and level != "sos")
        return True
    except RuntimeError as exc:
        log.warning("notify_failed", reason=str(exc))
        _queue(body, html=html, silent=silent)
        return False


def send_file(path: Path, caption: str = "") -> bool:
    """Upload a file to Telegram. Best-effort: False when not configured or it failed."""
    if not telegram.configured():
        return False
    try:
        telegram.send_document(path, caption=caption)
        return True
    except (RuntimeError, OSError) as exc:
        log.warning("notify_file_failed", reason=str(exc)[:120])
        return False


def send_once(
    con: duckdb.DuckDBPyConnection,
    key: str,
    text: str,
    *,
    within: timedelta,
    level: str = "info",
    html: bool = False,
    silent: bool = False,
) -> bool:
    """Deliver ``text`` unless something with this key went out within the cool-down.

    For the scheduled routine, which runs every hour and must say a thing once.
    Returns True when the message was sent now.
    """
    now = datetime.now()
    row = con.execute(
        "SELECT last_sent FROM alerts_sent WHERE kind = 'routine' AND key = ?", [key]
    ).fetchone()
    if row and now - row[0] < within:
        return False
    con.execute(
        "INSERT OR REPLACE INTO alerts_sent (kind, key, last_sent) VALUES ('routine', ?, ?)",
        [key, now],
    )
    send(text, level=level, html=html, silent=silent)
    return True
