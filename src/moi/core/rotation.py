"""Diversified core: a monthly ETF rotation with a trend filter (``config/core.yaml``).

Each month the tradable core ETFs are ranked by blended momentum; the top ``top_n`` get
one equal slot each, and a pick only keeps its slot if its momentum is positive and it
sits above its 10-month average — otherwise that slot is held as cash. Signals use
COMPLETED months only, so the picks are stable for the whole month and a weekly run
never churns them.

``core_targets`` then turns the picks into this week's weights under the risk policy:
look-through cluster caps, the account drawdown ladder, and staged entries.

A *market fund* (an ETF with ``role: market``, off unless ``market_weight`` is set) holds
money the picks and the theme ETF leave unused, up to that share of the account. It is
entered in the same weekly steps, is the first to give way when room is short, and what
is still idle after it goes to the cash ETF.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from pathlib import Path

import duckdb
import pandas as pd
import yaml
from pydantic import BaseModel

from moi.config import CONFIG_DIR
from moi.risk.engine import RiskReport
from moi.risk.policy import RiskPolicy, get_policy


class CoreConfig(BaseModel):
    weight: float = 0.70
    top_n: int = 5
    lookbacks_months: list[int] = [3, 6, 12]
    trend_months: int = 10
    step: float = 0.05
    park_cash: bool = True
    cash_step: float = 1.0
    cash_buffer: float = 0.03
    market_weight: float = 0.0  # the most the market fund(s) may hold; 0 = none


def load_core_config(path: Path | None = None) -> CoreConfig:
    path = path or CONFIG_DIR / "core.yaml"
    if not path.exists():
        return CoreConfig()
    return CoreConfig.model_validate(yaml.safe_load(path.read_text()) or {})


@lru_cache(maxsize=1)
def get_core_config() -> CoreConfig:
    return load_core_config()


@dataclass(frozen=True)
class CoreRow:
    ticker: str
    name: str | None
    momentum: float | None  # blended return over the lookbacks; None = not enough history
    above_trend: bool | None
    rank: int | None = None
    picked: bool = False  # in the top N by momentum
    invested: bool = False  # picked AND passes both filters (else the slot is cash)


@dataclass
class CorePlan:
    as_of: date | None  # the completed month-end the signals were computed on
    rows: list[CoreRow] = field(default_factory=list)
    slots: dict[str, float] = field(default_factory=dict)  # risky picks → full weight
    cash_slots: float = 0.0  # weight of slots held as cash this month
    cash_etf: str | None = None
    roles: dict[str, str] = field(default_factory=dict)  # every tradable ETF → role


def month_end_closes(
    con: duckdb.DuckDBPyConnection, tickers: list[str], today: date | None = None
) -> pd.DataFrame:
    """Last close of each COMPLETED month (index = month end, columns = tickers)."""
    if not tickers:
        return pd.DataFrame()
    marks = ", ".join("?" for _ in tickers)
    df = con.execute(
        f"SELECT ticker, date, coalesce(adj_close, close) AS px FROM prices_daily "
        f"WHERE ticker IN ({marks}) AND coalesce(adj_close, close) IS NOT NULL",
        tickers,
    ).df()
    if df.empty:
        return pd.DataFrame()
    df["date"] = pd.to_datetime(df["date"])
    panel = df.pivot_table(index="date", columns="ticker", values="px").sort_index()
    today = today or date.today()
    this_month = pd.Timestamp(today).to_period("M")
    panel = panel[panel.index.to_period("M") < this_month]
    return panel.resample("ME").last()


def core_plan(
    con: duckdb.DuckDBPyConnection, cfg: CoreConfig | None = None, today: date | None = None
) -> CorePlan:
    """Rank the core ETFs on the last completed month and assign the slots."""
    cfg = cfg or get_core_config()
    etfs = con.execute(
        "SELECT ticker, name, etf_role FROM universe WHERE active AND tradable_etf ORDER BY ticker"
    ).fetchall()
    roles = {str(t): str(r or "core") for t, _, r in etfs}
    names = {str(t): n for t, n, _ in etfs}
    cash_etf = next((t for t, r in roles.items() if r == "cash"), None)
    core = [t for t, r in roles.items() if r == "core"]
    plan = CorePlan(as_of=None, cash_etf=cash_etf, roles=roles)
    monthly = month_end_closes(con, core, today)
    if monthly.empty:
        return plan
    plan.as_of = monthly.index[-1].date()

    scored: list[tuple[str, float, bool]] = []
    unscored: list[str] = []
    longest = max(cfg.lookbacks_months)
    for ticker in core:
        series = monthly[ticker].dropna() if ticker in monthly.columns else pd.Series(dtype=float)
        # The series must reach the latest month-end and cover the longest lookback.
        if len(series) <= longest or series.index[-1] != monthly.index[-1]:
            unscored.append(ticker)
            continue
        last = float(series.iloc[-1])
        momentum = sum(last / float(series.iloc[-1 - k]) - 1 for k in cfg.lookbacks_months) / len(
            cfg.lookbacks_months
        )
        above = last > float(series.iloc[-cfg.trend_months :].mean())
        scored.append((ticker, momentum, above))
    scored.sort(key=lambda row: row[1], reverse=True)

    slot = cfg.weight / cfg.top_n
    for rank, (ticker, momentum, above) in enumerate(scored, start=1):
        picked = rank <= cfg.top_n
        invested = picked and above and momentum > 0
        plan.rows.append(
            CoreRow(ticker, names.get(ticker), momentum, above, rank, picked, invested)
        )
        if invested:
            plan.slots[ticker] = slot
        elif picked:
            plan.cash_slots += slot
    # Fewer scoreable ETFs than slots: the empty slots are cash too.
    plan.cash_slots += slot * max(0, cfg.top_n - min(cfg.top_n, len(scored)))
    plan.rows += [CoreRow(t, names.get(t), None, None) for t in unscored]
    return plan


def core_targets(
    plan: CorePlan,
    held: dict[str, float],
    report: RiskReport,
    *,
    stock_total: float = 0.0,
    policy: RiskPolicy | None = None,
    cfg: CoreConfig | None = None,
    blocked: dict[str, str] | None = None,
) -> tuple[dict[str, float], dict[str, str]]:
    """This week's weights for every tradable ETF, and the rule behind each.

    ``held`` = current weights of tradable ETFs; ``stock_total`` = the stock sleeve's
    clamped target (it shares the account with the core). A held ETF missing from the
    result means "target zero" (the diff turns that into SELL). ``blocked`` maps
    tickers to a reason they may not be ADDED to this week (the White Swan gate, when
    binding); it never forces a sale.

    Everything is sized against the whole account, so what the system does not manage
    (benchmark ETFs, stocks outside the universe) is counted too: it uses up cluster
    room, exposure under the drawdown ladder, and cash.
    """
    policy = policy or get_policy()
    cfg = cfg or get_core_config()
    notes: dict[str, str] = {}
    full = dict(plan.slots)
    by_row = {r.ticker: r for r in plan.rows}
    outside = [p for p in report.positions if p.ticker not in plan.roles and not p.in_universe]
    outside_total = sum(p.weight for p in outside)

    # 1. Look-through cluster caps. Stocks and outside holdings come first (the core
    #    cannot move them), then core picks, then legacy theme ETFs get what room is
    #    left (never more than they already hold).
    theme: dict[str, float] = {}
    forced = report.forced_exits
    cluster_room: list[tuple[dict[str, float], float]] = []  # what each cap leaves free
    for cluster in policy.clusters.values():
        cap = policy.sleeves.cluster_cap
        fixed = sum(p.weight * cluster.weights.get(p.ticker, 0.0) for p in outside)
        if cluster.universe:
            fixed += stock_total
        room = max(0.0, cap - fixed)
        core_use = sum(w * cluster.weights.get(t, 0.0) for t, w in full.items())
        if core_use > room:
            scale = room / core_use
            for t in list(full):
                if cluster.weights.get(t, 0.0) > 0:
                    full[t] *= scale
                    notes[t] = f"scaled to the {cap:.0%} look-through cap for its cluster"
            core_use = room
        room -= core_use
        for ticker, weight in held.items():
            look = cluster.weights.get(ticker, 0.0)
            if plan.roles.get(ticker) != "theme" or look <= 0 or weight <= 0:
                continue
            if ticker in forced:
                notes[ticker] = f"RISK EXIT — {forced[ticker]}"
                continue
            allowed = min(weight, room / look)
            room -= allowed * look
            if allowed > 1e-4:
                theme[ticker] = allowed
            if allowed < weight - 1e-4:
                notes[ticker] = (
                    f"RISK — trimmed to the {cap:.0%} look-through cap for its cluster "
                    "(no adds while the entry gate is closed)"
                )
        cluster_room.append((cluster.weights, room))

    # 2. What each pick would move to this week: staged, and not at all while the
    #    system cannot see the account or the pick is gated.
    want: dict[str, float] = {}
    why: dict[str, str] = {}
    for ticker, weight in full.items():
        have = held.get(ticker, 0.0)
        row = by_row.get(ticker)
        reason = (
            f"core pick #{row.rank}: momentum {row.momentum:+.0%}, above its "
            f"{cfg.trend_months}-month average"
            if row and row.momentum is not None
            else "core pick"
        )
        if report.account_blocks and weight > have:
            weight = have
            reason += " — adds blocked: " + "; ".join(report.account_blocks)
        elif blocked and ticker in blocked and weight > have:
            weight = have
            reason += f" — adds blocked: {blocked[ticker]}"
        elif weight > have + cfg.step:
            weight = have + cfg.step
            reason += f" — staged entry, +{cfg.step:.0%} of the account per week"
        want[ticker], why[ticker] = weight, reason

    # 3. Exposure budget: the drawdown ladder's cap, less a cash buffer, less what the
    #    stock sleeve and outside holdings already use. It is filled in order of what
    #    diversifies most: the core picks as held, then their staged adds, and the
    #    single-theme ETFs last. Under the ladder the concentrated bet goes first.
    laddered = report.exposure_cap < 1.0
    budget = max(0.0, min(report.exposure_cap, 1.0 - cfg.cash_buffer) - stock_total - outside_total)
    limit = (
        f"the drawdown ladder (account {report.drawdown:+.1%}, max "
        f"{report.exposure_cap:.0%} invested)"
        if laddered
        else f"the {cfg.cash_buffer:.0%} cash buffer"
    )
    trimmed = ("RISK — scaled by " if laddered else "trimmed to keep ") + limit
    kept = {t: min(w, held.get(t, 0.0)) for t, w in want.items()}
    left = budget
    if sum(kept.values()) > left + 1e-9:
        scale = left / sum(kept.values()) if kept else 0.0
        want = {t: w * scale for t, w in kept.items()}
        for t in want:
            if held.get(t, 0.0) > 0:
                notes[t] = trimmed
        left = 0.0
    else:
        left -= sum(kept.values())
        adds = {t: want[t] - kept[t] for t in want}
        if sum(adds.values()) > left + 1e-9:
            share = left / sum(adds.values())
            for t, add in adds.items():
                want[t] = kept[t] + add * share
                if add > 0:
                    why[t] += f" — limited by {limit}"
        left -= sum(want.values()) - sum(kept.values())
    if sum(theme.values()) > left + 1e-9:
        scale = max(0.0, left) / sum(theme.values())
        theme = {t: w * scale for t, w in theme.items() if w * scale > 1e-4}
        for t in held:
            if plan.roles.get(t) == "theme" and held[t] > 0 and t not in forced:
                notes[t] = trimmed + " (the theme ETF gives way before the core)"

    targets: dict[str, float] = dict(theme)
    for ticker, weight in want.items():
        if weight > 1e-4:
            targets[ticker] = weight
        notes.setdefault(ticker, why[ticker])

    # 3b. The market fund takes what is still unused, up to its share of the account,
    #     in the same weekly steps as a pick. It is the first to give way: when the
    #     picks or the ladder need the room, it is sold down before anything else.
    funds = sorted(t for t, r in plan.roles.items() if r == "market")
    free = max(0.0, left - sum(theme.values()))
    for ticker in funds:
        have = held.get(ticker, 0.0)
        weight = cfg.market_weight / len(funds)
        if weight <= 0 and have <= 0:
            continue
        reason = f"market fund: holds idle money, up to {weight:.0%} of the account"
        if report.account_blocks and weight > have:
            weight = have
            reason += " — adds blocked: " + "; ".join(report.account_blocks)
        elif blocked and ticker in blocked and weight > have:
            weight = have
            reason += f" — adds blocked: {blocked[ticker]}"
        elif weight > have + cfg.step:
            weight = have + cfg.step
            reason += f" — staged entry, +{cfg.step:.0%} of the account per week"
        for i, (looks, room) in enumerate(cluster_room):
            look = looks.get(ticker, 0.0)
            if look <= 0:
                continue
            if weight * look > room + 1e-9:
                weight = room / look
                reason = (
                    f"scaled to the {policy.sleeves.cluster_cap:.0%} look-through cap "
                    "for its cluster"
                )
            cluster_room[i] = (looks, room - weight * look)
        if weight > free + 1e-9:
            reason = (
                trimmed + " (the market fund gives way first)"
                if have > free + 1e-4
                else reason + f" — limited by {limit}"
            )
            weight = free
        free -= weight
        if weight > 1e-4:
            targets[ticker] = weight
        notes[ticker] = reason

    # 4. Held core ETFs that lost their slot rotate out.
    for ticker, weight in held.items():
        if weight <= 0 or ticker in targets or ticker in notes:
            continue
        role = plan.roles.get(ticker)
        if role == "core":
            row = by_row.get(ticker)
            if row is not None and row.picked and not row.invested:
                notes[ticker] = "rotated to cash: below its trend filter"
            else:
                notes[ticker] = f"rotated out: no longer a top-{cfg.top_n} core pick"

    # 5. Park idle cash in the T-bill ETF: everything this week's plan leaves unused
    #    beyond the cash buffer. That includes money a staged pick will take over the
    #    next weeks: the cash ETF is sold down again as each step is bought.
    if cfg.park_cash and plan.cash_etf:
        used = sum(targets.values()) + stock_total + outside_total
        parked = parkable(
            used, held.get(plan.cash_etf, 0.0), cfg, blind=bool(report.account_blocks)
        )
        if parked > 1e-3:
            targets[plan.cash_etf] = parked
            notes[plan.cash_etf] = PARKING_NOTE
    return targets, notes


PARKING_NOTE = "cash parking: idle money held in T-bills until a slot or an entry takes it"


def parkable(used: float, have: float, cfg: CoreConfig, *, blind: bool = False) -> float:
    """The cash ETF's weight when the rest of the account uses ``used`` of it.

    Everything idle beyond the cash buffer, never below zero, rising by at most
    ``cash_step`` a week, and never added to while the system cannot see the account.
    """
    parked = max(0.0, 1.0 - used - cfg.cash_buffer)
    parked = min(parked, have + cfg.cash_step)
    return min(parked, have) if blind else parked


def render_core(plan: CorePlan, targets: dict[str, float], cfg: CoreConfig | None = None) -> str:
    """Markdown summary of the month's ranking and this week's targets."""
    cfg = cfg or get_core_config()
    if plan.as_of is None:
        return "Core rotation unavailable: no price history for the core ETFs yet."
    lines = [
        f"_Signals from the month ending {plan.as_of}; {cfg.top_n} slots of "
        f"{cfg.weight / cfg.top_n:.0%} each; a pick needs positive momentum and to be above "
        f"its {cfg.trend_months}-month average, else its slot is cash._",
        "",
        "| rank | ETF | momentum | above trend | slot | target this week |",
        "|---|---|---|---|---|---|",
    ]
    for r in plan.rows:
        if r.momentum is None:
            continue
        slot = "invested" if r.invested else ("cash" if r.picked else "—")
        target = f"{targets[r.ticker]:.1%}" if r.ticker in targets else "—"
        label = f"{r.ticker} ({r.name})" if r.name else r.ticker
        lines.append(
            f"| {r.rank} | {label} | {r.momentum:+.1%} | "
            f"{'yes' if r.above_trend else 'no'} | {slot} | {target} |"
        )
    others = {t: w for t, w in targets.items() if t not in plan.slots}
    if others:
        lines.append("")
        for ticker, weight in sorted(others.items(), key=lambda kv: -kv[1]):
            role = plan.roles.get(ticker, "")
            lines.append(f"- {ticker} ({role}): target {weight:.1%}")
    missing = [r.ticker for r in plan.rows if r.momentum is None]
    if missing:
        lines += ["", f"_Not enough price history yet: {', '.join(missing)}_"]
    return "\n".join(lines)
