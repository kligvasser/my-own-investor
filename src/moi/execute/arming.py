"""Arming: the one act that lets approved orders go out with nobody at the keyboard.

``moi execute`` asks for a typed confirmation at the moment of sending. The weekly
routine moves that confirmation to the moment of approval: after reviewing the queue,
the owner *arms* the batch (with the unlock key, when one is configured). The scheduled
job (``moi execute --armed``) may then send exactly those suggestions, and nothing else.

What arming does and does not do:

- It freezes a list of suggestion ids. An approval given later is not in the list and
  is not sent until the owner arms again.
- It lapses after ``arm_days``. A new weekly report voids the approvals behind it and
  clears it at once.
- It is signed with the unlock key, so a process that can write to ``data/`` but cannot
  read the key cannot extend or forge it.
- It bypasses only the interactive rails (typed confirmation, the 60-minute unlock
  window). Every other rail in ``executor`` still applies to each order: kill switch,
  whitelist, caps, no shorting, no margin, approval age, live sizing.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import datetime, timedelta

import duckdb

from moi.config import DATA_DIR, get_settings
from moi.execute.executor import SafetyError, outdated_suggestions
from moi.execute.queue import approved_unexecuted
from moi.logging import get_logger

log = get_logger(__name__)

ARMED_FILE = DATA_DIR / "ARMED"


@dataclass(frozen=True)
class Armed:
    ids: tuple[str, ...]
    armed_at: datetime
    expires_at: datetime


def _signature(key: str, ids: tuple[str, ...], armed_at: datetime, expires_at: datetime) -> str:
    body = "|".join([*ids, armed_at.isoformat(), expires_at.isoformat()])
    return hmac.new(key.encode(), body.encode(), hashlib.sha256).hexdigest()


def armable(con: duckdb.DuckDBPyConnection) -> list[tuple[str, str, str, float | None]]:
    """Approved suggestions that could be armed now: (id, ticker, action, target weight)."""
    outdated = outdated_suggestions(con)
    return [
        (str(sid), str(ticker), str(action), tw)
        for sid, ticker, action, _cw, tw in approved_unexecuted(con)
        if sid not in outdated
    ]


def arm(con: duckdb.DuckDBPyConnection, key: str | None = None) -> Armed:
    """Arm every approved suggestion from the current weekly run.

    Raises SafetyError on a bad key, when order placement is switched off, or when
    there is nothing to arm.
    """
    s = get_settings()
    if s.allow_live and not s.trading_unlock_key:
        raise SafetyError(
            "live trading is allowed but MOI_TRADING_UNLOCK_KEY is not set — set it in .env "
            "so that arming a live account needs a secret"
        )
    if s.trading_unlock_key and not (
        key and hmac.compare_digest(key.strip(), s.trading_unlock_key)
    ):
        log.warning("arming_rejected")
        raise SafetyError("invalid unlock key")
    if s.ibkr.readonly:
        raise SafetyError(
            "order placement is switched off — set MOI_IBKR__READONLY=false in .env, "
            "run `moi schedule install` to restart the dashboard, then arm"
        )
    ids = tuple(sorted(sid for sid, *_ in armable(con)))
    if not ids:
        raise SafetyError("nothing approved to arm")
    now = datetime.now().replace(microsecond=0)
    batch = Armed(ids=ids, armed_at=now, expires_at=now + timedelta(days=s.arm_days))
    ARMED_FILE.parent.mkdir(parents=True, exist_ok=True)
    ARMED_FILE.write_text(
        json.dumps(
            {
                "ids": list(batch.ids),
                "armed_at": batch.armed_at.isoformat(),
                "expires_at": batch.expires_at.isoformat(),
                "signature": _signature(s.trading_unlock_key or "", *_fields(batch)),
            }
        )
    )
    log.warning("armed", orders=len(ids), until=batch.expires_at.isoformat())
    return batch


def _fields(batch: Armed) -> tuple[tuple[str, ...], datetime, datetime]:
    return batch.ids, batch.armed_at, batch.expires_at


def disarm() -> None:
    """Withdraw the armed batch. Orders already sent are not affected."""
    if ARMED_FILE.exists():
        ARMED_FILE.unlink()
        log.warning("disarmed")


def armed_batch(now: datetime | None = None) -> Armed | None:
    """The armed batch if one is in force: present, correctly signed and not lapsed."""
    if not ARMED_FILE.exists():
        return None
    try:
        raw = json.loads(ARMED_FILE.read_text())
        batch = Armed(
            ids=tuple(str(i) for i in raw["ids"]),
            armed_at=datetime.fromisoformat(raw["armed_at"]),
            expires_at=datetime.fromisoformat(raw["expires_at"]),
        )
        signature = str(raw["signature"])
    except (ValueError, KeyError, TypeError):
        log.warning("armed_file_unreadable")
        return None
    expected = _signature(get_settings().trading_unlock_key or "", *_fields(batch))
    if not hmac.compare_digest(signature, expected):
        log.warning("armed_file_signature_mismatch")
        return None
    if batch.expires_at <= (now or datetime.now()):
        return None
    return batch
