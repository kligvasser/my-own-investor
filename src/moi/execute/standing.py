"""Standing approval for stops: the one kind of order that does not wait for Sunday.

Everything else moi sends was approved, order by order, at the weekly sitting. A stop
is different: it is a rule the owner agreed to in advance, and a stop that waits a week
for a click is not a stop. So the owner can give a *standing approval*
(``moi standing on``, with the unlock key when one is configured). While it is in force:

- a managed position that closes past its trailing stop is queued as a sale at the next
  daily check, already approved, and goes out at the next US market open;
- a wider stop order rests at the broker for every such position
  (``execute/backstop.py``), for the days the Mac is off.

What it does and does not do:

- It can only sell a whole position that is past its stop. It never buys, never trims.
- It is signed with the unlock key: a process that can write to ``data/`` but cannot
  read the key cannot grant it, and changing the key withdraws it.
- It bypasses only the weekly approval and the arming of the batch. Every executor rail
  still applies to each order: kill switch, whitelist, caps (a large sale goes in
  parts), no shorting, live sizing, paper-only unless live trading is allowed.
- It does not lapse. ``moi standing off`` withdraws it; the kill switch overrides it.
- Rejecting a queued stop exit on the approval page sticks for a week.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import duckdb

from moi.config import DATA_DIR, get_settings
from moi.execute.executor import SafetyError, _working_tickers, kill_switch_on
from moi.logging import get_logger
from moi.runlog import new_run_id

log = get_logger(__name__)

STANDING_FILE = DATA_DIR / "STANDING"
STOP_ORIGIN = "stop"
REJECTION_STICKS = timedelta(days=7)  # an exit the owner rejected is not queued again
RETRY_WINDOW = timedelta(days=14)  # a lapsed stop order is re-priced for this long
_SCOPE = "standing approval: stop exits and broker backstops"


@dataclass(frozen=True)
class Standing:
    granted_at: datetime


def _signature(key: str, granted_at: datetime) -> str:
    body = f"{_SCOPE}|{granted_at.isoformat()}"
    return hmac.new(key.encode(), body.encode(), hashlib.sha256).hexdigest()


def grant(key: str | None = None) -> Standing:
    """Give the standing approval. Raises SafetyError on a bad key or when order
    placement is switched off (an approval that could send nothing would only mislead)."""
    s = get_settings()
    if s.allow_live and not s.trading_unlock_key:
        raise SafetyError(
            "live trading is allowed but MOI_TRADING_UNLOCK_KEY is not set — set it in .env "
            "so that a standing approval on a live account needs a secret"
        )
    if s.trading_unlock_key and not (
        key and hmac.compare_digest(key.strip(), s.trading_unlock_key)
    ):
        log.warning("standing_rejected")
        raise SafetyError("invalid unlock key")
    if s.ibkr.readonly:
        raise SafetyError(
            "order placement is switched off — set MOI_IBKR__READONLY=false in .env first"
        )
    now = datetime.now().replace(microsecond=0)
    STANDING_FILE.parent.mkdir(parents=True, exist_ok=True)
    STANDING_FILE.write_text(
        json.dumps(
            {
                "granted_at": now.isoformat(),
                "signature": _signature(s.trading_unlock_key or "", now),
            }
        )
    )
    log.warning("standing_granted")
    return Standing(granted_at=now)


def revoke() -> None:
    """Withdraw the standing approval. Orders already at the broker are not affected:
    ``backstop.maintain`` cancels the resting stops on its next run."""
    if STANDING_FILE.exists():
        STANDING_FILE.unlink()
        log.warning("standing_revoked")


def standing() -> Standing | None:
    """The standing approval if one is in force: present and correctly signed."""
    if not STANDING_FILE.exists():
        return None
    try:
        raw = json.loads(STANDING_FILE.read_text())
        granted_at = datetime.fromisoformat(raw["granted_at"])
        signature = str(raw["signature"])
    except (ValueError, KeyError, TypeError):
        log.warning("standing_file_unreadable")
        return None
    expected = _signature(get_settings().trading_unlock_key or "", granted_at)
    if not hmac.compare_digest(signature, expected):
        log.warning("standing_file_signature_mismatch")
        return None
    return Standing(granted_at=granted_at)


def open_stop_ids(con: duckdb.DuckDBPyConnection) -> set[str]:
    """Stop exits that are approved and may still need an order."""
    return {
        str(i)
        for (i,) in con.execute(
            "SELECT id FROM suggestions WHERE status = 'APPROVED' AND origin = ?", [STOP_ORIGIN]
        ).fetchall()
    }


def recent_stop_ids(con: duckdb.DuckDBPyConnection, now: datetime | None = None) -> set[str]:
    """Every recent stop exit, sent or not: an order of theirs that lapses unfilled at
    the close goes back on the list, like one from the armed batch."""
    return {
        str(i)
        for (i,) in con.execute(
            "SELECT id FROM suggestions WHERE origin = ? AND created_at >= ?",
            [STOP_ORIGIN, (now or datetime.now()) - RETRY_WINDOW],
        ).fetchall()
    }


def _armed_exits(con: duckdb.DuckDBPyConnection) -> set[str]:
    """Tickers whose whole position is already on its way out under the armed weekly
    batch: a second, standing, sale of the same shares would only be refused."""
    from moi.execute.arming import armed_batch

    batch = armed_batch()
    if batch is None or not batch.ids:
        return set()
    marks = ", ".join("?" for _ in batch.ids)
    return {
        str(t)
        for (t,) in con.execute(
            f"""SELECT ticker FROM suggestions
                WHERE status = 'APPROVED' AND action = 'SELL'
                  AND coalesce(target_weight, 0) <= 0 AND id IN ({marks})""",
            list(batch.ids),
        ).fetchall()
    }


def _last_friday(day: date) -> date:
    return day - timedelta(days=(day.weekday() - 4) % 7)


def queue_stop_exits(con: duckdb.DuckDBPyConnection, now: datetime | None = None) -> list[str]:
    """Queue a sale, already approved, for every position past its trailing stop.

    Runs before each unattended send. Returns the tickers newly queued (and tells the
    owner about them). Without a standing approval, with order placement off or with
    the kill switch on, it does nothing: the daily watch still reports the breach.

    A position whose full sale is already approved and armed in the weekly batch is
    left to that batch.

    A queued exit is withdrawn again when its stop no longer holds at the next check
    (the price closed back inside the stop, or the position is gone) and no order of
    its is working: the rule is re-read every day, exactly as the weekly report does.
    """
    from moi.risk.engine import assess

    if standing() is None or get_settings().ibkr.readonly or kill_switch_on(con):
        return []
    now = now or datetime.now()
    report = assess(con, now=now)
    forced = report.forced_exits
    weights = {p.ticker: p.weight for p in report.positions}
    working = _working_tickers(con)
    leaving = _armed_exits(con)

    for sid, ticker in con.execute(
        "SELECT id, ticker FROM suggestions WHERE status = 'APPROVED' AND origin = ?",
        [STOP_ORIGIN],
    ).fetchall():
        if ticker not in forced and ticker not in working:
            con.execute(
                "UPDATE suggestions SET status = 'SUPERSEDED', decided_at = ? WHERE id = ?",
                [now, sid],
            )
            log.info("stop_exit_withdrawn", ticker=ticker)

    queued: list[tuple[str, str]] = []
    for ticker, reason in forced.items():
        if weights.get(ticker, 0.0) <= 0 or ticker in working or ticker in leaving:
            continue
        # The account was last read at ``snapshot_at``: a sale filled since then means
        # the position on file is already gone.
        sold_since = con.execute(
            """SELECT 1 FROM orders WHERE ticker = ? AND side = 'SELL'
               AND (status = 'filled' OR coalesce(filled_qty, 0) > 0) AND filled_at > ?""",
            [ticker, report.snapshot_at],
        ).fetchone()
        standing_or_rejected = con.execute(
            """SELECT 1 FROM suggestions WHERE ticker = ? AND origin = ?
               AND (status = 'APPROVED' OR (status = 'REJECTED' AND decided_at >= ?))""",
            [ticker, STOP_ORIGIN, now - REJECTION_STICKS],
        ).fetchone()
        if sold_since or standing_or_rejected:
            continue
        con.execute(
            """INSERT INTO suggestions
               (id, created_at, week_end, ticker, action, current_weight, target_weight,
                thesis, status, decided_at, origin)
               VALUES (?, ?, ?, ?, 'SELL', ?, 0.0, ?, 'APPROVED', ?, ?)""",
            [
                new_run_id(),
                now,
                _last_friday(now.date()),
                ticker,
                weights[ticker],
                f"[stop exit; standing approval] {reason}",
                now,
                STOP_ORIGIN,
            ],
        )
        queued.append((ticker, reason))
        log.warning("stop_exit_queued", ticker=ticker, reason=reason)

    if queued:
        from moi.report.notify import send

        lines = ["moi stop exit (your standing approval):"]
        lines += [f"• SELL {ticker}: {reason}" for ticker, reason in queued]
        lines.append(
            "• Goes out at the next US market open. `moi standing off` or the kill switch "
            "stops it; rejecting it on the approval page holds it for a week."
        )
        send("\n".join(lines), level="sos")
    return [ticker for ticker, _ in queued]
