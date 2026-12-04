"""The weekly pipeline end to end, without a broker or a model.

The stock ranking and the broker read are stubbed; everything after them (risk rules,
White Swan gate, core rotation, suggestions, learning loop, report) runs for real
against a temp database.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from moi.core import rotation
from moi.report import weekly
from moi.risk import engine
from moi.risk.policy import Cluster, RiskPolicy
from moi.swan.state import CategoryState, SwanReport

NOW = datetime.now().replace(microsecond=0)
WEEK = pd.Timestamp(NOW.date())
STOCKS = ("AAA", "BBB", "CCC")


def _prices(db: Any, ticker: str, closes: list[float]) -> None:
    start = NOW.date() - timedelta(days=len(closes) - 1)
    db.executemany(
        "INSERT OR REPLACE INTO prices_daily (ticker, date, close, source) VALUES (?, ?, ?, 't')",
        [(ticker, start + timedelta(days=i), px) for i, px in enumerate(closes)],
    )


def _seed(db: Any, *, smh: list[float], holdings: dict[str, float], nlv: float) -> None:
    for t in STOCKS:
        db.execute(
            "INSERT INTO universe (ticker, sub_sector, is_benchmark, active) "
            "VALUES (?, 'optics', FALSE, TRUE)",
            [t],
        )
        _prices(db, t, [50.0] * 40)
    for t, role, growth in (("SMH", "theme", 0), ("XLE", "core", 0.3), ("BIL", "cash", 0.01)):
        db.execute(
            """INSERT INTO universe (ticker, name, is_benchmark, tradable_etf, etf_role, active)
               VALUES (?, ?, TRUE, TRUE, ?, TRUE)""",
            [t, t, role],
        )
        if t != "SMH":
            _prices(db, t, [100 * (1 + growth * i / 500) for i in range(500)])
    _prices(db, "SMH", smh)
    rows = holdings or {"CASHX": 0.0}
    for ticker, value in rows.items():
        db.execute(
            """INSERT INTO portfolio_snapshots
               (taken_at, account, ticker, quantity, avg_cost, market_value, net_liquidation)
               VALUES (?, 'DU1', ?, ?, 1, ?, ?)""",
            [NOW, ticker, 10 if value else 0, value, nlv],
        )


@pytest.fixture()
def stubs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    """Stub the ranking and the broker; ``state['held']`` is what the broker returns."""
    state: dict[str, Any] = {"held": {}}
    ranked = pd.DataFrame(
        {"ticker": list(STOCKS), "score": [0.9, 0.8, 0.7], "week_end": [WEEK] * len(STOCKS)}
    )
    monkeypatch.setattr(weekly, "latest_scores", lambda con: ranked)
    monkeypatch.setattr(weekly, "current_universe_weights", lambda con: state["held"])
    monkeypatch.setattr(weekly, "build_features", lambda con: None)
    monkeypatch.setattr(weekly, "REPORTS_DIR", tmp_path)
    # A fixed policy: the committed one starts its drawdown clock on a calendar date.
    policy = RiskPolicy(
        policy_start=date(2020, 1, 1),
        clusters={"ai_tech": Cluster(proxy="SMH", universe=True, weights={"SMH": 1.0})},
    )
    monkeypatch.setattr(engine, "get_policy", lambda: policy)
    monkeypatch.setattr(rotation, "get_policy", lambda: policy)
    return state


def test_healthy_account_gets_staged_buys_within_the_caps(db: Any, stubs: dict[str, Any]) -> None:
    _seed(db, smh=[100 + i * 0.5 for i in range(260)], holdings={}, nlv=100_000)
    plan = weekly.plan_week(db)

    assert plan.positions_known and plan.risk.buys_allowed
    assert {a.action for a in plan.actions} == {"BUY"}
    stocks = {a.ticker: a.target_weight for a in plan.actions if a.ticker in STOCKS}
    assert stocks and max(stocks.values()) <= 0.05 + 1e-9  # position cap
    assert sum(stocks.values()) <= 0.10 + 1e-9  # first tranche of the 30% sleeve
    assert sum(a.target_weight for a in plan.actions) <= 1.0
    assert all(a.target_weight >= 0 for a in plan.actions)


def test_stopped_holding_is_sold_and_nothing_is_bought_in_a_drawdown(
    db: Any, stubs: dict[str, Any]
) -> None:
    falling = [300.0 - i for i in range(260)]
    _seed(db, smh=falling, holdings={"AAA": 18_000, "BBB": 30_000}, nlv=80_000)
    _prices(db, "AAA", [100.0] * 30 + [60.0] * 10)  # 40% below its high since entry
    db.execute(
        """INSERT INTO portfolio_snapshots
           (taken_at, account, ticker, quantity, avg_cost, market_value, net_liquidation)
           VALUES (?, 'DU1', 'AAA', 10, 1, 30000, 100000)""",
        [NOW - timedelta(days=30)],
    )
    stubs["held"] = {"AAA": 0.225, "BBB": 0.375}
    plan = weekly.plan_week(db)

    by_ticker = {a.ticker: a for a in plan.actions}
    assert by_ticker["AAA"].action == "SELL"
    assert (by_ticker["AAA"].rule or "").startswith("RISK EXIT")
    assert not plan.risk.buys_allowed
    assert not [a for a in plan.actions if a.action in ("BUY", "ADD") and a.ticker in STOCKS]
    # The core may still be entered, but everything risky fits under the ladder's cap.
    risky = sum(plan.target.values()) + sum(w for t, w in plan.etf_target.items() if t != "BIL")
    assert plan.risk.exposure_cap < 1.0 and risky <= plan.risk.exposure_cap + 1e-9


def test_binding_white_swan_blocks_adds_but_never_sells(
    db: Any, stubs: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(db, smh=[100 + i * 0.5 for i in range(260)], holdings={"AAA": 2_000}, nlv=100_000)
    stubs["held"] = {"AAA": 0.02}

    negative = CategoryState(
        key="ai_hardware",
        name="AI hardware",
        proxy="SMH",
        score=-0.5,
        state=-1,
        weeks_negative=3,
        blocks=True,
        parts={"credit": -1},
        tickers=(*STOCKS, "XLE"),
    )
    swan = SwanReport(
        as_of=NOW.date(), drivers={}, categories={"ai_hardware": negative}, binding=True
    )
    monkeypatch.setattr(weekly, "assess_swan", lambda con: swan)
    plan = weekly.plan_week(db)

    assert plan.target == {"AAA": pytest.approx(0.02)}  # held, not added to, not sold
    assert "XLE" not in plan.etf_target
    assert not [a for a in plan.actions if a.ticker in (*STOCKS, "XLE")]


def test_white_swan_failure_does_not_cost_the_plan(
    db: Any, stubs: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed(db, smh=[100 + i * 0.5 for i in range(260)], holdings={}, nlv=100_000)

    def boom(con: Any) -> SwanReport:
        raise RuntimeError("driver map unreadable")

    monkeypatch.setattr(weekly, "assess_swan", boom)
    plan = weekly.plan_week(db)
    assert plan.swan is None and plan.actions


def test_run_weekly_queues_suggestions_and_records_claims(db: Any, stubs: dict[str, Any]) -> None:
    _seed(db, smh=[100 + i * 0.5 for i in range(260)], holdings={}, nlv=100_000)
    path = weekly.run_weekly(db, with_llm=False)

    text = path.read_text()
    assert "## Risk" in text and "## Diversified core" in text and "## Learning loop" in text
    assert path.with_suffix(".html").exists()
    pending = db.execute("SELECT count(*) FROM suggestions WHERE status = 'PENDING'").fetchone()
    assert pending and pending[0] > 0
    assert db.execute("SELECT count(*) FROM predictions").fetchone()[0] > 0
    assert db.execute("SELECT count(*) FROM target_books").fetchone()[0] > 0


def test_run_weekly_blind_stores_nothing(db: Any, stubs: dict[str, Any]) -> None:
    """Broker unreachable: the report says so and the queue stays empty."""
    _seed(db, smh=[100 + i * 0.5 for i in range(260)], holdings={"AAA": 4_000}, nlv=100_000)
    stubs["held"] = None
    path = weekly.run_weekly(db, with_llm=False)

    assert "BLIND" in path.read_text()
    assert db.execute("SELECT count(*) FROM suggestions").fetchone()[0] == 0
    assert db.execute("SELECT count(*) FROM target_books").fetchone()[0] == 0


def test_scheduled_run_refuses_to_build_a_blind_report(db: Any, stubs: dict[str, Any]) -> None:
    """The scheduled sitting waits for the broker instead of writing a report nobody can use."""
    from moi.schedule.sitting import READY_KEY, BrokerUnavailable

    _seed(db, smh=[100 + i * 0.5 for i in range(260)], holdings={"AAA": 4_000}, nlv=100_000)
    stubs["held"] = None
    with pytest.raises(BrokerUnavailable):
        weekly.run_weekly(db, with_llm=False, require_broker=True)
    assert db.execute("SELECT count(*) FROM controls WHERE key = ?", [READY_KEY]).fetchone() == (0,)


def test_a_new_report_marks_the_week_ready_and_clears_the_armed_batch(
    db: Any, stubs: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from moi.config import get_settings
    from moi.execute.arming import arm, armed_batch
    from moi.schedule.sitting import READY_KEY

    _seed(db, smh=[100 + i * 0.5 for i in range(260)], holdings={}, nlv=100_000)
    monkeypatch.setattr(get_settings().ibkr, "readonly", False)
    monkeypatch.setattr(get_settings(), "trading_unlock_key", None)
    monkeypatch.setattr(get_settings(), "allow_live", False)  # paper: arming needs no key
    weekly.run_weekly(db, with_llm=False)
    db.execute("UPDATE suggestions SET status = 'APPROVED', decided_at = now()")
    assert arm(db) and armed_batch() is not None

    weekly.run_weekly(db, with_llm=False, require_broker=True)
    assert armed_batch() is None  # last run's approvals were voided with it
    assert db.execute("SELECT count(*) FROM controls WHERE key = ?", [READY_KEY]).fetchone() == (1,)


def test_a_locked_out_name_gives_its_slot_to_the_next_in_the_ranking(
    db: Any, stubs: dict[str, Any]
) -> None:
    _seed(db, smh=[100 + i * 0.5 for i in range(260)], holdings={}, nlv=100_000)
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action, thesis, status)
           VALUES ('s0', ?, ?, 'AAA', 'SELL', '[RISK EXIT — trailing stop: -21%]', 'EXECUTED')""",
        [NOW - timedelta(days=6), NOW.date()],
    )
    db.execute(
        """INSERT INTO orders (order_id, suggestion_id, created_at, ticker, side, quantity,
               status, filled_at) VALUES ('o0', 's0', ?, 'AAA', 'SELL', 10, 'filled', ?)""",
        [NOW - timedelta(days=5), NOW - timedelta(days=5)],
    )
    plan = weekly.plan_week(db, top_n=2)
    # One name per sub-sector here: without the lockout AAA would take the only slot.
    assert [p.ticker for p in plan.portfolio.positions] == ["BBB"]
    assert set(plan.target) == {"BBB"}
