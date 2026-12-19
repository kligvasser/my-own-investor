"""Decision-outcome accounting: forward alpha vs SPY, verdicts, digest."""

from __future__ import annotations

from datetime import date, datetime

import duckdb

from moi.report.decisions import decision_outcomes, decisions_digest, scorecard


def _seed_prices(db: duckdb.DuckDBPyConnection) -> None:
    rows = [
        ("GOODT", date(2026, 7, 1), 100.0),
        ("GOODT", date(2026, 7, 29), 110.0),
        ("GOODT", date(2026, 8, 1), 120.0),
        ("LATE", date(2026, 7, 29), 50.0),
        ("LATE", date(2026, 8, 1), 51.0),
        ("SPY", date(2026, 7, 1), 500.0),
        ("SPY", date(2026, 7, 29), 500.0),
        ("SPY", date(2026, 8, 1), 505.0),
    ]
    db.executemany(
        "INSERT INTO prices_daily (ticker, date, close, source) VALUES (?, ?, ?, 'test')", rows
    )


def _suggest(
    db: duckdb.DuckDBPyConnection,
    sid: str,
    ticker: str,
    action: str,
    status: str,
    decided: datetime,
) -> None:
    db.execute(
        """INSERT INTO suggestions
           (id, created_at, week_end, ticker, action, status, decided_at, confidence)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'moderate')""",
        [sid, decided, decided.date(), ticker, action, status, decided],
    )


def test_outcomes_and_verdicts(db) -> None:
    _seed_prices(db)
    d0 = datetime(2026, 7, 1, 10, 0)
    _suggest(db, "a1", "GOODT", "BUY", "APPROVED", d0)  # +20% vs SPY +1% → good
    _suggest(db, "r1", "GOODT", "BUY", "REJECTED", d0)  # missed the same winner → bad
    _suggest(db, "a2", "LATE", "BUY", "APPROVED", datetime(2026, 7, 29, 9, 0))  # 3d → early
    _suggest(db, "a3", "NOPRICE", "SELL", "APPROVED", d0)  # no price history → no-data

    by_id = {o.suggestion_id: o for o in decision_outcomes(db)}
    good = by_id["a1"]
    assert good.baseline_price == 100.0
    assert abs(good.ticker_ret - 0.20) < 1e-9
    assert abs(good.bench_ret - 0.01) < 1e-9
    assert good.verdict == "good"
    assert by_id["r1"].verdict == "bad"  # same alpha, opposite call
    assert by_id["a2"].verdict == "too-early"
    assert by_id["a3"].verdict == "no-data"

    card = scorecard(list(by_id.values()))
    assert card["approval_hits"] == (1, 1)
    assert card["rejection_hits"] == (0, 1)
    assert card["too_early"] == 1


def test_an_approval_replaced_before_it_traded_is_judged_once(db) -> None:
    _seed_prices(db)
    _suggest(db, "old", "GOODT", "BUY", "APPROVED", datetime(2026, 7, 1, 10, 0))  # never sent
    _suggest(db, "new", "GOODT", "BUY", "EXECUTED", datetime(2026, 7, 2, 10, 0))  # the one sent
    _suggest(db, "no", "GOODT", "BUY", "REJECTED", datetime(2026, 7, 1, 10, 0))  # a real choice
    assert {o.suggestion_id for o in decision_outcomes(db)} == {"new", "no"}


def test_fill_price_beats_close(db) -> None:
    _seed_prices(db)
    d0 = datetime(2026, 7, 1, 10, 0)
    _suggest(db, "a1", "GOODT", "BUY", "EXECUTED", d0)
    db.execute(
        """INSERT INTO orders
           (order_id, suggestion_id, created_at, ticker, side, quantity, status,
            filled_at, fill_price)
           VALUES ('o1', 'a1', ?, 'GOODT', 'BUY', 10, 'filled', ?, 95.0)""",
        [d0, d0],
    )
    (outcome,) = decision_outcomes(db)
    assert outcome.baseline_price == 95.0  # what the decision actually cost
    assert abs(outcome.ticker_ret - (120.0 / 95.0 - 1)) < 1e-9


def test_sell_side_verdicts(db) -> None:
    _seed_prices(db)
    d0 = datetime(2026, 7, 1, 10, 0)
    _suggest(db, "s1", "GOODT", "SELL", "APPROVED", d0)  # sold a name that then won → bad
    _suggest(db, "s2", "GOODT", "TRIM", "REJECTED", d0)  # kept a winner → good
    by_id = {o.suggestion_id: o for o in decision_outcomes(db)}
    assert by_id["s1"].verdict == "bad"
    assert by_id["s2"].verdict == "good"


def test_digest_text(db) -> None:
    assert "No decided suggestions yet" in decisions_digest(db)
    _seed_prices(db)
    _suggest(db, "a1", "GOODT", "BUY", "APPROVED", datetime(2026, 7, 1, 10, 0))
    text = decisions_digest(db)
    assert "APPROVED BUY GOODT" in text
    assert "alpha +19.0pp" in text
    assert "approvals 1/1 good" in text
