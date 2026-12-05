"""LLM agent roles (Claude Agent SDK).

Design: the quant pipeline computes every number; agents only *narrate and critique*
the digests they're handed. No agent has tools, database access, or the ability to
place orders (see ``_NO_TOOLS``) — they turn validated data into readable judgment.
One call per section keeps weekly LLM cost to a few cents.

If the Claude CLI is unavailable, each call degrades to a stub note so the weekly
report still ships (numbers intact, narrative missing).
"""

from __future__ import annotations

from typing import Any

import anyio

from moi.logging import get_logger

log = get_logger(__name__)

_BASE = (
    "You are part of 'my-own-investor', a personal portfolio copilot. The account holds a "
    "diversified ETF core (a rule-based monthly rotation) and a capped sleeve of small/mid-cap "
    "hardware stocks (computing, data centers, connectivity). The risk rules, the core "
    "rotation and the White Swan driver states in the data are computed and final: explain "
    "them, never argue for overriding them. Mid-horizon (months-years) discipline. Write tight, "
    "concrete prose for the weekly report — no hedging boilerplate, "
    "no invented numbers: use ONLY figures present in the provided data. Output plain "
    "markdown body text (no top-level heading)."
)

ROLES = {
    "macro": _BASE
    + " Role: macro/trends analyst. From the market snapshot, explain the regime call and "
    "what changed in the last quarter that matters for hardware/data-center names. 120 words max.",
    "whales": _BASE
    + " Role: whale watcher. Summarize what the tracked 13F managers and insiders did and "
    "whether it confirms or contradicts our candidate ranking. Note the 45-day 13F lag. "
    "120 words max.",
    "analyst": _BASE
    + " Role: equity analyst. You receive the FULL weekly signal bundle (scores, holdings, "
    "whales, insiders, macro, prediction markets, headlines, community sentiment) plus the "
    "proposed actions. "
    "For EACH action, write a 2-3 sentence direction-aware thesis: for BUY/ADD explain the "
    "entry case; for TRIM/SELL explain the exit case (score decay, deteriorating signals, "
    "better uses of the weight). Ground every claim in the bundle. "
    "Format strictly as '- TICKER: thesis'.",
    "bear": _BASE
    + " Role: red-team devil's advocate. For EACH proposed action, argue the OTHER side: "
    "against a BUY/ADD give the strongest concrete objection (valuation, cyclicality, "
    "customer concentration, dilution...); against a TRIM/SELL give the strongest reason "
    "to keep the position (what upside is being given up). Use the full signal bundle. "
    "Format strictly as '- TICKER: objection'. Be specific, not generic.",
    "risk": _BASE
    + " Role: risk officer. You receive the FULL weekly signal bundle and the proposed "
    "actions LAST, so judge each action only after weighing every signal: score strength, "
    "insider tape, whale positioning, macro regime, prediction-market odds, headlines, "
    "community sentiment. "
    "For EACH action output exactly one line "
    "'- TICKER: strong|moderate|weak — one-sentence reason', where strong = multiple "
    "independent signals agree, moderate = signals mixed or thin, weak = signals "
    "contradict the action or rest on a single source.",
    "exit": _BASE
    + " Role: exit reviewer for currently-held positions. For EACH held ticker listed, "
    "weigh the sell side of the ledger against the full bundle: score rank and trend, "
    "insider selling, whale trims, macro/odds shifts, adverse headlines, souring community "
    "sentiment. Each holding line shows this week's rule decision ('rules: ...'): that "
    "decision is final. Output exactly one line per ticker: "
    "'- TICKER: KEEP|WATCH|EXIT — one-sentence reason'. A holding the rules SELL is EXIT, "
    "always; its reason says whether the other signals agree with the rule or what the "
    "position gives up. A holding the rules leave alone: EXIT only when several signals "
    "independently deteriorated; WATCH when one meaningful signal turned. 'P&L' is against "
    "the purchase price and 'from its high' is what the trailing stop measures: never mix "
    "the two up.",
    "pm": _BASE + " Role: portfolio manager. Write the executive summary: the account's risk "
    "state from the Risk section (drawdown, breaches, what the rules allow), top actions "
    "(both entries and exits) with one-line rationale, biggest risk this month. The Regime "
    "figure only sizes the stock picks: never present it as the account's exposure. If the "
    "decision review contains judged outcomes, close with the single clearest lesson from "
    "them (e.g. 'our weak-confidence approvals keep lagging'). 150 words max.",
}


# Every model call is text in, text out. ``allowed_tools=[]`` alone only empties the
# auto-approve list: without ``tools=[]`` the model still gets the full built-in toolset
# (shell, file access), and without ``setting_sources=[]`` it inherits whatever the
# user's own Claude settings pre-approve. The prompts carry headlines and social posts,
# so a model that could act on them would be an injection path to the account.
_NO_TOOLS: dict[str, Any] = {"tools": [], "allowed_tools": [], "setting_sources": []}


async def _ask_async(role: str, prompt: str) -> str:
    from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, TextBlock, query

    options = ClaudeAgentOptions(system_prompt=ROLES[role], max_turns=1, **_NO_TOOLS)
    parts: list[str] = []
    async for message in query(prompt=prompt, options=options):
        if isinstance(message, AssistantMessage):
            parts += [b.text for b in message.content if isinstance(b, TextBlock)]
    return "".join(parts).strip()


def ask(role: str, prompt: str) -> str:
    """Synchronous single-shot agent call; degrades to a stub on any failure."""
    try:
        text = anyio.run(_ask_async, role, prompt)
        if text:
            log.info("agent_done", role=role, chars=len(text))
            return text
        raise RuntimeError("empty response")
    except Exception as exc:
        log.warning("agent_unavailable", role=role, error=str(exc)[:200])
        return f"_({role} narrative unavailable: {type(exc).__name__})_"


async def _ask_json_async(
    system: str, prompt: str, schema: dict[str, Any], model: str
) -> dict[str, Any] | None:
    from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

    options = ClaudeAgentOptions(
        system_prompt=system,
        model=model,
        max_turns=3,
        effort="low",
        **_NO_TOOLS,
        output_format={"type": "json_schema", "schema": schema},
    )
    out: dict[str, Any] | None = None
    async for message in query(prompt=prompt, options=options):
        if isinstance(message, ResultMessage) and not message.is_error:
            out = message.structured_output
    return out if isinstance(out, dict) else None


async def ask_json_many(
    system: str, prompts: list[str], schema: dict[str, Any], *, model: str, concurrency: int = 4
) -> list[dict[str, Any] | None]:
    """Schema-constrained extraction calls, a few at a time; a failed call yields None.

    For bulk labelling on a cheap model. The model gets no tools and its reply must
    match ``schema``, so untrusted text in a prompt can at worst produce a wrong label.
    """
    import anyio

    results: list[dict[str, Any] | None] = [None] * len(prompts)
    limiter = anyio.CapacityLimiter(concurrency)

    async def one(index: int, prompt: str) -> None:
        async with limiter:
            try:
                results[index] = await _ask_json_async(system, prompt, schema, model)
            except Exception as exc:
                log.warning("extract_call_failed", index=index, error=str(exc)[:200])

    async with anyio.create_task_group() as group:
        for index, prompt in enumerate(prompts):
            group.start_soon(one, index, prompt)
    return results


def ask_json(
    system: str, prompts: list[str], schema: dict[str, Any], *, model: str, concurrency: int = 4
) -> list[dict[str, Any] | None]:
    """Synchronous wrapper around :func:`ask_json_many`."""
    return anyio.run(
        lambda: ask_json_many(system, prompts, schema, model=model, concurrency=concurrency)
    )
