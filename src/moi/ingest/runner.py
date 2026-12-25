"""Run every collector in sequence with per-step isolation (shared by CLI and weekly)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta

import duckdb

from moi.config import get_settings
from moi.logging import get_logger
from moi.universe import sync_universe

log = get_logger(__name__)

RETRY_DAYS = 14  # how far back the nightly job looks for stories still to label


def _run_watch(con: duckdb.DuckDBPyConnection) -> list[object]:
    from moi.orchestrator.watch import run_watch

    return list(run_watch(con))


def _run_swan(con: duckdb.DuckDBPyConnection) -> int:
    """Label the day's new stories and log where every driver and category stands."""
    from moi.swan.extract import extract_pending
    from moi.swan.state import assess_swan, log_states

    # Nightly, only recent stories: one the model keeps skipping is not re-sent forever
    # (`moi swan --backfill` covers the full history on demand).
    since = datetime.now() - timedelta(days=RETRY_DAYS)
    labelled, pending = extract_pending(con, since=since)
    log_states(con, assess_swan(con))
    if pending and not labelled:
        # States were still logged from what is stored, but the step must not read "ok".
        raise RuntimeError(f"story labelling returned nothing for {pending} stories")
    return labelled


def _score_predictions(con: duckdb.DuckDBPyConnection) -> int:
    from moi.learn.ledger import score_due

    return score_due(con)


Step = tuple[str, Callable[[duckdb.DuckDBPyConnection], int]]
YIELD_SECONDS = 20.0  # longer than a waiting job's poll (15 s), so it gets its turn


def _steps() -> list[Step]:
    from moi.ingest.congress import collect_congress
    from moi.ingest.edgar_13f import collect_13f
    from moi.ingest.edgar_form4 import collect_form4
    from moi.ingest.macro import collect_macro
    from moi.ingest.moves import sync_broker_moves
    from moi.ingest.news import collect_news
    from moi.ingest.polymarket import collect_polymarket
    from moi.ingest.prices import collect_prices
    from moi.ingest.social import collect_social

    settings = get_settings()
    return [
        # First and isolated like every other step: a universe.yaml typo must not
        # abort the whole nightly run before any collector fires.
        ("universe", sync_universe),
        ("prices", lambda con: collect_prices(con, years=settings.price_history_years)),
        ("13f", collect_13f),
        ("form4", collect_form4),
        ("congress", collect_congress),
        ("polymarket", collect_polymarket),
        ("news", collect_news),
        ("macro", collect_macro),
        # After prices (fresh closes size the estimates): snapshot the account when
        # TWS is up, diff vs the previous snapshot, and record any trade made outside
        # moi so the decision journal follows the IB portal silently.
        ("broker", sync_broker_moves),
        # Last: slowest step (external last30days engine, minutes per ticker) — its
        # per-ticker cadence window keeps most nightly runs a no-op.
        ("social", collect_social),
        # White Swan: after news and macro, so the day's stories and sensor data are in.
        # Logging the states nightly is what makes the record forward-looking.
        ("swan", _run_swan),
        ("learn", _score_predictions),
        # Urgent triggers ride on the nightly run: the standalone `moi watch` was never
        # scheduled, so stops, drawdown and a blind account would go unreported.
        ("watch", lambda con: len(_run_watch(con))),
    ]


def _run_step(step: Step, con: duckdb.DuckDBPyConnection) -> tuple[str, str]:
    name, fn = step
    try:
        return name, f"ok ({fn(con)} rows)"
    except Exception as exc:
        log.error("collect_step_failed", step=name, error=str(exc))
        return name, f"ERROR: {exc}"


def _mark_collected(con: duckdb.DuckDBPyConnection) -> None:
    # The weekly sitting skips its own collection when this one is recent.
    from moi.schedule.sitting import COLLECTED_KEY, mark

    mark(con, COLLECTED_KEY)


def collect_everything(con: duckdb.DuckDBPyConnection) -> list[tuple[str, str]]:
    """Run all collectors; a failing step is reported, not fatal. Returns (name, outcome)."""
    results = [_run_step(step, con) for step in _steps()]
    _mark_collected(con)
    return results


def collect_in_turns(
    connect: Callable[[], duckdb.DuckDBPyConnection], *, pause: float = YIELD_SECONDS
) -> list[tuple[str, str]]:
    """The same collection, letting go of the database between steps.

    DuckDB has one writer. The daily job used to hold the database from its first step
    to its last, and on a machine that sleeps that is most of a day: the hourly trading
    run found it busy through a whole session. Here each step opens the database, does
    its work and closes it, and the job then stays away for a moment so that a run that
    is waiting gets in before the next step starts. A step that cannot get the database
    is reported like any other failure; the rest still run.
    """
    import time

    results: list[tuple[str, str]] = []
    steps = _steps()
    for index, step in enumerate(steps):
        try:
            con = connect()
        except duckdb.IOException as exc:
            if index == 0:
                raise  # held before the job began: the caller reports it, as before
            log.error("collect_step_failed", step=step[0], error=str(exc))
            results.append((step[0], "ERROR: the database was busy"))
            continue
        try:
            results.append(_run_step(step, con))
            if index == len(steps) - 1:
                _mark_collected(con)
        finally:
            con.close()
        if pause and index < len(steps) - 1:
            time.sleep(pause)
    return results
