"""The weekly pipeline: rules decide, agents comment, the report is written.

``run_weekly`` is what the Saturday job executes. It has three stages:

1. ``plan_week`` — deterministic. The stock ranking proposes a sleeve, the risk rules
   (``config/risk.yaml``) clamp it, White Swan may block adds when binding, and the
   diversified core (``config/core.yaml``) fills the rest of the account. The result is
   a list of actions. No model is involved.
2. ``assess_actions`` — optional. Agents write a thesis, a bear case and a confidence
   grade for each action, and review every held position. They read one bundle holding
   every signal, and they cannot change an action.
3. Store the suggestions, record this week's claims for the learning loop, render.

With ``with_llm=False`` stage 2 is skipped and the report carries numbers only.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import duckdb
import pandas as pd

from moi.config import ROOT
from moi.core.rotation import CorePlan, core_plan, core_targets, render_core
from moi.db import set_control
from moi.desk.book import DeskBook, desk_claims, render_desk, sanitize
from moi.execute.arming import disarm
from moi.features.store import build_features
from moi.ingest.moves import detect_external_moves, match_moves_to_suggestions
from moi.ingest.quality import check_freshness
from moi.learn.attribution import store_target_book
from moi.learn.ledger import record
from moi.learn.mistakes import store_lessons
from moi.learn.report import record_weekly, render_learning
from moi.logging import get_logger
from moi.ml.composite import latest_scores
from moi.ml.portfolio import TargetPortfolio, build_portfolio
from moi.report.decisions import decisions_digest
from moi.report.digest import DESK_KEY, SUMMARY_KEY
from moi.report.digests import (
    holdings_digest,
    news_digest,
    social_digest,
    trends_digest,
    whale_digest,
)
from moi.report.html import render_html
from moi.report.render import render_markdown, signal_bundle
from moi.report.suggestions import (
    Action,
    benchmark_overlap,
    current_universe_weights,
    diff_actions,
    last_snapshot_weights,
    store_suggestions,
    tradable_etf_weights,
)
from moi.risk.engine import RiskReport, apply_policy, assess
from moi.risk.engine import render as render_risk
from moi.schedule.sitting import READY_KEY, BrokerUnavailable, mark
from moi.swan.state import SwanReport, assess_swan, log_states, render_swan

log = get_logger(__name__)

REPORTS_DIR = ROOT / "reports"

CONFIDENCE_LEVELS = {"strong", "moderate", "weak"}
CHANGES = ("BUY", "SELL", "ADD", "TRIM")


@dataclass
class WeeklyPlan:
    """What the rules decided this week, before any model is asked to comment."""

    portfolio: TargetPortfolio
    scores: dict[str, float]
    held: dict[str, float]  # stock sleeve as the broker (or the last snapshot) shows it
    held_etfs: dict[str, float]
    positions_known: bool  # False = broker unreachable; ``held`` is a stale book
    stale_book_at: datetime | None
    risk: RiskReport
    core: CorePlan
    swan: SwanReport | None
    target: dict[str, float]  # stock sleeve after the rules
    etf_target: dict[str, float]
    actions: list[Action] = field(default_factory=list)  # changes only

    @property
    def week(self) -> pd.Timestamp:
        return self.portfolio.week_end


@dataclass
class Narrative:
    """What the agents wrote. Empty when the report runs without them."""

    summary: str = ""
    macro: str = ""
    whales: str = ""
    exit_review: dict[str, str] = field(default_factory=dict)


def _swan(con: duckdb.DuckDBPyConnection) -> SwanReport | None:
    """This week's White Swan reading, logged. An extra lens must never cost the report."""
    try:
        report = assess_swan(con)
        log_states(con, report)
        return report
    except Exception as exc:
        log.warning("swan_unavailable", error=str(exc)[:200])
        return None


def plan_week(con: duckdb.DuckDBPyConnection, *, top_n: int = 12) -> WeeklyPlan:
    """Stage 1: ranking → risk rules → White Swan gate → diversified core → actions."""
    ranked = latest_scores(con)  # full ranking: the holdings review needs every rank
    scores = {str(t): float(s) for t, s in zip(ranked["ticker"], ranked["score"], strict=True)}

    current = current_universe_weights(con)  # also stores the snapshot the rules judge
    stale_book_at = None
    if current is not None:
        held = current
    else:
        # Broker down: judge the last book we saw rather than pretending there is none.
        fallback = last_snapshot_weights(con)
        held, stale_book_at = fallback if fallback else ({}, None)

    # The ranking proposes, the policy disposes. Names the rules are selling or have
    # locked out never take a slot: the next name in the ranking gets it instead.
    risk = assess(con)
    barred = set(risk.forced_exits) | {t for t in risk.locked if held.get(t, 0.0) == 0.0}
    eligible = ranked[~ranked["ticker"].isin(barred)] if barred else ranked
    if eligible.empty:
        eligible = ranked  # build_portfolio needs a ranking; apply_policy still bars them
    portfolio = build_portfolio(con, top_n=top_n, ranked=eligible)
    target, notes = apply_policy({p.ticker: p.weight for p in portfolio.positions}, held, risk)

    # White Swan is shown and logged in shadow mode. Only when binding may a category
    # that stayed negative block ADDING to it; it never sells and never sizes.
    swan = _swan(con)
    blocks = swan.blocks if swan is not None and swan.binding else {}
    for ticker, reason in blocks.items():
        have = held.get(ticker, 0.0)
        if target.get(ticker, 0.0) > have:
            notes[ticker] = f"adds blocked: {reason}"
            if have > 0:
                target[ticker] = have
            else:
                target.pop(ticker, None)

    # The core shares the account with the stock sleeve, so it is sized after it.
    held_etfs = tradable_etf_weights(con)
    core = core_plan(con)
    etf_target, etf_notes = core_targets(
        core, held_etfs, risk, stock_total=sum(target.values()), blocked=blocks
    )
    notes.update(etf_notes)

    # A trim a risk rule demands is proposed even when it is small.
    urgent = {t for t, note in notes.items() if note.startswith("RISK") or "position cap" in note}
    actions = [
        a
        for a in diff_actions(target, held, urgent=urgent)
        + diff_actions(etf_target, held_etfs, urgent=urgent)
        if a.action in CHANGES
    ]
    for a in actions:
        a.score = scores.get(a.ticker)
        a.rule = notes.get(a.ticker)
    return WeeklyPlan(
        portfolio=portfolio,
        scores=scores,
        held=held,
        held_etfs=held_etfs,
        positions_known=current is not None,
        stale_book_at=stale_book_at,
        risk=risk,
        core=core,
        swan=swan,
        target=target,
        etf_target=etf_target,
        actions=actions,
    )


def assess_actions(plan: WeeklyPlan, bundle: str) -> Narrative:
    """Stage 2: agents annotate the actions and review the holdings. They decide nothing."""
    from moi.orchestrator.agents import ask

    action_lines = "\n".join(
        f"- {a.ticker}: {a.action} {a.current_weight:.1%} -> {a.target_weight:.1%} "
        f"(score {a.score or 0:.3f})" + (f" [{a.rule}]" if a.rule else "")
        for a in plan.actions
    )
    actions_prompt = (
        f"{bundle}\n\n### Proposed actions (assess only after weighing ALL signals above)\n"
        f"{action_lines}"
    )
    if plan.actions:
        thesis = _parse_ticker_lines(ask("analyst", actions_prompt))
        bear = _parse_ticker_lines(ask("bear", actions_prompt))
        grades = _parse_ticker_lines(ask("risk", actions_prompt))
        for a in plan.actions:
            a.thesis = thesis.get(a.ticker)
            a.bear_case = bear.get(a.ticker)
            level, note = _split_verdict(grades.get(a.ticker), CONFIDENCE_LEVELS)
            if level:
                a.confidence = level
            a.risk_note = note
    out = Narrative()
    if plan.held:
        exit_prompt = (
            f"{bundle}\n\n### Held positions to review "
            "(judge only after weighing ALL signals above)\n"
            + "\n".join(f"- {t}" for t in sorted(plan.held))
        )
        out.exit_review = _parse_ticker_lines(ask("exit", exit_prompt))
    out.macro = ask("macro", bundle)
    out.whales = ask("whales", bundle)
    out.summary = ask(
        "pm",
        f"{actions_prompt}\n\n### Holdings exit review\n"
        + ("\n".join(f"- {t}: {v}" for t, v in out.exit_review.items()) or "none"),
    )
    return out


def run_weekly(
    con: duckdb.DuckDBPyConnection,
    *,
    with_llm: bool = True,
    top_n: int = 12,
    collect: bool = False,
    require_broker: bool = False,
    desk: DeskBook | None = None,
    desk_note: str | None = None,
) -> Path:
    """Execute the full weekly pipeline; returns the path of the written report.

    With ``desk`` (the desk's plan) the queue is the desk's book after the rules have
    cut it, and the desk's analysis replaces the commentary agents. ``desk_note`` says
    why the desk is missing or incomplete; it is printed in the report.

    ``require_broker`` is for the scheduled sitting: when the account cannot be read it
    raises ``BrokerUnavailable`` before any agent runs, instead of writing a report that
    queues nothing.
    """
    if collect:
        from moi.ingest.runner import collect_everything

        for name, outcome in collect_everything(con):
            log.info("weekly_collect_step", step=name, outcome=outcome)
    stale = [t.table for t in check_freshness(con) if t.state in ("stale", "empty")]
    build_features(con)

    rules_plan = plan = plan_week(con, top_n=top_n)
    if require_broker and not plan.positions_known:
        raise BrokerUnavailable("the broker did not return the account's positions")
    undecided: list[str] = []
    if desk is not None:
        from moi.desk.plan import plan_desk

        desk = sanitize(desk)
        plan, undecided = plan_desk(rules_plan, desk)
    risk_txt = render_risk(plan.risk)
    core_txt = render_core(plan.core, plan.etf_target)
    swan_txt = render_swan(plan.swan) if plan.swan is not None else ""

    # Every signal is gathered before any agent runs, and every agent gets all of it.
    focus = sorted(set(plan.target) | set(plan.held))
    whales = whale_digest(con)
    trends = trends_digest(con)
    news = news_digest(con, focus)
    social = social_digest(con, focus)
    # The weekly snapshot just landed: fold in trades made outside moi before the
    # decision review is written.
    detect_external_moves(con)
    match_moves_to_suggestions(con)
    decisions = decisions_digest(con)
    holdings = holdings_digest(
        con,
        plan.held,
        plan.scores,
        plan.target,
        from_high={p.ticker: p.from_high for p in plan.risk.positions if p.from_high is not None},
        rules={a.ticker: f"{a.action}" + (f" — {a.rule}" if a.rule else "") for a in plan.actions},
    )
    bundle = signal_bundle(
        plan.portfolio,
        holdings,
        whales,
        trends,
        news,
        social,
        decisions,
        risk_txt,
        core_txt,
        swan_txt,
    )
    if desk is not None:
        narrative = Narrative(summary=desk.summary, exit_review=desk.holdings_review)
    elif with_llm:
        narrative = assess_actions(plan, bundle)
    else:
        narrative = Narrative()

    # The binding rule leads the stored thesis so the approval card shows why. With a
    # desk, so does what the desk asked for when the rules cut it (or that it made no
    # call): the owner sees both numbers on the card, not only in the report.
    for a in plan.actions:
        tags = [a.rule] if a.rule else []
        if desk is not None and a.risk_note:
            tags.append(a.risk_note)
            a.risk_note = None  # carried by the thesis now; not repeated in the report
        if tags:
            tag = "; ".join(tags)
            a.thesis = f"[{tag}] {a.thesis}" if a.thesis else f"[{tag}]"

    # Deltas against a stale book must never reach the queue: sizes would be wrong
    # for whatever changed since the broker was last reachable.
    if plan.positions_known:
        store_suggestions(con, plan.week, plan.actions)
        # Approvals behind an armed batch were just voided by the new run.
        disarm()
        mark(con, READY_KEY)
        set_control(con, SUMMARY_KEY, narrative.summary)
        # Who made the plan, for the phone: the desk and its model, or why it did not.
        if desk is not None:
            set_control(con, DESK_KEY, f"desk|{desk.model or 'the desk'}")
        elif desk_note:
            from moi.report.notify import redact

            set_control(con, DESK_KEY, f"fallback|{redact(desk_note)}")
        else:
            set_control(con, DESK_KEY, "")
    else:
        log.warning("suggestions_not_stored", reason="broker unreachable (stale book)")

    # Learning loop: freeze this week's claims, keep the book the rules asked for,
    # then report how earlier claims turned out.
    learn_txt = ""
    try:
        # Nothing was queued against a stale book, so nothing is claimed from it either.
        if plan.positions_known:
            # The rules' claims are recorded from the rules' own plan, so the ledger keeps
            # scoring them next to the desk's calls whatever the desk decided.
            record_weekly(con, rules_plan.actions, plan.core, plan.risk, plan.swan)
            if desk is not None:
                record(con, desk_claims(desk))
                # What the desk learned this week, kept for every later week to answer to.
                store_lessons(con, desk.lessons)
            # The book the rules asked for includes what they leave alone: holdings
            # outside the universe stay in it, or the shadow would look better or worse
            # for positions no rule could have changed.
            outside = {p.ticker: p.weight for p in plan.risk.positions if not p.managed}
            store_target_book(
                con, plan.week.date(), {**outside, **rules_plan.target, **rules_plan.etf_target}
            )
        learn_txt = render_learning(con)
    except Exception as exc:
        log.warning("learning_unavailable", error=str(exc)[:200])

    text = render_markdown(
        week=plan.week,
        stale=stale,
        summary=narrative.summary,
        portfolio=plan.portfolio,
        macro_txt=narrative.macro,
        changed=plan.actions,
        positions_known=plan.positions_known,
        stale_book_at=plan.stale_book_at,
        risk_txt=risk_txt,
        core_txt=core_txt,
        swan_txt=swan_txt,
        learn_txt=learn_txt,
        desk_txt=render_desk(desk, undecided, desk_note) if (desk or desk_note) else "",
        target=plan.target,
        held=plan.held,
        exit_review=narrative.exit_review,
        holdings=holdings,
        etfs=benchmark_overlap(con),
        whales_txt=narrative.whales,
        whales=whales,
        trends=trends,
        social=social,
        decisions=decisions,
    )
    REPORTS_DIR.mkdir(exist_ok=True)
    iso = plan.week.isocalendar()
    path = REPORTS_DIR / f"{iso.year}-W{iso.week:02d}.md"
    path.write_text(text)
    html_path = path.with_suffix(".html")
    html_path.write_text(render_html(text, title=f"Weekly report {iso.year}-W{iso.week:02d}"))
    log.info(
        "weekly_report_written", path=str(path), html=str(html_path), suggestions=len(plan.actions)
    )
    return path


def _parse_ticker_lines(text: str) -> dict[str, str]:
    """Parse '- TICKER: prose' lines from agent output."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip().lstrip("-*").strip()
        if ":" in line:
            head, _, body = line.partition(":")
            ticker = head.strip().upper().strip("*_`")
            if ticker.isalpha() and 1 <= len(ticker) <= 6 and body.strip():
                out[ticker] = body.strip()
    return out


def _split_verdict(text: str | None, levels: set[str]) -> tuple[str | None, str | None]:
    """Extract the leading grade word ('strong — reason' → ('strong', full text))."""
    if not text:
        return None, None
    first = text.split()[0].strip("*_:—-.,").lower()
    return (first if first in levels else None), text
