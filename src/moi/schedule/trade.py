"""Sending armed orders unattended: ``moi execute --armed``, run every hour by launchd.

Each run looks at the New York clock and does one of three things:

- **open** (09:35 to 15:50 ET on a trading day; to 12:50 on the three short days):
  reconcile earlier orders, check every
  order still live against the price now and cancel the ones that cannot fill where
  they are, then send whatever is left of the armed batch at the price now. A buy that
  is waiting for cash from a sell goes out an hour later, once the sell has filled.
  Under the owner's standing approval (``execute/standing.py``) it also queues and sends
  the sale of any position past its stop, and keeps the backstop stop orders at the
  broker in step with the positions.
- **after** (from the close to 20:00 ET): reconcile, put orders that lapsed unfilled back on the
  list for tomorrow, and send one summary of the day.
- **closed**: nothing, without touching the database or the broker.

The run places nothing the owner did not approve and arm (``execute/arming.py``) or
cover with the standing approval for stops, and every executor rail applies to every
order. Weekends and the exchange's holidays (``schedule/market_days.py``) are closed
days: an order sent on one would wait at the broker and fill at the next open, at a
price set days earlier.
"""

from __future__ import annotations

import json
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import duckdb

from moi.config import get_settings
from moi.db import get_control, set_control
from moi.execute import backstop
from moi.execute.arming import Armed, armable, armed_batch
from moi.execute.executor import (
    NOTHING_ARMED,
    PRICE_DISPUTE,
    SafetyError,
    execute_approved,
    reprice_working,
    sync_fills,
)
from moi.execute.standing import open_stop_ids, queue_stop_exits, recent_stop_ids, standing
from moi.logging import get_logger
from moi.report.notify import send, send_once
from moi.schedule.market_days import closes_at, holiday, is_session, previous_session
from moi.schedule.sitting import READY_KEY

log = get_logger(__name__)

NEW_YORK = ZoneInfo("America/New_York")
FIRST_ORDER = time(9, 35)  # a few minutes after the open: the opening auction is over
LAST_ORDER = time(15, 50)
CLOSE = time(16, 0)
STOP_BEFORE_CLOSE = timedelta(minutes=10)  # no new order in the closing minutes
WRAP_UP_UNTIL = time(20, 0)

COLLECT_OVERDUE = timedelta(hours=30)  # the daily collection runs every morning
REMIND_WITHIN = timedelta(days=5)  # a report older than this is last week's business
REFUSALS_KEY = "trade_refusals"  # the latest run's refusals, for the day's summary
PROBLEM = ("UNKNOWN", "ERROR", "HALTED")


def _new_york(now: datetime | None) -> datetime:
    return (now or datetime.now(NEW_YORK)).astimezone(NEW_YORK)


def market_phase(now: datetime | None = None) -> str:
    """'open', 'after' or 'closed', by the New York clock and the exchange's calendar."""
    ny = _new_york(now)
    if not is_session(ny.date()):
        return "closed"
    close = closes_at(ny.date())
    last_order = (datetime.combine(ny.date(), close) - STOP_BEFORE_CLOSE).time()
    if FIRST_ORDER <= ny.time() < last_order:
        return "open"
    if close <= ny.time() < WRAP_UP_UNTIL:
        return "after"
    return "closed"


def closed_because(now: datetime | None = None) -> str:
    """Why nothing is sent right now, in a few words (for the log and a run by hand)."""
    ny = _new_york(now)
    name = holiday(ny.date())
    if name:
        return f"the US market is closed for {name}"
    if is_session(ny.date()) and closes_at(ny.date()) != CLOSE:
        return f"the US market closes early today ({closes_at(ny.date()):%H:%M} New York time)"
    return "the US market is closed"


def last_close(now: datetime | None = None) -> datetime:
    """The most recent regular close, as a naive local time (how orders are stamped)."""
    ny = _new_york(now)
    day = previous_session(ny.date())
    close = datetime.combine(day, closes_at(day), tzinfo=NEW_YORK)
    if ny < close:
        day = previous_session(day - timedelta(days=1))
        close = datetime.combine(day, closes_at(day), tzinfo=NEW_YORK)
    return close.astimezone().replace(tzinfo=None)


def queue_url() -> str:
    return f"http://127.0.0.1:{get_settings().dashboard_port}/queue"


def _open_orders(con: duckdb.DuckDBPyConnection) -> int:
    row = con.execute(
        "SELECT count(*) FROM orders WHERE status IN ('submitted', 'unknown')"
    ).fetchone()
    return int(row[0]) if row else 0


def _reconcile(con: duckdb.DuckDBPyConnection, batch: Armed | None, now: datetime | None) -> None:
    if not _open_orders(con):
        return
    retry = set(batch.ids if batch else ()) | recent_stop_ids(con)
    try:
        lines = sync_fills(con, retry=retry, session_end=last_close(now))
    except (ConnectionError, TimeoutError):
        # A broker that is down or does not answer: the orders are checked again next hour,
        # and the rest of this run (the send has its own handling) still happens.
        log.warning("trade_sync_skipped", reason="broker unreachable or not answering")
        return
    for line in lines:
        log.info("trade_sync", line=line)


def _reprice(con: duckdb.DuckDBPyConnection, batch: Armed | None) -> None:
    """Before the send: an order from an earlier run that the market has moved away from
    is cancelled, so the send that follows places it again at the price now. A failure
    here never stops the run: the order simply stays where it is for another hour."""
    # A stop exit is re-priced only while the standing approval is in force: without it
    # the send would not place it again.
    stops = recent_stop_ids(con) if standing() is not None else set()
    retry = set(batch.ids if batch else ()) | stops
    try:
        lines = reprice_working(con, retry, wide=stops)
    except Exception as exc:  # whatever went wrong, the send that follows still runs
        log.warning("reprice_skipped", kind=type(exc).__name__, reason=str(exc)[:200])
        return
    for line in lines:
        log.info("trade_reprice", line=line)
    moved = [line for line in lines if "RE-PRICED" in line or "not confirmed" in line]
    if moved:
        send("moi re-priced orders:\n" + "\n".join(f"• {line}" for line in moved))


def _nudge_unarmed(con: duckdb.DuckDBPyConnection) -> None:
    """Once a week: the market is open and this week's suggestions were never armed.

    Only after a report from the last few days: an old queue is not worth a reminder.
    """
    raw = get_control(con, READY_KEY)
    try:
        ready_at = datetime.fromisoformat(raw) if raw else None
    except ValueError:
        ready_at = None
    if ready_at is None or datetime.now() - ready_at > REMIND_WITHIN:
        return
    row = con.execute("SELECT count(*) FROM suggestions WHERE status = 'PENDING'").fetchone()
    pending = int(row[0]) if row else 0
    approved = len(armable(con))
    if not pending and not approved:
        return
    parts = []
    if pending:
        parts.append(f"{pending} waiting for your decision")
    if approved:
        parts.append(f"{approved} approved but not armed")
    send_once(
        con,
        "unarmed",
        "moi weekly routine:\n"
        f"• Nothing is being sent this week: {', '.join(parts)}. Review at {queue_url()}",
        within=timedelta(days=6),
        level="warn",
    )


def _send_armed(con: duckdb.DuckDBPyConnection) -> list[str]:
    try:
        lines = execute_approved(con, armed=True)
    except (SafetyError, ConnectionError, TimeoutError) as exc:
        # The whole batch is held up (kill switch, broker down or not answering, placement
        # off): say so once a day, not once an hour.
        log.warning("armed_run_blocked", reason=str(exc)[:200])
        send_once(
            con,
            f"blocked:{datetime.now():%Y-%m-%d}",
            f"moi weekly routine:\n• Armed orders were not sent: {exc}",
            within=timedelta(hours=20),
            level="sos",
        )
        return []
    lines = [line for line in lines if line != NOTHING_ARMED]
    refused = [line for line in lines if line.startswith("REFUSED")]
    set_control(con, REFUSALS_KEY, json.dumps(refused))
    _refresh_disputed_prices(con, refused)
    sent = [line for line in lines if line.startswith("SUBMITTED")]
    problems = [line for line in lines if line.startswith(PROBLEM)]
    if sent or problems:
        body = [f"moi placed {len(sent)} order(s):"] if sent else ["moi order problem:"]
        body += [f"• {line}" for line in sent + problems]
        if refused:
            body.append(f"• {len(refused)} more waiting (retried every hour)")
        send("\n".join(body), level="sos" if problems else "ok")
    return lines


def _refresh_disputed_prices(con: duckdb.DuckDBPyConnection, refused: list[str]) -> None:
    """An order held because the stored price is far from the broker's (a split the
    price history has not caught up with): fetch that ticker's prices again, so the
    next run can send it. A restated history replaces the stored one."""
    tickers = sorted({line.split()[1].rstrip(":") for line in refused if PRICE_DISPUTE in line})
    if not tickers:
        return
    try:
        from moi.ingest.prices import collect_prices

        collect_prices(con, years=get_settings().price_history_years, tickers=tickers)
    except Exception as exc:  # the order simply waits for the next collection
        log.warning("disputed_prices_not_refreshed", tickers=tickers, error=str(exc)[:200])


def _day_summary(con: duckdb.DuckDBPyConnection, batch: Armed | None, now: datetime | None) -> None:
    """One message after the close, on a day something was sent or is still waiting."""
    ny = _new_york(now)
    session_start = (
        ny.replace(hour=0, minute=0, second=0, microsecond=0).astimezone().replace(tzinfo=None)
    )
    counts = {
        str(status): int(n)
        for status, n in con.execute(
            "SELECT status, count(*) FROM orders WHERE created_at >= ? GROUP BY status",
            [session_start],
        ).fetchall()
    }
    covered = set(batch.ids if batch else ()) | open_stop_ids(con)
    waiting = [row for row in armable(con) if row[0] in covered]
    if not counts and not waiting:
        return
    lines = [f"moi after the close ({ny:%a %d %b}):"]
    if counts:
        sent = sum(counts.values())
        detail = ", ".join(f"{n} {status}" for status, n in sorted(counts.items()))
        lines.append(f"• {sent} order(s) sent today: {detail}")
    if waiting:
        names = ", ".join(f"{action} {ticker}" for _sid, ticker, action, _tw in waiting)
        lines.append(f"• Still to send, retried at the next open: {names}")
        reasons = json.loads(get_control(con, REFUSALS_KEY) or "[]")
        lines += [f"• {reason}" for reason in reasons[:5]]
    send_once(con, f"summary:{ny:%Y-%m-%d}", "\n".join(lines), within=timedelta(hours=20))


def run_armed(con: duckdb.DuckDBPyConnection, now: datetime | None = None) -> list[str]:
    """One scheduled run. Returns the executor's lines (empty when nothing was tried)."""
    phase = market_phase(now)
    if phase == "closed":
        return []
    batch = armed_batch()
    _reconcile(con, batch, now)
    if phase == "after":
        _day_summary(con, batch, now)
        return []
    stops = bool(queue_stop_exits(con) or open_stop_ids(con)) and standing() is not None
    lines: list[str] = []
    if batch is None:
        _nudge_unarmed(con)
    if batch is not None or stops:
        _reprice(con, batch)
        lines = _send_armed(con)
    _keep_backstops(con)
    return lines


def _keep_backstops(con: duckdb.DuckDBPyConnection) -> None:
    """After the sends: one stop order at the broker per managed position.

    A failure here never stops the run. Stops already at the broker stay there whatever
    happens on this side.
    """
    try:
        lines = backstop.maintain(con)
    except (SafetyError, ConnectionError, TimeoutError) as exc:
        log.warning("backstops_not_checked", reason=str(exc)[:200])
        send_once(
            con,
            f"backstops:{datetime.now():%Y-%m-%d}",
            f"moi stops:\n• The stop orders at the broker were not checked: {exc}\n"
            "• Those already resting there stay in force.",
            within=timedelta(hours=20),
            level="warn",
        )
        return
    for line in lines:
        log.info("backstop", line=line)
    if lines:
        urgent = any(line.startswith(("SOLD", "PROBLEM", "REFUSED")) for line in lines)
        send(
            "moi stops at the broker:\n" + "\n".join(f"• {line}" for line in lines),
            level="sos" if urgent else "ok",
        )
