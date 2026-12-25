"""The weekly learning section: what was claimed, what came true, what it cost."""

from __future__ import annotations

from datetime import date

import duckdb

from moi.core.rotation import CorePlan, get_core_config
from moi.learn.attribution import Attribution, attribute, shadow_book
from moi.learn.ledger import (
    LABELS,
    Claim,
    calibration,
    experiment_status,
    record,
    score_due,
    scoreboard,
)
from moi.logging import get_logger
from moi.report.suggestions import Action
from moi.risk.engine import RiskReport
from moi.risk.policy import RiskPolicy, get_policy
from moi.swan.state import SwanReport

log = get_logger(__name__)

MARKET = "SPY"
STOCK_HORIZON = 91
CORE_HORIZON = 30
SWAN_HORIZON = 56


def weekly_claims(
    actions: list[Action],
    core: CorePlan,
    risk: RiskReport,
    swan: SwanReport | None,
    policy: RiskPolicy | None = None,
) -> list[Claim]:
    """Restate this week's rule outputs as claims that prices can prove wrong."""
    policy = policy or get_policy()
    cash = core.cash_etf
    theme_proxy = next((c.proxy for c in policy.clusters.values() if c.universe), MARKET)
    claims: list[Claim] = []
    for a in actions:
        is_etf = a.ticker in core.roles
        rule = a.rule or ""
        if a.action in ("BUY", "ADD") and not is_etf:
            claims.append(
                Claim(
                    "stock_pick",
                    a.ticker,
                    theme_proxy,
                    1,
                    STOCK_HORIZON,
                    f"{a.ticker} beats {theme_proxy} over 13 weeks",
                    a.confidence,
                )
            )
        elif (
            a.action in ("SELL", "TRIM")
            and rule.startswith("RISK EXIT")
            and ("trailing stop" in rule or "trend gate is off" in rule)
            and cash
        ):
            # A stop and a closed entry gate are different rules on trial: keep their
            # records apart. Other exits (the drawdown ladder, a blind account, an
            # unknown trend) are not a forecast about the stock and claim nothing.
            stopped = "trailing stop" in rule
            claims.append(
                Claim(
                    "risk_exit" if stopped else "gate_exit",
                    a.ticker,
                    cash,
                    -1,
                    STOCK_HORIZON,
                    f"{a.ticker} does worse than cash over 13 weeks "
                    f"({'stop exit' if stopped else 'entry gate closed'})",
                )
            )
        elif a.action == "TRIM" and "look-through cap" in rule and is_etf and cash:
            claims.append(
                Claim(
                    "cluster_cap",
                    a.ticker,
                    cash,
                    -1,
                    STOCK_HORIZON,
                    f"{a.ticker} does worse than cash over 13 weeks (cap trim)",
                )
            )
    for ticker in core.slots:
        claims.append(
            Claim(
                "core_pick", ticker, MARKET, 1, CORE_HORIZON, f"{ticker} beats {MARKET} this month"
            )
        )
    if cash and get_core_config().market_weight > 0:
        # Idle money in the market fund in place of T-bills is a bet that it beats them.
        in_book = {p.ticker for p in risk.positions if p.weight > 0}
        in_book |= {a.ticker for a in actions if a.action in ("BUY", "ADD")}
        for ticker in sorted(t for t, r in core.roles.items() if r == "market"):
            if ticker not in in_book:
                continue
            claims.append(
                Claim(
                    "market_fund",
                    ticker,
                    cash,
                    1,
                    STOCK_HORIZON,
                    f"{ticker} beats cash over 13 weeks (idle money in the market fund)",
                )
            )
    if cash:
        for row in core.rows:
            if row.picked and not row.invested:
                claims.append(
                    Claim(
                        "core_cash",
                        row.ticker,
                        cash,
                        -1,
                        CORE_HORIZON,
                        f"{row.ticker} does worse than cash this month (below its trend)",
                    )
                )
        for cluster in risk.clusters:
            proxy = cluster.trend.proxy if cluster.trend else None
            if not proxy:
                continue
            closed = cluster.allowed_tranches == 0
            claims.append(
                Claim(
                    "trend_gate_closed" if closed else "trend_gate_open",
                    proxy,
                    cash,
                    -1 if closed else 1,
                    STOCK_HORIZON,
                    f"{proxy} {'does worse than' if closed else 'beats'} cash over 13 weeks "
                    f"(entry gate {'closed' if closed else 'open'})",
                )
            )
    if swan is not None:
        for cat in swan.categories.values():
            if cat.blocks:
                claims.append(
                    Claim(
                        "swan_negative",
                        cat.proxy,
                        MARKET,
                        -1,
                        SWAN_HORIZON,
                        f"{cat.proxy} lags {MARKET} over 8 weeks ({cat.name} drivers negative)",
                    )
                )
            elif cat.state > 0:
                claims.append(
                    Claim(
                        "swan_positive",
                        cat.proxy,
                        MARKET,
                        1,
                        SWAN_HORIZON,
                        f"{cat.proxy} beats {MARKET} over 8 weeks ({cat.name} drivers positive)",
                    )
                )
    return claims


def record_weekly(
    con: duckdb.DuckDBPyConnection,
    actions: list[Action],
    core: CorePlan,
    risk: RiskReport,
    swan: SwanReport | None,
    made_on: date | None = None,
) -> int:
    score_due(con, made_on)
    return record(con, weekly_claims(actions, core, risk, swan), made_on)


def _attribution_row(a: Attribution) -> str:
    return (
        f"| {a.label} ({a.start} → {a.end}) | {a.account:+.1%} | {a.market:+.1%} | "
        f"{a.category:+.1%} | {a.selection:+.1%} | {a.other:+.1%} |"
    )


def render_learning(con: duckdb.DuckDBPyConnection, today: date | None = None) -> str:
    """Markdown for the report's learning section."""
    today = today or date.today()
    policy = get_policy()
    lines: list[str] = []

    candidates = [
        attribute(con, label="Whole record"),
        attribute(con, since=policy.policy_start, label="Since the new rules"),
    ]
    spans = [a for a in candidates if a is not None]
    if spans:
        lines += [
            "**Where the return came from** (percent of the starting account):",
            "",
            "| period | account | market | category choice | stock selection | other |",
            "|---|---|---|---|---|---|",
            *[_attribution_row(a) for a in spans],
        ]
        if any(a.long_gaps for a in spans):
            lines += [
                "",
                "_Some snapshots are more than 10 days apart; trades inside those gaps "
                "land in the last column._",
            ]
        lines.append("")

    shadow = shadow_book(con)
    if shadow is not None:
        if shadow.end > shadow.start:
            actual = f"{shadow.actual:+.1%}" if shadow.actual is not None else "n/a"
            lines += [
                f"**Rules followed exactly vs the real account** since {shadow.start} "
                f"({shadow.weeks} weekly books): shadow {shadow.shadow:+.1%}, actual {actual}.",
                "",
            ]
        else:
            lines += [
                f"**Shadow book started {shadow.start}.** From next week it shows what "
                "following every suggestion exactly would have returned, next to the "
                "real account.",
                "",
            ]

    board = scoreboard(con, today)
    if board:
        lines += [
            "**Prediction ledger** (each rule's claims, scored when due):",
            "",
            "| claim | open | scored | right | wrong | average edge | running edge (open) |",
            "|---|---|---|---|---|---|---|",
        ]
        for s in board:
            edge = f"{s.edge:+.1%}" if s.edge is not None else "—"
            running = f"{s.running:+.1%}" if s.running is not None else "—"
            lines.append(
                f"| {LABELS.get(s.source, s.source)} | {s.open} | {s.resolved} | {s.right} | "
                f"{s.wrong} | {edge} | {running} |"
            )
        lines.append("")
        grades = calibration(con)
        if grades:
            parts = [
                f"{grade}: {right}/{decisive} right"
                for grade, (right, decisive) in sorted(grades.items())
                if decisive
            ]
            if parts:
                lines += ["**Confidence grades so far:** " + "; ".join(parts), ""]

    experiments = experiment_status(board)
    if experiments:
        lines += [
            "**Rules on trial:**",
            "",
            "| rule | status | evidence | verdict |",
            "|---|---|---|---|",
        ]
        for e in experiments:
            verdict = e.verdict.upper() if e.verdict != "collecting" else "collecting evidence"
            if e.next_step:
                verdict += f" → {e.next_step}"
            lines.append(f"| {e.id}: {e.hypothesis} | {e.status} | {e.detail} | {verdict} |")

    # Mistakes and lessons: the losses no forecast covers (fills, lapses, outages).
    try:
        from moi.learn.mistakes import render_mistakes

        mistakes = render_mistakes(con, today)
    except Exception as exc:  # the ledger above is still worth showing
        log.warning("mistakes_unavailable", error=str(exc)[:160])
        mistakes = ""
    if mistakes:
        lines += ["", mistakes]
    return "\n".join(lines).strip()
