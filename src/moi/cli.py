"""``moi`` command-line interface (typer)."""

from __future__ import annotations

from pathlib import Path

import typer

from moi.config import get_settings
from moi.logging import configure_logging, get_logger

app = typer.Typer(
    name="moi",
    help="my-own-investor — AI-assisted, human-approved IBKR portfolio copilot.",
    no_args_is_help=True,
    add_completion=False,
)
db_app = typer.Typer(help="Database and migrations.", no_args_is_help=True)
ibkr_app = typer.Typer(help="Interactive Brokers connectivity.", no_args_is_help=True)
collect_app = typer.Typer(help="Data collectors.", no_args_is_help=True)
universe_app = typer.Typer(help="Investment universe.", no_args_is_help=True)
features_app = typer.Typer(help="Feature engineering.", no_args_is_help=True)
ml_app = typer.Typer(help="Model training and evaluation.", no_args_is_help=True)
backtest_app = typer.Typer(help="Backtesting.", no_args_is_help=True)
app.add_typer(db_app, name="db")
app.add_typer(ibkr_app, name="ibkr")
app.add_typer(collect_app, name="collect")
app.add_typer(universe_app, name="universe")
app.add_typer(features_app, name="features")
app.add_typer(ml_app, name="ml")
app.add_typer(backtest_app, name="backtest")

log = get_logger(__name__)


@app.callback()
def _root(verbose: bool = typer.Option(False, "--verbose", "-v", help="Debug logging.")) -> None:
    settings = get_settings()
    configure_logging(level="DEBUG" if verbose else settings.log_level, json=settings.log_json)


# --------------------------------------------------------------------------- #
# db
# --------------------------------------------------------------------------- #
@db_app.command("init")
def db_init() -> None:
    """Create the database and apply all migrations."""
    from moi.db import connect

    con = connect()
    version = con.execute("SELECT max(version) FROM schema_version").fetchone()
    v = version[0] if version else 0
    typer.echo(f"Database ready at {get_settings().db_path} (schema v{v}).")


# --------------------------------------------------------------------------- #
# universe
# --------------------------------------------------------------------------- #
@universe_app.command("sync")
def universe_sync() -> None:
    """Load config/universe.yaml into the database."""
    from moi.db import connect
    from moi.universe import sync_universe

    con = connect()
    n = sync_universe(con)
    typer.echo(f"Synced {n} instruments into the universe table.")


@universe_app.command("list")
def universe_list() -> None:
    """Print the current universe."""
    from moi.db import connect

    con = connect()
    rows = con.execute(
        "SELECT ticker, sub_sector, is_benchmark FROM universe WHERE active "
        "ORDER BY is_benchmark, sub_sector, ticker"
    ).fetchall()
    for ticker, sub, bench in rows:
        tag = "benchmark" if bench else (sub or "-")
        typer.echo(f"  {ticker:6}  {tag}")
    typer.echo(f"\n{len(rows)} active instruments.")


# --------------------------------------------------------------------------- #
# ibkr
# --------------------------------------------------------------------------- #
@ibkr_app.command("ping")
def ibkr_ping() -> None:
    """Connect to IB Gateway/TWS, print account summary, disconnect."""
    from moi.ingest.ibkr import ping

    try:
        info = ping()
    except ConnectionError as exc:
        typer.secho(str(exc), fg=typer.colors.RED)
        raise typer.Exit(code=1) from exc

    typer.secho(f"Connected. Account: {info.account}", fg=typer.colors.GREEN)
    typer.echo(f"  Net liquidation: {info.net_liquidation}")
    typer.echo(f"  Total cash:      {info.total_cash}")
    typer.echo(f"  Open positions:  {len(info.positions)}")
    for sym, pos, cost in info.positions:
        typer.echo(f"    {sym:6} qty={pos:>10} avg_cost={cost}")


# --------------------------------------------------------------------------- #
# collect
# --------------------------------------------------------------------------- #
@collect_app.command("prices")
def collect_prices_cmd(
    source: str = typer.Option("yfinance", help="Price source: yfinance | ibkr."),
    years: int | None = typer.Option(None, help="History window; defaults to config."),
    full: bool = typer.Option(
        False, "--full", help="Refetch the whole window (after adding tickers)."
    ),
) -> None:
    """Refresh daily OHLCV (incremental by default; --full for complete backfill)."""
    from moi.db import connect
    from moi.ingest.prices import collect_prices
    from moi.universe import sync_universe

    settings = get_settings()
    con = connect()
    sync_universe(con)  # ensure universe table is current before collecting
    written = collect_prices(
        con, years=years or settings.price_history_years, source=source, full=full
    )
    typer.secho(f"Upserted {written} price rows from {source}.", fg=typer.colors.GREEN)


@collect_app.command("13f")
def collect_13f_cmd() -> None:
    """Fetch whale 13F holdings (config/whales.yaml) with QoQ change status."""
    from moi.db import connect
    from moi.ingest.edgar_13f import collect_13f

    written = collect_13f(connect())
    typer.secho(f"Upserted {written} 13F holding rows.", fg=typer.colors.GREEN)


@collect_app.command("form4")
def collect_form4_cmd(
    per_ticker: int = typer.Option(10, help="Recent Form 4 filings per ticker."),
) -> None:
    """Fetch insider Form 4 transactions for universe tickers."""
    from moi.db import connect
    from moi.ingest.edgar_form4 import collect_form4

    written = collect_form4(connect(), filings_per_ticker=per_ticker)
    typer.secho(f"Upserted {written} insider transaction rows.", fg=typer.colors.GREEN)


@collect_app.command("congress")
def collect_congress_cmd() -> None:
    """Fetch congressional trade disclosures (needs a Quiver/Unusual Whales API key)."""
    from moi.db import connect
    from moi.ingest.congress import collect_congress

    written = collect_congress(connect())
    typer.secho(f"Upserted {written} congress trade rows.", fg=typer.colors.GREEN)


@collect_app.command("polymarket")
def collect_polymarket_cmd() -> None:
    """Fetch Polymarket probability series (config/polymarket.yaml)."""
    from moi.db import connect
    from moi.ingest.polymarket import collect_polymarket

    written = collect_polymarket(connect())
    typer.secho(f"Upserted {written} probability points.", fg=typer.colors.GREEN)


@collect_app.command("news")
def collect_news_cmd() -> None:
    """Fetch news headlines (per-ticker + sector RSS feeds)."""
    from moi.db import connect
    from moi.ingest.news import collect_news

    written = collect_news(connect())
    typer.secho(f"Ingested {written} news items.", fg=typer.colors.GREEN)


@collect_app.command("macro")
def collect_macro_cmd() -> None:
    """Fetch FRED macro series (needs MOI_FRED_API_KEY)."""
    from moi.db import connect
    from moi.ingest.macro import collect_macro

    written = collect_macro(connect())
    typer.secho(f"Upserted {written} macro points.", fg=typer.colors.GREEN)


@collect_app.command("broker")
def collect_broker_cmd() -> None:
    """Snapshot the IBKR account and record trades made outside moi (position diff)."""
    from moi.db import connect
    from moi.ingest.moves import sync_broker_moves

    detected = sync_broker_moves(connect())
    typer.secho(
        f"{detected} external move(s) detected." if detected else "No external moves.",
        fg=typer.colors.GREEN,
    )


_TICKERS_ARGUMENT = typer.Argument(
    None, help="Explicit tickers (default: holdings + top-scored candidates)."
)


@collect_app.command("social")
def collect_social_cmd(
    tickers: list[str] = _TICKERS_ARGUMENT,
    force: bool = typer.Option(False, "--force", help="Ignore the cadence window; re-collect."),
) -> None:
    """Community sentiment via the last30days engine (slow: minutes per ticker)."""
    from moi.db import connect
    from moi.ingest.social import collect_social, engine_install_hint, engine_script

    settings = get_settings().social
    if engine_script(settings.engine_dir) is None:
        typer.secho(engine_install_hint(settings.engine_dir), fg=typer.colors.RED)
        raise typer.Exit(1)
    written = collect_social(
        connect(), tickers=[t.upper() for t in tickers] if tickers else None, force=force
    )
    typer.secho(f"Stored {written} community/social items.", fg=typer.colors.GREEN)


@collect_app.command("all")
def collect_all_cmd() -> None:
    """Run every collector in sequence (daily job). Failures don't abort the run."""
    import duckdb

    from moi.db import connect
    from moi.ingest.runner import collect_in_turns
    from moi.report.digest import send_daily
    from moi.schedule import health

    # Scheduled job: wait out a dashboard-launched run instead of dying on the lock, and
    # let go of the database between steps so the hourly trading run is never shut out.
    # Busy even after the wait is worth a word at once: there is no retry until tomorrow.
    with health.watched("collect", ignore=(duckdb.IOException,), busy_threshold=1):
        results = collect_in_turns(lambda: connect(wait_lock_seconds=900))
        con = connect(wait_lock_seconds=900)
    health.beat("collect")
    typer.echo("\ncollect all — summary")
    failed = False
    for name, outcome in results:
        color = typer.colors.GREEN if outcome.startswith("ok") else typer.colors.RED
        if not outcome.startswith("ok"):
            failed = True
        typer.secho(f"  {name:12} {outcome}", fg=color)
    # One bad day of a free data source is normal; two in a row is worth a message.
    health.report_many(
        {f"collect.{name}": (not outcome.startswith("ok"), outcome) for name, outcome in results},
        group="daily collection",
        threshold=2,
    )
    try:
        if send_daily(con):
            typer.echo("  daily digest sent")
        health.report("daily digest", failed=False)
    except Exception as exc:  # the digest must never fail the collection
        typer.secho(f"  daily digest failed: {type(exc).__name__}", fg=typer.colors.YELLOW)
        health.report("daily digest", failed=True, detail=f"{type(exc).__name__}: {exc}")
    if failed:
        raise typer.Exit(code=1)


# --------------------------------------------------------------------------- #
# status
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# features / ml / backtest
# --------------------------------------------------------------------------- #
@features_app.command("build")
def features_build() -> None:
    """Compute all weekly features (momentum, whales, market) into the feature store."""
    from moi.db import connect
    from moi.features.store import build_features

    written = build_features(connect())
    typer.secho(f"Upserted {written} feature values.", fg=typer.colors.GREEN)


@ml_app.command("train")
def ml_train() -> None:
    """Evaluate the composite scorer and the LightGBM challenger; print IC metrics."""
    from moi.db import connect
    from moi.ml.composite import evaluate_composite
    from moi.ml.ranker import train_walkforward

    con = connect()
    _, comp_metrics = evaluate_composite(con)
    typer.echo("composite (production scorer):")
    for k, v in comp_metrics.items():
        typer.echo(f"  {k:22} {v:.4f}")

    result = train_walkforward(con)
    typer.echo("lightgbm challenger (walk-forward, out-of-sample):")
    for k, v in result.metrics.items():
        typer.echo(f"  {k:22} {v:.4f}")
    if result.metrics["rank_ic_mean"] > comp_metrics["rank_ic_mean"]:
        typer.secho("challenger beats composite — consider promotion", fg=typer.colors.YELLOW)
    else:
        typer.echo("composite remains the production scorer")


@ml_app.command("scores")
def ml_scores() -> None:
    """Print the latest weekly candidate ranking from the production scorer."""
    from moi.db import connect
    from moi.ml.composite import latest_scores

    ranked = latest_scores(connect())
    week = ranked["week_end"].iloc[0].date() if len(ranked) else "?"
    typer.echo(f"composite ranking for week ending {week}:")
    for i, row in ranked.iterrows():
        typer.echo(f"  {i + 1:>2}. {row.ticker:6} score={row.score:.3f}")


@ml_app.command("portfolio")
def ml_portfolio(
    top_n: int = typer.Option(12, help="Max positions."),
    max_sector_share: float = typer.Option(0.30, help="Max share of book per sub-sector."),
) -> None:
    """Print the current target portfolio (scores + sector caps + regime scaling)."""
    from moi.db import connect
    from moi.ml.portfolio import build_portfolio

    p = build_portfolio(connect(), top_n=top_n, max_sector_share=max_sector_share)
    typer.echo(
        f"target portfolio for week ending {p.week_end.date()} "
        f"(regime: {p.regime.name}, gross {p.regime.gross:.0%}):"
    )
    for pos in p.positions:
        typer.echo(f"  {pos.ticker:6} {pos.weight:6.1%}  {pos.sub_sector:28} score={pos.score:.3f}")
    typer.echo(f"  {'CASH':6} {p.cash_weight:6.1%}")


@backtest_app.command("run")
def backtest_run(
    scorer: str = typer.Option("composite", help="Scorer: composite | lgbm."),
    top_n: int = typer.Option(12, help="Positions held."),
    rebalance_weeks: int = typer.Option(4, help="Weeks between rebalances."),
    cost_bps: float = typer.Option(15.0, help="Per-side cost in basis points."),
    lag_weeks: int = typer.Option(
        0, help="Score→trade delay in weeks (1 stress-tests the report→Monday lag)."
    ),
) -> None:
    """End-to-end: scores → cost-aware backtest vs baselines → report in docs/backtests/."""
    from datetime import date as _date

    import pandas as pd

    from moi.backtest.engine import BacktestConfig, gate_passed, render_report, run_backtest
    from moi.config import ROOT
    from moi.db import connect

    con = connect()
    if scorer == "lgbm":
        from moi.ml.ranker import train_walkforward

        wf = train_walkforward(con)
        predictions, model_metrics, importances = wf.predictions, wf.metrics, wf.importances
    else:
        from moi.ml.composite import COMPOSITE_SPEC, evaluate_composite

        predictions, model_metrics = evaluate_composite(con)
        predictions = predictions.dropna(subset=["label"])
        importances = pd.Series({feat: abs(sign) for feat, sign in COMPOSITE_SPEC})

    cfg = BacktestConfig(
        top_n=top_n,
        rebalance_weeks=rebalance_weeks,
        cost_bps_per_side=cost_bps,
        lag_weeks=lag_weeks,
    )
    result = run_backtest(con, predictions, cfg)

    report = render_report(result, model_metrics, importances)
    out_dir = ROOT / "docs" / "backtests" / _date.today().isoformat()
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"report-{result.run_id}.md"
    out_path.write_text(report)

    strat, ew = result.metrics["strategy"], result.metrics["equal_weight_universe"]
    typer.echo(
        f"strategy: ann {strat['ann_return']:+.1%}, sharpe {strat['sharpe']:.2f}, "
        f"maxDD {strat['max_drawdown']:.1%}"
    )
    typer.echo(f"eq-weight: ann {ew['ann_return']:+.1%}, sharpe {ew['sharpe']:.2f}")
    if gate_passed(result.metrics):
        typer.secho(f"GATE PASSED — report: {out_path}", fg=typer.colors.GREEN)
    else:
        typer.secho(f"GATE NOT PASSED — report: {out_path}", fg=typer.colors.RED)
        raise typer.Exit(code=2)


@backtest_app.command("policy")
def backtest_policy(
    years: int = typer.Option(
        11, help="Years of ETF history to fetch for the run (0 = use stored prices only)."
    ),
) -> None:
    """Replay the account rules (core rotation, theme gate, caps, drawdown ladder) on ETFs."""
    from datetime import date as _date
    from datetime import timedelta

    import pandas as pd

    from moi.backtest.policy import MARKET, metrics, render_report, run_report
    from moi.config import ROOT
    from moi.runlog import new_run_id
    from moi.universe import load_universe

    etfs = [i for i in load_universe() if i.tradable_etf]
    core = [i.ticker for i in etfs if i.etf_role == "core"]
    cash = next((i.ticker for i in etfs if i.etf_role == "cash"), None)
    theme = next((i.ticker for i in etfs if i.etf_role == "theme"), None)
    if not core or not cash or not theme:
        typer.secho("universe.yaml needs core, cash and theme ETFs.", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    tickers = sorted({*core, cash, theme, MARKET})
    if years > 0:
        # Fetched for this run only; nothing is stored. A year of warm-up comes first.
        from moi.ingest.prices import fetch_yfinance

        today = _date.today()
        rows, failed = fetch_yfinance(tickers, today - timedelta(days=365 * (years + 1)), today)
        if failed:
            typer.secho(f"No history for: {', '.join(failed)}", fg=typer.colors.YELLOW)
        frame = pd.DataFrame(
            [(r.date, r.ticker, r.adj_close or r.close) for r in rows],
            columns=["date", "ticker", "px"],
        )
    else:
        from moi.db import connect

        marks = ", ".join("?" for _ in tickers)
        frame = (
            connect()
            .execute(
                f"SELECT date, ticker, coalesce(adj_close, close) AS px FROM prices_daily "
                f"WHERE ticker IN ({marks})",
                tickers,
            )
            .df()
        )
    frame["date"] = pd.to_datetime(frame["date"])
    prices = frame.pivot_table(index="date", columns="ticker", values="px").sort_index()
    prices = prices[prices[MARKET].notna()] if MARKET in prices.columns else prices
    start = prices.index[0] + pd.Timedelta(days=365)
    report = run_report(prices, core=core, cash=cash, theme=theme, start=start.date())

    out_dir = ROOT / "docs" / "backtests" / _date.today().isoformat()
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"policy-{new_run_id()}.md"
    out_path.write_text(render_report(report))
    for run in report.runs:
        m = metrics(run.nav)
        typer.echo(
            f"{run.label:22} {m['cagr']:+.1%}/yr  worst drawdown {m['max_drawdown']:+.1%}  "
            f"worst 12-month {m['worst_12m_drawdown']:+.1%}"
        )
    typer.secho(f"Report: {out_path}", fg=typer.colors.GREEN)


# --------------------------------------------------------------------------- #
# approval / execution
# --------------------------------------------------------------------------- #
@app.command("approve")
def approve(suggestion_id: str) -> None:
    """Approve a pending suggestion (makes it executable)."""
    from moi.db import connect
    from moi.execute.queue import decide

    ok = decide(connect(), suggestion_id, "APPROVED")
    typer.secho(
        "Approved." if ok else "Not found or not pending.",
        fg=typer.colors.GREEN if ok else typer.colors.RED,
    )


@app.command("reject")
def reject(suggestion_id: str) -> None:
    """Reject a pending suggestion."""
    from moi.db import connect
    from moi.execute.queue import decide

    ok = decide(connect(), suggestion_id, "REJECTED")
    typer.secho(
        "Rejected." if ok else "Not found or not pending.",
        fg=typer.colors.GREEN if ok else typer.colors.RED,
    )


@app.command("kill")
def kill(state: str = typer.Argument(..., help="on | off")) -> None:
    """Set the kill switch. 'on' blocks all order placement immediately.

    Always writes the data/KILL file sentinel (works even while another process
    holds the database lock); the DB flag is updated best-effort.
    """
    import duckdb as _duckdb

    from moi.execute.executor import set_kill_file, set_kill_switch

    if state not in ("on", "off"):
        typer.secho("state must be 'on' or 'off'", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    on = state == "on"
    set_kill_file(on)  # takes effect immediately, no lock needed
    try:
        from moi.db import connect

        set_kill_switch(connect(), on)
    except _duckdb.Error:
        typer.secho(
            "database is locked — file sentinel set; DB flag will sync on next write",
            fg=typer.colors.YELLOW,
        )
    typer.secho(
        f"Kill switch {state.upper()}.",
        fg=typer.colors.RED if on else typer.colors.GREEN,
    )


@app.command("unlock")
def unlock() -> None:
    """Open the timed live-execution window (prompts for MOI_TRADING_UNLOCK_KEY)."""
    from moi.execute.executor import SafetyError, unlock_trading

    key = typer.prompt("Unlock key", hide_input=True)
    try:
        until = unlock_trading(key)
    except SafetyError as exc:
        typer.secho(f"REFUSED: {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=1) from exc
    typer.secho(
        f"Trading unlocked until {until:%H:%M} — `moi lock` closes it early.",
        fg=typer.colors.YELLOW,
    )


@app.command("lock")
def lock_cmd() -> None:
    """Close the live-execution window immediately."""
    from moi.execute.executor import lock_trading

    lock_trading()
    typer.secho("Trading locked.", fg=typer.colors.GREEN)


@app.command("arm")
def arm_cmd() -> None:
    """Arm the approved suggestions so the scheduled job may send them unattended."""
    from moi.config import get_settings
    from moi.db import connect
    from moi.execute.arming import arm, armable
    from moi.execute.executor import SafetyError

    con = connect()
    batch = armable(con)
    if not batch:
        typer.echo("Nothing approved to arm.")
        raise typer.Exit(code=1)
    for _sid, ticker, action, tw in batch:
        typer.echo(f"  {action:5} {ticker:6}" + (f" → {tw:.1%}" if tw is not None else ""))
    key = None
    if get_settings().trading_unlock_key:
        key = typer.prompt("Unlock key", hide_input=True)
    try:
        armed = arm(con, key)
    except SafetyError as exc:
        typer.secho(f"REFUSED: {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=1) from exc
    typer.secho(
        f"Armed {len(armed.ids)} order(s) until {armed.expires_at:%a %d %b %H:%M}. They go "
        "out after the next US market open — `moi disarm` withdraws them.",
        fg=typer.colors.YELLOW,
    )


@app.command("disarm")
def disarm_cmd() -> None:
    """Withdraw the armed batch (orders already sent are not affected)."""
    from moi.execute.arming import disarm

    disarm()
    typer.secho("Disarmed.", fg=typer.colors.GREEN)


@app.command("standing")
def standing_cmd(
    state: str = typer.Argument("status", help="on | off | status"),
) -> None:
    """The standing approval for stops: sell a position past its stop without waiting
    for the weekly sitting, and keep a wider stop order resting at the broker.

    `on` asks for the unlock key (when one is configured) after showing what it will do
    right away. `off` withdraws it and cancels the stop orders at the broker.
    """
    from moi.config import get_settings
    from moi.db import connect
    from moi.execute import backstop
    from moi.execute.executor import SafetyError, kill_switch_on
    from moi.execute.standing import grant, open_stop_ids, revoke, standing
    from moi.risk.engine import assess
    from moi.risk.policy import get_policy

    if state not in ("on", "off", "status"):
        typer.secho("state must be 'on', 'off' or 'status'", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    con = connect()
    policy = get_policy()
    settings = get_settings()

    def show() -> None:
        report = assess(con, policy)
        held = {
            str(t): float(q)
            for t, q in con.execute(
                "SELECT ticker, quantity FROM portfolio_snapshots "
                "WHERE taken_at = (SELECT max(taken_at) FROM portfolio_snapshots)"
            ).fetchall()
        }
        granted = standing()
        typer.secho(
            "Standing approval: "
            + (f"ON since {granted.granted_at:%a %d %b %Y %H:%M}" if granted else "off"),
            fg=typer.colors.YELLOW if granted else typer.colors.CYAN,
        )
        if settings.ibkr.readonly:
            typer.echo("  Order placement is switched off (MOI_IBKR__READONLY): nothing is sent.")
        if kill_switch_on(con):
            typer.secho("  The kill switch is ON: nothing is sent.", fg=typer.colors.RED)
        typer.echo(
            f"  Rule stop {policy.exit.trailing_stop:.0%} below the highest close since entry "
            "(checked daily, sold at the next US open)."
        )
        typer.echo(
            f"  Broker backstop {policy.exit.broker_stop:.0%} below the high (a trailing stop "
            "order resting at the broker)."
            if policy.exit.broker_stop
            else "  Broker backstop: off (exit.broker_stop in config/risk.yaml)."
        )
        past = report.forced_exits
        typer.echo(f"  Past the rule stop now: {len(past)}")
        for ticker, reason in past.items():
            typer.echo(f"    SELL {ticker:6} {reason}")
        queued = open_stop_ids(con)
        if queued:
            typer.echo(f"  Stop exits queued and approved: {len(queued)}")
        resting = backstop.resting(con)
        typer.echo(f"  Stop orders at the broker (as journaled): {len(resting)}")
        for ticker, qty, price, pct, at in resting:
            typer.echo(
                f"    {ticker:6} {qty:g} shares, placed {at:%d %b} at {price:,.2f}, "
                f"trails {pct:.0%}"
            )
        plans = backstop.plan_backstops(con, held, report, policy)
        have = {r[0] for r in resting}
        todo = [p for p in plans if p.ticker not in have]
        if todo:
            typer.echo("  Stop orders it would place (from the last account reading):")
            for p in todo:
                typer.echo(
                    f"    {p.ticker:6} {p.quantity} shares if it falls to {p.stop_price:,.2f}"
                )

    if state == "status":
        show()
        return
    if state == "off":
        revoke()
        typer.secho("Standing approval withdrawn.", fg=typer.colors.GREEN)
        try:
            for line in backstop.maintain(con):
                typer.echo(f"  {line}")
        except (SafetyError, ConnectionError) as exc:
            left = len(backstop.resting(con))
            if left:
                typer.secho(
                    f"  {left} stop order(s) are still at the broker ({exc}). The hourly job "
                    "cancels them once TWS is up, or cancel them in TWS.",
                    fg=typer.colors.YELLOW,
                )
        return

    show()
    typer.echo("")
    typer.secho(
        "Turning this on lets moi sell every position listed as past its stop at the next "
        "US market open, and any later one the day after it closes past its stop, without "
        "asking you again. It never buys.",
        fg=typer.colors.YELLOW,
    )
    if not typer.confirm("Give the standing approval?", default=False):
        raise typer.Exit(code=1)
    key = typer.prompt("Unlock key", hide_input=True) if settings.trading_unlock_key else None
    try:
        grant(key)
    except SafetyError as exc:
        typer.secho(f"REFUSED: {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=1) from exc
    typer.secho(
        "Standing approval ON. `moi standing off` withdraws it; `moi kill on` stops everything.",
        fg=typer.colors.YELLOW,
    )


@app.command("execute")
def execute(
    yes: bool = typer.Option(False, "--yes", help="Skip the live-account confirmation prompt."),
    armed: bool = typer.Option(
        False,
        "--armed",
        help="Scheduled, unattended run: send only the armed batch, only in US market hours.",
    ),
) -> None:
    """Place orders for APPROVED suggestions (paper account only unless allow_live).

    On a non-paper account the full batch (orders + total dollars) is shown and must
    be confirmed interactively before anything is sent, unless --yes is passed.
    With --armed nothing is asked: the batch was confirmed when it was armed.
    """
    from moi.db import connect
    from moi.execute.executor import PlannedOrder, SafetyError, execute_approved

    if armed:
        from datetime import datetime

        import duckdb

        from moi.report.notify import flush_outbox
        from moi.schedule import health
        from moi.schedule.launchd import rotate_logs
        from moi.schedule.trade import (
            COLLECT_OVERDUE,
            FIRST_ORDER,
            LAST_ORDER,
            closed_because,
            market_phase,
            run_armed,
        )

        # The hourly run is also the routine's caretaker: it retries undelivered
        # messages, keeps the logs small, and notices a daily collection that stopped.
        flush_outbox()
        rotate_logs()
        health.check_overdue({"collect": COLLECT_OVERDUE})
        phase = market_phase()
        if phase != "open":
            # For a run started by hand, which would otherwise end without a word. In the
            # hourly job's log the timed line also shows that the job ran (the machine
            # was awake).
            typer.echo(
                f"{datetime.now():%Y-%m-%d %H:%M} {closed_because()}: armed orders go out "
                f"on trading days, {FIRST_ORDER:%H:%M} to {LAST_ORDER:%H:%M} New York time"
            )
        if phase == "closed":
            return  # every hour, all week: stay off the database outside the session
        try:
            with health.watched("trading job", ignore=(duckdb.IOException,), busy_threshold=3):
                for line in run_armed(connect(wait_lock_seconds=600)):
                    typer.echo(f"  {line}")
        except duckdb.IOException:
            typer.echo("database busy — the next hourly run will try again")
        return

    def confirm(account: str, plans: list[PlannedOrder]) -> bool:
        total = sum(p.est_value for p in plans)
        live = not account.startswith("DU")
        typer.secho(
            f"about to submit {len(plans)} order(s) on account {account}"
            + (" (LIVE MONEY)" if live else " (paper)"),
            fg=typer.colors.RED if live else typer.colors.CYAN,
            bold=live,
        )
        for p in plans:
            typer.echo(
                f"  {p.side:4} {p.quantity:>5} {p.ticker:6} limit {p.limit_price}"
                f"  ≈ ${p.est_value:,.0f}"
            )
        typer.echo(f"  total ≈ ${total:,.0f}")
        if not live or yes:
            return True
        return bool(typer.confirm("Submit these LIVE orders?", default=False))

    try:
        results = execute_approved(connect(), confirm=confirm)
    except (SafetyError, ConnectionError) as exc:
        typer.secho(f"BLOCKED: {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=1) from exc
    for line in results:
        color = typer.colors.GREEN if line.startswith("SUBMITTED") else typer.colors.YELLOW
        typer.secho(f"  {line}", fg=color)


@app.command("dashboard")
def dashboard(
    host: str = typer.Option(
        "127.0.0.1",
        "--host",
        help="Address to serve on. The default is this machine only: the dashboard has "
        "no login and can approve suggestions.",
    ),
    headless: bool = typer.Option(
        False, "--headless", help="Do not open a browser (for the always-on service)."
    ),
) -> None:
    """Launch the Streamlit dashboard (this machine only, unless --host says otherwise)."""
    import subprocess
    import sys

    from moi.config import ROOT, get_settings

    if host not in ("127.0.0.1", "localhost", "::1"):
        typer.secho(
            f"Serving on {host}: anyone who can reach this address can read the account "
            "and approve suggestions.",
            fg=typer.colors.YELLOW,
        )
    command = [
        sys.executable,
        "-m",
        "streamlit",
        "run",
        str(ROOT / "dashboard" / "app.py"),
        "--server.address",
        host,
        "--server.port",
        str(get_settings().dashboard_port),
    ]
    if headless:
        command += ["--server.headless", "true", "--browser.gatherUsageStats", "false"]
    subprocess.run(command, check=False)


# --------------------------------------------------------------------------- #
# notifications
# --------------------------------------------------------------------------- #
notify_app = typer.Typer(help="Telegram notifications.")
app.add_typer(notify_app, name="notify")


@notify_app.command("test")
def notify_test() -> None:
    """Send a test message to the configured Telegram chat."""
    from moi.report import telegram

    if not telegram.configured():
        typer.secho(
            "Telegram is not configured: set MOI_TELEGRAM_BOT_TOKEN and "
            "MOI_TELEGRAM_CHAT_ID in .env.",
            fg=typer.colors.YELLOW,
        )
        raise typer.Exit(code=1)
    try:
        telegram.send_message("✅ moi is connected. Alerts and digests will arrive here.")
    except RuntimeError as exc:
        typer.secho(str(exc), fg=typer.colors.RED)
        raise typer.Exit(code=1) from exc
    typer.secho("Sent. Check the chat.", fg=typer.colors.GREEN)


@notify_app.command("digest")
def notify_digest(
    send_it: bool = typer.Option(
        False, "--send", help="Send it now (also when today's digest already went out)."
    ),
) -> None:
    """Show the daily digest; --send delivers it."""
    from moi.db import connect
    from moi.report.digest import compose_daily, send_daily

    if send_it:
        send_daily(connect(), force=True)
        typer.secho("Digest sent.", fg=typer.colors.GREEN)
        return
    typer.echo(compose_daily(connect(read_only=True)))


# --------------------------------------------------------------------------- #
# schedule
# --------------------------------------------------------------------------- #
schedule_app = typer.Typer(help="The weekly routine's scheduled jobs (macOS launchd).")
app.add_typer(schedule_app, name="schedule")


@schedule_app.command("install")
def schedule_install(
    dashboard: bool = typer.Option(
        True, "--dashboard/--no-dashboard", help="Also keep the dashboard running."
    ),
) -> None:
    """Install or refresh the jobs: daily collection, weekly report, armed orders."""
    from moi.schedule import launchd

    try:
        labels = launchd.install(dashboard=dashboard)
    except RuntimeError as exc:
        typer.secho(str(exc), fg=typer.colors.RED)
        raise typer.Exit(code=1) from exc
    for label in labels:
        typer.secho(f"  loaded {label}", fg=typer.colors.GREEN)


@schedule_app.command("status")
def schedule_status() -> None:
    """Show which jobs are installed and how their last run ended."""
    from moi.schedule import launchd

    try:
        rows = launchd.status()
    except RuntimeError as exc:
        typer.secho(str(exc), fg=typer.colors.RED)
        raise typer.Exit(code=1) from exc
    for label, loaded, detail in rows:
        typer.secho(
            f"  {label:20} {detail}", fg=typer.colors.GREEN if loaded else typer.colors.YELLOW
        )


@schedule_app.command("remove")
def schedule_remove() -> None:
    """Unload and delete every moi job."""
    from moi.schedule import launchd

    try:
        labels = launchd.remove()
    except RuntimeError as exc:
        typer.secho(str(exc), fg=typer.colors.RED)
        raise typer.Exit(code=1) from exc
    for label in labels:
        typer.echo(f"  removed {label}")


# --------------------------------------------------------------------------- #
# weekly / watch
# --------------------------------------------------------------------------- #
@app.command("run")
def run_all(
    no_llm: bool = typer.Option(False, "--no-llm", help="Numbers-only report (skip agents)."),
    top_n: int = typer.Option(12, help="Max positions in the target portfolio."),
) -> None:
    """One-shot pipeline: collect all data → weekly report → urgent triggers → queue."""
    from moi.db import connect, scalar
    from moi.orchestrator.watch import run_watch
    from moi.report.weekly import run_weekly

    con = connect(wait_lock_seconds=300)
    typer.secho("1/3 collecting data + building report…", fg=typer.colors.CYAN)
    path = run_weekly(con, with_llm=not no_llm, top_n=top_n, collect=True)
    typer.secho(f"    report: {path}", fg=typer.colors.GREEN)

    typer.secho("2/3 checking urgent triggers…", fg=typer.colors.CYAN)
    alerts = run_watch(con)
    if alerts:
        for a in alerts:
            typer.secho(f"    [{a.kind}] {a.message}", fg=typer.colors.YELLOW)
    else:
        typer.echo("    no urgent alerts")

    pending = scalar(con, "SELECT count(*) FROM suggestions WHERE status = 'PENDING'")
    typer.secho("3/3 done.", fg=typer.colors.CYAN)
    typer.secho(
        f"    {pending} suggestions pending — review in `moi dashboard` (Approval queue).",
        fg=typer.colors.GREEN,
    )


@app.command("weekly")
def weekly(
    no_llm: bool = typer.Option(False, "--no-llm", help="Numbers-only report (skip agents)."),
    no_desk: bool = typer.Option(
        False, "--no-desk", help="Rules' plan with the commentary agents, no desk agent."
    ),
    top_n: int = typer.Option(12, help="Max positions in the target portfolio."),
    collect: bool = typer.Option(False, "--collect", help="Run all collectors first."),
    auto: bool = typer.Option(
        False,
        "--auto",
        help="Scheduled run: build this week's report once, waiting for the broker login.",
    ),
    early: bool = typer.Option(
        False,
        "--early",
        help="Sit down early, this once: the report already built stands in for the coming "
        "sitting day, so the scheduled routine does not rebuild it (and void approvals).",
    ),
) -> None:
    """Run the full weekly pipeline: [collect →] brief → desk → rules → suggestions → report."""
    from moi.db import connect
    from moi.desk.flow import build_week

    if early:
        from moi.schedule import sitting

        con = connect(wait_lock_seconds=60)
        try:
            day = sitting.hold_early(con)
            ready_at = sitting._since(con, sitting.READY_KEY)
            announced = sitting._since(con, sitting.ANNOUNCED_KEY)
            if ready_at is not None and (announced is None or announced < ready_at):
                sitting.announce(con)
        except ValueError as exc:
            typer.secho(str(exc), fg=typer.colors.RED)
            raise typer.Exit(1) from exc
        finally:
            con.close()
        typer.secho(
            f"The report already built stands in for {day:%A %-d %B}: the routine will not "
            "rebuild it that day. The week after runs as usual.",
            fg=typer.colors.GREEN,
        )
        return

    if auto:
        import duckdb

        from moi.schedule import health
        from moi.schedule.sitting import run_sitting

        try:
            with health.watched("weekly report", ignore=(duckdb.IOException,), busy_threshold=3):
                outcome = run_sitting(lambda: connect(wait_lock_seconds=900), with_llm=not no_llm)
        except duckdb.IOException:
            typer.echo("database busy — the next hourly run will try again")
            return
        typer.echo(f"weekly sitting: {outcome}")
        return

    if collect:
        from moi.ingest.runner import collect_everything

        con = connect(wait_lock_seconds=900)
        try:
            for name, outcome in collect_everything(con):
                typer.echo(f"  {name:12s} {outcome}")
        finally:
            con.close()
    path = build_week(
        lambda: connect(wait_lock_seconds=900),
        with_llm=not no_llm,
        top_n=top_n,
        use_desk=False if (no_desk or no_llm) else None,
    )
    typer.secho(f"Weekly report written: {path}", fg=typer.colors.GREEN)


desk_app = typer.Typer(
    help="The weekly desk: the agent that studies the week and writes the plan.",
    no_args_is_help=True,
)
app.add_typer(desk_app, name="desk")


def _desk_folder(folder: Path | None) -> Path:
    from moi.desk import DESK_DIR
    from moi.desk.book import BRIEF_JSON

    if folder is not None:
        return folder
    if (Path.cwd() / BRIEF_JSON).exists():
        return Path.cwd()
    weeks = sorted(p for p in DESK_DIR.glob("*-W*") if (p / BRIEF_JSON).exists())
    if not weeks:
        typer.secho("No prepared week: run `moi desk prepare`.", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    return weeks[-1]


@desk_app.command("prepare")
def desk_prepare(top_n: int = typer.Option(12, help="Max positions for the rules' plan.")) -> None:
    """Read the broker, plan the rules' week and write the desk's brief."""
    from moi.db import connect
    from moi.desk.flow import prepare
    from moi.schedule.sitting import BrokerUnavailable

    con = connect(wait_lock_seconds=900)
    try:
        folder = prepare(con, top_n=top_n, require_broker=True)
    except BrokerUnavailable as exc:
        typer.secho(f"{exc}: is TWS logged in?", fg=typer.colors.RED)
        raise typer.Exit(code=1) from exc
    finally:
        con.close()
    typer.echo(f"week folder: {folder}")
    typer.echo(f"brief:       {folder / 'brief.md'}")


@desk_app.command("sql")
def desk_sql(
    query: str = typer.Argument(..., help="One SELECT statement."),
    max_rows: int = typer.Option(200, help="Rows to print at most."),
) -> None:
    """Run one read-only SELECT against the database and print the rows."""
    from moi.desk.sql import QueryRefused, run_select

    try:
        df = run_select(query, max_rows=max_rows)
    except QueryRefused as exc:
        typer.secho(f"REFUSED: {exc}", fg=typer.colors.RED)
        raise typer.Exit(code=1) from exc
    typer.echo(df.to_string(index=False) if not df.empty else "(no rows)")


@desk_app.command("check")
def desk_check(
    folder: Path | None = typer.Argument(None, help="Week folder (default: the latest)."),
) -> None:
    """Validate proposals.json against the brief: format, tickers, coverage."""
    from moi.desk.book import BriefContract, DeskError, check_against, load_book

    folder = _desk_folder(folder)
    try:
        book = load_book(folder)
    except DeskError as exc:
        typer.secho(str(exc), fg=typer.colors.RED)
        raise typer.Exit(code=1) from exc
    problems = check_against(book, BriefContract.load(folder))
    if problems:
        typer.secho("proposals.json disagrees with the brief:", fg=typer.colors.RED)
        for p in problems:
            typer.echo(f"- {p}")
        raise typer.Exit(code=1)
    total = sum(e.target_weight for e in book.entries)
    typer.secho(
        f"OK: {len(book.entries)} positions, {total:.1%} of the account allocated.",
        fg=typer.colors.GREEN,
    )


@desk_app.command("submit")
def desk_submit(
    folder: Path | None = typer.Argument(None, help="Week folder (default: the latest)."),
) -> None:
    """Run the desk's plan through the rules, queue it and write the report."""
    from moi.db import connect
    from moi.desk.flow import usable_book
    from moi.report.weekly import run_weekly

    folder = _desk_folder(folder)
    book, note = usable_book(folder)
    if book is None:
        typer.secho(f"NOT submitted: {note}", fg=typer.colors.RED)
        raise typer.Exit(code=1)
    con = connect(wait_lock_seconds=900)
    try:
        path = run_weekly(con, require_broker=True, desk=book, desk_note=note)
        queued = con.execute("SELECT count(*) FROM suggestions WHERE status = 'PENDING'").fetchone()
    finally:
        con.close()
    typer.secho(f"Report: {path}", fg=typer.colors.GREEN)
    typer.echo(f"{queued[0] if queued else 0} suggestion(s) waiting for your approval.")


@desk_app.command("run")
def desk_run() -> None:
    """Headless: prepare, let the desk agent work, submit. What the Sunday job does."""
    from moi.db import connect
    from moi.desk.flow import build_week

    path = build_week(lambda: connect(wait_lock_seconds=900), require_broker=True, use_desk=True)
    typer.secho(f"Weekly report written: {path}", fg=typer.colors.GREEN)


@app.command("orders")
def orders_cmd(
    sync: bool = typer.Option(False, "--sync", help="Reconcile fills with IBKR (needs gateway)."),
    resolve: str | None = typer.Option(
        None,
        "--resolve",
        metavar="ORDER_ID",
        help="Settle an order TWS has no record of (check TWS first).",
    ),
    outcome: str = typer.Option(
        "cancelled",
        "--as",
        help="With --resolve: cancelled, filled, or unsent (it never reached the broker; "
        "send its approved suggestion again).",
    ),
) -> None:
    """List recent orders; --sync updates their status from the broker."""
    from moi.db import connect

    con = connect()
    if resolve:
        from moi.execute.executor import SafetyError, resolve_order

        try:
            typer.secho(resolve_order(con, resolve, outcome), fg=typer.colors.GREEN)
        except SafetyError as exc:
            typer.secho(f"REFUSED: {exc}", fg=typer.colors.RED)
            raise typer.Exit(code=1) from exc
        return
    if sync:
        from moi.execute.executor import sync_fills

        try:
            for line in sync_fills(con):
                typer.echo(f"  {line}")
        except ConnectionError as exc:
            typer.secho(str(exc), fg=typer.colors.RED)
            raise typer.Exit(code=1) from exc
    rows = con.execute(
        """SELECT created_at, ticker, side, quantity, limit_price, status, fill_price, order_id
           FROM orders ORDER BY created_at DESC LIMIT 20"""
    ).fetchall()
    for created, ticker, side, qty, lim, st, fill, oid in rows:
        open_id = f"  id={oid}" if st in ("submitted", "unknown") else ""
        typer.echo(f"  {created} {side:4} {qty:>6} {ticker:6} lim={lim} {st} fill={fill}{open_id}")
    if not rows:
        typer.echo("No orders journaled yet.")


@app.command("watch")
def watch() -> None:
    """Check urgent triggers (big moves, fresh whale filings, data quality)."""
    from moi.db import connect
    from moi.orchestrator.watch import run_watch

    alerts = run_watch(connect())
    if alerts:
        for a in alerts:
            typer.secho(f"  [{a.kind}] {a.message}", fg=typer.colors.YELLOW)
        raise typer.Exit(code=1)
    typer.secho("No urgent alerts.", fg=typer.colors.GREEN)


@app.command("risk")
def risk_cmd(
    refresh: bool = typer.Option(
        False, "--refresh", help="Take a fresh broker snapshot first (needs TWS)."
    ),
) -> None:
    """Risk status: drawdown, look-through concentration, stops, and the jump-in gate."""
    from moi.db import connect
    from moi.risk.engine import assess, render

    con = connect()
    if refresh:
        from moi.ingest.moves import sync_broker_moves

        sync_broker_moves(con)
    report = assess(con)
    when = f"{report.snapshot_at:%Y-%m-%d %H:%M}" if report.snapshot_at else "never"
    typer.secho(f"Risk status (account snapshot: {when})", bold=True)
    typer.echo(render(report))
    if report.positions:
        typer.echo("\nPositions (weight, from high since entry):")
        for p in report.positions:
            drop = f"{p.from_high:+.0%}" if p.from_high is not None else "n/a"
            flags = " ".join(f for f, on in (("STOP", p.stop_hit), ("OVERSIZE", p.over_cap)) if on)
            kind = "stock" if p.in_universe else "other"
            color = typer.colors.RED if flags else None
            typer.secho(f"  {p.ticker:6} {p.weight:6.1%}  {drop:>5}  {kind:5} {flags}", fg=color)
    if report.breaches:
        raise typer.Exit(code=1)


@app.command("swan")
def swan_cmd(
    extract: bool = typer.Option(False, "--extract", help="Label new stories first."),
    backfill: bool = typer.Option(
        False, "--backfill", help="Label EVERY unlabelled story (minutes; a few cents)."
    ),
    study: bool = typer.Option(
        False, "--study", help="Score every edge of the driver map against what happened next."
    ),
    history: int = typer.Option(
        0, "--history", help="Fill in this many past weeks of states (marked backfilled)."
    ),
    horizon: int = typer.Option(8, "--horizon", help="Study horizon in weeks."),
) -> None:
    """White Swan: what is moving each category (drivers, news signals, market sensors)."""
    from moi.db import connect
    from moi.swan.state import SwanData, assess_swan, log_states, render_swan

    if backfill:
        from moi.swan.extract import backfill as run_backfill

        typer.echo(f"Labelled {run_backfill()} stories.")
    con = connect()
    if extract:
        from moi.swan.extract import extract_pending

        labelled, pending = extract_pending(con)
        typer.echo(f"Labelled {labelled} stories ({pending} still pending).")
    data = SwanData.load(con)
    report = assess_swan(con, data=data)
    log_states(con, report)
    if history:
        from moi.swan.state import backfill_history

        typer.echo(f"Backfilled {backfill_history(con, weeks=history, data=data)} past weeks.")
    typer.echo(render_swan(report))
    if study:
        from moi.swan.study import render_study, run_study

        typer.echo("")
        typer.echo(render_study(run_study(con, horizon_weeks=horizon, data=data)))


@app.command("learn")
def learn_cmd() -> None:
    """Learning loop: score due predictions, then show attribution, ledger and trials."""
    from moi.db import connect
    from moi.learn.ledger import score_due
    from moi.learn.report import render_learning

    con = connect()
    scored = score_due(con)
    if scored:
        typer.echo(f"Scored {scored} predictions that came due.\n")
    typer.echo(render_learning(con) or "Nothing recorded yet — run `moi weekly` first.")


@app.command("queue")
def queue() -> None:
    """Show pending suggestions (the approval queue)."""
    from moi.db import connect

    rows = (
        connect()
        .execute(
            """SELECT id, week_end, action, ticker, current_weight, target_weight, confidence
           FROM suggestions WHERE status = 'PENDING' ORDER BY created_at DESC"""
        )
        .fetchall()
    )
    if not rows:
        typer.echo("Queue is empty.")
        return
    for sid, week, action, ticker, cw, tw, conf in rows:
        typer.echo(
            f"  {sid}  {week}  {action:5} {ticker:6} {cw or 0:.1%} -> {tw or 0:.1%}  ({conf})"
        )
    typer.echo(f"\n{len(rows)} pending. (approval UI arrives in Phase 4)")


@app.command("status")
def status() -> None:
    """Print a data-freshness board (green/red per table) and recent runs."""
    from moi.db import connect, scalar
    from moi.ingest.quality import check_freshness

    con = connect()
    universe_n = scalar(con, "SELECT count(*) FROM universe WHERE active")
    typer.echo("data status")
    typer.echo(f"  universe (active)  : {universe_n}")

    state_colors = {
        "ok": typer.colors.GREEN,
        "stale": typer.colors.RED,
        "empty": typer.colors.RED,
        "skipped": typer.colors.YELLOW,
    }
    for ts in check_freshness(con):
        typer.secho(
            f"  {ts.table:18} : {ts.state:7} {ts.rows:>7} rows, latest {ts.latest}",
            fg=state_colors.get(ts.state, typer.colors.YELLOW),
        )

    from moi.ingest.quality import price_gaps

    gaps = price_gaps(con)
    if gaps:
        typer.secho("per-ticker price gaps", fg=typer.colors.RED)
        for g in gaps:
            typer.secho(
                f"  {g.ticker:6} latest {g.latest or 'never'} ({g.lag_days}d behind)",
                fg=typer.colors.RED,
            )

    last_runs = con.execute(
        "SELECT job, status, rows_written, finished_at FROM run_log "
        "ORDER BY started_at DESC LIMIT 8"
    ).fetchall()
    if last_runs:
        typer.echo("recent runs")
        status_colors = {
            "ok": typer.colors.GREEN,
            "partial": typer.colors.YELLOW,
            "error": typer.colors.RED,
        }
        for job, st, rows, fin in last_runs:
            c = status_colors.get(st, typer.colors.YELLOW)
            typer.secho(f"  {job:20} {st:7} rows={rows} at {fin}", fg=c)


if __name__ == "__main__":
    app()
