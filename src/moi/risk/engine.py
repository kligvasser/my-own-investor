"""Risk engine: account snapshot + prices + policy → a verdict the pipeline must obey.

Everything here is deterministic and LLM-free. The weekly pipeline builds its target
portfolio first and then passes it through :func:`apply_policy`; the watcher calls
:func:`assess` daily so a breach is reported the day it happens, not on Saturday.

Rules (see ``config/risk.yaml``):
    account ladder   full risk until ``ladder_start`` below the rolling high, then
                     exposure is cut linearly to ``min_exposure`` at ``max_drawdown``
    look-through cap a correlated cluster (stocks AND ETFs) may not exceed ``cluster_cap``
    entry gate       a cluster is entered in thirds: the first when its proxy holds above
                     the fast average (and that average is rising), the rest above the slow
    exit             trailing stop from the highest close since entry; gate off → sleeve out
    blind            no fresh account snapshot → no new buys, loudly
    stale            prices too old to judge: a stale proxy holds the sleeve (no buys, no
                     exits) and a stale holding gets no stop, both loudly

Stocks take the first claim on a cluster's room: the cap is shared with the theme ETFs,
and those are trimmed to make room, never the other way round. Holdings the rules do
not manage (anything outside the universe and the tradable ETFs) are counted against
every cap but never traded: a cap they break is named for manual action.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import duckdb
import pandas as pd

from moi.risk.policy import AccountRules, EntryRules, RiskPolicy, get_policy

STALE_PRICES = timedelta(days=7)  # a close older than this is not a reading of today

# --------------------------------------------------------------------------- #
# pure rules
# --------------------------------------------------------------------------- #


def exposure_cap(drawdown: float, rules: AccountRules) -> float:
    """Max share of the account that may be invested, given drawdown from the high.

    ``drawdown`` is ≤ 0 (e.g. -0.10). Full exposure until ``ladder_start``; linear cut
    to ``min_exposure`` at ``max_drawdown``; the floor holds beyond it.
    """
    loss = max(0.0, -drawdown)
    if loss <= rules.ladder_start:
        return 1.0
    span = rules.max_drawdown - rules.ladder_start
    if span <= 0:
        return rules.min_exposure
    return max(rules.min_exposure, min(1.0, (rules.max_drawdown - loss) / span))


def confirmed_state(
    above: Sequence[bool], below: Sequence[bool], confirm: int, *, start: bool = False
) -> list[bool]:
    """On/off state that only flips after ``confirm`` consecutive contrary closes.

    It starts off: a gate is closed until the prices open it. Starting on would let a
    series too short to judge, or one that never met the entry condition, read as open.
    """
    state, run, out = start, 0, []
    for up, down in zip(above, below, strict=True):
        contrary = down if state else up
        run = run + 1 if contrary else 0
        if run >= confirm:
            state, run = not state, 0
        out.append(state)
    return out


@dataclass(frozen=True)
class Trend:
    """Entry-gate state of a cluster proxy."""

    proxy: str
    price: float | None = None
    fast_ma: float | None = None
    slow_ma: float | None = None
    fast_on: bool = False
    slow_on: bool = False
    fast_trigger: float | None = None  # close needed (held ``confirm_days``) to turn fast on
    slow_trigger: float | None = None
    # False = too little or too old a history to judge. Unknown is not "off": the sleeve
    # is held as it is (no buys, no exits) until the prices come back.
    known: bool = True
    note: str = ""

    def allowed_tranches(self, tranches: int) -> int:
        if self.slow_on:
            return tranches
        return 1 if self.fast_on else 0


def trend_state(prices: pd.Series, rules: EntryRules, proxy: str = "") -> Trend:
    """Evaluate the two-speed trend gate on a daily close series (oldest first)."""
    p = prices.dropna()
    if len(p) < rules.fast_ma + rules.rising_lookback:
        return Trend(
            proxy=proxy,
            price=float(p.iloc[-1]) if len(p) else None,
            known=False,
            note=f"only {len(p)} closes of {proxy}",
        )
    fast = p.rolling(rules.fast_ma).mean()
    slow = p.rolling(rules.slow_ma).mean()
    up_band, down_band = 1 + rules.band, 1 - rules.band
    rising = fast > fast.shift(rules.rising_lookback)
    fast_on = confirmed_state(
        ((p > fast * up_band) & rising).tolist(),
        (p < fast * down_band).tolist(),
        rules.confirm_days,
    )[-1]
    has_slow = len(p) >= rules.slow_ma
    slow_on = (
        confirmed_state(
            (p > slow * up_band).tolist(), (p < slow * down_band).tolist(), rules.confirm_days
        )[-1]
        if has_slow
        else False
    )
    return Trend(
        proxy=proxy,
        price=float(p.iloc[-1]),
        fast_ma=float(fast.iloc[-1]),
        slow_ma=float(slow.iloc[-1]) if has_slow else None,
        fast_on=bool(fast_on),
        slow_on=bool(slow_on),
        fast_trigger=float(fast.iloc[-1] * up_band),
        slow_trigger=float(slow.iloc[-1] * up_band) if has_slow else None,
    )


# --------------------------------------------------------------------------- #
# report types
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class PositionRisk:
    ticker: str
    weight: float
    in_universe: bool
    held_since: date | None
    high: float | None  # highest close since entry
    last: float | None
    stop_hit: bool = False
    over_cap: bool = False
    is_theme_etf: bool = False  # tradable cluster-proxy ETF (stop applies, grandfathered)
    managed: bool = True  # a universe stock or a tradable ETF: the rules may trade it
    stale: bool = False  # its last close is too old to judge a stop on

    @property
    def from_high(self) -> float | None:
        if self.high and self.last:
            return self.last / self.high - 1
        return None


@dataclass(frozen=True)
class ClusterRisk:
    name: str
    exposure: float  # look-through share of the account
    cap: float
    trend: Trend
    allowed_tranches: int
    adds_allowed: bool  # proxy above its level at first entry (never add to a loser)


@dataclass
class RiskReport:
    as_of: datetime
    snapshot_at: datetime | None = None
    nlv: float | None = None
    high: float | None = None
    drawdown: float = 0.0
    exposure_cap: float = 1.0
    invested: float = 0.0
    satellite_weight: float = 0.0
    blind: bool = True
    positions: list[PositionRisk] = field(default_factory=list)
    clusters: list[ClusterRisk] = field(default_factory=list)
    locked: set[str] = field(default_factory=set)  # recently sold — no re-buy yet
    breaches: list[str] = field(default_factory=list)
    buy_blocks: list[str] = field(default_factory=list)
    # The subset of buy_blocks that stops the core from adding too: the system cannot
    # see the account. (The drawdown ladder binds the core through ``exposure_cap``.)
    account_blocks: list[str] = field(default_factory=list)
    satellite_target_cap: float = 0.0  # most the stock sleeve may hold after this week

    @property
    def buys_allowed(self) -> bool:
        return not self.buy_blocks

    @property
    def forced_exits(self) -> dict[str, str]:
        """Stocks and theme ETFs the rules say to sell, with the reason."""
        out: dict[str, str] = {}
        for p in self.positions:
            if (p.in_universe or p.is_theme_etf) and p.stop_hit and p.from_high is not None:
                out[p.ticker] = f"trailing stop: {p.from_high:+.0%} from its high since entry"
        return out


# --------------------------------------------------------------------------- #
# assessment
# --------------------------------------------------------------------------- #


def _closes(con: duckdb.DuckDBPyConnection, ticker: str) -> pd.Series:
    df = con.execute(
        "SELECT date, coalesce(adj_close, close) AS px FROM prices_daily "
        "WHERE ticker = ? AND coalesce(adj_close, close) IS NOT NULL ORDER BY date",
        [ticker],
    ).df()
    return pd.Series(df["px"].to_numpy(), index=pd.to_datetime(df["date"]), dtype=float)


def _held_since(con: duckdb.DuckDBPyConnection, account: str) -> dict[str, date]:
    """Start of each ticker's current uninterrupted holding run, from snapshots."""
    stamps = [
        t
        for (t,) in con.execute(
            "SELECT DISTINCT taken_at FROM portfolio_snapshots WHERE account = ? "
            "ORDER BY taken_at DESC",
            [account],
        ).fetchall()
    ]
    held_at: dict[datetime, set[str]] = {}
    for taken_at, ticker in con.execute(
        "SELECT taken_at, ticker FROM portfolio_snapshots WHERE account = ? AND quantity > 0",
        [account],
    ).fetchall():
        held_at.setdefault(taken_at, set()).add(ticker)
    since: dict[str, date] = {}
    if not stamps:
        return since
    for ticker in held_at.get(stamps[0], set()):
        start = stamps[0]
        for stamp in stamps[1:]:
            if ticker not in held_at.get(stamp, set()):
                break
            start = stamp
        since[ticker] = start.date()
    return since


def _recently_stopped(con: duckdb.DuckDBPyConnection, days: int, now: datetime) -> set[str]:
    """Tickers a trailing stop sold within ``days``: no re-buy until the lockout ends.

    Only stop exits lock a name out. A trim, a rotation or a sale the owner made by
    hand says nothing about the name's trend, and locking it would block the next pick.
    """
    cutoff = now - timedelta(days=days)
    return {
        str(t)
        for (t,) in con.execute(
            """SELECT DISTINCT o.ticker FROM orders o
               JOIN suggestions s ON s.id = o.suggestion_id
               WHERE o.side = 'SELL' AND (o.status = 'filled' OR coalesce(o.filled_qty, 0) > 0)
                 AND o.filled_at >= ? AND s.thesis LIKE '%trailing stop%'""",
            [cutoff],
        ).fetchall()
    }


def assess(
    con: duckdb.DuckDBPyConnection,
    policy: RiskPolicy | None = None,
    *,
    now: datetime | None = None,
) -> RiskReport:
    """Judge the latest account snapshot against the policy."""
    policy = policy or get_policy()
    now = now or datetime.now()
    report = RiskReport(as_of=now)

    head = con.execute(
        "SELECT taken_at, account, net_liquidation FROM portfolio_snapshots "
        "ORDER BY taken_at DESC LIMIT 1"
    ).fetchone()
    if not head or not head[2]:
        msg = "no account snapshot — start TWS and run `moi collect broker`"
        report.buy_blocks.append(msg)
        report.account_blocks.append(msg)
        report.breaches.append("BLIND: the system has never seen the account")
        return report
    taken_at, account, nlv = head[0], str(head[1]), float(head[2])
    report.snapshot_at, report.nlv = taken_at, nlv
    age_days = (now - taken_at).total_seconds() / 86400
    report.blind = age_days > policy.account.blind_after_days
    if report.blind:
        msg = f"account snapshot is {age_days:.0f} days old — the system cannot see the book"
        report.breaches.append(f"BLIND: {msg}")
        report.buy_blocks.append(msg)
        report.account_blocks.append(msg)

    # ---- account ladder ----------------------------------------------------------
    window_start = max(
        datetime.combine(policy.policy_start, datetime.min.time()),
        now - timedelta(days=policy.account.hwm_window_days),
    )
    # Deposits and withdrawals are not performance: the high is taken on the account
    # value net of the money moved in or out since the policy started.
    earned = nlv - policy.net_flows(taken_at.date())
    history = con.execute(
        "SELECT taken_at, max(net_liquidation) FROM portfolio_snapshots "
        "WHERE account = ? AND taken_at >= ? AND net_liquidation > 0 GROUP BY taken_at",
        [account, window_start],
    ).fetchall()
    peak = max([float(v) - policy.net_flows(t.date()) for t, v in history] + [earned])
    report.drawdown = earned / peak - 1 if peak > 0 else 0.0
    report.high = nlv / (1 + report.drawdown) if report.drawdown > -1 else nlv
    report.exposure_cap = exposure_cap(report.drawdown, policy.account)
    if -report.drawdown >= policy.account.max_drawdown:
        report.breaches.append(
            f"LIMIT: account is {report.drawdown:+.1%} from its high — at or past the "
            f"{policy.account.max_drawdown:.0%} limit"
        )
    if -report.drawdown > policy.account.ladder_start:
        # Stocks only. The core is bound by the exposure cap itself: it may rotate and
        # refill up to the cap, otherwise every rotation would sell and never rebuy.
        report.buy_blocks.append(
            f"account is {report.drawdown:+.1%} from its high (no new stock buys past "
            f"-{policy.account.ladder_start:.1%})"
        )

    # ---- positions -----------------------------------------------------------------
    # A stock dropped from the universe is still a stock the system bought: it keeps its
    # stop and counts in the sleeve until it is sold.
    universe = {
        t for (t,) in con.execute("SELECT ticker FROM universe WHERE NOT is_benchmark").fetchall()
    }
    etf_roles = {
        str(t): str(r or "core")
        for t, r in con.execute(
            "SELECT ticker, etf_role FROM universe WHERE active AND tradable_etf"
        ).fetchall()
    }
    stale_before = pd.Timestamp(now - STALE_PRICES)
    policy_start = pd.Timestamp(policy.policy_start)
    since = _held_since(con, account)
    rows = con.execute(
        "SELECT ticker, market_value FROM portfolio_snapshots "
        "WHERE account = ? AND taken_at = ? AND quantity > 0 ORDER BY market_value DESC",
        [account, taken_at],
    ).fetchall()
    weights: dict[str, float] = {}
    for ticker, market_value in rows:
        weight = float(market_value or 0.0) / nlv
        weights[ticker] = weight
        in_universe = ticker in universe
        is_theme_etf = etf_roles.get(ticker) == "theme"
        entry = since.get(ticker)
        closes = _closes(con, ticker)
        managed = in_universe or ticker in etf_roles
        stale = managed and (not len(closes) or closes.index[-1] < stale_before)
        high_px = last_px = None
        if len(closes):
            last_px = float(closes.iloc[-1])
            start = pd.Timestamp(entry) if entry else closes.index[0]
            if is_theme_etf:
                # Grandfathered: a theme ETF held from before the policy is judged from
                # the day the policy started, not from its pre-policy peak.
                start = max(start, policy_start)
            window = closes[closes.index >= start]
            high_px = float(window.max()) if len(window) else last_px
        stop_hit = bool(
            (in_universe or is_theme_etf)
            and not stale  # an old close cannot say where the price is today
            and high_px
            and last_px
            and last_px / high_px - 1 <= -policy.exit.trailing_stop
        )
        report.positions.append(
            PositionRisk(
                ticker=ticker,
                weight=weight,
                in_universe=in_universe,
                is_theme_etf=is_theme_etf,
                held_since=entry,
                high=high_px,
                last=last_px,
                stop_hit=stop_hit,
                over_cap=in_universe and weight > policy.sleeves.max_position + 0.005,
                managed=managed,
                stale=stale,
            )
        )
    # T-bill parking is not risk: it does not count against the drawdown ladder.
    report.invested = sum(w for t, w in weights.items() if etf_roles.get(t) != "cash")
    report.satellite_weight = sum(w for t, w in weights.items() if t in universe)
    report.locked = _recently_stopped(con, policy.exit.stop_lockout_days, now)

    stale_held = [p for p in report.positions if p.stale]
    if stale_held:
        report.breaches.append(
            f"STALE: no recent price for {len(stale_held)} holding(s), so their stops "
            "cannot be checked: " + ", ".join(p.ticker for p in stale_held)
        )

    stops = [p for p in report.positions if p.stop_hit]
    if stops:
        report.breaches.append(
            f"STOP: {len(stops)} position(s) are past the "
            f"{policy.exit.trailing_stop:.0%} trailing stop: "
            + ", ".join(f"{p.ticker} ({p.from_high:+.0%})" for p in stops)
        )
    over = [p for p in report.positions if p.over_cap]
    if over:
        report.breaches.append(
            f"SIZE: {len(over)} position(s) above the {policy.sleeves.max_position:.0%} cap: "
            + ", ".join(f"{p.ticker} ({p.weight:.1%})" for p in over)
        )
    if report.satellite_weight > policy.sleeves.satellite_cap + 0.01:
        report.breaches.append(
            f"SLEEVE: single stocks are {report.satellite_weight:.0%} of the account "
            f"(cap {policy.sleeves.satellite_cap:.0%})"
        )
    if report.invested > report.exposure_cap + 0.02:
        report.breaches.append(
            f"LADDER: {report.invested:.0%} invested, but the drawdown ladder allows "
            f"{report.exposure_cap:.0%}"
        )

    # ---- clusters (look-through) -----------------------------------------------------
    tranche_caps: list[float] = []
    for name, cluster in policy.clusters.items():
        exposure = 0.0
        unmanaged: dict[str, float] = {}  # look-through the rules cannot trade away
        stock_weight = 0.0
        first_entry: date | None = None
        for ticker, weight in weights.items():
            if cluster.universe and ticker in universe:
                exposure += weight
                stock_weight += weight
                entry = since.get(ticker)
                if entry and (first_entry is None or entry < first_entry):
                    first_entry = entry
            elif ticker in cluster.weights:
                exposure += weight * cluster.weights[ticker]
                if ticker not in etf_roles:
                    unmanaged[ticker] = weight * cluster.weights[ticker]
        proxy_closes = _closes(con, cluster.proxy)
        trend = trend_state(proxy_closes, policy.entry, cluster.proxy)
        if trend.known and (not len(proxy_closes) or proxy_closes.index[-1] < stale_before):
            last = proxy_closes.index[-1].date() if len(proxy_closes) else "never"
            trend = Trend(
                proxy=cluster.proxy,
                price=trend.price,
                known=False,
                note=f"{cluster.proxy} last closed {last}",
            )
        allowed = trend.allowed_tranches(policy.entry.tranches)
        adds_allowed = True
        if first_entry is not None and len(proxy_closes):
            at_entry = proxy_closes[proxy_closes.index >= pd.Timestamp(first_entry)]
            if len(at_entry) and trend.price is not None:
                adds_allowed = trend.price >= float(at_entry.iloc[0])
        report.clusters.append(
            ClusterRisk(
                name=name,
                exposure=exposure,
                cap=policy.sleeves.cluster_cap,
                trend=trend,
                allowed_tranches=allowed,
                adds_allowed=adds_allowed,
            )
        )
        if exposure > policy.sleeves.cluster_cap + 0.01:
            manual = ""
            if sum(unmanaged.values()) > policy.sleeves.cluster_cap + 0.01:
                manual = (
                    "; most of it is in holdings moi does not trade ("
                    + ", ".join(sorted(unmanaged))
                    + "): reduce them by hand"
                )
            report.breaches.append(
                f"CONCENTRATION: {name} is {exposure:.0%} of the account look-through "
                f"(cap {policy.sleeves.cluster_cap:.0%}){manual}"
            )
        if cluster.universe:
            if not trend.known:
                report.buy_blocks.append(
                    f"{name}: trend unknown ({trend.note}); the sleeve is held, no buys"
                )
            elif allowed == 0:
                report.buy_blocks.append(
                    f"{name}: trend gate is off ({cluster.proxy} below its averages)"
                )
            elif not adds_allowed:
                report.buy_blocks.append(
                    f"{name}: {cluster.proxy} is below its level at first entry "
                    "(never add to a loser)"
                )
            # The stock sleeve may fill the tranches the gate allows, inside whatever
            # room the cluster cap leaves after holdings the rules cannot trade. The
            # theme ETFs give way to the stocks (``core_targets`` trims them).
            if trend.known:
                by_gate = policy.sleeves.satellite_cap * allowed / policy.entry.tranches
            else:
                by_gate = stock_weight  # unknown: hold what is there
            by_cluster = max(0.0, policy.sleeves.cluster_cap - sum(unmanaged.values()))
            tranche_caps.append(min(by_gate, by_cluster))

    gate_cap = min(tranche_caps) if tranche_caps else policy.sleeves.satellite_cap
    gate_cap *= report.exposure_cap
    if report.buys_allowed:
        # Staged entry: at most one tranche more than is already held.
        one_tranche = policy.sleeves.satellite_cap / policy.entry.tranches
        report.satellite_target_cap = min(gate_cap, report.satellite_weight + one_tranche)
    else:
        report.satellite_target_cap = min(gate_cap, report.satellite_weight)
    return report


# --------------------------------------------------------------------------- #
# applying the verdict to a target portfolio
# --------------------------------------------------------------------------- #


def apply_policy(
    target: dict[str, float],
    held: dict[str, float],
    report: RiskReport,
    policy: RiskPolicy | None = None,
) -> tuple[dict[str, float], dict[str, str]]:
    """Clamp a target portfolio (universe tickers → weight) to what the rules allow.

    Returns the clamped target and a per-ticker note explaining every rule that bit.
    A ticker missing from the result means "target zero" (the diff turns that into SELL).
    """
    policy = policy or get_policy()
    notes: dict[str, str] = {}
    out: dict[str, float] = {}
    forced = report.forced_exits
    for ticker, weight in target.items():
        if ticker in forced:
            continue
        if ticker in report.locked and held.get(ticker, 0.0) == 0.0:
            notes[ticker] = f"blocked: sold within the last {policy.exit.stop_lockout_days} days"
            continue
        if not report.buys_allowed:
            if held.get(ticker, 0.0) == 0.0:
                continue  # no new names while buys are blocked
            weight = min(weight, held[ticker])
        capped = min(weight, policy.sleeves.max_position)
        if capped < weight:
            notes[ticker] = f"sized down to the {policy.sleeves.max_position:.0%} position cap"
        out[ticker] = capped
    for ticker, reason in forced.items():
        if held.get(ticker, 0.0) > 0:
            notes[ticker] = f"RISK EXIT — {reason}"

    total = sum(out.values())
    cap = report.satellite_target_cap
    if total > cap:
        scale = cap / total if total > 0 else 0.0
        out = {t: w * scale for t, w in out.items() if w * scale > 1e-4}
        reason = (
            "; ".join(report.buy_blocks)
            if report.buy_blocks
            else f"stock sleeve limited to {cap:.0%} this week (staged entry / caps)"
        )
        for ticker in target:
            if ticker not in forced and ticker not in notes:
                notes[ticker] = f"RISK — {reason}"
    # Held names that end with no target are exits; say why when the rules caused it.
    for ticker, weight in held.items():
        if weight > 0 and ticker not in out and ticker not in notes:
            notes[ticker] = (
                "RISK EXIT — " + "; ".join(report.buy_blocks)
                if cap <= 1e-4 and report.buy_blocks
                else "dropped from the target ranking"
            )
    return out, notes


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #


def render(report: RiskReport, policy: RiskPolicy | None = None) -> str:
    """Plain-markdown risk summary for the CLI, the weekly report and the agents."""
    policy = policy or get_policy()
    if report.nlv is None:
        return "**Risk: BLIND** — no account snapshot. " + " ".join(report.buy_blocks)
    # The drawdown clock starts with the rules: until they are a year old the high is
    # the high since then, and calling it a 12-month high hides every earlier loss.
    recent_start = policy.policy_start > date.today() - timedelta(days=365)
    high_label = (
        f"high since the rules started on {policy.policy_start} (earlier losses are not "
        "counted; see the learning loop)"
        if recent_start
        else "12-month high"
    )
    lines = [
        f"- Account value ${report.nlv:,.0f}; {high_label} ${report.high:,.0f}; "
        f"drawdown {report.drawdown:+.1%} (limit -{policy.account.max_drawdown:.0%})",
        f"- Invested {report.invested:.0%}; the drawdown ladder allows up to "
        f"{report.exposure_cap:.0%}",
        f"- Single stocks {report.satellite_weight:.0%} of the account "
        f"(cap {policy.sleeves.satellite_cap:.0%}); allowed after this week: "
        f"{report.satellite_target_cap:.0%}",
    ]
    for c in report.clusters:
        t = c.trend
        lines.append(
            f"- Cluster {c.name}: {c.exposure:.0%} look-through (cap {c.cap:.0%}); "
            f"gate allows {c.allowed_tranches}/{policy.entry.tranches} of the sleeve"
        )
        if not t.known:
            lines.append(f"  - Trend unknown ({t.note}): the sleeve is held, no buys or exits")
        elif t.price is not None and t.fast_trigger is not None:
            slow = f", then full size above {t.slow_trigger:,.0f}" if t.slow_trigger else ""
            if c.allowed_tranches == 0:
                lines.append(
                    f"  - Jump-in signal: {t.proxy} closing above {t.fast_trigger:,.0f} for "
                    f"{policy.entry.confirm_days} days with its {policy.entry.fast_ma}-day "
                    f"average rising opens the first third{slow} (now {t.price:,.0f})"
                )
            elif c.allowed_tranches < policy.entry.tranches and t.slow_trigger:
                lines.append(
                    f"  - First third is open; the rest opens when {t.proxy} holds above "
                    f"{t.slow_trigger:,.0f} for {policy.entry.confirm_days} days "
                    f"(now {t.price:,.0f})"
                )
    outside = [p for p in report.positions if not p.managed]
    if outside:
        lines.append(
            "- Not managed by the rules (counted against the caps, never traded): "
            + ", ".join(f"{p.ticker} {p.weight:.1%}" for p in outside)
        )
    if report.breaches:
        lines.append("")
        lines.append("**Rule breaches:**")
        lines += [f"- {b}" for b in report.breaches]
    if report.buy_blocks:
        lines.append("")
        lines.append("**New buys blocked:** " + "; ".join(report.buy_blocks))
    else:
        lines.append("")
        lines.append("New buys allowed (one tranche this week).")
    return "\n".join(lines)
