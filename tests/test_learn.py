"""Learning loop: the prediction ledger, experiment gates, attribution, shadow book."""

from __future__ import annotations

from datetime import date, datetime

import pytest

from moi.core.rotation import CorePlan, CoreRow
from moi.learn.attribution import attribute, shadow_book, store_target_book
from moi.learn.ledger import (
    Claim,
    SourceScore,
    experiment_status,
    record,
    score_due,
    scoreboard,
)
from moi.learn.report import render_learning, weekly_claims
from moi.report.suggestions import Action
from moi.risk.engine import ClusterRisk, RiskReport, Trend
from moi.risk.policy import Cluster, RiskPolicy

D0, D1 = date(2026, 12, 4), date(2027, 1, 2)


def _px(db, ticker: str, day: date, close: float) -> None:
    db.execute(
        "INSERT OR REPLACE INTO prices_daily (ticker, date, close, source) VALUES (?, ?, ?, 't')",
        [ticker, day, close],
    )


def _claim(source: str = "core_pick", subject: str = "XLE", direction: int = 1) -> Claim:
    return Claim(source, subject, "SPY", direction, 30, f"{subject} vs SPY")


def test_one_claim_per_rule_ticker_and_month_with_frozen_prices(db) -> None:
    _px(db, "XLE", D0, 100)
    _px(db, "SPY", D0, 500)
    assert record(db, [_claim(), _claim(), _claim(subject="NOPRICE")], D0) == 1
    assert record(db, [_claim()], date(2026, 12, 18)) == 0  # same month: not repeated
    row = db.execute("SELECT base_subject, base_benchmark, due_on FROM predictions").fetchone()
    assert row == (100.0, 500.0, date(2027, 1, 3))


def test_claims_are_scored_right_wrong_or_wash_when_due(db) -> None:
    for ticker, start, end in (("XLE", 100, 110), ("XLV", 100, 95), ("XLP", 100, 102.5)):
        _px(db, ticker, D0, start)
        _px(db, ticker, D1, end)
    _px(db, "SPY", D0, 500)
    _px(db, "SPY", D1, 510)  # +2%
    record(db, [_claim(subject=s) for s in ("XLE", "XLV", "XLP")], D0)
    assert score_due(db, date(2026, 12, 20)) == 0  # not due yet
    assert score_due(db, date(2027, 1, 4)) == 3
    got = dict(db.execute("SELECT subject, outcome FROM predictions").fetchall())
    assert got == {"XLE": "right", "XLV": "wrong", "XLP": "wash"}
    board = scoreboard(db, D1)[0]
    assert (board.resolved, board.right, board.wrong, board.hit_rate) == (3, 1, 1, 0.5)


def test_a_stalled_price_feed_does_not_settle_a_claim(db) -> None:
    """A verdict is permanent: it waits for closes near the due date."""
    for ticker, start, stale in (("XLE", 100, 130), ("SPY", 500, 500)):
        _px(db, ticker, D0, start)
        _px(db, ticker, date(2026, 12, 10), stale)  # the feed stops here
    record(db, [_claim()], D0)
    assert score_due(db, date(2027, 1, 20)) == 0
    assert db.execute("SELECT outcome FROM predictions").fetchone()[0] is None
    for ticker, end in (("XLE", 95), ("SPY", 500)):
        _px(db, ticker, D1, end)  # prices catch up
    assert score_due(db, date(2027, 1, 20)) == 1
    assert db.execute("SELECT outcome FROM predictions").fetchone()[0] == "wrong"


def test_washes_do_not_count_toward_an_experiment_sample(db) -> None:
    board = [
        SourceScore("core_pick", open=0, resolved=6, right=2, wrong=0, edge=0.01, running=None)
    ]
    entries = [{"id": "a", "measure": {"source": "core_pick", "min_resolved": 4}}]
    (a,) = experiment_status(board, entries)
    assert a.verdict == "collecting"
    assert a.detail.startswith("2 of 4 decided (4 too close to call)")


def test_open_claims_are_marked_to_market(db) -> None:
    _px(db, "SMH", D0, 400)
    _px(db, "BIL", D0, 90)
    _px(db, "SMH", date(2026, 12, 18), 360)  # -10%
    _px(db, "BIL", date(2026, 12, 18), 90)
    record(db, [Claim("trend_gate_closed", "SMH", "BIL", -1, 91, "SMH lags cash")], D0)
    board = scoreboard(db, date(2026, 12, 18))[0]
    assert board.open == 1 and board.running == pytest.approx(0.10)


def test_experiments_report_collecting_passing_and_failing(db) -> None:
    from moi.learn.ledger import SourceScore

    board = [
        SourceScore("core_pick", open=2, resolved=4, right=3, wrong=1, edge=0.02, running=0.01),
        SourceScore("risk_exit", open=0, resolved=4, right=1, wrong=3, edge=-0.03, running=None),
    ]
    entries = [
        {
            "id": "a",
            "measure": {"source": "core_pick", "min_resolved": 4, "min_hit_rate": 0.6},
            "if_pass": "go live",
        },
        {
            "id": "b",
            "measure": {"source": "risk_exit", "min_resolved": 4, "min_hit_rate": 0.5},
            "if_fail": "widen",
        },
        {"id": "c", "measure": {"source": "swan_negative", "min_resolved": 20}},
    ]
    a, b, c = experiment_status(board, entries)
    assert (a.verdict, a.next_step) == ("passing", "go live")
    assert (b.verdict, b.next_step) == ("failing", "widen")
    assert c.verdict == "collecting" and c.detail == "0 of 20 decided"


def test_attribution_splits_market_category_and_selection(db) -> None:
    for ticker, bench, role in (("AAA", False, None), ("SMH", True, "theme"), ("SPY", True, None)):
        db.execute(
            "INSERT INTO universe (ticker, is_benchmark, etf_role, active) VALUES (?, ?, ?, TRUE)",
            [ticker, bench, role],
        )
    for ticker, start, end in (("SPY", 100, 110), ("SMH", 100, 120), ("AAA", 100, 130)):
        _px(db, ticker, D0, start)
        _px(db, ticker, date(2026, 12, 11), end)
    for when, nlv, values in (
        # Late evening: after the US close wherever the tests run from UTC-4 to UTC+3.
        (datetime(2026, 12, 4, 23, 30), 100_000, {"AAA": 50_000, "SMH": 50_000}),
        (datetime(2026, 12, 11, 23, 30), 125_000, {"AAA": 65_000, "SMH": 60_000}),
    ):
        for ticker, value in values.items():
            db.execute(
                "INSERT INTO portfolio_snapshots VALUES (?, 'U1', ?, 1, 1, ?, ?)",
                [when, ticker, value, nlv],
            )
    policy = RiskPolicy(clusters={"ai": Cluster(proxy="SMH", universe=True, weights={})})
    a = attribute(db, policy=policy)
    assert a is not None
    assert a.account == pytest.approx(0.25)
    assert a.market == pytest.approx(0.10)  # all of it invested, SPY +10%
    assert a.category == pytest.approx(0.10)  # both halves ride SMH, +10 points over SPY
    assert a.selection == pytest.approx(0.05)  # AAA beat SMH by 10 points on half the book
    assert a.other == pytest.approx(0.0)
    assert attribute(db, since=date(2026, 12, 10), policy=policy) is None  # one snapshot


def test_shadow_book_replays_the_weekly_targets(db) -> None:
    for ticker, a, b, c in (("XLE", 100, 110, 121), ("BIL", 100, 100, 100)):
        _px(db, ticker, D0, a)
        _px(db, ticker, date(2026, 12, 11), b)
        _px(db, ticker, date(2026, 12, 18), c)
    store_target_book(db, D0, {"XLE": 0.5, "BIL": 0.3})
    store_target_book(db, date(2026, 12, 11), {"XLE": 1.0})
    shadow = shadow_book(db)
    assert shadow is not None and shadow.weeks == 2
    assert shadow.shadow == pytest.approx(1.05 * 1.10 - 1)


def test_first_target_book_of_a_week_stands_and_cash_weeks_are_kept(db) -> None:
    store_target_book(db, D0, {"XLE": 0.5})
    store_target_book(db, D0, {"XLV": 0.9})  # a mid-week rerun, with later information
    assert db.execute("SELECT ticker, weight FROM target_books").fetchall() == [("XLE", 0.5)]
    store_target_book(db, date(2026, 12, 11), {})  # the rules asked for nothing
    assert db.execute("SELECT count(DISTINCT week_end) FROM target_books").fetchone()[0] == 2


def test_market_fund_claims_it_beats_cash_only_when_it_is_in_the_book(monkeypatch) -> None:
    from moi.core.rotation import CoreConfig
    from moi.risk.engine import PositionRisk

    core = CorePlan(
        as_of=date(2026, 11, 30), cash_etf="BIL", roles={"DIA": "market", "BIL": "cash"}
    )
    policy = RiskPolicy()
    empty = RiskReport(as_of=datetime(2026, 12, 25))
    holding = RiskReport(
        as_of=datetime(2026, 12, 25),
        positions=[PositionRisk("DIA", 0.05, False, None, high=500, last=500)],
    )
    buy = Action("DIA", "BUY", 0.0, 0.05, rule="market fund: holds idle money")

    def claims(actions, risk):
        return {
            (c.source, c.subject, c.benchmark, c.direction)
            for c in weekly_claims(actions, core, risk, None, policy)
        }

    monkeypatch.setattr("moi.learn.report.get_core_config", lambda: CoreConfig(market_weight=0.15))
    assert claims([], empty) == set()  # neither held nor bought: nothing to score
    assert claims([buy], empty) == {("market_fund", "DIA", "BIL", 1)}
    assert claims([], holding) == {("market_fund", "DIA", "BIL", 1)}
    monkeypatch.setattr("moi.learn.report.get_core_config", lambda: CoreConfig())
    assert claims([buy], empty) == set()  # switched off


def test_weekly_claims_restate_rule_outputs(db) -> None:
    sell = Action("AAOI", "SELL", 0.05, 0.0, rule="RISK EXIT — trailing stop: -40% from its high")
    trim = Action("SMH", "TRIM", 0.41, 0.30, rule="RISK — trimmed to the 30% look-through cap")
    buy = Action("CIEN", "BUY", 0.0, 0.03, confidence="strong")
    gate = Action("FN", "SELL", 0.04, 0.0, rule="RISK EXIT — ai_tech: trend gate is off")
    ladder = Action("XLE", "TRIM", 0.14, 0.10, rule="RISK — scaled by the drawdown ladder")
    blind = Action("ALAB", "SELL", 0.03, 0.0, rule="RISK EXIT — account snapshot is 5 days old")
    core = CorePlan(
        as_of=date(2026, 11, 30),
        rows=[
            CoreRow("XLE", "Energy", 0.1, True, 1, True, True),
            CoreRow("DBC", "Commodities", 0.05, False, 2, True, False),
        ],
        slots={"XLE": 0.14},
        cash_etf="BIL",
        roles={"XLE": "core", "DBC": "core", "BIL": "cash", "SMH": "theme"},
    )
    trend = Trend("SMH", 440, 500, 540, False, False, 535, 538)
    risk = RiskReport(
        as_of=datetime(2026, 12, 4),
        clusters=[ClusterRisk("ai_tech", 0.99, 0.30, trend, 0, False)],
    )
    policy = RiskPolicy(clusters={"ai_tech": Cluster(proxy="SMH", universe=True, weights={})})
    got = {
        (c.source, c.subject, c.benchmark, c.direction)
        for c in weekly_claims([sell, trim, buy, gate, ladder, blind], core, risk, None, policy)
    }
    assert got == {
        ("risk_exit", "AAOI", "BIL", -1),
        ("gate_exit", "FN", "BIL", -1),  # a different rule on trial than the stop
        # an exit for a blind account forecasts nothing about ALAB: no claim
        ("cluster_cap", "SMH", "BIL", -1),
        ("stock_pick", "CIEN", "SMH", 1),
        ("core_pick", "XLE", "SPY", 1),
        ("core_cash", "DBC", "BIL", -1),
        ("trend_gate_closed", "SMH", "BIL", -1),
    }


def test_learning_section_renders_on_an_empty_database(db) -> None:
    text = render_learning(db, D0)
    assert "Rules on trial" in text and "collecting evidence" in text


def test_a_snapshot_is_priced_at_the_last_close_it_has_seen() -> None:
    from zoneinfo import ZoneInfo

    from moi.learn.attribution import session_of

    ny = ZoneInfo("America/New_York")
    israel = ZoneInfo("Asia/Jerusalem")
    # Friday 11:39 in New York: the market is open, the book holds Thursday's close.
    assert session_of(datetime(2026, 12, 4, 11, 39, tzinfo=ny)) == date(2026, 12, 3)
    assert session_of(datetime(2026, 12, 4, 16, 5, tzinfo=ny)) == date(2026, 12, 4)
    # Saturday morning in Israel is Friday night in New York.
    assert session_of(datetime(2026, 12, 5, 6, 22, tzinfo=israel)) == date(2026, 12, 4)
    # Monday before the open still holds Friday's close.
    assert session_of(datetime(2026, 12, 7, 8, 0, tzinfo=ny)) == date(2026, 12, 4)


def test_attribution_measures_holdings_at_the_snapshot_prices(db) -> None:
    """A mid-session snapshot is neither day's close: the account and its holdings are
    measured at the prices the snapshots carried, so the day's move is not split between
    the market and "other". The S&P 500, not held, still uses the closes."""
    from zoneinfo import ZoneInfo

    ny = ZoneInfo("America/New_York")
    for ticker, bench, role in (("AAA", False, None), ("SMH", True, "theme"), ("SPY", True, None)):
        db.execute(
            "INSERT INTO universe (ticker, is_benchmark, etf_role, active) VALUES (?, ?, ?, TRUE)",
            [ticker, bench, role],
        )
    for ticker, thu, fri in (("SPY", 100, 99), ("SMH", 100, 90), ("AAA", 100, 80)):
        _px(db, ticker, date(2026, 12, 3), thu)
        _px(db, ticker, date(2026, 12, 4), fri)
    # 11:39: SMH already 96, AAA 90. Close: SMH 90, AAA 80.
    for when, nlv, smh, aaa in (
        (datetime(2026, 12, 4, 11, 39, tzinfo=ny), 100_000, 96.0, 90.0),
        (datetime(2026, 12, 4, 23, 0, tzinfo=ny), 50_000 * 90 / 96 + 50_000 * 80 / 90, 90.0, 80.0),
    ):
        local = when.astimezone().replace(tzinfo=None)  # snapshots store local wall time
        for ticker, price in (("SMH", smh), ("AAA", aaa)):
            qty = 50_000 / (96.0 if ticker == "SMH" else 90.0)
            db.execute(
                "INSERT INTO portfolio_snapshots VALUES (?, 'U1', ?, ?, 1, ?, ?)",
                [local, ticker, qty, qty * price, nlv],
            )
    policy = RiskPolicy(clusters={"ai": Cluster(proxy="SMH", universe=True, weights={})})
    a = attribute(db, policy=policy)
    assert a is not None
    # SMH -6.25% and AAA -11.1% from the snapshot prices; SPY -1% from the closes.
    assert a.market == pytest.approx(-0.01)
    assert a.category == pytest.approx(-0.0625 + 0.01)
    assert a.selection == pytest.approx(0.5 * ((80 / 90 - 1) - (90 / 96 - 1)))
    assert a.other == pytest.approx(0.0, abs=1e-9)


def test_a_split_after_the_claim_does_not_read_as_a_crash(db) -> None:
    """The start is read on the basis the history is on now, not the price frozen then."""
    _px(db, "SITM", D0, 435.0)
    _px(db, "BIL", D0, 90.0)
    record(db, [Claim("stop_exit", "SITM", "BIL", -1, 91, "SITM lags cash")], D0)
    # 3-for-1: the history is restated to a third, and the stock has in fact risen 20%.
    _px(db, "SITM", D0, 145.0)
    _px(db, "SITM", date(2026, 12, 18), 174.0)
    _px(db, "BIL", date(2026, 12, 18), 90.0)
    board = scoreboard(db, date(2026, 12, 18))[0]
    assert board.running == pytest.approx(-0.20)  # the claim is behind, not 60 points ahead


def test_a_dividend_counts_toward_the_return(db) -> None:
    db.execute(
        "INSERT INTO prices_daily (ticker, date, close, adj_close, source) VALUES "
        "('XLE', ?, 100, 100, 't'), ('BIL', ?, 91.5, 91.5, 't')",
        [D0, D0],
    )
    record(db, [Claim("desk", "XLE", "BIL", 1, 28, "XLE beats cash")], D0)
    # XLE pays 1% and closes at 99: flat with the payment. The history is restated.
    db.execute("UPDATE prices_daily SET adj_close = 99 WHERE ticker = 'XLE'")
    db.execute(
        "INSERT INTO prices_daily (ticker, date, close, adj_close, source) VALUES "
        "('XLE', ?, 99, 99, 't'), ('BIL', ?, 91.5, 91.5, 't')",
        [D1, D1],
    )
    assert scoreboard(db, D1)[0].running == pytest.approx(0.0)


def test_the_frozen_price_stands_in_when_the_claims_day_is_gone(db) -> None:
    _px(db, "XLE", D0, 100)
    _px(db, "SPY", D0, 500)
    record(db, [_claim()], D0)
    db.execute("DELETE FROM prices_daily WHERE date = ?", [D0])
    _px(db, "XLE", D1, 110)
    _px(db, "SPY", D1, 500)
    assert scoreboard(db, D1)[0].running == pytest.approx(0.10)


def test_a_deposit_is_not_a_gain_in_the_attribution(db) -> None:
    from moi.risk.policy import Flow

    db.execute("INSERT INTO universe (ticker, is_benchmark, active) VALUES ('SPY', TRUE, TRUE)")
    _px(db, "SPY", D0, 100)
    _px(db, "SPY", date(2026, 12, 11), 110)
    for when, nlv, value in (
        (datetime(2026, 12, 4, 23, 30), 100_000, 100_000),
        (datetime(2026, 12, 11, 23, 30), 120_000, 110_000),  # +10% and 10,000 paid in
    ):
        db.execute(
            "INSERT INTO portfolio_snapshots VALUES (?, 'U1', 'SPY', 1, 1, ?, ?)",
            [when, value, nlv],
        )
    policy = RiskPolicy(flows=[Flow(date=date(2026, 12, 7), amount=10_000)])
    a = attribute(db, policy=policy)
    assert a is not None and a.account == pytest.approx(0.10)
    unlisted = attribute(db, policy=RiskPolicy())
    assert unlisted is not None and unlisted.account == pytest.approx(0.20)
