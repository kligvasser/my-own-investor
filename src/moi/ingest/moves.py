"""Silent tracking of trades made outside moi (IB portal / TWS by hand).

The user can trade wherever they like; accountability must not depend on the
approval queue being the only door. Nightly: snapshot the account (when TWS is up),
diff consecutive snapshots, subtract anything moi's own order journal explains, and
record the rest as external moves. A move that matches a recent APPROVED suggestion
upgrades it to EXECUTED with the estimated fill — the decision scorecard then judges
it like any other decision. Anything else is tracked as UNADVISED and judged too.

Detection is pure DB work and idempotent (deterministic ids), so gaps are fine:
if TWS was down for three days, the next snapshot pair simply covers three days.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from itertools import pairwise

import duckdb

from moi.logging import get_logger
from moi.runlog import track_run

log = get_logger(__name__)

QTY_EPS = 1e-6
MIN_VALUE_USD = 200.0  # ignore dust (DRIP fractions, rounding) — not decisions
MATCH_WINDOW_DAYS = 7  # a suggestion approved this long before the fill can claim it
MATCH_GRACE_DAYS = 2  # ...or this soon after — approving right after trading is normal


def snapshot_account(con: duckdb.DuckDBPyConnection) -> bool:
    """Write a fresh account snapshot if TWS is reachable. Best-effort."""
    from moi.report.suggestions import current_universe_weights

    return current_universe_weights(con) is not None


def _own_order_qty(
    con: duckdb.DuckDBPyConnection, ticker: str, t0: datetime, t1: datetime
) -> float:
    """Signed quantity moi's own orders explain for (t0, t1].

    That includes the shares an order filled before it lapsed or was cancelled.
    """
    row = con.execute(
        """
        SELECT coalesce(sum(CASE WHEN side = 'BUY' THEN q ELSE -q END), 0)
        FROM (
            SELECT side, filled_at,
                   CASE WHEN status = 'filled' THEN coalesce(filled_qty, quantity)
                        ELSE coalesce(filled_qty, 0) END AS q
            FROM orders WHERE ticker = ?
        )
        WHERE q > 0 AND filled_at > ? AND filled_at <= ?
        """,
        [ticker, t0, t1],
    ).fetchone()
    return float(row[0]) if row else 0.0


def _est_price(
    con: duckdb.DuckDBPyConnection,
    ticker: str,
    delta: float,
    prev: tuple[float, float] | None,
    new: tuple[float, float] | None,
) -> float | None:
    """Estimate the fill price: avg-cost algebra for buys, else the latest close.

    IB's avg_cost moves only on buys: new_ac*new_q = old_ac*old_q + delta*price.
    """
    if delta > 0 and prev and new:
        (prev_qty, prev_ac), (new_qty, new_ac) = prev, new
        implied = (new_ac * new_qty - prev_ac * prev_qty) / delta
        if implied > 0:
            return implied
    if delta > 0 and new and prev is None:
        return new[1]  # fresh position: avg_cost IS the fill estimate
    row = con.execute(
        "SELECT close FROM prices_daily WHERE ticker = ? AND close IS NOT NULL "
        "ORDER BY date DESC LIMIT 1",
        [ticker],
    ).fetchone()
    return float(row[0]) if row else None


def detect_external_moves(
    con: duckdb.DuckDBPyConnection, *, min_value_usd: float = MIN_VALUE_USD
) -> int:
    """Diff every consecutive snapshot pair per account; store unexplained changes."""
    stamps = con.execute(
        "SELECT DISTINCT account, taken_at FROM portfolio_snapshots ORDER BY account, taken_at"
    ).fetchall()
    by_account: dict[str, list[datetime]] = {}
    for account, taken_at in stamps:
        by_account.setdefault(account, []).append(taken_at)

    written = 0
    for account, times in by_account.items():
        for t0, t1 in pairwise(times):
            prev = {
                t: (float(q), float(ac))
                for t, q, ac in con.execute(
                    "SELECT ticker, quantity, avg_cost FROM portfolio_snapshots "
                    "WHERE account = ? AND taken_at = ?",
                    [account, t0],
                ).fetchall()
            }
            new = {
                t: (float(q), float(ac))
                for t, q, ac in con.execute(
                    "SELECT ticker, quantity, avg_cost FROM portfolio_snapshots "
                    "WHERE account = ? AND taken_at = ?",
                    [account, t1],
                ).fetchall()
            }
            for ticker in sorted(set(prev) | set(new)):
                prev_qty = prev[ticker][0] if ticker in prev else 0.0
                new_qty = new[ticker][0] if ticker in new else 0.0
                delta = new_qty - prev_qty
                if abs(delta) <= QTY_EPS:
                    continue
                # Subtract what moi's own executor did in this window.
                residual = delta - _own_order_qty(con, ticker, t0, t1)
                if abs(residual) <= QTY_EPS:
                    continue
                price = _est_price(con, ticker, residual, prev.get(ticker), new.get(ticker))
                value = abs(residual) * price if price else None
                if value is not None and value < min_value_usd:
                    continue
                move_id = hashlib.sha1(
                    f"{account}|{ticker}|{t0.isoformat()}|{t1.isoformat()}".encode()
                ).hexdigest()[:16]
                if con.execute("SELECT 1 FROM external_moves WHERE id = ?", [move_id]).fetchone():
                    continue  # this snapshot pair was already processed
                con.execute(
                    """
                    INSERT INTO external_moves
                        (id, detected_at, account, ticker, prev_qty, new_qty, delta_qty,
                         est_price, est_value, prev_taken_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [move_id, t1, account, ticker, prev_qty, new_qty, residual, price, value, t0],
                )
                written += 1
    return written


def match_moves_to_suggestions(
    con: duckdb.DuckDBPyConnection,
    *,
    window_days: int = MATCH_WINDOW_DAYS,
    grace_days: int = MATCH_GRACE_DAYS,
) -> int:
    """Claim external moves for APPROVED suggestions decided around the same time.

    A match upgrades the suggestion to EXECUTED and writes a synthetic filled order
    at the estimated price, so the decision scorecard judges it from what the trade
    actually (approximately) cost. Direction must agree. The decision may come
    shortly *after* the fill (trade in the IB portal, then click approve) — the
    trade and the card describe the same point in time either way; the suggestion
    closest in time to the fill wins.
    """
    moves = con.execute(
        "SELECT id, detected_at, ticker, delta_qty, est_price FROM external_moves "
        "WHERE suggestion_id IS NULL ORDER BY detected_at"
    ).fetchall()
    matched = 0
    for move_id, detected_at, ticker, delta_qty, est_price in moves:
        actions = ("BUY", "ADD") if delta_qty > 0 else ("SELL", "TRIM")
        row = con.execute(
            f"""
            SELECT id FROM suggestions
            WHERE ticker = ? AND status = 'APPROVED'
              AND action IN ({", ".join("?" for _ in actions)})
              AND decided_at > ? AND decided_at <= ?
            ORDER BY abs(epoch(decided_at) - epoch(?::TIMESTAMP)) LIMIT 1
            """,
            [
                ticker,
                *actions,
                detected_at - timedelta(days=window_days),
                detected_at + timedelta(days=grace_days),
                detected_at,
            ],
        ).fetchone()
        if not row:
            continue
        (sid,) = row
        con.execute("UPDATE external_moves SET suggestion_id = ? WHERE id = ?", [sid, move_id])
        con.execute(
            "UPDATE suggestions SET status = 'EXECUTED' WHERE id = ?",
            [sid],
        )
        con.execute(
            """
            INSERT OR REPLACE INTO orders
                (order_id, suggestion_id, created_at, ticker, side, quantity,
                 status, filled_at, fill_price, detail)
            VALUES (?, ?, ?, ?, ?, ?, 'filled', ?, ?, 'external fill (position diff)')
            """,
            [
                f"ext-{move_id}",
                sid,
                detected_at,
                ticker,
                "BUY" if delta_qty > 0 else "SELL",
                abs(delta_qty),
                detected_at,
                est_price,
            ],
        )
        matched += 1
        log.info("external_move_matched", ticker=ticker, suggestion=sid, qty=delta_qty)
    return matched


def sync_broker_moves(con: duckdb.DuckDBPyConnection) -> int:
    """Nightly step: snapshot (best-effort) → diff → match. Returns moves detected."""
    with track_run(con, job="collect.broker") as run:
        fresh = snapshot_account(con)
        detected = detect_external_moves(con)
        matched = match_moves_to_suggestions(con)
        run.add_rows(detected)
        if not fresh:
            # Never a silent green: without a snapshot the system cannot see the book.
            run.add_failures()
        run.detail = f"snapshot={'ok' if fresh else 'FAILED (TWS unreachable)'} matched={matched}"
    if detected:
        log.info("external_moves_detected", count=detected, matched=matched)
    return detected
