"""Text of the weekly report: the signal bundle the agents read and the markdown itself.

Pure formatting. Every number arrives already computed; nothing here reads the database
or decides anything.
"""

from __future__ import annotations

from datetime import datetime

import pandas as pd

from moi.ml.portfolio import TargetPortfolio
from moi.report.suggestions import Action


def _regime_line(portfolio: TargetPortfolio) -> str:
    """The regime scales how big the stock picks are drawn, before the risk rules cut
    them. It is not the account's exposure, and must not read like it."""
    return (
        f"the stock picks are drawn at {portfolio.regime.gross:.0%} of the account in total, "
        "before the risk rules cap the sleeve; the Risk section sets what the account holds"
    )


def signal_bundle(
    portfolio: TargetPortfolio,
    holdings: str,
    whales: str,
    trends: str,
    news: str,
    social: str,
    decisions: str,
    risk_txt: str = "",
    core_txt: str = "",
    swan_txt: str = "",
) -> str:
    """Every signal the pipeline collected, as one prompt block handed to each agent."""
    ranking = "\n".join(
        f"- {p.ticker}: score {p.score:.3f} ({p.sub_sector})" for p in portfolio.positions
    )
    return "\n\n".join(
        [
            "### Risk rules (computed and binding — actions already reflect them; "
            f"never argue for breaking them)\n{risk_txt or 'unavailable'}",
            "### Diversified core (rule-based monthly ETF rotation — computed, not a "
            f"judgment call)\n{core_txt or 'unavailable'}",
            "### White Swan (what is moving each category: extracted news signals and "
            "market sensors; computed. Explain it, do not second-guess the arithmetic)\n"
            f"{swan_txt or 'unavailable'}",
            f"### Regime (stock-ranker sizing only; the risk rules above decide total "
            f"exposure)\n{_regime_line(portfolio)}",
            f"### Target ranking (top {len(portfolio.positions)})\n{ranking}",
            f"### Current holdings\n{holdings}",
            f"### Whales & insiders\n{whales}",
            f"### Macro & prediction markets\n{trends}",
            f"### Recent headlines\n{news}",
            f"### Community & social sentiment\n{social}",
            f"### Decision review (our past approvals/rejections, marked to market)\n{decisions}",
        ]
    )


def render_markdown(
    *,
    week: pd.Timestamp,
    stale: list[str],
    summary: str,
    portfolio: TargetPortfolio,
    macro_txt: str,
    changed: list[Action],
    positions_known: bool,
    held: dict[str, float],
    stale_book_at: datetime | None = None,
    risk_txt: str = "",
    core_txt: str = "",
    swan_txt: str = "",
    learn_txt: str = "",
    desk_txt: str = "",
    target: dict[str, float] | None = None,
    exit_review: dict[str, str],
    holdings: str,
    etfs: list[tuple[str, float]],
    whales_txt: str,
    whales: str,
    trends: str,
    social: str,
    decisions: str,
) -> str:
    lines = [
        f"# Weekly report — week ending {week.date()}",
        f"_generated {datetime.now():%Y-%m-%d %H:%M}_",
        "",
        "> Model output for personal review — not financial advice.",
        "",
    ]
    if stale:
        lines += [f"**⚠ data warning:** stale/empty tables: {', '.join(stale)}", ""]
    if not positions_known:
        seen = (
            f"showing the book as last seen on {stale_book_at:%Y-%m-%d}"
            if stale_book_at
            else "no earlier snapshot exists"
        )
        lines += [
            f"**⚠ BLIND: the broker was unreachable — {seen}. Nothing was queued. "
            "Start TWS and rerun `moi weekly`.**",
            "",
        ]
    if summary:
        lines += ["## Summary", "", summary, ""]
    if desk_txt:
        lines += ["## Desk analysis", "", desk_txt, ""]
    if risk_txt:
        lines += ["## Risk", "", risk_txt, ""]
    if core_txt:
        lines += ["## Diversified core", "", core_txt, ""]
    if swan_txt:
        lines += ["## White Swan — what is moving each category", "", swan_txt, ""]
    lines += [
        "## Regime",
        "",
        f"**{portfolio.regime.name}** — {_regime_line(portfolio)}",
        "",
        macro_txt,
        "",
        "## Proposed actions" + ("" if positions_known else " (broker unreachable — not queued)"),
        "",
    ]
    if changed:
        lines += [
            "| action | ticker | now | target | score | confidence |",
            "|---|---|---|---|---|---|",
        ]
        for a in changed:
            score = f"{a.score:.3f}" if a.score is not None else "—"
            lines.append(
                f"| {a.action} | {a.ticker} | {a.current_weight:.1%} | {a.target_weight:.1%} "
                f"| {score} | {a.confidence} |"
            )
        lines.append("")
        for a in changed:
            if not (a.thesis or a.bear_case or a.risk_note or a.rule):
                continue
            lines += [
                f"### {a.action} {a.ticker} — {a.current_weight:.1%} → {a.target_weight:.1%}",
                "",
            ]
            if a.thesis:
                lines += [f"**Thesis:** {a.thesis}", ""]
            if a.bear_case:
                lines += [f"**Bear case:** {a.bear_case}", ""]
            if a.risk_note:
                lines += [f"**Risk vet:** {a.risk_note}", ""]
        if positions_known:
            lines += [
                f"{len(changed)} suggestions queued as PENDING — approve via dashboard/CLI.",
                "",
            ]
        else:
            lines += [
                "**⚠ NOT queued:** the broker was unreachable, so these deltas are against "
                "the last book the system saw — start TWS and rerun `moi weekly`.",
                "",
            ]
    else:
        lines += ["No changes proposed this week.", ""]

    lines += ["## Holdings review — sell side", ""]
    if held:
        lines += [
            "_Every held position judged against the full signal bundle (KEEP / WATCH / EXIT). "
            "A holding the risk rules sell is EXIT; the note says whether the other signals "
            "agree._",
            "",
        ]
        for ticker, weight in sorted(held.items(), key=lambda kv: kv[1], reverse=True):
            verdict = exit_review.get(ticker)
            if verdict:
                lines.append(f"- **{ticker}** ({weight:.1%}): {verdict}")
            else:
                lines.append(f"- **{ticker}** ({weight:.1%}): _no review available_")
        lines += [
            "",
            "<details><summary>Holdings signal data</summary>",
            "",
            holdings,
            "",
            "</details>",
            "",
        ]
    else:
        lines += [
            "No universe holdings to review"
            + ("" if positions_known else " (broker unreachable and no earlier snapshot)")
            + ".",
            "",
        ]

    lines += ["## Target portfolio", ""]
    allowed = target if target is not None else {p.ticker: p.weight for p in portfolio.positions}
    for p in portfolio.positions:
        if p.ticker in allowed:
            lines.append(
                f"- {p.ticker}: {allowed[p.ticker]:.1%} ({p.sub_sector}, score {p.score:.3f})"
            )
    blocked = [p.ticker for p in portfolio.positions if p.ticker not in allowed]
    if blocked:
        lines.append(
            f"- _ranked but not allowed by the risk rules this week: {', '.join(blocked)}_"
        )
    lines += [f"- Stock sleeve total: {sum(allowed.values()):.1%} of the account", ""]

    if etfs:
        held_txt = ", ".join(f"{t} {w:.1%}" for t, w in etfs)
        lines += [
            "> **Not managed by the system:** other ETF holdings — "
            + held_txt
            + ". The system never places orders on these; they still count toward "
            "the look-through cluster caps.",
            "",
        ]
    lines += ["## Whale watch", "", whales_txt or "", "", whales, ""]
    lines += ["## Trends", "", trends, ""]
    lines += ["## Community pulse", "", social, ""]
    if learn_txt:
        lines += ["## Learning loop", "", learn_txt, ""]
    lines += ["## Decision review", "", decisions, ""]
    return "\n".join(lines)
