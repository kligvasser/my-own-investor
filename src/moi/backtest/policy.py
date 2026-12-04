"""Policy backtest: the account-level rules replayed day by day on ETF history.

Simulates what ``config/risk.yaml`` and ``config/core.yaml`` describe, using the same
rule functions the live engine uses (``exposure_cap``, ``confirmed_state``):

* a core that rotates monthly into the top-momentum ETFs above their trend, holding
  T-bills for a slot whose pick fails the filter;
* a theme satellite (the cluster proxy ETF stands in for the stock sleeve) entered in
  tranches through the two-speed trend gate, with a trailing stop and a lockout;
* the look-through cluster cap and the account drawdown ladder.

Simplifications, all of which flatter nothing important but should be known: weights
are reset to target daily (cost charged on the change), core entries are not staged,
the satellite is the proxy ETF rather than picked stocks, fills are at the close, and
when the drawdown ladder binds the whole book is scaled in proportion (live, the stock
sleeve is cut first and this week's core additions give way before holdings).

The rules were designed after the 2026 drawdown with that history in view. A backtest
of rules chosen in hindsight is an upper bound, not a forecast.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

import pandas as pd

from moi.core.rotation import CoreConfig, get_core_config
from moi.risk.engine import confirmed_state, exposure_cap
from moi.risk.policy import RiskPolicy, get_policy

TRADING_YEAR = 252
MARKET = "SPY"
STRESS = {
    "2018 Q4": ("2018-09-20", "2018-12-24"),
    "2020 crash": ("2020-02-19", "2020-03-23"),
    "2022": ("2022-01-03", "2022-12-30"),
    "2026 H2": ("2026-06-22", "2026-12-31"),
}


@dataclass(frozen=True)
class PolicyRun:
    label: str
    nav: pd.Series
    exposure: pd.Series  # share of the account in risky assets
    satellite: pd.Series  # share in the theme satellite


@dataclass
class PolicyReport:
    start: date
    end: date
    runs: list[PolicyRun] = field(default_factory=list)
    market: pd.Series | None = None


def _gate(prices: pd.Series, policy: RiskPolicy) -> tuple[pd.Series, pd.Series]:
    """Daily (slow_on, fast_on) states of the two-speed trend gate."""
    e = policy.entry
    fast, slow = prices.rolling(e.fast_ma).mean(), prices.rolling(e.slow_ma).mean()
    up, down = 1 + e.band, 1 - e.band
    slow_on = confirmed_state(
        (prices > slow * up).tolist(), (prices < slow * down).tolist(), e.confirm_days
    )
    rising = fast > fast.shift(e.rising_lookback)
    fast_on = confirmed_state(
        ((prices > fast * up) & rising).tolist(), (prices < fast * down).tolist(), e.confirm_days
    )
    return pd.Series(slow_on, index=prices.index), pd.Series(fast_on, index=prices.index)


def simulate(
    prices: pd.DataFrame,
    *,
    core: list[str],
    cash: str,
    theme: str,
    policy: RiskPolicy | None = None,
    cfg: CoreConfig | None = None,
    start: str | date | None = None,
    cost: float = 0.001,
    use_ladder: bool = True,
    use_cluster_cap: bool = True,
    label: str = "policy",
) -> PolicyRun:
    """Run the policy over daily closes (date index, one column per ticker)."""
    policy = policy or get_policy()
    cfg = cfg or get_core_config()
    px = prices.sort_index().ffill()
    rets = px.pct_change().fillna(0.0)
    core = [t for t in core if t in px.columns and t != theme]
    # Month-ends are the last TRADING day of each month. Calendar month-ends would miss
    # every month that closes on a weekend and rotate on the previous month's signal.
    monthly = px[core].groupby([px.index.year, px.index.month]).tail(1)
    momentum = sum(monthly / monthly.shift(k) - 1 for k in cfg.lookbacks_months) / len(
        cfg.lookbacks_months
    )
    trend = monthly.rolling(cfg.trend_months).mean()
    slow_on, fast_on = _gate(px[theme].dropna(), policy)
    cluster = next((c for c in policy.clusters.values() if c.proxy == theme), None)
    look = cluster.weights if cluster else {}
    sat_cap, cluster_cap = policy.sleeves.satellite_cap, policy.sleeves.cluster_cap
    tranches = policy.entry.tranches
    stop, lockout = policy.exit.trailing_stop, policy.exit.stop_lockout_days
    window = round(policy.account.hwm_window_days * TRADING_YEAR / 365)

    days = px.index[px.index >= pd.Timestamp(start)] if start else px.index
    month_ends = set(monthly.index)
    nav, navs = 1.0, []
    weights: dict[str, float] = {}
    slots: list[str] = []
    held_tranches, sat_high, sat_entry, lock_until = 0, 0.0, 0.0, None
    exposure, satellite = [], []
    for day in days:
        nav *= 1 + sum(w * rets.at[day, t] for t, w in weights.items())
        navs.append(nav)
        drawdown = nav / max(navs[-window:]) - 1
        cap = exposure_cap(drawdown, policy.account) if use_ladder else 1.0

        if day in month_ends or not slots:
            done = monthly.index[monthly.index <= day if day in month_ends else monthly.index < day]
            if len(done):
                end = done[-1]
                ranked = momentum.loc[end].dropna().sort_values(ascending=False).head(cfg.top_n)
                slots = [
                    t if ranked[t] > 0 and monthly.at[end, t] > trend.at[end, t] else cash
                    for t in ranked.index
                ]
                slots += [cash] * (cfg.top_n - len(slots))

        if held_tranches and day in slow_on.index:
            sat_high = max(sat_high, float(px.at[day, theme]))  # highest daily close, as live
        if day.weekday() == 4 and day in slow_on.index:  # weekly satellite decisions
            price = float(px.at[day, theme])
            if held_tranches:
                stopped = price <= sat_high * (1 - stop)
                if stopped or not (slow_on[day] or fast_on[day]):
                    if stopped:
                        lock_until = day + pd.Timedelta(days=lockout)
                    held_tranches = 0
            allowed = tranches if slow_on[day] else (1 if fast_on[day] else 0)
            may_add = (
                held_tranches < allowed
                and cap >= 1.0  # no adds while the drawdown ladder is active
                and (lock_until is None or day >= lock_until)
                and (held_tranches == 0 or price >= sat_entry)  # never add to a loser
            )
            if may_add:
                if held_tranches == 0:
                    sat_entry = sat_high = price
                held_tranches += 1
            held_tranches = min(held_tranches, allowed)

        target: dict[str, float] = {}
        for ticker in slots:
            target[ticker] = target.get(ticker, 0.0) + cfg.weight / cfg.top_n
        sat = sat_cap * held_tranches / tranches
        if use_cluster_cap:
            in_core = sum(w * look.get(t, 0.0) for t, w in target.items())
            sat = max(0.0, min(sat, cluster_cap - in_core))
        if sat > 0:
            target[theme] = target.get(theme, 0.0) + sat
        risky = {t: w for t, w in target.items() if t != cash}
        total = sum(risky.values())
        scale = cap / total if total > cap else 1.0
        new = {t: w * scale for t, w in risky.items()}
        new[cash] = 1 - sum(new.values())
        turnover = sum(abs(new.get(t, 0.0) - weights.get(t, 0.0)) for t in set(new) | set(weights))
        nav *= 1 - turnover * cost
        navs[-1] = nav
        weights = new
        exposure.append(1 - new[cash])
        satellite.append(new.get(theme, 0.0) if theme not in slots else sat * scale)
    return PolicyRun(
        label,
        pd.Series(navs, index=days),
        pd.Series(exposure, index=days),
        pd.Series(satellite, index=days),
    )


def metrics(nav: pd.Series) -> dict[str, float]:
    daily = nav.pct_change().dropna()
    years = len(nav) / TRADING_YEAR
    rolling = nav / nav.rolling(TRADING_YEAR, min_periods=1).max() - 1
    return {
        "cagr": float((nav.iloc[-1] / nav.iloc[0]) ** (1 / years) - 1) if years > 0 else 0.0,
        "vol": float(daily.std() * TRADING_YEAR**0.5),
        "max_drawdown": float((nav / nav.cummax() - 1).min()),
        "worst_12m_drawdown": float(rolling.min()),
    }


def _span(nav: pd.Series, start: str, end: str) -> float | None:
    seg = nav.loc[start:end]
    if len(seg) < 5:
        return None
    return float(seg.iloc[-1] / seg.iloc[0] - 1)


def run_report(
    prices: pd.DataFrame,
    *,
    core: list[str],
    cash: str,
    theme: str,
    start: str | date | None = None,
    policy: RiskPolicy | None = None,
    cfg: CoreConfig | None = None,
) -> PolicyReport:
    """The live policy, its ablations, and nearby drawdown limits, on the same data."""
    policy = policy or get_policy()

    def run(pol: RiskPolicy, label: str, *, ladder: bool = True, cap: bool = True) -> PolicyRun:
        return simulate(
            prices,
            core=core,
            cash=cash,
            theme=theme,
            policy=pol,
            cfg=cfg,
            start=start,
            use_ladder=ladder,
            use_cluster_cap=cap,
            label=label,
        )

    runs = [
        run(policy, "Live policy"),
        run(policy, "No drawdown ladder", ladder=False),
        run(policy, "No look-through cap", cap=False),
    ]
    for limit in (0.10, 0.20, 0.25):
        account = policy.account.model_copy(
            update={"max_drawdown": limit, "ladder_start": limit / 2}
        )
        runs.append(
            run(policy.model_copy(update={"account": account}), f"Drawdown limit {limit:.0%}")
        )
    nav = runs[0].nav
    market = None
    if MARKET in prices.columns:
        m = prices[MARKET].ffill().reindex(nav.index)
        market = m / m.iloc[0]
    return PolicyReport(nav.index[0].date(), nav.index[-1].date(), runs, market)


def render_report(report: PolicyReport, policy: RiskPolicy | None = None) -> str:
    policy = policy or get_policy()
    lines = [
        f"# Policy backtest — {report.start} to {report.end}",
        "",
        "The account rules in `config/risk.yaml` and `config/core.yaml`, replayed daily on "
        "ETF history with the live rule functions. The theme satellite is the cluster "
        "proxy ETF, not picked stocks.",
        "",
        "> These rules were chosen after the 2026 drawdown, with this history in view. "
        "Read the numbers as an upper bound. The prediction ledger (`moi learn`) is the "
        "out-of-sample evidence.",
        "",
        "| variant | return / yr | volatility | worst drawdown | worst 12-month drawdown | "
        "avg invested | avg satellite |",
        "|---|---|---|---|---|---|---|",
    ]
    rows = [(r.label, r.nav, r.exposure.mean(), r.satellite.mean()) for r in report.runs]
    if report.market is not None:
        rows.append((f"{MARKET} buy and hold", report.market, 1.0, 0.0))
    for label, nav, invested, sat in rows:
        m = metrics(nav)
        lines.append(
            f"| {label} | {m['cagr']:+.1%} | {m['vol']:.1%} | {m['max_drawdown']:+.1%} | "
            f"{m['worst_12m_drawdown']:+.1%} | {invested:.0%} | {sat:.0%} |"
        )
    live = report.runs[0].nav
    limit = policy.account.max_drawdown
    worst = metrics(live)["worst_12m_drawdown"]
    verdict = "held" if worst >= -limit else "was breached"
    lines += [
        "",
        f"The {limit:.0%} limit {verdict} in this history: the live policy's worst "
        f"12-month drawdown was {worst:+.1%}.",
        "",
        "| stress window | live policy | " + (f"{MARKET} |" if report.market is not None else ""),
        "|---|---|" + ("---|" if report.market is not None else ""),
    ]
    for name, (a, b) in STRESS.items():
        got = _span(live, a, b)
        if got is None:
            continue
        row = f"| {name} ({a} → {b}) | {got:+.1%} |"
        if report.market is not None:
            mk = _span(report.market, a, b)
            row += f" {mk:+.1%} |" if mk is not None else " — |"
        lines.append(row)
    lines += ["", "| year | live policy | " + (f"{MARKET} |" if report.market is not None else "")]
    lines.append("|---|---|" + ("---|" if report.market is not None else ""))
    for year in sorted(set(live.index.year)):
        got = _span(live, f"{year}-01-01", f"{year}-12-31")
        if got is None:
            continue
        row = f"| {year} | {got:+.1%} |"
        if report.market is not None:
            mk = _span(report.market, f"{year}-01-01", f"{year}-12-31")
            row += f" {mk:+.1%} |" if mk is not None else " — |"
        lines.append(row)
    return "\n".join(lines) + "\n"
