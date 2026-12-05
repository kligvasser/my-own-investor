"""External-move detection: snapshot diffs, own-order exclusion, suggestion matching."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import duckdb

from moi.ingest.moves import detect_external_moves, match_moves_to_suggestions
from moi.orchestrator.watch import external_move_alerts
from moi.report.decisions import decision_outcomes, external_outcomes

T0 = datetime(2026, 7, 1, 22, 0)
T1 = datetime(2026, 7, 2, 22, 0)


def _snap(
    db: duckdb.DuckDBPyConnection, taken: datetime, ticker: str, qty: float, avg_cost: float
) -> None:
    db.execute(
        """INSERT INTO portfolio_snapshots
           (taken_at, account, ticker, quantity, avg_cost, market_value, net_liquidation)
           VALUES (?, 'DU1', ?, ?, ?, ?, 100000)""",
        [taken, ticker, qty, avg_cost, qty * avg_cost],
    )


def _price(db: duckdb.DuckDBPyConnection, ticker: str, day: date, close: float) -> None:
    db.execute(
        "INSERT INTO prices_daily (ticker, date, close, source) VALUES (?, ?, ?, 'test')",
        [ticker, day, close],
    )


def test_detects_buy_sell_and_new_position(db) -> None:
    _snap(db, T0, "VRT", 100, 100.0)
    _snap(db, T0, "OLDX", 30, 50.0)
    # T1: bought 50 VRT @ ~120 (avg cost algebra), opened SMCI, closed OLDX.
    _snap(db, T1, "VRT", 150, 320.0 / 3)  # (100*100 + 50*120) / 150
    _snap(db, T1, "SMCI", 40, 50.0)
    _price(db, "OLDX", T1.date(), 55.0)

    assert detect_external_moves(db) == 3
    moves = {
        t: (d, p)
        for t, d, p in db.execute(
            "SELECT ticker, delta_qty, est_price FROM external_moves"
        ).fetchall()
    }
    assert moves["VRT"][0] == 50 and abs(moves["VRT"][1] - 120.0) < 0.01
    assert moves["SMCI"] == (40, 50.0)  # fresh position: avg_cost is the estimate
    assert moves["OLDX"][0] == -30 and moves["OLDX"][1] == 55.0  # close fallback

    assert detect_external_moves(db) == 0  # idempotent: pair already processed


def test_a_split_is_not_a_trade(db) -> None:
    """The share count changes, the total cost and the value do not."""
    _snap(db, T0, "VRT", 4, 300.0)
    _snap(db, T1, "VRT", 12, 100.0)  # 3-for-1
    _snap(db, T0, "OLDX", 100, 2.0)
    _snap(db, T1, "OLDX", 10, 20.0)  # 1-for-10 reverse split
    assert detect_external_moves(db) == 0


def test_tripling_a_position_is_still_a_trade(db) -> None:
    _snap(db, T0, "VRT", 5, 100.0)
    _snap(db, T1, "VRT", 15, 100.0)  # ten more shares bought at cost
    assert detect_external_moves(db) == 1
    (delta, price) = db.execute("SELECT delta_qty, est_price FROM external_moves").fetchone()
    assert delta == 10 and abs(price - 100.0) < 0.01


def test_own_orders_are_not_external(db) -> None:
    _snap(db, T0, "VRT", 100, 100.0)
    _snap(db, T1, "VRT", 150, 320.0 / 3)
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action, status, decided_at)
           VALUES ('s1', ?, ?, 'VRT', 'BUY', 'EXECUTED', ?)""",
        [T0, T0.date(), T0],
    )
    db.execute(
        """INSERT INTO orders (order_id, suggestion_id, created_at, ticker, side, quantity,
                               status, filled_at, fill_price)
           VALUES ('o1', 's1', ?, 'VRT', 'BUY', 50, 'filled', ?, 119.5)""",
        [T0, T0 + timedelta(hours=1)],
    )
    assert detect_external_moves(db) == 0  # fully explained by moi's own fill


def test_dust_is_ignored(db) -> None:
    _snap(db, T0, "VRT", 100, 100.0)
    _snap(db, T1, "VRT", 100.5, 100.0)  # DRIP fraction ≈ $50
    assert detect_external_moves(db) == 0


def test_match_upgrades_suggestion_and_scorecard_sees_it(db) -> None:
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action, status, decided_at)
           VALUES ('s1', ?, ?, 'VRT', 'BUY', 'APPROVED', ?)""",
        [T0, T0.date(), T0 + timedelta(hours=1)],
    )
    _snap(db, T0, "VRT", 0.0, 0.0)
    _snap(db, T1, "VRT", 50, 120.0)
    _price(db, "VRT", date(2026, 8, 1), 150.0)
    _price(db, "SPY", T1.date(), 500.0)
    _price(db, "SPY", date(2026, 8, 1), 505.0)

    assert detect_external_moves(db) == 1
    assert match_moves_to_suggestions(db) == 1
    (status,) = db.execute("SELECT status FROM suggestions WHERE id = 's1'").fetchone()
    assert status == "EXECUTED"
    assert external_outcomes(db) == []  # claimed moves are no longer unadvised

    (outcome,) = decision_outcomes(db)
    assert outcome.baseline_price == 120.0  # the estimated external fill
    assert outcome.verdict == "good"  # +25% vs SPY +1%


def test_match_accepts_approval_shortly_after_fill(db) -> None:
    """Trade in the IB portal first, click approve minutes later — same decision."""
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action, status, decided_at)
           VALUES ('s1', ?, ?, 'VRT', 'BUY', 'APPROVED', ?)""",
        [T0, T0.date(), T1 + timedelta(minutes=5)],
    )
    _snap(db, T0, "VRT", 0.0, 0.0)
    _snap(db, T1, "VRT", 50, 120.0)
    detect_external_moves(db)
    assert match_moves_to_suggestions(db) == 1
    (status,) = db.execute("SELECT status FROM suggestions WHERE id = 's1'").fetchone()
    assert status == "EXECUTED"


def test_match_rejects_approval_beyond_grace(db) -> None:
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action, status, decided_at)
           VALUES ('s1', ?, ?, 'VRT', 'BUY', 'APPROVED', ?)""",
        [T0, T0.date(), T1 + timedelta(days=3)],
    )
    _snap(db, T0, "VRT", 0.0, 0.0)
    _snap(db, T1, "VRT", 50, 120.0)
    detect_external_moves(db)
    assert match_moves_to_suggestions(db) == 0  # 3 days later is a new decision


def test_unmatched_move_is_judged_unadvised(db) -> None:
    _snap(db, T0, "SMCI", 0.0, 0.0)
    _snap(db, T1, "SMCI", 100, 50.0)
    _price(db, "SMCI", date(2026, 8, 1), 45.0)
    _price(db, "SPY", T1.date(), 500.0)
    _price(db, "SPY", date(2026, 8, 1), 505.0)
    detect_external_moves(db)
    match_moves_to_suggestions(db)

    (outcome,) = external_outcomes(db)
    assert outcome.status == "UNADVISED" and outcome.action == "BUY"
    assert outcome.verdict == "bad"  # -10% vs SPY +1%, bought anyway


def test_watch_alert_for_recent_unadvised_move(db) -> None:
    now = datetime.now()
    _snap(db, now - timedelta(days=1), "VRT", 100, 100.0)
    _snap(db, now, "VRT", 150, 320.0 / 3)
    detect_external_moves(db)
    (alert,) = external_move_alerts(db)
    assert alert.kind == "external_move"
    assert "BUY 50 VRT" in alert.message


def test_a_partial_fill_counts_as_own_shares(db) -> None:
    """An order that ended part-filled: the filled shares are moi's, the rest someone else's."""
    _snap(db, T0, "VRT", 100, 100.0)
    _snap(db, T1, "VRT", 150, 100.0)
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action, status, decided_at)
           VALUES ('s1', ?, ?, 'VRT', 'BUY', 'APPROVED', ?)""",
        [T0, T0.date(), T0],
    )
    db.execute(
        """INSERT INTO orders (order_id, suggestion_id, created_at, ticker, side, quantity,
                               status, filled_at, fill_price, filled_qty)
           VALUES ('o1', 's1', ?, 'VRT', 'BUY', 80, 'expired', ?, 100, 30)""",
        [T0, T0 + timedelta(hours=1)],
    )
    assert detect_external_moves(db) == 1
    (delta,) = db.execute("SELECT delta_qty FROM external_moves").fetchone()
    assert delta == 20  # 50 more shares, 30 of them moi's
