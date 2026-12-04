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


def collect_everything(con: duckdb.DuckDBPyConnection) -> list[tuple[str, str]]:
    """Run all collectors; a failing step is reported, not fatal. Returns (name, outcome)."""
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

    steps: list[tuple[str, Callable[[], int]]] = [
        # First and isolated like every other step: a universe.yaml typo must not
        # abort the whole nightly run before any collector fires.
        ("universe", lambda: sync_universe(con)),
        ("prices", lambda: collect_prices(con, years=settings.price_history_years)),
        ("13f", lambda: collect_13f(con)),
        ("form4", lambda: collect_form4(con)),
        ("congress", lambda: collect_congress(con)),
        ("polymarket", lambda: collect_polymarket(con)),
        ("news", lambda: collect_news(con)),
        ("macro", lambda: collect_macro(con)),
        # After prices (fresh closes size the estimates): snapshot the account when
        # TWS is up, diff vs the previous snapshot, and record any trade made outside
        # moi so the decision journal follows the IB portal silently.
        ("broker", lambda: sync_broker_moves(con)),
        # Last: slowest step (external last30days engine, minutes per ticker) — its
        # per-ticker cadence window keeps most nightly runs a no-op.
        ("social", lambda: collect_social(con)),
        # White Swan: after news and macro, so the day's stories and sensor data are in.
        # Logging the states nightly is what makes the record forward-looking.
        ("swan", lambda: _run_swan(con)),
        ("learn", lambda: _score_predictions(con)),
        # Urgent triggers ride on the nightly run: the standalone `moi watch` was never
        # scheduled, so stops, drawdown and a blind account would go unreported.
        ("watch", lambda: len(_run_watch(con))),
    ]
    results: list[tuple[str, str]] = []
    for name, fn in steps:
        try:
            results.append((name, f"ok ({fn()} rows)"))
        except Exception as exc:
            log.error("collect_step_failed", step=name, error=str(exc))
            results.append((name, f"ERROR: {exc}"))
    # The weekly sitting skips its own collection when this one is recent.
    from moi.schedule.sitting import COLLECTED_KEY, mark

    mark(con, COLLECTED_KEY)
    return results
