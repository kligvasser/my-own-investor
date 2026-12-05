"""Risk engine: ladder, trend gate, look-through caps, stops, and target clamping."""

from __future__ import annotations

from datetime import date, datetime, timedelta

import pandas as pd
import pytest

from moi.risk.engine import apply_policy, assess, confirmed_state, exposure_cap, trend_state
from moi.risk.policy import (
    AccountRules,
    Cluster,
    EntryRules,
    Flow,
    RiskPolicy,
    load_policy,
)

NOW = datetime(2026, 12, 4, 18, 0)


def _policy() -> RiskPolicy:
    return RiskPolicy(
        policy_start=date(2026, 1, 1),
        clusters={"ai_tech": Cluster(proxy="SMH", universe=True, weights={"SMH": 1.0})},
    )


def _prices(db, ticker: str, closes: list[float]) -> None:
    end = NOW.date()
    start = end - timedelta(days=len(closes) - 1)
    for i, px in enumerate(closes):
        db.execute(
            "INSERT OR REPLACE INTO prices_daily (ticker, date, close, source) "
            "VALUES (?, ?, ?, 't')",
            [ticker, start + timedelta(days=i), px],
        )


def _universe(db, *tickers: str) -> None:
    for t in tickers:
        db.execute(
            "INSERT OR REPLACE INTO universe (ticker, is_benchmark, active) "
            "VALUES (?, FALSE, TRUE)",
            [t],
        )
    db.execute(
        "INSERT OR REPLACE INTO universe (ticker, is_benchmark, active) VALUES ('SMH', TRUE, TRUE)"
    )


def _snapshot(db, taken_at: datetime, nlv: float, holdings: dict[str, float]) -> None:
    for ticker, value in holdings.items():
        db.execute(
            """INSERT INTO portfolio_snapshots
               (taken_at, account, ticker, quantity, avg_cost, market_value, net_liquidation)
               VALUES (?, 'U1', ?, 10, 1, ?, ?)""",
            [taken_at, ticker, value, nlv],
        )


# ---- pure rules ---------------------------------------------------------------------


def test_exposure_ladder() -> None:
    rules = AccountRules()
    assert exposure_cap(0.0, rules) == 1.0
    assert exposure_cap(-0.075, rules) == 1.0
    assert exposure_cap(-0.1125, rules) == pytest.approx(0.5)
    assert exposure_cap(-0.15, rules) == rules.min_exposure
    assert exposure_cap(-0.40, rules) == rules.min_exposure


def test_confirmed_state_needs_consecutive_closes() -> None:
    below = [True, True, False, True, True, True]
    above = [not b for b in below]
    assert confirmed_state(above, below, 3, start=True) == [True, True, True, True, True, False]
    # A gate starts closed and needs the same confirmation to open.
    assert confirmed_state([True] * 4, [False] * 4, 3) == [False, False, True, True]
    assert confirmed_state([False] * 4, [False] * 4, 3) == [False] * 4


def test_trend_gate_does_not_open_on_a_short_or_drifting_history() -> None:
    """Too little history to confirm, or a series that never met the entry condition,
    must read as closed rather than as whatever the starting state was."""
    rules = EntryRules()
    falling = pd.Series([300.0 - i * 0.5 for i in range(202)])
    assert trend_state(falling, rules).allowed_tranches(rules.tranches) == 0
    flat = pd.Series([100.0] * 260)
    assert trend_state(flat, rules).allowed_tranches(rules.tranches) == 0


def test_trend_gate_off_in_downtrend_and_on_in_uptrend() -> None:
    rules = EntryRules()
    idx = pd.date_range("2025-01-01", periods=300, freq="D")
    up = pd.Series([100 + i * 0.5 for i in range(300)], index=idx)
    down = pd.Series([250 - i * 0.5 for i in range(300)], index=idx)
    assert trend_state(up, rules).allowed_tranches(3) == 3
    off = trend_state(down, rules)
    assert off.allowed_tranches(3) == 0
    assert off.fast_trigger is not None and off.fast_trigger > off.price


def test_trend_gate_first_tranche_on_recovery() -> None:
    """A long fall then a sustained bounce: fast gate opens before the slow one."""
    rules = EntryRules()
    closes = [300 - i for i in range(200)] + [100 + i * 1.5 for i in range(40)]
    series = pd.Series(closes, index=pd.date_range("2025-01-01", periods=len(closes), freq="D"))
    trend = trend_state(series, rules)
    assert trend.fast_on and not trend.slow_on
    assert trend.allowed_tranches(3) == 1


def test_trend_gate_without_history_is_closed() -> None:
    series = pd.Series([1.0, 2.0, 3.0], index=pd.date_range("2026-01-01", periods=3, freq="D"))
    assert trend_state(series, EntryRules()).allowed_tranches(3) == 0


# ---- assessment ---------------------------------------------------------------------


def test_no_snapshot_is_blind_and_blocks_buys(db) -> None:
    report = assess(db, _policy(), now=NOW)
    assert not report.buys_allowed
    assert any("BLIND" in b for b in report.breaches)


def test_stale_snapshot_is_blind(db) -> None:
    _universe(db, "AAA")
    _snapshot(db, NOW - timedelta(days=10), 100_000, {"AAA": 3_000})
    report = assess(db, _policy(), now=NOW)
    assert report.blind
    assert not report.buys_allowed


def test_concentration_stops_and_gate(db) -> None:
    """A concentrated book: everything in one cluster, stocks far below their highs."""
    _universe(db, "AAA", "BBB")
    falling = [300 - i for i in range(260)]
    _prices(db, "SMH", falling)
    _prices(db, "AAA", [100.0] * 30 + [60.0] * 5)  # -40% from its high since entry
    _prices(db, "BBB", [50.0] * 35)
    _snapshot(db, NOW - timedelta(days=30), 100_000, {"AAA": 30_000, "BBB": 30_000})
    _snapshot(db, NOW, 80_000, {"AAA": 18_000, "BBB": 30_000, "SMH": 32_000})
    report = assess(db, _policy(), now=NOW)

    kinds = {b.split(":", 1)[0] for b in report.breaches}
    assert {"STOP", "SIZE", "SLEEVE", "CONCENTRATION", "LIMIT"} <= kinds
    assert report.forced_exits.keys() == {"AAA"}
    assert report.drawdown == pytest.approx(-0.20)
    assert report.exposure_cap == AccountRules().min_exposure
    cluster = report.clusters[0]
    assert cluster.exposure == pytest.approx(1.0)
    assert cluster.allowed_tranches == 0
    assert report.satellite_target_cap == 0.0

    held = {"AAA": 0.225, "BBB": 0.375}
    target, notes = apply_policy({"AAA": 0.04, "BBB": 0.04, "CCC": 0.04}, held, report)
    assert target == {}
    assert notes["AAA"].startswith("RISK EXIT")
    assert notes["BBB"].startswith("RISK")


def test_healthy_account_stages_one_tranche(db) -> None:
    _universe(db, "AAA", "BBB", "CCC")
    _prices(db, "SMH", [100 + i * 0.5 for i in range(260)])
    _snapshot(db, NOW, 100_000, {})
    db.execute(
        """INSERT INTO portfolio_snapshots
           (taken_at, account, ticker, quantity, avg_cost, market_value, net_liquidation)
           VALUES (?, 'U1', 'CASHX', 0, 0, 0, 100000)""",
        [NOW],
    )
    report = assess(db, _policy(), now=NOW)
    assert report.buys_allowed
    assert report.clusters[0].allowed_tranches == 3
    assert report.satellite_target_cap == pytest.approx(0.10)  # one third of the 30% sleeve

    target, _ = apply_policy({"AAA": 0.08, "BBB": 0.08, "CCC": 0.08}, {}, report)
    assert sum(target.values()) == pytest.approx(0.10)
    assert max(target.values()) <= 0.05 + 1e-9


def test_etf_holdings_use_up_the_cluster_cap(db) -> None:
    """Look-through: a 25% SMH position leaves only 5% for hardware stocks."""
    _universe(db, "AAA")
    _prices(db, "SMH", [100 + i * 0.5 for i in range(260)])
    _snapshot(db, NOW, 100_000, {"SMH": 25_000})
    report = assess(db, _policy(), now=NOW)
    assert report.satellite_target_cap == pytest.approx(0.05)


def _sold(db, ticker: str, thesis: str, days_ago: int = 3) -> None:
    sid = f"s-{ticker}"
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action, thesis, status)
           VALUES (?, ?, ?, ?, 'SELL', ?, 'EXECUTED')""",
        [sid, NOW - timedelta(days=days_ago + 1), NOW.date(), ticker, thesis],
    )
    db.execute(
        """INSERT INTO orders (order_id, suggestion_id, created_at, ticker, side, quantity,
               status, filled_at)
           VALUES (?, ?, ?, ?, 'SELL', 10, 'filled', ?)""",
        [
            f"o-{ticker}",
            sid,
            NOW - timedelta(days=days_ago),
            ticker,
            NOW - timedelta(days=days_ago),
        ],
    )


def test_only_stop_exits_lock_a_name_out(db) -> None:
    """A stop sale locks the name out; a rotation sale or a sale by hand does not."""
    _universe(db, "AAA", "BBB", "CCC")
    _prices(db, "SMH", [100 + i * 0.5 for i in range(260)])
    _snapshot(db, NOW, 100_000, {"SMH": 1_000})
    _sold(db, "AAA", "[RISK EXIT — trailing stop: -22% from its high since entry]")
    _sold(db, "BBB", "[dropped from the target ranking]")
    db.execute(
        """INSERT INTO external_moves (id, detected_at, account, ticker, prev_qty, new_qty,
               delta_qty, est_price, est_value, prev_taken_at)
           VALUES ('m1', ?, 'U1', 'CCC', 10, 0, -10, 10, 100, ?)""",
        [NOW - timedelta(days=3), NOW - timedelta(days=4)],
    )
    report = assess(db, _policy(), now=NOW)
    assert report.locked == {"AAA"}
    target, notes = apply_policy({"AAA": 0.03, "BBB": 0.03, "CCC": 0.03}, {}, report)
    assert "AAA" not in target and {"BBB", "CCC"} <= target.keys()
    assert "sold within" in notes["AAA"]


def test_an_old_stop_no_longer_locks(db) -> None:
    _universe(db, "AAA")
    _prices(db, "SMH", [100 + i * 0.5 for i in range(260)])
    _snapshot(db, NOW, 100_000, {"SMH": 1_000})
    _sold(db, "AAA", "[RISK EXIT — trailing stop: -22%]", days_ago=60)
    assert assess(db, _policy(), now=NOW).locked == set()


def test_a_stale_proxy_holds_the_sleeve(db) -> None:
    """Old proxy prices are not a closed gate: no buys, and no exits either."""
    _universe(db, "AAA")
    rising = [100 + i * 0.5 for i in range(260)]
    for i, px in enumerate(rising):  # the series ends three weeks ago
        db.execute(
            "INSERT INTO prices_daily (ticker, date, close, source) VALUES ('SMH', ?, ?, 't')",
            [NOW.date() - timedelta(days=21 + len(rising) - i), px],
        )
    _prices(db, "AAA", [50.0] * 40)
    _snapshot(db, NOW, 100_000, {"AAA": 4_000})
    report = assess(db, _policy(), now=NOW)
    cluster = report.clusters[0]
    assert not cluster.trend.known
    assert any("trend unknown" in b for b in report.buy_blocks)
    assert report.satellite_target_cap == pytest.approx(0.04)
    target, notes = apply_policy({"AAA": 0.05}, {"AAA": 0.04}, report)
    assert target == {"AAA": pytest.approx(0.04)}
    assert not notes.get("AAA", "").startswith("RISK EXIT")


def test_a_holding_with_stale_prices_gets_no_stop(db) -> None:
    _universe(db, "AAA")
    _prices(db, "SMH", [100 + i * 0.5 for i in range(260)])
    for i, px in enumerate([100.0] * 30 + [60.0] * 5):  # a crash, but weeks ago
        db.execute(
            "INSERT INTO prices_daily (ticker, date, close, source) VALUES ('AAA', ?, ?, 't')",
            [NOW.date() - timedelta(days=60 - i), px],
        )
    _snapshot(db, NOW, 100_000, {"AAA": 4_000})
    report = assess(db, _policy(), now=NOW)
    assert report.forced_exits == {}
    assert any(b.startswith("STALE") and "AAA" in b for b in report.breaches)


def test_a_stock_dropped_from_the_universe_keeps_its_stop(db) -> None:
    _universe(db, "AAA")
    db.execute("UPDATE universe SET active = FALSE WHERE ticker = 'AAA'")
    _prices(db, "SMH", [100 + i * 0.5 for i in range(260)])
    _prices(db, "AAA", [100.0] * 30 + [60.0] * 5)
    _snapshot(db, NOW - timedelta(days=30), 100_000, {"AAA": 4_000})
    _snapshot(db, NOW, 100_000, {"AAA": 2_400})
    report = assess(db, _policy(), now=NOW)
    assert "AAA" in report.forced_exits
    assert report.satellite_weight == pytest.approx(0.024)


def test_unmanaged_holdings_over_the_cap_are_named_for_manual_action(db) -> None:
    _universe(db, "AAA")
    _prices(db, "SMH", [100 + i * 0.5 for i in range(260)])
    _snapshot(db, NOW, 100_000, {"SMH": 40_000, "XYZ": 5_000})
    report = assess(db, _policy(), now=NOW)
    breach = next(b for b in report.breaches if b.startswith("CONCENTRATION"))
    assert "by hand" in breach and "SMH" in breach
    assert [p.ticker for p in report.positions if not p.managed] == ["SMH", "XYZ"]
    assert report.satellite_target_cap == 0.0


def test_stocks_come_before_the_theme_etf(db) -> None:
    """A theme ETF the rules trade does not crowd the stocks out of the cluster cap."""
    _universe(db, "AAA")
    db.execute(
        "INSERT OR REPLACE INTO universe (ticker, is_benchmark, active, tradable_etf, etf_role) "
        "VALUES ('SOXX', TRUE, TRUE, TRUE, 'theme')"
    )
    _prices(db, "SMH", [100 + i * 0.5 for i in range(260)])
    _prices(db, "SOXX", [100 + i * 0.5 for i in range(260)])
    _snapshot(db, NOW, 100_000, {"SOXX": 25_000})
    policy = RiskPolicy(
        policy_start=date(2026, 1, 1),
        clusters={
            "ai_tech": Cluster(proxy="SMH", universe=True, weights={"SMH": 1.0, "SOXX": 1.0})
        },
    )
    report = assess(db, policy, now=NOW)
    assert report.satellite_target_cap == pytest.approx(0.10)  # one tranche, not 5%


def test_committed_policy_file_loads() -> None:
    policy = load_policy()
    assert policy.account.max_drawdown == 0.15
    assert "ai_tech" in policy.clusters


def test_a_withdrawal_is_not_a_drawdown(db) -> None:
    """Same positions, money taken out: the ladder must not engage."""
    _universe(db, "AAA")
    _prices(db, "SMH", [100 + i * 0.5 for i in range(260)])
    _prices(db, "AAA", [50.0] * 40)
    _snapshot(db, NOW - timedelta(days=10), 100_000, {"AAA": 4_000})
    _snapshot(db, NOW, 85_000, {"AAA": 4_000})
    blunt = assess(db, _policy(), now=NOW)
    assert blunt.drawdown == pytest.approx(-0.15)  # unrecorded, it looks like a loss

    policy = _policy().model_copy(
        update={"flows": [Flow(date=(NOW - timedelta(days=5)).date(), amount=-15_000)]}
    )
    report = assess(db, policy, now=NOW)
    assert report.drawdown == pytest.approx(0.0)
    assert report.exposure_cap == 1.0
    assert not any(b.startswith("LIMIT") for b in report.breaches)


def test_flows_file_is_read_next_to_the_policy(tmp_path) -> None:
    (tmp_path / "risk.yaml").write_text("policy_start: 2026-01-01\n")
    (tmp_path / "flows.local.yaml").write_text("- {date: 2026-03-01, amount: 5000}\n")
    policy = load_policy(tmp_path / "risk.yaml")
    assert policy.net_flows(date(2026, 2, 1)) == 0
    assert policy.net_flows(date(2026, 3, 1)) == 5000


def test_ladder_blocks_stock_buys_but_not_the_core(db) -> None:
    _universe(db, "AAA")
    _prices(db, "SMH", [100 + i * 0.5 for i in range(260)])
    _prices(db, "AAA", [50.0] * 40)
    _snapshot(db, NOW - timedelta(days=10), 100_000, {"AAA": 4_000})
    _snapshot(db, NOW, 90_000, {"AAA": 4_000})
    report = assess(db, _policy(), now=NOW)
    assert report.exposure_cap < 1.0
    assert not report.buys_allowed  # no new stocks
    assert not report.account_blocks  # the core is bound by the exposure cap instead


def test_never_add_to_a_loser(db) -> None:
    """The gate is open, but the theme is below where the sleeve was first entered."""
    _universe(db, "AAA")
    rising = [100 + i * 0.5 for i in range(250)]
    _prices(db, "SMH", [*rising, *[rising[-1] * 0.97] * 10])  # a 3% dip, still above trend
    _prices(db, "AAA", [50.0] * 40)
    _snapshot(db, NOW - timedelta(days=12), 100_000, {"AAA": 4_000})  # entered before the dip
    _snapshot(db, NOW, 100_000, {"AAA": 4_000})
    report = assess(db, _policy(), now=NOW)
    cluster = report.clusters[0]
    assert cluster.allowed_tranches > 0 and not cluster.adds_allowed
    assert any("never add to a loser" in b for b in report.buy_blocks)
    target, _ = apply_policy({"AAA": 0.05, "BBB": 0.05}, {"AAA": 0.04}, report)
    assert target == {"AAA": pytest.approx(0.04)}  # held, not added to; nothing new


def test_an_all_cash_account_is_seen_not_blind(db, monkeypatch) -> None:
    """After a full liquidation the latest snapshot must be the empty book, not the
    last book that still had positions."""
    import moi.ingest.ibkr as ibkr
    from moi.ingest.ibkr import AccountInfo
    from moi.report.suggestions import current_universe_weights, tradable_etf_weights

    _universe(db, "AAA")
    _prices(db, "SMH", [100 + i * 0.5 for i in range(260)])
    _snapshot(db, datetime.now() - timedelta(days=1), 100_000, {"AAA": 4_000, "SMH": 20_000})
    empty = AccountInfo(
        account="U1",
        net_liquidation=100_000.0,
        total_cash=100_000.0,
        positions=[],
        market_values={},
    )
    monkeypatch.setattr(ibkr, "ping", lambda settings=None: empty)
    assert current_universe_weights(db) == {}
    report = assess(db, _policy())
    assert not report.blind and report.invested == 0.0 and not report.positions
    assert tradable_etf_weights(db) == {}


def test_the_high_is_named_for_what_it_covers() -> None:
    """While the rules are under a year old, the drawdown high is the high since they
    started: calling it a 12-month high would hide every earlier loss."""
    from datetime import date, datetime, timedelta

    from moi.risk.engine import RiskReport, render
    from moi.risk.policy import RiskPolicy

    report = RiskReport(as_of=datetime.now(), nlv=97_500, high=100_000, drawdown=-0.025)
    young = RiskPolicy(policy_start=date.today() - timedelta(days=1))
    assert "high since the rules started" in render(report, young)
    old = RiskPolicy(policy_start=date.today() - timedelta(days=400))
    assert "12-month high $100,000" in render(report, old)
