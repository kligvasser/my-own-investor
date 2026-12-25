"""Price normalization and idempotent upsert."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from moi.ingest.prices import PriceRow, normalize_yf_frame, upsert_prices


def _frame() -> pd.DataFrame:
    idx = pd.to_datetime(["2026-01-02", "2026-01-05"])
    return pd.DataFrame(
        {
            "Open": [10.0, 11.0],
            "High": [10.5, 11.5],
            "Low": [9.5, 10.5],
            "Close": [10.2, 11.2],
            "Adj Close": [10.1, 11.1],
            "Volume": [1000, 2000],
        },
        index=idx,
    )


def test_normalize_yf_frame() -> None:
    rows = normalize_yf_frame("ALAB", _frame())
    assert len(rows) == 2
    assert rows[0].ticker == "ALAB"
    assert rows[0].date == date(2026, 1, 2)
    assert rows[0].close == 10.2
    assert rows[0].adj_close == 10.1
    assert rows[0].volume == 1000
    assert rows[0].source == "yfinance"


def test_normalize_empty_frame() -> None:
    assert normalize_yf_frame("ALAB", pd.DataFrame()) == []


def test_incremental_starts_are_per_ticker(db) -> None:
    from datetime import date, timedelta

    from moi.ingest.prices import incremental_starts

    today = date(2026, 7, 6)
    full = today - timedelta(days=int(2 * 365.25) + 5)
    # Empty table → full window for everyone.
    assert incremental_starts(db, 2, ["X", "Y"], today=today) == {"X": full, "Y": full}
    # A ticker resumes a week before ITS OWN latest bar; a laggard resumes from
    # its stale date (heals the gap); a brand-new ticker gets the full window.
    db.execute(
        "INSERT INTO prices_daily (ticker, date, close, source) VALUES ('X', '2026-07-01', 1, 't')"
    )
    db.execute(
        "INSERT INTO prices_daily (ticker, date, close, source) VALUES ('Y', '2026-05-01', 1, 't')"
    )
    starts = incremental_starts(db, 2, ["X", "Y", "NEW"], today=today)
    assert starts == {"X": date(2026, 6, 24), "Y": date(2026, 4, 24), "NEW": full}


def test_diverged_tickers_detects_retro_adjustment(db) -> None:
    from moi.ingest.prices import diverged_tickers

    db.execute(
        "INSERT INTO prices_daily (ticker, date, close, source) "
        "VALUES ('X', '2026-07-01', 100, 't')"
    )
    db.execute(
        "INSERT INTO prices_daily (ticker, date, close, source) VALUES ('Y', '2026-07-01', 50, 't')"
    )
    refetched = [
        PriceRow("X", date(2026, 7, 1), None, None, None, 10.0, 10.0, None, "yfinance"),  # 10:1
        PriceRow("Y", date(2026, 7, 1), None, None, None, 50.01, 50.0, None, "yfinance"),
    ]
    assert diverged_tickers(db, refetched) == {"X"}


def _stored(db, ticker: str, days: int, close: float, volume: int = 1000) -> None:
    for i in range(days):
        db.execute(
            "INSERT INTO prices_daily (ticker, date, open, high, low, close, adj_close, volume, "
            "source) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 't')",
            [
                ticker,
                date(2026, 7, 1) + timedelta(days=i),
                close,
                close,
                close,
                close,
                close,
                volume,
            ],
        )


def test_a_session_still_open_has_no_close_yet() -> None:
    from zoneinfo import ZoneInfo

    from moi.ingest.prices import unfinished_session

    ny = ZoneInfo("America/New_York")
    assert unfinished_session(datetime(2026, 12, 7, 9, 55, tzinfo=ny)) == date(2026, 12, 7)
    assert unfinished_session(datetime(2026, 12, 7, 17, 0, tzinfo=ny)) is None
    # 06:30 in Jerusalem is still the evening before in New York, after its close
    assert (
        unfinished_session(datetime(2026, 12, 8, 6, 30, tzinfo=ZoneInfo("Asia/Jerusalem"))) is None
    )


def test_only_a_split_explains_a_rescale() -> None:
    from moi.ingest.prices import split_factor

    assert split_factor([(300.0, 100.0), (330.0, 110.0)]) == pytest.approx(1 / 3)
    assert split_factor([(10.0, 100.0)]) == pytest.approx(10.0)  # reverse split
    assert split_factor([(100.0, 97.0)]) is None  # a partial bar, or bad data
    assert split_factor([(300.0, 100.0), (330.0, 300.0)]) is None  # not one factor
    assert split_factor([]) is None


def test_a_split_the_source_is_still_restating_keeps_the_history(db) -> None:
    from moi.ingest.prices import heal_diverged

    _stored(db, "X", 10, 300.0)
    last = date(2026, 7, 10)
    fresh = [
        PriceRow("X", last, 300.0, 310.0, 290.0, 100.0, 100.0, 3000, "yfinance"),  # half restated
        PriceRow("X", last + timedelta(days=1), 99.0, 101.0, 98.0, 100.5, 100.5, 3100, "yfinance"),
    ]
    rows, unhealed = heal_diverged(db, fresh, healed=fresh[1:], diverged={"X"})

    assert unhealed == []
    assert [r.date for r in rows] == [last + timedelta(days=1)]  # stored days are kept as they are
    n, low, high, volume = db.execute(
        "SELECT count(*), min(close), max(high), max(volume) FROM prices_daily WHERE ticker = 'X'"
    ).fetchone()
    assert (n, volume) == (10, 3000)
    assert low == pytest.approx(100.0) and high == pytest.approx(100.0)


def test_a_short_refetch_that_is_not_a_split_changes_nothing(db) -> None:
    from moi.ingest.prices import heal_diverged

    _stored(db, "X", 10, 300.0)
    fresh = [PriceRow("X", date(2026, 7, 10), None, None, None, 280.0, 280.0, None, "yfinance")]
    rows, unhealed = heal_diverged(db, fresh, healed=fresh, diverged={"X"})

    assert (rows, unhealed) == ([], ["X"])
    assert db.execute("SELECT count(*), min(close) FROM prices_daily").fetchone() == (10, 300.0)


def test_a_full_refetch_replaces_the_history(db) -> None:
    from moi.ingest.prices import heal_diverged

    _stored(db, "X", 10, 300.0)
    full = [
        PriceRow(
            "X", date(2026, 7, 1) + timedelta(days=i), None, None, None, 150.0, 150.0, None, "y"
        )
        for i in range(10)
    ]
    rows, unhealed = heal_diverged(db, full[-1:], healed=full, diverged={"X"})

    assert unhealed == [] and len(rows) == 10
    assert db.execute("SELECT count(*) FROM prices_daily").fetchone()[0] == 0  # then upserted


def test_upsert_is_idempotent(db) -> None:
    rows = normalize_yf_frame("ALAB", _frame())
    assert upsert_prices(db, rows) == 2
    # Re-running the same rows must not create duplicates.
    upsert_prices(db, rows)
    count = db.execute("SELECT count(*) FROM prices_daily").fetchone()[0]
    assert count == 2

    # An updated close for an existing (ticker, date) overwrites, not appends.
    changed = [PriceRow(**{**rows[0].__dict__, "close": 99.0})]
    upsert_prices(db, changed)
    count = db.execute("SELECT count(*) FROM prices_daily").fetchone()[0]
    close = db.execute(
        "SELECT close FROM prices_daily WHERE ticker='ALAB' AND date='2026-01-02'"
    ).fetchone()[0]
    assert count == 2
    assert close == 99.0


def test_a_dividend_restates_the_adjusted_history(db) -> None:
    """Only the adjusted close moves on a dividend, and that is enough to refetch."""
    from moi.ingest.prices import diverged_tickers

    for ticker in ("PAID", "QUIET"):
        db.execute(
            "INSERT INTO prices_daily (ticker, date, close, adj_close, source) "
            "VALUES (?, '2026-12-18', 91.5, 91.5, 't')",
            [ticker],
        )
    refetched = [
        # A 0.3% payment went ex since the bar was stored: same close, lower adjusted close.
        PriceRow("PAID", date(2026, 12, 18), None, None, None, 91.5, 91.225, None, "yfinance"),
        PriceRow("QUIET", date(2026, 12, 18), None, None, None, 91.5, 91.5001, None, "yfinance"),
    ]
    assert diverged_tickers(db, refetched) == {"PAID"}
