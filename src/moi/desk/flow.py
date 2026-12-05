"""One week, end to end: prepare the brief, let the desk work, submit through the rules.

The database is never held while the agent works (it can take an hour, and the
hourly jobs need the file). If the desk cannot produce a usable plan, the week falls
back to the rules' plan with the usual commentary, and the owner is told why.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import duckdb

from moi.config import get_settings
from moi.desk.book import BriefContract, DeskBook, DeskError, check_against, load_book
from moi.logging import get_logger

log = get_logger(__name__)

MAX_ATTEMPTS = 2  # a desk that failed twice this week gives way to the rules


def prepare(
    con: duckdb.DuckDBPyConnection, *, top_n: int = 12, require_broker: bool = False
) -> Path:
    """Read the broker, plan the rules' week and write the brief. Returns the folder."""
    from moi.desk.brief import write_brief
    from moi.features.store import build_features
    from moi.ingest.moves import detect_external_moves, match_moves_to_suggestions
    from moi.report import weekly
    from moi.schedule.sitting import BrokerUnavailable

    build_features(con)
    detect_external_moves(con)
    match_moves_to_suggestions(con)
    plan = weekly.plan_week(con, top_n=top_n)
    if require_broker and not plan.positions_known:
        raise BrokerUnavailable("the broker did not return the account's positions")
    return write_brief(con, plan)


def usable_book(folder: Path) -> tuple[DeskBook | None, str | None]:
    """The desk's plan if it can be used, else (None, why not)."""
    try:
        book = load_book(folder)
    except DeskError as exc:
        return None, str(exc)
    try:
        problems = check_against(book, BriefContract.load(folder))
    except (OSError, ValueError, KeyError) as exc:
        return None, f"brief.json unreadable: {exc}"
    # Undecided tickers follow the rules; anything else is the desk's mistake to report.
    serious = [p for p in problems if not p.startswith("no decision for")]
    if serious:
        return None, "the plan does not match the brief:\n- " + "\n- ".join(serious)
    return book, ("; ".join(problems) or None)


def build_week(
    connect: Callable[[], duckdb.DuckDBPyConnection],
    *,
    with_llm: bool = True,
    require_broker: bool = False,
    top_n: int = 12,
    use_desk: bool | None = None,
) -> Path:
    """Build this week's report and queue. Raises BrokerUnavailable like run_weekly."""
    from moi.desk.runner import attempts, run_desk
    from moi.report import weekly

    settings = get_settings().desk
    desk_on = (settings.enabled and with_llm) if use_desk is None else use_desk
    book: DeskBook | None = None
    note: str | None = None
    if desk_on:
        con = connect()
        try:
            folder = prepare(con, top_n=top_n, require_broker=require_broker)
        finally:
            con.close()
        if attempts(folder) >= MAX_ATTEMPTS:
            note = f"the desk failed {MAX_ATTEMPTS} times this week; the rules' plan applies"
        else:
            run = run_desk(folder)
            if run.ok:
                book, note = usable_book(folder)
                if book is not None:
                    book.model = run.model
            else:
                note = f"the desk did not finish: {run.error}"
        if book is None:
            _warn_fallback(note or "unknown")
    con = connect()
    try:
        return weekly.run_weekly(
            con,
            with_llm=with_llm,
            require_broker=require_broker,
            top_n=top_n,
            desk=book,
            desk_note=note,
        )
    finally:
        con.close()


def _warn_fallback(why: str) -> None:
    from moi.report.notify import send

    log.warning("desk_fallback", reason=why[:300])
    send(
        "moi weekly desk did not produce a plan; this week's queue is the rules' plan.\n"
        f"• {why[:600]}",
        level="warn",
    )
