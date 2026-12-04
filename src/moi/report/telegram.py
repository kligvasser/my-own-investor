"""Telegram transport: one bot, one chat, outgoing only.

Nothing here reads messages or accepts commands. Errors never carry the request URL,
which holds the bot token.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any

import httpx

from moi.config import get_settings
from moi.logging import get_logger

log = get_logger(__name__)

MAX_TEXT = 4000  # Telegram refuses anything over 4096 characters
MAX_CAPTION = 1000  # its limit for a document caption is 1024
TIMEOUT = 15.0
_transport = httpx.post  # the one place a request leaves; tests replace it


class Rejected(RuntimeError):
    """Telegram refused this message (bad request, bad markup). Sending it again won't help."""


def configured() -> bool:
    s = get_settings()
    return bool(s.telegram_bot_token and s.telegram_chat_id)


def _post(method: str, *, data: dict[str, Any], files: dict[str, Any] | None = None) -> None:
    """One Bot API call. Raises RuntimeError with no token in it."""
    s = get_settings()
    url = f"https://api.telegram.org/bot{s.telegram_bot_token}/{method}"
    try:
        if files is None:
            resp = _transport(url, json=data, timeout=TIMEOUT)
        else:
            resp = _transport(url, data=data, files=files, timeout=TIMEOUT * 4)
    except httpx.HTTPError as exc:
        # Never str(exc): it embeds the URL.
        raise RuntimeError(f"Telegram {method} failed: {type(exc).__name__}") from None
    if resp.status_code != 200:
        detail = ""
        with contextlib.suppress(ValueError):
            detail = str(resp.json().get("description", ""))[:120]
        message = f"Telegram {method} failed: HTTP {resp.status_code} {detail}".rstrip()
        # 4xx is about the message itself (except 429, too many requests): retrying the
        # same text fails the same way. 5xx and 429 are worth another try later.
        if 400 <= resp.status_code < 500 and resp.status_code != 429:
            raise Rejected(message)
        raise RuntimeError(message)


def clip_lines(text: str, limit: int = MAX_TEXT) -> str:
    """Shorten to ``limit`` by dropping whole lines from the end.

    A cut in the middle of a line could split an HTML tag or entity, and Telegram
    rejects the whole message for that.
    """
    if len(text) <= limit:
        return text
    kept: list[str] = []
    size = 0
    for line in text.splitlines():
        if size + len(line) + 1 > limit - 2:
            break
        kept.append(line)
        size += len(line) + 1
    return "\n".join([*kept, "…"])


def send_message(text: str, *, html: bool = False, silent: bool = False) -> None:
    """Send to the configured chat, or raise RuntimeError. ``html`` text must be escaped."""
    data: dict[str, Any] = {
        "chat_id": get_settings().telegram_chat_id,
        "text": clip_lines(text),
        "disable_web_page_preview": True,
    }
    if html:
        data["parse_mode"] = "HTML"
    if silent:
        data["disable_notification"] = True
    _post("sendMessage", data=data)


def send_document(path: Path, *, caption: str = "", silent: bool = True) -> None:
    """Upload a file to the configured chat, or raise RuntimeError."""
    data: dict[str, Any] = {
        "chat_id": get_settings().telegram_chat_id,
        "caption": caption[:MAX_CAPTION],
        "disable_notification": "true" if silent else "false",
    }
    with path.open("rb") as fh:
        _post("sendDocument", data=data, files={"document": (path.name, fh)})
