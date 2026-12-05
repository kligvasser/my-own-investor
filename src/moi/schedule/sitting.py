"""The weekly sitting, prepared unattended: ``moi weekly --auto``.

launchd starts this every hour through the sitting day and the morning after. A run:

1. stops at once if this week's report is already built (or one built a day or two
   early was named as this sitting's with ``moi weekly --early``);
2. refreshes the data if the daily collection has not run in the last half day;
3. waits for the broker. The report sizes every order against the live account, so it
   needs TWS logged in; a report built blind would queue nothing. If TWS is not
   reachable the owner is told once, and the run keeps polling until it gives way to
   the next hourly start;
4. builds the report, queues the suggestions, and tells the owner they are ready.

A report that was built but never announced (the run died in between) is announced by
the next run. If the last scheduled run of the week finds no report, the owner gets an
SOS: no report means no orders that week.

So the owner's part is to log in to TWS and wait for the notification.
"""

from __future__ import annotations

import socket
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime, timedelta

import duckdb

from moi.config import get_settings
from moi.db import get_control, set_control
from moi.logging import get_logger
from moi.report.notify import send_once

log = get_logger(__name__)

READY_KEY = "weekly_ready_at"  # set by run_weekly when a report was built on a live book
ANNOUNCED_KEY = "weekly_announced_at"  # set once the owner was told the report is ready
COLLECTED_KEY = "collect_finished_at"  # set by the collectors' runner
EARLY_KEY = "weekly_early_for"  # the one sitting day an early report stands in for
EARLY_WITHIN = timedelta(days=2)  # how long before its sitting day that report may be built
COLLECT_FRESH = timedelta(hours=12)
FIRST_HOUR = 7  # the sitting runs start at this hour on the sitting day …
LAST_HOUR = 15  # … and run until this hour the morning after
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


class BrokerUnavailable(RuntimeError):
    """The broker could not be read, so no report was built."""


def weekday_index(name: str) -> int:
    """0 = Monday … 6 = Sunday, from a day name such as 'sunday'."""
    try:
        return WEEKDAYS.index(name.strip().lower())
    except ValueError as exc:
        raise ValueError(f"weekly_day must be a day name, got {name!r}") from exc


def window_start(now: datetime, weekday: int) -> datetime:
    """Midnight of the most recent sitting day: a report built since then is this week's."""
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return start - timedelta(days=(now.weekday() - weekday) % 7)


def _since(con: duckdb.DuckDBPyConnection, key: str) -> datetime | None:
    raw = get_control(con, key)
    try:
        return datetime.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def mark(con: duckdb.DuckDBPyConnection, key: str) -> None:
    set_control(con, key, datetime.now().isoformat(timespec="seconds"))


def hold_early(con: duckdb.DuckDBPyConnection, now: datetime | None = None) -> datetime:
    """Let the report already built stand in for the coming sitting day.

    For the week the owner sits down a day or two early: the scheduled routine then
    leaves that report, its queue, the approvals and the armed batch alone on the
    sitting day. One time only: the mark names that day, and the week after runs as
    usual. Returns the sitting day; raises ValueError when there is no recent report.
    """
    now = now or datetime.now()
    coming = window_start(now, weekday_index(get_settings().weekly_day)) + timedelta(days=7)
    ready_at = _since(con, READY_KEY)
    if ready_at is None or coming - ready_at > EARLY_WITHIN:
        raise ValueError(
            f"no report built in the two days before {coming:%A %-d %B} — "
            "build it first (`moi weekly`)"
        )
    set_control(con, EARLY_KEY, coming.date().isoformat())
    log.info("sitting_held_early", stands_in_for=coming.date().isoformat())
    return coming


def _dashboard_up() -> bool:
    try:
        with socket.create_connection(("127.0.0.1", get_settings().dashboard_port), timeout=0.5):
            return True
    except OSError:
        return False


def announce(con: duckdb.DuckDBPyConnection) -> None:
    """Tell the owner the report is ready and, on macOS, open the approval page."""
    from moi.report.digest import send_ready
    from moi.schedule.trade import queue_url

    mark(con, ANNOUNCED_KEY)  # first: a crash while sending costs the message, not a loop
    if send_ready(con) and sys.platform == "darwin" and _dashboard_up():
        subprocess.run(["open", queue_url()], check=False, timeout=10, capture_output=True)


def _last_run(now: datetime, start: datetime) -> bool:
    """Is this the last scheduled run of the week (the morning after, from LAST_HOUR)?"""
    return now - start >= timedelta(days=1, hours=LAST_HOUR)


def _missed(con: duckdb.DuckDBPyConnection, now: datetime, start: datetime) -> None:
    if _last_run(now, start):
        send_once(
            con,
            f"missed {start:%Y-%m-%d}",
            "moi weekly report:\n• Not built this week: TWS was never reachable. No orders "
            "go out until there is a report. Log in to TWS and run `moi weekly`.",
            within=timedelta(days=6),
            level="sos",
        )


def run_sitting(
    connect: Callable[[], duckdb.DuckDBPyConnection],
    *,
    with_llm: bool = True,
    wait_minutes: float = 50,
    poll_seconds: float = 30,
    now: datetime | None = None,
) -> str:
    """One scheduled run. Returns 'done' (already built), 'waiting' or 'ready'."""
    from moi.desk.flow import build_week
    from moi.ingest.runner import collect_everything
    from moi.ops import tws_reachable

    now = now or datetime.now()
    start = window_start(now, weekday_index(get_settings().weekly_day))
    con = connect()
    try:
        ready_at = _since(con, READY_KEY)
        early = get_control(con, EARLY_KEY) == start.date().isoformat()
        if ready_at is not None and (ready_at >= start or early):
            announced = _since(con, ANNOUNCED_KEY)
            if announced is None or announced < ready_at:
                announce(con)
            return "done"
        collected = _since(con, COLLECTED_KEY)
        if collected is None or now - collected > COLLECT_FRESH:
            for name, outcome in collect_everything(con):
                log.info("sitting_collect_step", step=name, outcome=outcome)
        if not tws_reachable():
            send_once(
                con,
                "login",
                "moi weekly report:\n• Waiting for TWS. Log in and the report builds itself.",
                within=timedelta(hours=20),
                level="warn",
            )
    finally:
        con.close()  # never hold the database while waiting for a login

    deadline = time.monotonic() + wait_minutes * 60
    while not tws_reachable():
        if time.monotonic() >= deadline:
            log.info("sitting_waiting", reason="broker not reachable")
            con = connect()
            try:
                _missed(con, now, start)
            finally:
                con.close()
            return "waiting"
        time.sleep(poll_seconds)

    # The desk (when on) works for up to an hour: build_week holds the database only
    # while preparing and submitting, never while the agent thinks.
    try:
        build_week(connect, with_llm=with_llm, require_broker=True)
    except BrokerUnavailable as exc:
        log.info("sitting_waiting", reason="broker reachable but the account was not read")
        con = connect()
        try:
            send_once(
                con,
                "broker unreadable",
                "moi weekly report:\n• TWS answers but the account could not be read "
                f"({exc}). Check that the API is enabled and not read-only-blocked; the "
                "next hourly run tries again.",
                within=timedelta(hours=20),
                level="warn",
            )
            _missed(con, now, start)
        finally:
            con.close()
        return "waiting"
    con = connect()
    try:
        announce(con)
        return "ready"
    finally:
        con.close()
