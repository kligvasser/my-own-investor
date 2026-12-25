"""Diversified core: monthly rotation picks and the weekly clamp under the risk verdict."""

from __future__ import annotations

from datetime import date, datetime

import pandas as pd
import pytest

from moi.core.rotation import CoreConfig, core_plan, core_targets, render_core
from moi.risk.engine import PositionRisk, RiskReport
from moi.risk.policy import Cluster, RiskPolicy

TODAY = date(2026, 12, 4)
CFG = CoreConfig(top_n=3, weight=0.60, step=0.05, cash_step=0.15, cash_buffer=0.03)


def _etf(db, ticker: str, role: str = "core") -> None:
    db.execute(
        """INSERT OR REPLACE INTO universe
           (ticker, name, is_benchmark, tradable_etf, etf_role, active)
           VALUES (?, ?, TRUE, TRUE, ?, TRUE)""",
        [ticker, ticker, role],
    )


def _monthly(db, ticker: str, start: float, monthly_growth: float, months: int = 16) -> None:
    """One close per month-end, ending November 2026, growing at a constant rate."""
    ends = pd.date_range(end="2026-11-30", periods=months, freq="ME")
    for i, day in enumerate(ends):
        db.execute(
            "INSERT OR REPLACE INTO prices_daily (ticker, date, close, source) "
            "VALUES (?, ?, ?, 't')",
            [ticker, day.date(), start * (1 + monthly_growth) ** i],
        )


def _report(**kw) -> RiskReport:
    return RiskReport(as_of=datetime(2026, 12, 4), nlv=100_000, high=100_000, blind=False, **kw)


def _policy() -> RiskPolicy:
    return RiskPolicy(
        clusters={"ai_tech": Cluster(proxy="SMH", universe=True, weights={"SMH": 1.0, "XLK": 1.0})}
    )


def _seed(db) -> None:
    for ticker, growth in (("XLE", 0.04), ("XLV", 0.03), ("XLP", 0.02), ("XLF", 0.01)):
        _etf(db, ticker)
        _monthly(db, ticker, 100, growth)
    _etf(db, "TLT")
    _monthly(db, "TLT", 100, -0.02)  # falling: negative momentum, below trend
    _etf(db, "BIL", "cash")
    _etf(db, "SMH", "theme")


def test_plan_ranks_by_momentum_and_fills_slots(db) -> None:
    _seed(db)
    plan = core_plan(db, CFG, today=TODAY)
    assert plan.as_of == date(2026, 11, 30)
    assert [r.ticker for r in plan.rows if r.picked] == ["XLE", "XLV", "XLP"]
    assert plan.slots == pytest.approx({"XLE": 0.20, "XLV": 0.20, "XLP": 0.20})
    assert plan.cash_slots == 0
    assert plan.cash_etf == "BIL"


def test_current_month_is_ignored(db) -> None:
    """A crash in the running month must not change this month's picks."""
    _seed(db)
    db.execute(
        "INSERT INTO prices_daily (ticker, date, close, source) "
        "VALUES ('XLE', '2026-12-03', 1.0, 't')"
    )
    plan = core_plan(db, CFG, today=TODAY)
    assert "XLE" in plan.slots


def test_pick_below_trend_becomes_cash(db) -> None:
    _etf(db, "TLT")
    _monthly(db, "TLT", 100, -0.02)
    _etf(db, "BIL", "cash")
    plan = core_plan(db, CFG, today=TODAY)
    assert plan.slots == {}
    assert plan.cash_slots == pytest.approx(0.60)  # all three slots held as cash


def test_too_little_history_is_not_scored(db) -> None:
    _etf(db, "XLE")
    _monthly(db, "XLE", 100, 0.02, months=6)
    plan = core_plan(db, CFG, today=TODAY)
    assert plan.slots == {}
    assert plan.rows[0].momentum is None


def test_targets_are_staged_and_cash_is_parked(db) -> None:
    _seed(db)
    plan = core_plan(db, CFG, today=TODAY)
    targets, notes = core_targets(plan, {}, _report(), policy=_policy(), cfg=CFG)
    assert targets["XLE"] == pytest.approx(0.05)  # first step, not the full 20%
    assert "staged entry" in notes["XLE"]
    assert targets["BIL"] == pytest.approx(0.15)  # capped by cash_step
    # Next week: already holding 5% of each → up one more step.
    held = {"XLE": 0.05, "XLV": 0.05, "XLP": 0.05, "BIL": 0.15}
    targets, _ = core_targets(plan, held, _report(), policy=_policy(), cfg=CFG)
    assert targets["XLE"] == pytest.approx(0.10)
    assert targets["BIL"] == pytest.approx(0.30)
    # Once the steps and the buffer leave less than that, T-bills hold what is left.
    held = {"XLE": 0.15, "XLV": 0.15, "XLP": 0.15, "BIL": 0.45}
    targets, _ = core_targets(plan, held, _report(), policy=_policy(), cfg=CFG)
    assert targets["BIL"] == pytest.approx(1.0 - 0.60 - CFG.cash_buffer)


def test_theme_etf_is_trimmed_to_the_cluster_cap(db) -> None:
    _seed(db)
    plan = core_plan(db, CFG, today=TODAY)
    targets, notes = core_targets(plan, {"SMH": 0.41}, _report(), policy=_policy(), cfg=CFG)
    assert targets["SMH"] == pytest.approx(0.30)
    assert "look-through cap" in notes["SMH"]


def test_theme_etf_past_its_stop_is_sold(db) -> None:
    _seed(db)
    plan = core_plan(db, CFG, today=TODAY)
    stopped = PositionRisk(
        "SMH", 0.30, False, None, high=100, last=75, stop_hit=True, is_theme_etf=True
    )
    targets, notes = core_targets(
        plan, {"SMH": 0.30}, _report(positions=[stopped]), policy=_policy(), cfg=CFG
    )
    assert "SMH" not in targets
    assert notes["SMH"].startswith("RISK EXIT")


def test_drawdown_ladder_trims_holdings_that_exceed_the_cap(db) -> None:
    _seed(db)
    plan = core_plan(db, CFG, today=TODAY)
    report = _report(drawdown=-0.12, exposure_cap=0.40)
    held = {"XLE": 0.20, "XLV": 0.20, "XLP": 0.02}
    targets, notes = core_targets(plan, held, report, policy=_policy(), cfg=CFG)
    risky = sum(w for t, w in targets.items() if t != "BIL")
    assert risky == pytest.approx(0.40)
    assert targets["XLP"] < 0.02  # under-weight, but nothing is added past the cap
    assert notes["XLE"].startswith("RISK") and "ladder" in notes["XLE"]


def test_ladder_does_not_trim_a_book_already_under_the_cap(db) -> None:
    """The cap applies to what is actually held, not to the full slot sizes."""
    _seed(db)
    plan = core_plan(db, CFG, today=TODAY)
    report = _report(drawdown=-0.10, exposure_cap=0.60)
    targets, notes = core_targets(
        plan, {"XLE": 0.14}, report, stock_total=0.10, policy=_policy(), cfg=CFG
    )
    assert targets["XLE"] >= 0.14
    assert not notes["XLE"].startswith("RISK")


def test_rotation_under_the_ladder_rebuys_instead_of_draining_the_core(db) -> None:
    """Every held ETF lost its slot while the ladder is active: the sells must be
    matched by entries into the new picks, up to the exposure cap."""
    _seed(db)
    plan = core_plan(db, CFG, today=TODAY)
    report = _report(drawdown=-0.08, exposure_cap=0.93)
    targets, _ = core_targets(plan, {"XLF": 0.20, "TLT": 0.20}, report, policy=_policy(), cfg=CFG)
    assert "XLF" not in targets and "TLT" not in targets
    risky = sum(w for t, w in targets.items() if t != "BIL")
    assert risky == pytest.approx(3 * CFG.step)  # staged entries, not zero


def test_adds_give_way_first_when_the_ladder_binds(db) -> None:
    _seed(db)
    plan = core_plan(db, CFG, today=TODAY)
    report = _report(drawdown=-0.12, exposure_cap=0.40)
    held = {"XLE": 0.20, "XLV": 0.14}
    targets, notes = core_targets(plan, held, report, policy=_policy(), cfg=CFG)
    assert targets["XLE"] == pytest.approx(0.20) and targets["XLV"] >= 0.14  # nothing trimmed
    assert sum(w for t, w in targets.items() if t != "BIL") == pytest.approx(0.40)
    assert "limited by the drawdown ladder" in notes["XLP"]


def test_blind_account_blocks_every_add_including_cash_parking(db) -> None:
    _seed(db)
    plan = core_plan(db, CFG, today=TODAY)
    report = _report(account_blocks=["account snapshot is 5 days old"])
    targets, notes = core_targets(plan, {"XLE": 0.10}, report, policy=_policy(), cfg=CFG)
    assert targets == {"XLE": pytest.approx(0.10)}
    assert "adds blocked" in notes["XLE"]


def test_outside_holdings_use_up_cash_exposure_and_cluster_room(db) -> None:
    """A benchmark ETF or an outside stock is not managed, but it is still in the account."""
    _seed(db)
    _etf(db, "XLK")
    _monthly(db, "XLK", 100, 0.06)  # the strongest pick, and inside the AI/tech cluster
    plan = core_plan(db, CFG, today=TODAY)
    policy = RiskPolicy(
        clusters={
            "ai_tech": Cluster(
                proxy="SMH", universe=True, weights={"SMH": 1.0, "XLK": 1.0, "QQQ": 0.6}
            )
        }
    )
    outside = [
        PositionRisk("SPY", 0.20, False, None, None, None),
        PositionRisk("QQQ", 0.20, False, None, None, None),
    ]
    held = {"XLK": 0.15, "XLE": 0.20, "XLV": 0.15}
    targets, notes = core_targets(
        plan, held, _report(positions=outside), stock_total=0.10, policy=policy, cfg=CFG
    )
    # Cluster: stocks 10% + QQQ 0.6 x 20% = 22% already used, so XLK gets at most 8%.
    assert targets["XLK"] == pytest.approx(0.08)
    assert "look-through cap" in notes["XLK"]
    # The account: 40% outside, 10% stocks, and the core must fit in the rest.
    total = sum(targets.values()) + 0.10 + 0.40
    assert total == pytest.approx(1.0 - CFG.cash_buffer)
    assert "BIL" not in targets  # no idle cash to park


def test_cash_buffer_is_kept_at_full_allocation(db) -> None:
    _seed(db)
    plan = core_plan(db, CFG, today=TODAY)
    held = {"XLE": 0.20, "XLV": 0.20, "XLP": 0.20}
    targets, _ = core_targets(plan, held, _report(), stock_total=0.40, policy=_policy(), cfg=CFG)
    assert sum(targets.values()) + 0.40 == pytest.approx(1.0 - CFG.cash_buffer)


def test_held_etf_without_a_slot_rotates_out(db) -> None:
    _seed(db)
    plan = core_plan(db, CFG, today=TODAY)
    targets, notes = core_targets(plan, {"XLF": 0.14}, _report(), policy=_policy(), cfg=CFG)
    assert "XLF" not in targets
    assert "rotated out" in notes["XLF"]


def test_render_lists_picks(db) -> None:
    _seed(db)
    plan = core_plan(db, CFG, today=TODAY)
    targets, _ = core_targets(plan, {}, _report(), policy=_policy(), cfg=CFG)
    text = render_core(plan, targets, CFG)
    assert "| 1 | XLE (XLE)" in text and "invested" in text


def test_the_theme_etf_gives_way_before_the_core_under_the_ladder(db) -> None:
    """The concentrated bet is cut first; the diversified core keeps what it holds."""
    _seed(db)
    plan = core_plan(db, CFG, today=TODAY)
    report = _report(drawdown=-0.12, exposure_cap=0.40)
    held = {"XLE": 0.20, "XLV": 0.20, "SMH": 0.15}
    targets, notes = core_targets(plan, held, report, policy=_policy(), cfg=CFG)
    assert targets["XLE"] == pytest.approx(0.20) and targets["XLV"] == pytest.approx(0.20)
    assert "SMH" not in targets
    assert "gives way before the core" in notes["SMH"]


def test_core_steps_come_before_the_theme_etf(db) -> None:
    _seed(db)
    plan = core_plan(db, CFG, today=TODAY)
    report = _report(drawdown=-0.12, exposure_cap=0.50)
    held = {"XLE": 0.20, "XLV": 0.20, "XLP": 0.05, "SMH": 0.15}
    targets, _ = core_targets(plan, held, report, policy=_policy(), cfg=CFG)
    # 50% budget: 45% core held, the next core step takes the last 5%, the theme nothing.
    assert sum(w for t, w in targets.items() if t != "BIL") == pytest.approx(0.50)
    assert "SMH" not in targets


def test_all_idle_cash_is_parked_beyond_the_buffer(db) -> None:
    """T-bills hold everything this week's plan leaves unused, also what a staged pick
    takes later: they are sold down again as each step is bought."""
    _seed(db)
    cfg = CFG.model_copy(update={"cash_step": 1.0})
    plan = core_plan(db, cfg, today=TODAY)
    targets, notes = core_targets(plan, {}, _report(), policy=_policy(), cfg=cfg)
    # Three picks at their first 5% step, the 3% buffer, the rest parked.
    assert targets["BIL"] == pytest.approx(1.0 - 0.15 - 0.03)
    assert "cash parking" in notes["BIL"]
    # Next week the picks take another step each, out of the T-bills.
    held = {"XLE": 0.05, "XLV": 0.05, "XLP": 0.05, "BIL": 0.82}
    targets, _ = core_targets(plan, held, _report(), policy=_policy(), cfg=cfg)
    assert targets["XLE"] == pytest.approx(0.10)
    assert targets["BIL"] == pytest.approx(1.0 - 0.30 - 0.03)


def test_parking_counts_stocks_and_never_adds_while_the_account_is_unseen(db) -> None:
    _seed(db)
    cfg = CFG.model_copy(update={"cash_step": 1.0})
    plan = core_plan(db, cfg, today=TODAY)
    targets, _ = core_targets(plan, {}, _report(), stock_total=0.20, policy=_policy(), cfg=cfg)
    assert targets["BIL"] == pytest.approx(1.0 - 0.15 - 0.20 - 0.03)
    blind = _report(account_blocks=["the account snapshot is too old"])
    targets, _ = core_targets(plan, {"BIL": 0.10}, blind, policy=_policy(), cfg=cfg)
    assert targets["BIL"] == pytest.approx(0.10)  # kept, not added to


# --------------------------------------------------------------------------- #
# The market fund: idle money in a broad fund in place of T-bills
# --------------------------------------------------------------------------- #
MARKET_CFG = CFG.model_copy(update={"market_weight": 0.15})


def test_market_fund_is_off_unless_a_weight_is_set(db) -> None:
    _seed(db)
    _etf(db, "DIA", "market")
    plan = core_plan(db, CFG, today=TODAY)
    targets, notes = core_targets(plan, {}, _report(), policy=_policy(), cfg=CFG)
    assert "DIA" not in targets and "DIA" not in notes
    # It is not ranked with the core funds either.
    assert "DIA" not in {r.ticker for r in plan.rows}


def test_market_fund_takes_idle_money_in_steps_before_tbills(db) -> None:
    _seed(db)
    _etf(db, "DIA", "market")
    plan = core_plan(db, MARKET_CFG, today=TODAY)
    targets, notes = core_targets(plan, {}, _report(), policy=_policy(), cfg=MARKET_CFG)
    assert targets["DIA"] == pytest.approx(0.05)
    assert notes["DIA"].startswith("market fund") and "staged entry" in notes["DIA"]
    held = {"XLE": 0.20, "XLV": 0.20, "XLP": 0.20, "DIA": 0.10, "BIL": 0.27}
    targets, notes = core_targets(plan, held, _report(), policy=_policy(), cfg=MARKET_CFG)
    assert targets["DIA"] == pytest.approx(0.15)  # its ceiling, and no further
    assert "staged entry" not in notes["DIA"]
    # T-bills hold only what the picks and the market fund leave.
    assert targets["BIL"] == pytest.approx(1.0 - 0.60 - 0.15 - CFG.cash_buffer)


def test_market_fund_gives_way_to_the_picks_and_the_theme(db) -> None:
    _seed(db)
    _etf(db, "DIA", "market")
    plan = core_plan(db, MARKET_CFG, today=TODAY)
    held = {"XLE": 0.20, "XLV": 0.20, "XLP": 0.20, "SMH": 0.30, "DIA": 0.15}
    targets, notes = core_targets(plan, held, _report(), policy=_policy(), cfg=MARKET_CFG)
    assert targets["SMH"] == pytest.approx(0.30) and targets["XLE"] == pytest.approx(0.20)
    assert targets["DIA"] == pytest.approx(0.97 - 0.60 - 0.30)
    assert notes["DIA"].startswith("trimmed to keep")  # a limit the desk cannot overrule
    assert "BIL" not in targets


def test_market_fund_is_sold_first_under_the_drawdown_ladder(db) -> None:
    _seed(db)
    _etf(db, "DIA", "market")
    plan = core_plan(db, MARKET_CFG, today=TODAY)
    report = _report(drawdown=-0.12, exposure_cap=0.40)
    held = {"XLE": 0.20, "XLV": 0.14, "DIA": 0.15}
    targets, notes = core_targets(plan, held, report, policy=_policy(), cfg=MARKET_CFG)
    assert targets["XLE"] == pytest.approx(0.20) and targets["XLV"] >= 0.14
    assert "DIA" not in targets
    assert notes["DIA"].startswith("RISK") and "ladder" in notes["DIA"]


def test_market_fund_is_not_added_to_while_the_account_is_blind(db) -> None:
    _seed(db)
    _etf(db, "DIA", "market")
    plan = core_plan(db, MARKET_CFG, today=TODAY)
    report = _report(account_blocks=["account snapshot is 5 days old"])
    targets, notes = core_targets(plan, {"DIA": 0.05}, report, policy=_policy(), cfg=MARKET_CFG)
    assert targets["DIA"] == pytest.approx(0.05)
    assert "adds blocked" in notes["DIA"]


def test_market_fund_inside_a_cluster_respects_its_cap(db) -> None:
    """A market fund that is partly the theme (QQQ, say) uses the theme's room."""
    _seed(db)
    _etf(db, "QQQ", "market")
    plan = core_plan(db, MARKET_CFG, today=TODAY)
    policy = RiskPolicy(
        clusters={"ai_tech": Cluster(proxy="SMH", universe=True, weights={"SMH": 1.0, "QQQ": 0.6})}
    )
    held = {"SMH": 0.27, "QQQ": 0.10}
    targets, notes = core_targets(plan, held, _report(), policy=policy, cfg=MARKET_CFG)
    assert targets["QQQ"] == pytest.approx(0.05)  # 3% of cluster room left, at 0.6 look-through
    assert "look-through cap" in notes["QQQ"]
