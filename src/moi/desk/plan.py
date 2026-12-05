"""Turn the desk's book into this week's actions, with the rules cutting it.

The desk decides; the rules set the ceilings it cannot pass:

* Stocks go through ``apply_policy`` exactly as the ranking's picks do: stops and
  other forced exits stand, no new names while buys are blocked, the position cap, the
  sleeve and cluster caps, the lockout after a stop.
* White Swan, when binding, blocks adding to a category, as it does for the rules.
* ETFs: never above what the rules size for this week (staged entry, the exposure
  budget under the drawdown ladder, the cluster cap). Where the rules cut an ETF for
  risk, that cut is a ceiling; an ordinary rotation call (a pick that lost its slot)
  is advice the desk may overrule by holding.
* Everything risky together stays inside the exposure budget; the desk's adds give
  way first.

A ticker the desk did not decide on follows the rules' plan.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from moi.core.rotation import PARKING_NOTE, core_targets, get_core_config, parkable
from moi.desk.book import DeskBook
from moi.report.suggestions import diff_actions
from moi.risk.engine import apply_policy

if TYPE_CHECKING:
    from moi.report.weekly import WeeklyPlan

CHANGES = ("BUY", "SELL", "ADD", "TRIM")
# Rule notes that mean a risk limit, not a preference: the desk cannot go above them.
HARD_NOTES = ("RISK", "scaled to the", "trimmed to keep", "sized down to")
EPS = 1e-4


def required_tickers(rules: WeeklyPlan) -> list[str]:
    """What the desk must decide on: every holding moi manages, every rules action."""
    held = {t for t, w in {**rules.held, **rules.held_etfs}.items() if w > 0}
    acted = {a.ticker for a in rules.actions}
    return sorted(held | acted)


def plan_desk(rules: WeeklyPlan, book: DeskBook) -> tuple[WeeklyPlan, list[str]]:
    """The week's plan with the desk's book in place of the ranking's.

    Returns the new plan and the tickers the desk left undecided (they follow the rules).
    """
    risk = rules.risk
    etf_universe = set(rules.core.roles) | set(rules.held_etfs)
    # Only what moi manages can be traded: a scored universe stock, a held one, or a
    # tradable ETF. Anything else in the book is ignored here (``moi desk check`` and
    # the submit flow already refuse a plan that names one).
    tradable = set(rules.scores) | set(rules.held) | etf_universe
    wanted = {t: w for t, w in book.weights().items() if t in tradable}
    undecided = [t for t in required_tickers(rules) if t not in wanted]

    # --- stocks ------------------------------------------------------------------
    desk_stocks = {t: w for t, w in wanted.items() if t not in etf_universe}
    for t in undecided:
        if t not in etf_universe:
            desk_stocks[t] = rules.target.get(t, 0.0)
    target, notes = apply_policy(
        {t: w for t, w in desk_stocks.items() if w > EPS}, rules.held, risk
    )
    for t, note in list(notes.items()):
        if note == "dropped from the target ranking":
            del notes[t]  # the desk's own exit, not a rule
    blocks = rules.swan.blocks if rules.swan is not None and rules.swan.binding else {}
    for ticker, reason in blocks.items():
        have = rules.held.get(ticker, 0.0)
        if target.get(ticker, 0.0) > have:
            notes[ticker] = f"adds blocked: {reason}"
            if have > 0:
                target[ticker] = have
            else:
                target.pop(ticker, None)

    # --- ETFs ----------------------------------------------------------------------
    rules_etf, etf_notes = core_targets(
        rules.core, rules.held_etfs, risk, stock_total=sum(target.values()), blocked=blocks
    )
    etf_target: dict[str, float] = {}
    for t in sorted(etf_universe | set(rules_etf)):
        held = rules.held_etfs.get(t, 0.0)
        rule_w = rules_etf.get(t, 0.0)
        note = etf_notes.get(t, "")
        if t in wanted:
            desk_w = wanted[t]
        elif t in undecided or t in rules_etf:
            desk_w = rule_w
        else:
            desk_w = held  # never mentioned, not acted on by anyone: unchanged
        hard = note.startswith(HARD_NOTES)
        ceiling = rule_w if hard else max(rule_w, held)
        w = min(desk_w, ceiling)
        if w < desk_w - EPS:
            notes[t] = (
                note if hard else f"held to what the rules size this week ({note or 'no room'})"
            )
        elif hard and t in wanted:
            notes[t] = note
        if w > EPS:
            etf_target[t] = w

    # --- the exposure budget ------------------------------------------------------
    cfg = get_core_config()
    cash_etf = rules.core.cash_etf
    outside = sum(p.weight for p in risk.positions if not p.managed)
    budget = max(0.0, min(risk.exposure_cap, 1.0 - cfg.cash_buffer) - outside)
    risky = {t: w for t, w in etf_target.items() if t != cash_etf}
    excess = sum(target.values()) + sum(risky.values()) - budget
    if excess > EPS:
        adds = {
            t: w - rules.held_etfs.get(t, 0.0)
            for t, w in risky.items()
            if w > rules.held_etfs.get(t, 0.0)
        }
        if adds:
            cut = min(1.0, excess / sum(adds.values()))
            for t, add in adds.items():
                etf_target[t] -= add * cut
                notes[t] = "RISK — adds scaled to keep the account inside its exposure budget"
            excess -= sum(adds.values()) * cut
        # Then what the desk kept above the rules' plan (a hold the rules would rotate).
        kept = {
            t: w - rules_etf.get(t, 0.0)
            for t, w in etf_target.items()
            if t != cash_etf and w > rules_etf.get(t, 0.0) + EPS
        }
        if excess > EPS and kept:
            cut = min(1.0, excess / sum(kept.values()))
            for t, extra in kept.items():
                etf_target[t] -= extra * cut
                notes[t] = "RISK — held weight scaled to keep the account inside its budget"
    # T-bills hold what is left: everything idle beyond the cash buffer, which now
    # includes what the desk held back. The desk may park less; it cannot park more.
    if cash_etf:
        etf_target.pop(cash_etf, None)
        have = rules.held_etfs.get(cash_etf, 0.0)
        used = sum(target.values()) + sum(etf_target.values()) + outside
        room = parkable(used, have, cfg, blind=bool(risk.account_blocks)) if cfg.park_cash else 0.0
        asked = wanted.get(cash_etf, room)
        if asked > room + EPS:
            notes[cash_etf] = "cash parking limited to the money left over"
        elif asked < room - EPS:
            notes.pop(cash_etf, None)  # the desk's own, smaller, call
        else:
            notes[cash_etf] = PARKING_NOTE
        if min(asked, room) > EPS:
            etf_target[cash_etf] = min(asked, room)

    # --- actions ----------------------------------------------------------------
    urgent = {t for t, note in notes.items() if note.startswith(("RISK", "sized down"))}
    actions = [
        a
        for a in diff_actions(target, rules.held, urgent=urgent)
        + diff_actions(
            {t: w for t, w in etf_target.items() if w > EPS}, rules.held_etfs, urgent=urgent
        )
        if a.action in CHANGES
    ]
    for a in actions:
        a.score = rules.scores.get(a.ticker)
        a.rule = notes.get(a.ticker)
        entry = book.entry(a.ticker)
        if entry is not None:
            a.thesis, a.bear_case, a.confidence = entry.thesis, entry.bear_case, entry.confidence
            if abs(a.target_weight - entry.target_weight) > EPS:
                a.risk_note = (
                    f"the desk asked for {entry.target_weight:.1%}; the rules allow "
                    f"{a.target_weight:.1%}"
                )
        elif a.ticker in undecided:
            a.risk_note = "the desk made no call; the rules' plan applies"
    plan = replace(
        rules,
        target=target,
        etf_target={t: w for t, w in etf_target.items() if w > EPS},
        actions=actions,
    )
    return plan, undecided
