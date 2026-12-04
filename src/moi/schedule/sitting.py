"""The weekly sitting, prepared unattended: ``moi weekly --auto``.

launchd starts this every hour through the sitting day and the morning after. A run:

1. stops at once if this week's report is already built;
2. refreshes the data if the daily collection has not run in the last half day;
3. waits for the broker. The report sizes every order against the live account, so it
   needs TWS logged in; a report built blind would queue nothing. If TWS is not
   reachable the owner is told once, and the run keeps polling until it gives way to
   the next hourly start;
4. builds the report, queues the suggestions, and tells the owner they are ready.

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
COLLECTED_KEY = "collect_finished_at"  # set by the collectors' runner
COLLECT_FRESH = timedelta(hours=12)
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

    if send_ready(con) and sys.platform == "darwin" and _dashboard_up():
        subprocess.run(["open", queue_url()], check=False, timeout=10, capture_output=True)


def run_sitting(
    connect: Callable[[], duckdb.DuckDBPyConnection],
    *,
    with_llm: bool = True,
    wait_minutes: float = 50,
    poll_seconds: float = 30,
    now: datetime | None = None,
) -> str:
    """One scheduled run. Returns 'done' (already built), 'waiting' or 'ready'."""
    from moi.ingest.runner import collect_everything
    from moi.ops import tws_reachable
    from moi.report.weekly import run_weekly

    now = now or datetime.now()
    start = window_start(now, weekday_index(get_settings().weekly_day))
    con = connect()
    try:
        ready_at = _since(con, READY_KEY)
        if ready_at is not None and ready_at >= start:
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
            return "waiting"
        time.sleep(poll_seconds)

    con = connect()
    try:
        try:
            run_weekly(con, with_llm=with_llm, require_broker=True)
        except BrokerUnavailable:
            log.info("sitting_waiting", reason="broker reachable but the account was not read")
            return "waiting"
        announce(con)
        return "ready"
    finally:
        con.close()
