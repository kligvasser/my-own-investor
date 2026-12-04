"""Rule pages: risk status, White Swan drivers, and the learning loop.

Everything shown here is computed by the same functions the weekly report uses
(``moi.risk``, ``moi.swan``, ``moi.learn``); the pages only read.
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import streamlit as st
from common import page, plain, q, read_connection

_VERDICT = {1: "positive", 0: "neutral", -1: "negative"}
_STATE = {1: "up", 0: "flat", -1: "down"}


# --------------------------------------------------------------------------- #
# Risk
# --------------------------------------------------------------------------- #
@page
def risk() -> None:
    from moi.risk.engine import assess
    from moi.risk.policy import get_policy

    st.title("Risk")
    policy = get_policy()
    with read_connection() as con:
        report = assess(con, policy)

    if report.blind:
        seen = f"{report.snapshot_at:%Y-%m-%d %H:%M}" if report.snapshot_at else "never"
        st.error(
            f"The account has not been seen since {seen}. Start TWS and run "
            "**Collect data** on Mission control; until then nothing below is current.",
            icon=":material/visibility_off:",
        )
    limit = policy.account.max_drawdown
    with st.container(horizontal=True):
        st.metric("Account value", f"${report.nlv:,.0f}" if report.nlv else "—", border=True)
        st.metric(
            "Drawdown from 12-month high",
            f"{report.drawdown:+.1%}",
            f"limit -{limit:.0%}",
            delta_color="off",
            border=True,
        )
        st.metric(
            "Invested",
            f"{report.invested:.0%}",
            f"ladder allows {report.exposure_cap:.0%}",
            delta_color="off",
            border=True,
        )
        st.metric(
            "Single stocks",
            f"{report.satellite_weight:.0%}",
            f"cap {policy.sleeves.satellite_cap:.0%}",
            delta_color="off",
            border=True,
        )

    left, right = st.columns([3, 2], gap="large")
    with left:
        st.subheader("Rule breaches")
        if report.breaches:
            for breach in report.breaches:
                st.warning(breach, icon=":material/warning:")
        else:
            st.success("No rule is breached.", icon=":material/check_circle:")
        if report.buy_blocks:
            st.info("New buys blocked: " + "; ".join(report.buy_blocks), icon=":material/block:")
    with right:
        st.subheader("When to jump back in")
        for cluster in report.clusters:
            trend = cluster.trend
            with st.container(border=True):
                st.markdown(
                    f"**{cluster.name}** — {cluster.exposure:.0%} of the account "
                    f"look-through (cap {cluster.cap:.0%})"
                )
                st.markdown(
                    f"Gate allows **{cluster.allowed_tranches}/{policy.entry.tranches}** "
                    "of the stock sleeve."
                )
                if trend.price and trend.fast_trigger:
                    full = f"{trend.slow_trigger:,.0f}" if trend.slow_trigger else "n/a"
                    st.caption(
                        f"{trend.proxy} is at {trend.price:,.0f}. The first third opens when it "
                        f"closes above {trend.fast_trigger:,.0f} for "
                        f"{policy.entry.confirm_days} days with its {policy.entry.fast_ma}-day "
                        f"average rising; full size above {full}."
                    )

    if report.positions:
        st.subheader("Positions against the stop")
        table = pd.DataFrame(
            [
                {
                    "ticker": p.ticker,
                    "weight": p.weight * 100,
                    "from high since entry": p.from_high * 100 if p.from_high is not None else None,
                    "stop hit": p.stop_hit,
                    "oversize": p.over_cap,
                    "kind": "stock"
                    if p.in_universe
                    else ("theme ETF" if p.is_theme_etf else "other"),
                }
                for p in sorted(report.positions, key=lambda p: -p.weight)
            ]
        )
        st.dataframe(
            table,
            hide_index=True,
            width="stretch",
            column_config={
                "weight": st.column_config.NumberColumn(format="%.1f%%"),
                "from high since entry": st.column_config.NumberColumn(format="%.0f%%"),
            },
        )
        st.caption(
            f"A stock or theme ETF is sold when it falls {policy.exit.trailing_stop:.0%} from "
            "its high since entry. Edit the rules in `config/risk.yaml`."
        )


# --------------------------------------------------------------------------- #
# White Swan
# --------------------------------------------------------------------------- #
@st.cache_data(ttl=300, max_entries=4, show_spinner="Reading the drivers…")
def _swan_tables(today: date) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, list[str]], bool, int]:
    from moi.swan.config import get_swan_config
    from moi.swan.state import assess_swan

    cfg = get_swan_config()
    with read_connection() as con:
        report = assess_swan(con, cfg, as_of=today)
    cats = pd.DataFrame(
        [
            {
                "category": f"{c.name} ({c.proxy})",
                "verdict": _VERDICT[c.state],
                "score": c.score,
                "weeks negative": c.weeks_negative,
                "would block adds": c.blocks,
                "against": ", ".join(cfg.drivers[d].name for d, p in c.parts.items() if p < 0),
                "for": ", ".join(cfg.drivers[d].name for d, p in c.parts.items() if p > 0),
            }
            for c in sorted(report.categories.values(), key=lambda c: c.score)
        ]
    )
    drivers = pd.DataFrame(
        [
            {
                "driver": d.name,
                "state": _STATE[d.state],
                "news net": d.news_net,
                "shift vs baseline": d.news_shift,
                "stories": d.news_stories,
                "market sensor": d.sensor_text or "",
            }
            for d in report.drivers.values()
        ]
    )
    evidence = {d.name: list(d.evidence) for d in report.drivers.values() if d.evidence}
    return cats, drivers, evidence, report.binding, report.stories_in_window


@st.cache_data(ttl=3600, max_entries=2, show_spinner="Scoring the driver map…")
def _swan_study(today: date) -> str:
    from moi.swan.study import render_study, run_study

    with read_connection() as con:
        return render_study(run_study(con))


@page
def white_swan() -> None:
    from moi.swan.config import get_swan_config

    st.title("White Swan")
    cfg = get_swan_config()
    cats, drivers, evidence, binding, stories = _swan_tables(date.today())
    if binding:
        st.warning(
            f"Binding: a category negative for {cfg.persist_weeks}+ weeks blocks adding to it.",
            icon=":material/gavel:",
        )
    else:
        st.info(
            "Shadow mode: these readings are logged and scored but cannot change an order "
            "until the rule passes its trial (see Learning loop).",
            icon=":material/visibility:",
        )
    st.caption(
        f"What moves each category, from {stories} weighted news signals in the last "
        f"{cfg.window_days} days plus market sensors. A cheap model only extracts what each "
        "story reports about a driver; it never forecasts a price."
    )

    st.subheader("Categories")
    st.dataframe(
        cats,
        hide_index=True,
        width="stretch",
        column_config={"score": st.column_config.NumberColumn(format="%+.2f")},
    )

    st.subheader("Drivers")
    st.dataframe(
        drivers,
        hide_index=True,
        width="stretch",
        column_config={
            "news net": st.column_config.NumberColumn(format="%+.2f"),
            "shift vs baseline": st.column_config.NumberColumn(format="%+.2f"),
        },
    )
    if evidence:
        with st.expander("Latest stories behind each driver"):
            for name, titles in evidence.items():
                st.markdown(f"**{name}**")
                for title in titles:
                    st.markdown(f"- {plain(title)}")

    st.subheader("Category score over time")
    history = q(
        "SELECT as_of, key, score, backfilled FROM swan_states WHERE scope = 'category' "
        "ORDER BY as_of"
    )
    if history.empty:
        st.info("No history yet — it builds nightly, or run `moi swan --history 26`.")
    else:
        names = {k: c.name for k, c in cfg.categories.items()}
        history["category"] = history["key"].map(names).fillna(history["key"])
        options = sorted(history["category"].unique())
        default = [
            n for n in ("AI and data-center hardware", "Energy", "Treasury bonds") if n in options
        ]
        picked = st.pills("Categories", options, selection_mode="multi", default=default)
        if picked:
            wide = history[history["category"].isin(picked)].pivot_table(
                index="as_of", columns="category", values="score"
            )
            st.line_chart(wide, y_label="score (negative = drivers against it)")
        if history["backfilled"].any():
            st.caption(
                "Readings before the system went live were filled in after the fact with "
                "today's labels and settings. They are context, not a track record."
            )

    st.subheader("Does the map hold up?")
    st.caption(
        "Every link in `config/swan.yaml` is a claim. This scores each one against what the "
        "category did over the following 8 weeks; links that stay unsupported should be removed."
    )
    if st.toggle("Score the driver map now"):
        st.markdown(_swan_study(date.today()))


# --------------------------------------------------------------------------- #
# Learning loop
# --------------------------------------------------------------------------- #
@page
def learning() -> None:
    from moi.learn.attribution import attribute, shadow_book
    from moi.learn.ledger import LABELS, experiment_status, scoreboard
    from moi.risk.policy import get_policy

    st.title("Learning loop")
    st.caption(
        "Every rule's output is frozen as a claim prices can prove wrong, and scored when "
        "due. Nothing here is narrative: it is what was claimed, what happened, and what "
        "it cost."
    )
    policy = get_policy()
    with read_connection() as con:
        whole = attribute(con, label="Whole record")
        since = attribute(con, since=policy.policy_start, label="Since the new rules")
        shadow = shadow_book(con)
        board = scoreboard(con)
    experiments = experiment_status(board)

    st.subheader("Where the return came from")
    span = since or whole
    if span is None:
        st.info("Needs two account snapshots — they are taken whenever TWS is reachable.")
    else:
        if since is not None and whole is not None:
            choice = st.segmented_control("Period", [whole.label, since.label], default=since.label)
            span = whole if choice == whole.label else since
        st.caption(f"{span.start} → {span.end}, as percent of the starting account.")
        with st.container(horizontal=True):
            st.metric("Account", f"{span.account:+.1%}", border=True)
            st.metric("Market (S&P 500)", f"{span.market:+.1%}", border=True)
            st.metric("Category choice", f"{span.category:+.1%}", border=True)
            st.metric("Stock selection", f"{span.selection:+.1%}", border=True)
            st.metric("Cash, trades, other", f"{span.other:+.1%}", border=True)
        if span.long_gaps:
            st.caption(
                "Some snapshots are more than 10 days apart; trades inside those gaps land "
                "in the last box."
            )

    st.subheader("Rules followed exactly vs the real account")
    if shadow is None:
        st.info("The shadow book starts with the next weekly report.")
    elif shadow.end <= shadow.start:
        st.info(
            f"The shadow book started {shadow.start}. From next week this compares "
            "following every suggestion exactly with what the account actually did."
        )
    else:
        with st.container(horizontal=True):
            st.metric("Shadow book", f"{shadow.shadow:+.1%}", border=True)
            st.metric(
                "Real account",
                f"{shadow.actual:+.1%}" if shadow.actual is not None else "—",
                border=True,
            )
        st.caption(f"Since {shadow.start}, over {shadow.weeks} weekly books.")

    st.subheader("Rules on trial")
    if experiments:
        trials = pd.DataFrame(
            [
                {
                    "rule": e.id,
                    "status": e.status,
                    "claim": e.hypothesis,
                    "evidence": e.detail,
                    "verdict": e.verdict,
                    "next step": e.next_step or "",
                }
                for e in experiments
            ]
        )
        st.dataframe(trials, hide_index=True, width="stretch")
        st.caption(
            "Live rules only reduce risk and are measured for what they cost. Shadow rules "
            "cannot change an order until they pass. Bars are set in `config/experiments.yaml`."
        )

    st.subheader("Prediction ledger")
    if not board:
        st.info("No claims yet — they are recorded with each weekly report.")
        return
    ledger = pd.DataFrame(
        [
            {
                "claim": LABELS.get(s.source, s.source),
                "open": s.open,
                "scored": s.resolved,
                "right": s.right,
                "wrong": s.wrong,
                "average edge": s.edge * 100 if s.edge is not None else None,
                "running edge (open)": s.running * 100 if s.running is not None else None,
            }
            for s in board
        ]
    )
    pct = st.column_config.NumberColumn(format="%+.1f%%")
    st.dataframe(
        ledger,
        hide_index=True,
        width="stretch",
        column_config={"average edge": pct, "running edge (open)": pct},
    )
    claims = q(
        "SELECT made_on AS made, due_on AS due, subject, claim, outcome, realized "
        "FROM predictions ORDER BY due_on, subject"
    )
    with st.expander(f"All {len(claims)} claims"):
        claims["realized"] = claims["realized"] * 100
        st.dataframe(
            claims,
            hide_index=True,
            width="stretch",
            column_config={"realized": st.column_config.NumberColumn(format="%+.1f%%")},
        )
