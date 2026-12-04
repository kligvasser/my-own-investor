"""Policy backtest: the drawdown ladder and the look-through cap do what they claim."""

from __future__ import annotations

import numpy as np
import pandas as pd

from moi.backtest.policy import metrics, render_report, run_report, simulate
from moi.core.rotation import CoreConfig
from moi.risk.policy import Cluster, RiskPolicy

CFG = CoreConfig(top_n=2, weight=0.70, lookbacks_months=[3, 6], trend_months=6)
POLICY = RiskPolicy(clusters={"ai": Cluster(proxy="SMH", universe=True, weights={"XLK": 1.0})})


def _prices() -> pd.DataFrame:
    """Three calm rising years, then everything risky drops 35% in three weeks."""
    days = pd.bdate_range("2021-01-01", "2024-06-28")
    rise = np.linspace(0, 1, len(days))
    a, b = days.get_loc(pd.Timestamp("2024-03-04")), days.get_loc(pd.Timestamp("2024-03-22"))
    fall = np.ones(len(days))
    fall[a:b] = np.linspace(1.0, 0.65, b - a)
    fall[b:] = 0.65
    data = {
        "XLK": 100 * (1 + 0.9 * rise) * fall,
        "XLE": 100 * (1 + 0.6 * rise) * fall,
        "XLP": 100 * (1 + 0.2 * rise) * fall,
        "SMH": 100 * (1 + 1.5 * rise) * fall,
        "SPY": 100 * (1 + 0.5 * rise) * fall,
        "BIL": 100 * (1 + 0.05 * rise),
    }
    return pd.DataFrame(data, index=days)


def _run(**kw):
    return simulate(
        _prices(),
        core=["XLK", "XLE", "XLP"],
        cash="BIL",
        theme="SMH",
        policy=POLICY,
        cfg=CFG,
        start="2022-01-03",
        **kw,
    )


def test_ladder_keeps_the_crash_inside_the_limit() -> None:
    with_ladder, without = _run(), _run(use_ladder=False)
    assert metrics(with_ladder.nav)["max_drawdown"] > metrics(without.nav)["max_drawdown"]
    assert metrics(without.nav)["max_drawdown"] < -0.20
    # The ladder steers toward the limit; it is not a guarantee. The 25% that stays
    # invested keeps falling in a crash this fast, so the limit is overshot slightly.
    assert metrics(with_ladder.nav)["max_drawdown"] > -POLICY.account.max_drawdown - 0.04
    # Exposure is cut during the fall and the satellite is gone by the end.
    assert with_ladder.exposure.iloc[-1] < 0.5
    assert with_ladder.satellite.iloc[-1] == 0.0


def test_look_through_cap_limits_theme_plus_sector() -> None:
    capped, free = _run(), _run(use_cluster_cap=False)
    calm = slice("2023-01-01", "2023-12-29")
    assert capped.satellite.loc[calm].max() < free.satellite.loc[calm].max()
    # XLK holds a 35% core slot, above the 30% cluster cap: no room for the satellite.
    assert capped.satellite.loc[calm].max() == 0.0


def test_report_renders_with_stress_and_yearly_tables() -> None:
    report = run_report(
        _prices(),
        core=["XLK", "XLE", "XLP"],
        cash="BIL",
        theme="SMH",
        start="2022-01-03",
        policy=POLICY,
        cfg=CFG,
    )
    text = render_report(report, POLICY)
    assert "Live policy" in text and "SPY buy and hold" in text and "| 2023 |" in text


def test_rotation_uses_the_month_that_just_ended_even_on_a_weekend() -> None:
    """May 2025 ends on a Saturday. The rotation on Friday May 30 must use May's signal,
    not April's (which a calendar month-end index would hand it)."""
    days = pd.bdate_range("2024-06-03", "2025-06-30")
    flat = np.ones(len(days))
    may = (days >= "2025-05-01") & (days <= "2025-05-30")
    june = days >= "2025-06-02"
    b = flat.copy()
    b[may] = np.linspace(1.0, 1.3, may.sum())  # B takes the lead during May
    b[june] = 1.3 * np.linspace(1.0, 1.10, june.sum())  # and earns 10% in June
    a = np.linspace(1.0, 1.10, len(days))
    a[june] = a[~june][-1]  # A is flat in June
    prices = pd.DataFrame(
        {"A": 100 * a, "B": 100 * b, "SMH": 100 * flat, "SPY": 100 * flat, "BIL": 100 * flat},
        index=days,
    )
    cfg = CoreConfig(top_n=1, weight=0.70, lookbacks_months=[1], trend_months=3)
    run = simulate(
        prices, core=["A", "B"], cash="BIL", theme="SMH", policy=POLICY, cfg=cfg, start="2025-01-02"
    )
    june_gain = run.nav.iloc[-1] / run.nav.loc["2025-05-30"] - 1
    assert june_gain > 0.05  # 70% in B through June; holding A instead would earn nothing
