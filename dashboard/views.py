"""All data pages (everything except Mission control), one function per page."""

from __future__ import annotations

import json

import pandas as pd
import plotly.express as px
import streamlit as st
from common import DBBusy, execute_write, page, plain, q, read_connection

from moi.config import ROOT


# --------------------------------------------------------------------------- #
# Weekly report
# --------------------------------------------------------------------------- #
@page
def weekly_report() -> None:
    st.title("Weekly report")
    reports = sorted((ROOT / "reports").glob("*.md"), reverse=True)
    if not reports:
        st.info("No reports yet — run **Full pipeline** from Mission control.")
        return
    left, mid, right = st.columns([3, 1, 1])
    pick = left.selectbox("Report", [p.name for p in reports], label_visibility="collapsed")
    md_path = ROOT / "reports" / pick
    text = md_path.read_text()
    mid.download_button("Markdown", text, file_name=pick, width="stretch")
    # HTML is written by the pipeline; render on the fly for reports that predate it.
    html_path = md_path.with_suffix(".html")
    if html_path.exists():
        html = html_path.read_text()
    else:
        from moi.report.html import render_html

        html = render_html(text, title=md_path.stem)
    right.download_button(
        "HTML (phone)", html, file_name=html_path.name, mime="text/html", width="stretch"
    )
    st.markdown(plain(text))


# --------------------------------------------------------------------------- #
# Approval queue
# --------------------------------------------------------------------------- #
@page
def approval_queue() -> None:
    st.title("Approval queue")
    rows = q(
        """SELECT id, week_end, action, ticker, current_weight, target_weight,
                  score, thesis, bear_case, confidence
           FROM suggestions WHERE status = 'PENDING' ORDER BY created_at DESC"""
    )
    net_liq = None
    snap = q("SELECT net_liquidation FROM portfolio_snapshots ORDER BY taken_at DESC LIMIT 1")
    if not snap.empty and pd.notna(snap.iloc[0, 0]):
        net_liq = float(snap.iloc[0, 0])

    if rows.empty:
        st.success("Nothing waiting for a decision.")
    else:
        week = pd.Timestamp(rows["week_end"].iloc[0])
        head, button = st.columns([4, 1])
        head.caption(f"{len(rows)} pending · week ending {week:%a %-d %b %Y}")
        with button:
            if st.button(f"Approve all {len(rows)}", key="approve_all", width="stretch"):
                from moi.execute.queue import approve_all

                try:
                    execute_write(lambda con: approve_all(con))
                except DBBusy:
                    st.warning("Database busy (job running) — try again in a moment.")
                else:
                    st.rerun()

    for _, r in rows.iterrows():
        with st.container(border=True):
            left, right = st.columns([4, 1])
            with left:
                st.subheader(f"{r['action']} {r['ticker']}")
                size = ""
                if net_liq and pd.notna(r["target_weight"]) and pd.notna(r["current_weight"]):
                    delta_usd = (r["target_weight"] - r["current_weight"]) * net_liq
                    if abs(delta_usd) >= 50:
                        size = f" · ≈ ${abs(delta_usd):,.0f} {'buy' if delta_usd > 0 else 'sell'}"
                cw = f"{r['current_weight']:.1%}" if pd.notna(r["current_weight"]) else "—"
                tw = f"{r['target_weight']:.1%}" if pd.notna(r["target_weight"]) else "—"
                score = f" · score {r['score']:.3f}" if pd.notna(r["score"]) else ""
                grade = f" · {r['confidence']}" if r["confidence"] else ""
                st.caption(f"{cw} → {tw}{size}{score}{grade}")
                if r["thesis"]:
                    st.markdown(f"**Thesis:** {plain(r['thesis'])}")
                if r["bear_case"]:
                    st.markdown(f"**Bear case:** {plain(r['bear_case'])}")
            with right:
                sid = r["id"]
                _decide_button("✅ Approve", f"a{sid}", sid, "APPROVED")
                _decide_button("❌ Reject", f"r{sid}", sid, "REJECTED")
                _decide_button("💤 Snooze", f"s{sid}", sid, "SNOOZED")

    _ready_to_send(net_liq)
    _sent_orders()


def _ready_to_send(net_liq: float | None) -> None:
    """Approved suggestions, and the one step that lets them go out: arming."""
    from moi.execute.arming import armable, armed_batch

    with read_connection() as con:
        ready = armable(con)
    if not ready:
        return
    batch = armed_batch()
    armed_ids = set(batch.ids) if batch else set()
    late = [sid for sid, *_ in ready if sid not in armed_ids]

    st.subheader("Approved")
    for sid, ticker, action, tw in ready:
        c1, c2 = st.columns([4, 1])
        target = f" → {tw:.1%}" if tw is not None and pd.notna(tw) else ""
        state = "armed" if sid in armed_ids else "not armed"
        c1.markdown(f"**{action} {ticker}**{target} · {state}")
        with c2:
            _decide_button("↩ Revoke", f"rev{sid}", sid, "REJECTED")

    if batch and not late:
        st.success(
            f"Armed until {batch.expires_at:%a %d %b %H:%M}. These orders are sent after the "
            "next US market open and retried each day until then. Nothing more to do."
        )
        if st.button("Disarm", key="disarm"):
            from moi.execute.arming import disarm

            disarm()
            st.rerun()
        return
    if batch:
        st.warning(f"{len(late)} approved after you armed. Arm again to include them.")
    _arm_form(len(ready))


def _arm_form(count: int) -> None:
    from moi.config import get_settings
    from moi.execute.arming import arm
    from moi.execute.executor import SafetyError

    needs_key = bool(get_settings().trading_unlock_key)
    with st.form("arm"):
        st.caption(
            "Arming lets the scheduled job send exactly these orders after the next US "
            "market open, with no further confirmation. Caps, the kill switch and the "
            "other safety rules still apply to each order."
        )
        key = st.text_input("Unlock key", type="password") if needs_key else None
        if st.form_submit_button(f"Arm {count} order(s)", type="primary"):
            try:
                with read_connection() as con:
                    arm(con, key)
            except SafetyError as exc:
                st.error(str(exc))
            else:
                st.rerun()


def _sent_orders() -> None:
    """Orders from the last ten days, so one look shows what the routine did."""
    orders = q(
        """SELECT created_at AS sent, side, quantity, ticker, limit_price AS "limit",
                  status, fill_price AS fill
           FROM orders WHERE created_at >= current_date - INTERVAL 10 DAY
           ORDER BY created_at DESC"""
    )
    if orders.empty:
        return
    st.subheader("Orders sent")
    st.dataframe(
        orders,
        hide_index=True,
        column_config={
            "sent": st.column_config.DatetimeColumn("Sent", format="ddd D MMM HH:mm"),
            "quantity": st.column_config.NumberColumn("Qty", format="%d"),
            "limit": st.column_config.NumberColumn("Limit", format="%.2f"),
            "fill": st.column_config.NumberColumn("Fill", format="%.2f"),
        },
    )


def _decide_button(label: str, widget_key: str, sid: str, decision: str) -> None:
    """Queue-decision button that survives a locked DB (asks to retry, keeps the click)."""
    from moi.execute.queue import decide

    if st.button(label, key=widget_key, width="stretch"):
        try:
            execute_write(lambda con: decide(con, sid, decision))
        except DBBusy:
            st.warning("Database busy (job running) — try again in a moment.")
            return
        st.rerun()


# --------------------------------------------------------------------------- #
# Portfolio
# --------------------------------------------------------------------------- #
@page
def portfolio() -> None:
    st.title("My holdings")
    from moi.report.performance import PERIODS, holdings_view, normalized_window

    with read_connection() as con:
        view = holdings_view(con)

    if view is None:
        st.info("No account snapshot yet — run the pipeline with TWS running to capture one.")
        return

    t = view.table
    total_pnl = float(t["pnl"].sum())
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Net liquidation", f"${view.net_liquidation:,.0f}")
    c2.metric(
        "Unrealized P&L",
        f"${total_pnl:,.0f}",
        f"{total_pnl / (t['value'].sum() - total_pnl):+.1%}",
    )
    c3.metric("Positions", f"{len(t)}")
    c4.metric("Snapshot", f"{view.taken_at:%Y-%m-%d}")

    st.subheader("Performance by period")
    st.caption(
        "Price return of the current holdings, value-weighted — ignores trades "
        "and cash within the period."
    )
    perf_rows = []
    for label, source in (
        ("Portfolio", view.portfolio_returns),
        ("SPY", view.benchmark_returns),
    ):
        perf_rows.append({"": label, **{p: source.get(p) for p in PERIODS}})
    perf = pd.DataFrame(perf_rows).set_index("")
    st.dataframe(perf.style.format("{:+.1%}", na_rep="—"), width="stretch")

    st.subheader("Holdings")
    show = t[
        [
            "ticker",
            "qty",
            "avg_cost",
            "price",
            "value",
            "weight",
            "pnl",
            "pnl_pct",
            "1W",
            "1M",
            "3M",
            "1Y",
        ]
    ]
    st.dataframe(
        show.style.format(
            {
                "qty": "{:.0f}",
                "avg_cost": "${:.2f}",
                "price": "${:.2f}",
                "value": "${:,.0f}",
                "weight": "{:.1%}",
                "pnl": "${:,.0f}",
                "pnl_pct": "{:+.1%}",
                "1W": "{:+.1%}",
                "1M": "{:+.1%}",
                "3M": "{:+.1%}",
                "1Y": "{:+.1%}",
            },
            na_rep="—",
        ),
        width="stretch",
        hide_index=True,
    )

    st.subheader("Relative performance")
    window_label = st.radio(
        "Window", list(PERIODS), index=1, horizontal=True, label_visibility="collapsed"
    )
    norm = normalized_window(view.closes, PERIODS[window_label]).reset_index()
    long = norm.melt(id_vars="date", var_name="ticker", value_name="indexed")
    fig = px.line(
        long.dropna(),
        x="date",
        y="indexed",
        color="ticker",
        title=f"Indexed to 100 — last {window_label}",
    )
    fig.update_layout(legend={"orientation": "h", "y": -0.25}, yaxis_title=None)
    st.plotly_chart(fig, width="stretch")

    st.subheader("Weights")
    st.plotly_chart(
        px.bar(t.sort_values("value"), x="value", y="ticker", orientation="h").update_layout(
            xaxis_title="market value ($)", yaxis_title=None
        ),
        width="stretch",
    )


# --------------------------------------------------------------------------- #
# Holdings X-ray
# --------------------------------------------------------------------------- #
@page
def xray() -> None:
    st.title("Holdings X-ray")
    st.caption(
        "How does the current book behave as a whole? Frozen-weights analysis: "
        "today's weights applied backwards — behavior of the book, not realized P&L."
    )
    from moi.report.performance import holdings_view
    from moi.report.xray import (
        contribution,
        correlation_matrix,
        growth_frame,
        insights,
        risk_table,
    )

    with read_connection() as con:
        view = holdings_view(con)

    if view is None:
        st.info("No account snapshot yet — run the pipeline with TWS running first.")
        return

    weights = dict(zip(view.table["ticker"], view.table["weight"], strict=True))
    windows = {"3M": 63, "6M": 126, "1Y": 252, "3Y": 756}
    label = st.radio(
        "Window", list(windows), index=2, horizontal=True, label_visibility="collapsed"
    )
    days = windows[label]

    risk = risk_table(view.closes, weights, days)
    corr = correlation_matrix(view.closes, list(weights), days)
    contrib = contribution(view.closes, weights, days)

    st.subheader("What the numbers say")
    for note in insights(weights, risk, corr, contrib):
        st.markdown(f"- {note}")

    st.subheader(f"Growth of 100 — last {label}")
    growth = growth_frame(view.closes, weights, days).reset_index()
    long = growth.melt(id_vars="date", var_name="series", value_name="value")
    fig = px.line(long.dropna(), x="date", y="value", color="series")
    fig.update_layout(legend={"orientation": "h", "y": -0.25}, yaxis_title=None)
    st.plotly_chart(fig, width="stretch")

    st.subheader("Risk profile")
    st.caption("Daily returns over the window, annualized where applicable.")
    st.dataframe(
        risk.style.format(
            {
                "beta": "{:.2f}",
                "ann_vol": "{:.0%}",
                "sharpe": "{:.2f}",
                "max_dd": "{:.0%}",
                "corr": "{:.2f}",
            },
            na_rep="—",
        ),
        width="stretch",
    )

    st.subheader("Contribution to portfolio return")
    st.caption("weight times return over the window — who actually moved the book.")
    st.plotly_chart(
        px.bar(
            contrib.reset_index().rename(columns={"index": "ticker", 0: "contribution"}),
            x="contribution",
            y="ticker",
            orientation="h",
        ).update_layout(xaxis_tickformat="+.1%", yaxis_title=None),
        width="stretch",
    )

    st.subheader("Correlation between holdings")
    st.plotly_chart(
        px.imshow(
            corr, zmin=-1, zmax=1, color_continuous_scale="RdBu_r", text_auto=".2f", aspect="auto"
        ),
        width="stretch",
    )


# --------------------------------------------------------------------------- #
# Candidates
# --------------------------------------------------------------------------- #
@page
def candidates() -> None:
    st.title("Candidate ranking")
    feats = q(
        """SELECT f.ticker, f.feature, f.value FROM features_weekly f
           WHERE f.week_end = (SELECT max(week_end) FROM features_weekly)
             AND f.ticker != '_MARKET_'
             AND f.feature IN ('ret_13w', 'ret_26w', 'ret_52w', 'dist_52w_high',
                               'adv_dollar_13w_log')"""
    )
    if feats.empty:
        st.info("No features yet — run **Collect data** then a report from Mission control.")
        return

    week = q("SELECT max(week_end) AS w FROM features_weekly")["w"][0]
    st.caption(f"Composite scorer inputs, week ending {pd.Timestamp(week):%Y-%m-%d}")

    wide = feats.pivot_table(index="ticker", columns="feature", values="value")
    sug = q(
        """SELECT ticker, score FROM suggestions
           WHERE week_end = (SELECT max(week_end) FROM suggestions) AND score IS NOT NULL"""
    )
    if not sug.empty:
        wide = wide.join(sug.groupby("ticker")["score"].max())

    held = set(
        q(
            """SELECT ticker FROM portfolio_snapshots
               WHERE taken_at = (SELECT max(taken_at) FROM portfolio_snapshots)"""
        )["ticker"]
    )
    wide = wide.sort_values("score" if "score" in wide.columns else "ret_26w", ascending=False)
    wide.insert(0, "held", ["★" if t in held else "" for t in wide.index])

    fmt = {c: "{:+.1%}" for c in wide.columns if c.startswith(("ret_", "dist_"))}
    fmt.update({"adv_dollar_13w_log": "{:.1f}", "score": "{:.3f}"})
    st.dataframe(wide.style.format(fmt, na_rep="—"), width="stretch")

    if "score" in wide.columns:
        scored = wide.dropna(subset=["score"]).reset_index()
        fig = px.bar(scored, x="score", y="ticker", orientation="h", color="held")
        fig.update_layout(
            showlegend=False, yaxis={"categoryorder": "total ascending"}, yaxis_title=None
        )
        st.plotly_chart(fig, width="stretch")


# --------------------------------------------------------------------------- #
# Whales
# --------------------------------------------------------------------------- #
@page
def whales() -> None:
    st.title("Whale watch")
    period = q("SELECT max(period) AS p FROM filings_13f")["p"][0]
    if pd.isna(period):
        st.info("No 13F data yet — run **Collect data** from Mission control.")
        return
    st.caption(f"Latest 13F quarter: {pd.Timestamp(period):%Y-%m-%d} (filings lag ~45 days)")

    managers = sorted(q("SELECT DISTINCT manager_name FROM filings_13f")["manager_name"])
    pick = st.multiselect("Managers", managers, default=managers)

    st.subheader("Universe overlap")
    overlap = q(
        """SELECT f.manager_name, f.ticker, f.change_status,
                  round(f.value_usd / 1e6, 1) AS value_mm
           FROM filings_13f f JOIN universe u ON u.ticker = f.ticker AND u.active
           WHERE f.period = (SELECT max(period) FROM filings_13f)
           ORDER BY f.value_usd DESC"""
    )
    overlap = overlap[overlap["manager_name"].isin(pick)]
    if overlap.empty:
        st.caption("No overlap between tracked managers and the universe this quarter.")
    else:
        st.dataframe(overlap, width="stretch", hide_index=True)

    st.subheader("All tracked-manager moves")
    moves = q(
        """SELECT manager_name, coalesce(ticker, issuer) AS name, change_status,
                  round(value_usd / 1e6, 1) AS value_mm
           FROM filings_13f WHERE period = (SELECT max(period) FROM filings_13f)
           ORDER BY value_usd DESC LIMIT 100"""
    )
    st.dataframe(moves[moves["manager_name"].isin(pick)], width="stretch", hide_index=True)

    st.subheader("Insider activity (90 days)")
    ins = q(
        """SELECT ticker, count(*) FILTER (code='P') AS buys,
                  count(*) FILTER (code='S') AS sells
           FROM insider_form4 WHERE tx_date > current_date - INTERVAL 90 DAY
           GROUP BY ticker ORDER BY buys DESC, sells DESC"""
    )
    st.dataframe(ins, width="stretch", hide_index=True)


# --------------------------------------------------------------------------- #
# Trends
# --------------------------------------------------------------------------- #
@page
def trends() -> None:
    st.title("Trends")
    pm = q(
        """SELECT s.ts, s.prob, m.question, m.category FROM polymarket_series s
           JOIN polymarket_markets m ON m.slug = s.slug
           WHERE NOT m.closed ORDER BY s.ts"""
    )
    if pm.empty:
        st.caption("No Polymarket data yet.")
    else:
        st.subheader("Polymarket odds")
        st.caption("Latest probability per market; delta = change over the last 7 days.")
        latest = pm.groupby(["category", "question"], as_index=False).last()
        cutoff = pm["ts"].max() - pd.Timedelta(days=7)
        week_ago = pm[pm["ts"] <= cutoff].groupby("question")["prob"].last()
        for category, group in latest.groupby("category"):
            st.markdown(f"**{category}**")
            cols = st.columns(4)
            for i, (_, row) in enumerate(group.iterrows()):
                prev = week_ago.get(row["question"])
                delta = f"{(row['prob'] - prev) * 100:+.0f} pp" if prev is not None else None
                cols[i % 4].metric(str(row["question"])[:70], f"{row['prob']:.0%}", delta)

        st.subheader("History")
        categories = sorted(pm["category"].unique())
        pick = st.multiselect("Categories", categories, default=categories)
        sub = pm[pm["category"].isin(pick)]
        fig = px.line(sub, x="ts", y="prob", color="question", line_dash="category")
        fig.update_layout(legend={"orientation": "h", "y": -0.35}, yaxis_tickformat=".0%")
        st.plotly_chart(fig, width="stretch")

    with st.expander("🗂 Manage tracked markets (rotate expiring slugs, search & add)"):
        _manage_markets()


def _manage_markets() -> None:
    """Rotate date-dependent Polymarket slugs without touching YAML by hand."""
    from datetime import datetime, timedelta

    from moi.ingest.polymarket import (
        add_market_to_config,
        collect_single_market,
        config_slugs,
        remove_market_from_config,
        search_markets,
    )

    tracked = config_slugs()
    rows = q(
        """SELECT m.slug, m.question, m.category, m.closed, m.end_date,
                  max_by(s.prob, s.ts) AS prob
           FROM polymarket_markets m LEFT JOIN polymarket_series s USING (slug)
           GROUP BY ALL ORDER BY m.closed DESC, m.end_date NULLS LAST"""
    )
    rows = rows[rows["slug"].isin(tracked)]

    st.markdown("**Tracked** — 🔴 closed (rotate) · 🟠 ends within 7 days · 🟢 open")
    soon = datetime.now() + timedelta(days=7)
    for _, r in rows.iterrows():
        if r["closed"]:
            dot, note = "🔴", "closed"
        elif pd.notna(r["end_date"]) and r["end_date"] < soon:
            dot, note = "🟠", f"ends {r['end_date']:%b %d}"
        else:
            dot = "🟢"
            note = f"ends {r['end_date']:%b %d}" if pd.notna(r["end_date"]) else "open-ended"
        c1, c2 = st.columns([6, 1])
        prob = f"{r['prob']:.0%}" if pd.notna(r["prob"]) else "—"
        c1.markdown(f"{dot} **{prob}** · {plain(r['question'] or r['slug'])}")
        c1.caption(f"{r['category']} · {note}")
        if c2.button("Remove", key=f"pmrm{r['slug']}"):
            remove_market_from_config(str(r["slug"]))
            st.rerun()

    st.divider()
    st.markdown("**Find a market** (Gamma search, open markets only, sorted by volume)")
    c1, c2 = st.columns([4, 1])
    query = c1.text_input(
        "Search", placeholder="e.g. nvidia largest company august", label_visibility="collapsed"
    )
    if c2.button("Search", width="stretch") and query:
        try:
            st.session_state["pm_results"] = search_markets(query)
        except Exception as exc:  # network — show, don't crash the page
            st.error(f"Search failed: {exc}")

    for res in st.session_state.get("pm_results", []):
        if res["slug"] in tracked:
            continue
        c1, c2, c3 = st.columns([5, 2, 1])
        ends = f" · ends {res['end_date']:%b %d}" if res["end_date"] else ""
        c1.markdown(plain(res["question"]))
        c1.caption(f"${res['volume'] / 1e6:.1f}M volume{ends} · {res['slug'][:60]}")
        existing = sorted({str(c) for c in rows["category"].dropna()} | {"other"})
        category = c2.selectbox(
            "category", existing, key=f"pmcat{res['slug']}", label_visibility="collapsed"
        )
        if c3.button("Add", key=f"pmadd{res['slug']}", width="stretch"):
            try:
                add_market_to_config(res["slug"], category)
            except ValueError as exc:
                st.error(str(exc))
                continue

            def _fetch_now(con, s=res["slug"], c=category) -> None:
                collect_single_market(con, s, c)

            try:  # fetch the series right away so it shows up without waiting for nightly
                execute_write(_fetch_now)
            except Exception:
                st.warning("Added — first collection deferred to the next collect run.")
            else:
                st.rerun()

    macro = q("SELECT series_id, date, value FROM macro_series ORDER BY date")
    if not macro.empty:
        st.subheader("Macro (FRED)")
        options = sorted(macro["series_id"].unique())
        wanted = [s for s in ("T10Y2Y", "BAMLH0A0HYM2") if s in options]
        pick = st.multiselect("FRED series", options, default=wanted or options[:2])
        sub = macro[macro["series_id"].isin(pick)]
        st.plotly_chart(px.line(sub, x="date", y="value", color="series_id"), width="stretch")


# --------------------------------------------------------------------------- #
# Model health
# --------------------------------------------------------------------------- #
@page
def model_health() -> None:
    st.title("Model health")
    runs = q("SELECT created_at, kind, metrics FROM model_runs ORDER BY created_at DESC LIMIT 20")
    if runs.empty:
        st.info("No model runs yet — use **Re-evaluate model** on Mission control.")
    else:
        parsed = pd.json_normalize(runs["metrics"].map(_loads))
        table = pd.concat([runs[["created_at", "kind"]], parsed], axis=1)
        num_cols = [c for c in table.columns if c not in ("created_at", "kind")]
        st.subheader("Recent evaluations")
        st.dataframe(
            table.style.format({c: "{:.4f}" for c in num_cols}, na_rep="—"),
            width="stretch",
            hide_index=True,
        )
        if "rank_ic_mean" in table.columns and table["rank_ic_mean"].notna().sum() > 1:
            st.subheader("Out-of-sample rank-IC over time")
            fig = px.line(
                table.dropna(subset=["rank_ic_mean"]),
                x="created_at",
                y="rank_ic_mean",
                color="kind",
                markers=True,
            )
            st.plotly_chart(fig, width="stretch")

    bts = q(
        "SELECT created_at, config, metrics FROM backtest_runs ORDER BY created_at DESC LIMIT 10"
    )
    st.subheader("Recent backtests")
    st.dataframe(bts, width="stretch", hide_index=True)
    st.caption("Gate: strategy Sharpe must beat equal-weight universe after costs.")


def _loads(raw: object) -> dict:
    try:
        out = json.loads(str(raw))
        return out if isinstance(out, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


# --------------------------------------------------------------------------- #
# Journal
# --------------------------------------------------------------------------- #
@page
def journal() -> None:
    from moi.report.decisions import (
        BENCHMARK,
        decision_outcomes,
        external_outcomes,
        scorecard,
    )

    st.title("Journal")

    st.subheader("Decision scorecard")
    st.caption(
        f"Every approved/rejected suggestion, marked to market against {BENCHMARK} from its "
        "decision date. An approval is *good* when the name has since beaten "
        f"{BENCHMARK}; a rejection is *good* when the name has since lagged it "
        "(the miss you dodged). Inaction is judged as strictly as action. Trades made "
        "directly in the IB portal are detected from nightly account snapshots and "
        "scored the same way (UNADVISED rows)."
    )
    with read_connection() as con:
        outcomes = sorted(
            decision_outcomes(con) + external_outcomes(con), key=lambda o: o.decided_at
        )
    if not outcomes:
        st.info(
            "No decisions yet. Approve or reject suggestions in the queue — or trade in "
            "the IB portal — and every decision lands here with its forward alpha so "
            "your own hit rate builds over time."
        )
    else:
        card = scorecard(outcomes)
        good_a, n_a = card["approval_hits"]
        good_r, n_r = card["rejection_hits"]
        avg_a = card["avg_approval_alpha"]
        c1, c2, c3, c4 = st.columns(4)
        c1.metric("Decisions", f"{card['total']}", f"{card['too_early']} awaiting verdict")
        c2.metric("Approvals right", f"{good_a}/{n_a}" if n_a else "—")
        c3.metric("Rejections right", f"{good_r}/{n_r}" if n_r else "—")
        c4.metric("Avg approval alpha", f"{avg_a * 100:+.1f}pp" if avg_a is not None else "—")

        table = pd.DataFrame(
            [
                {
                    "decided": o.decided_at.date(),
                    "decision": o.status,
                    "action": o.action,
                    "ticker": o.ticker,
                    "confidence": o.confidence,
                    "entry": o.baseline_price,
                    "now": o.latest_price,
                    "return": o.ticker_ret,
                    BENCHMARK: o.bench_ret,
                    "alpha pp": o.alpha * 100 if o.alpha is not None else None,
                    "verdict": o.verdict,
                }
                for o in reversed(outcomes)
            ]
        )
        st.dataframe(
            table.style.format(
                {
                    "entry": "${:.2f}",
                    "now": "${:.2f}",
                    "return": "{:+.1%}",
                    BENCHMARK: "{:+.1%}",
                    "alpha pp": "{:+.1f}",
                },
                na_rep="—",
            ),
            width="stretch",
            hide_index=True,
        )

        # Sign-normalized (decision_alpha) so up is always a good call, whatever the
        # action/decision combination. Okabe-Ito pair (CVD-safe); the verdict also
        # rides the legend, tooltip, and table — never color alone.
        from moi.report.decisions import decision_alpha

        judged = [o for o in outcomes if o.alpha is not None]
        if judged:
            plot = pd.DataFrame(
                [
                    {
                        "decision": f"{o.decided_at:%y-%m-%d} {o.status[:3]} {o.action} {o.ticker}",
                        "decision alpha (pp)": decision_alpha(o) * 100,
                        "verdict": o.verdict,
                    }
                    for o in judged
                ]
            )
            fig = px.bar(
                plot,
                x="decision",
                y="decision alpha (pp)",
                color="verdict",
                color_discrete_map={
                    "good": "#009E73",
                    "bad": "#D55E00",
                    "wash": "#8C8C8C",
                    "too-early": "#8C8C8C",
                },
                title=f"Decision alpha vs {BENCHMARK} — approvals earn it, rejections dodge it",
            )
            fig.update_layout(xaxis_title=None, legend_title=None)
            st.plotly_chart(fig, width="stretch")

    st.subheader("Suggestions")
    statuses = ["PENDING", "APPROVED", "REJECTED", "SNOOZED", "SUPERSEDED", "EXECUTED"]
    pick = st.multiselect("Status", statuses, default=statuses)
    sug = q(
        """SELECT created_at, week_end, action, ticker, status, decided_at
           FROM suggestions ORDER BY created_at DESC LIMIT 500"""
    )
    st.dataframe(sug[sug["status"].isin(pick)].head(200), width="stretch", hide_index=True)

    st.subheader("Orders")
    st.dataframe(
        q("SELECT * FROM orders ORDER BY created_at DESC LIMIT 200"),
        width="stretch",
        hide_index=True,
    )
