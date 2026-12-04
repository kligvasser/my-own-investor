"""Turn target-vs-current portfolio deltas into suggestion rows (the approval queue)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import duckdb
import pandas as pd

from moi.logging import get_logger
from moi.runlog import new_run_id

log = get_logger(__name__)

WEIGHT_BAND = 0.02  # ignore drifts smaller than 2% of the book (churn hysteresis)
URGENT_BAND = 0.005  # a change a risk rule demands is not churn
EMPTY_BOOK = "CASH"  # placeholder snapshot row for an account with no positions


@dataclass
class Action:
    ticker: str
    action: str  # BUY | ADD | TRIM | SELL
    current_weight: float
    target_weight: float
    score: float | None = None
    thesis: str | None = None
    bear_case: str | None = None
    confidence: str = "moderate"
    risk_note: str | None = None  # risk-officer verdict prose (report only, not persisted)
    rule: str | None = None  # binding risk rule that shaped this action (moi.risk.engine)


def diff_actions(
    target: dict[str, float],
    current: dict[str, float],
    band: float = WEIGHT_BAND,
    *,
    urgent: set[str] | None = None,
) -> list[Action]:
    """Compare target weights vs current weights (universe tickers only).

    Changes smaller than ``band`` are ignored as churn. ``urgent`` names tickers whose
    target was set by a risk rule: their trims use the much narrower ``URGENT_BAND``,
    otherwise a ladder or position-cap trim of a point or two would never be proposed
    and the breach would repeat every week with nothing to approve.
    """
    actions: list[Action] = []
    for ticker, tw in target.items():
        cw = current.get(ticker, 0.0)
        trim_band = URGENT_BAND if urgent and ticker in urgent else band
        if cw == 0.0 and tw > 0:
            actions.append(Action(ticker, "BUY", cw, tw))
        elif tw - cw > band:
            actions.append(Action(ticker, "ADD", cw, tw))
        elif cw - tw > trim_band:
            actions.append(Action(ticker, "TRIM", cw, tw))
    for ticker, cw in current.items():
        if ticker not in target and cw > 0:
            actions.append(Action(ticker, "SELL", cw, 0.0))
    order = {"BUY": 0, "SELL": 1, "ADD": 2, "TRIM": 3}
    actions.sort(key=lambda a: (order[a.action], -a.target_weight))
    return actions


def current_universe_weights(con: duckdb.DuckDBPyConnection) -> dict[str, float] | None:
    """Current book weights for universe tickers from the live IBKR account.

    Returns None when TWS is unreachable (report then proposes a fresh build).
    Non-universe holdings are ignored — the system never advises outside its universe.
    """
    try:
        from moi.ingest.ibkr import ping

        info = ping()
    except Exception as exc:
        log.warning("positions_unavailable", error=str(exc)[:120])
        return None

    if not info.net_liquidation:
        return None
    # Candidates only: benchmark ETFs (SPY/QQQ/SMH/...) are outside the advised sleeve —
    # the executor whitelist refuses them, so suggesting SELLs on them would create
    # suggestions the system cannot execute. They surface via benchmark_overlap() instead.
    universe = {
        t
        # Inactive too: a stock dropped from the universe is still one the system holds,
        # and the rules must be able to sell it.
        for (t,) in con.execute("SELECT ticker FROM universe WHERE NOT is_benchmark").fetchall()
    }
    now = datetime.now()
    weights: dict[str, float] = {}
    for symbol, qty, avg_cost in info.positions:
        row = con.execute(
            "SELECT close FROM prices_daily WHERE ticker = ? ORDER BY date DESC LIMIT 1",
            [symbol],
        ).fetchone()
        price = float(row[0]) if row else float(avg_cost)
        # Prefer the broker's live value: net_liquidation is live too, and mixing it
        # with yesterday's close misstates every weight on a big-move day.
        market_value = info.market_values.get(symbol, qty * price)
        con.execute(
            """INSERT OR REPLACE INTO portfolio_snapshots
               (taken_at, account, ticker, quantity, avg_cost, market_value, net_liquidation)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            [now, info.account, symbol, qty, avg_cost, market_value, info.net_liquidation],
        )
        if symbol in universe:
            weights[symbol] = market_value / info.net_liquidation
    if not info.positions:
        # An all-cash account is still an account: without a row the latest stored
        # snapshot would be an older book, and the rules would judge positions that
        # are no longer held.
        con.execute(
            """INSERT OR REPLACE INTO portfolio_snapshots
               (taken_at, account, ticker, quantity, avg_cost, market_value, net_liquidation)
               VALUES (?, ?, ?, 0, 0, 0, ?)""",
            [now, info.account, EMPTY_BOOK, info.net_liquidation],
        )
    return weights


def last_snapshot_weights(
    con: duckdb.DuckDBPyConnection,
) -> tuple[dict[str, float], datetime] | None:
    """Universe weights from the most recent stored snapshot, with its timestamp.

    The fallback when TWS is down: a stale book is still a book. Reporting "no
    holdings" because the broker was unreachable would hide whatever the book is doing.
    """
    rows = con.execute(
        """SELECT s.ticker, s.market_value / s.net_liquidation, s.taken_at
           FROM portfolio_snapshots s
           JOIN universe u ON u.ticker = s.ticker AND NOT u.is_benchmark
           WHERE s.taken_at = (SELECT max(taken_at) FROM portfolio_snapshots)
             AND s.quantity > 0 AND s.net_liquidation > 0"""
    ).fetchall()
    if not rows:
        return None
    return {str(t): float(w) for t, w, _ in rows}, rows[0][2]


def tradable_etf_weights(con: duckdb.DuckDBPyConnection) -> dict[str, float]:
    """Weights of held tradable ETFs (core / cash / theme) from the latest snapshot."""
    rows = con.execute(
        """SELECT s.ticker, s.market_value / s.net_liquidation
           FROM portfolio_snapshots s
           JOIN universe u ON u.ticker = s.ticker AND u.active AND u.tradable_etf
           WHERE s.taken_at = (SELECT max(taken_at) FROM portfolio_snapshots)
             AND s.quantity > 0 AND s.net_liquidation > 0"""
    ).fetchall()
    return {str(t): float(w) for t, w in rows}


def benchmark_overlap(con: duckdb.DuckDBPyConnection) -> list[tuple[str, float]]:
    """Benchmark-ETF holdings (weight of book) from the latest account snapshot.

    Reported as context — the system never proposes orders on these; rotating them
    into the managed sleeve is a manual decision.
    """
    rows = con.execute(
        """SELECT s.ticker, s.market_value / s.net_liquidation
           FROM portfolio_snapshots s
           JOIN universe u ON u.ticker = s.ticker AND u.is_benchmark
                AND NOT coalesce(u.tradable_etf, FALSE)
           WHERE s.taken_at = (SELECT max(taken_at) FROM portfolio_snapshots)
           ORDER BY 2 DESC"""
    ).fetchall()
    return [(str(t), float(w)) for t, w in rows]


def store_suggestions(
    con: duckdb.DuckDBPyConnection, week_end: pd.Timestamp, actions: list[Action]
) -> int:
    """Persist this week's actions, superseding any still-pending older suggestions.

    Each weekly run is a full restatement of intent — leaving last week's PENDING rows
    active would flood the queue with near-duplicates.
    """
    superseded = con.execute(
        "UPDATE suggestions SET status = 'SUPERSEDED', decided_at = ? WHERE status = 'PENDING'",
        [datetime.now()],
    ).fetchone()
    if superseded:
        log.info("suggestions_superseded", count=superseded[0])
    for a in actions:
        con.execute(
            """INSERT INTO suggestions
               (id, created_at, week_end, ticker, action, current_weight, target_weight,
                score, thesis, bear_case, confidence, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING')""",
            [
                new_run_id(),
                datetime.now(),
                pd.Timestamp(week_end).date(),
                a.ticker,
                a.action,
                a.current_weight,
                a.target_weight,
                a.score,
                a.thesis,
                a.bear_case,
                a.confidence,
            ],
        )
    return len(actions)
