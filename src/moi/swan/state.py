"""Driver and category states: where each force stands, and what that means per category.

Deterministic. The model's part ended at extraction (``moi.swan.extract``); everything
here is counting and arithmetic over stored signals, macro series and prices.

A driver's state is up (+1), flat (0) or down (-1), from two independent readings:
the news flow (how the net direction of distinct, weighted stories over the evidence
window has shifted against the driver's own baseline) and, where configured, a market
sensor (an unusual move against its own history). A category's score is the average of its
drivers' states times its exposure signs. The gate is asymmetric on purpose: a negative
score that persists blocks ADDING to the category; a positive score never increases a
position on its own, it is only shown as a tilt.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import duckdb
import pandas as pd

from moi.swan.config import Sensor, SwanConfig, get_swan_config

TRADING_YEAR = 252
SLOW_MA = 200
TRANSIENT_WEIGHT = 0.5  # a story whose effect lasts days counts half
MIN_HISTORY = 12  # observations needed before a change can be called unusual


@dataclass
class SwanData:
    """Everything the states are computed from, loaded once."""

    signals: pd.DataFrame  # driver, published_at, direction, weight, title
    macro: dict[str, pd.Series] = field(default_factory=dict)
    prices: pd.DataFrame = field(default_factory=pd.DataFrame)  # date index by ticker
    stocks: list[str] = field(default_factory=list)

    @classmethod
    def load(cls, con: duckdb.DuckDBPyConnection, cfg: SwanConfig | None = None) -> SwanData:
        cfg = cfg or get_swan_config()
        sig = con.execute(
            """SELECT g.driver, s.published_at, g.direction, s.kind, s.lasting, s.title
               FROM news_signals g JOIN news_stories s USING (story_id)
               WHERE s.published_at IS NOT NULL"""
        ).df()
        if sig.empty:
            sig = pd.DataFrame(columns=["driver", "published_at", "direction", "weight", "title"])
        else:
            base = sig["kind"].map(cfg.kind_weights).fillna(0.0)
            lasting = sig["lasting"].fillna(False).astype(bool)
            sig["weight"] = base * lasting.map({True: 1.0, False: TRANSIENT_WEIGHT})
            sig["published_at"] = pd.to_datetime(sig["published_at"])
            sig = sig[sig["weight"] > 0][["driver", "published_at", "direction", "weight", "title"]]
        macro_df = con.execute("SELECT series_id, date, value FROM macro_series").df()
        macro: dict[str, pd.Series] = {}
        if not macro_df.empty:
            macro_df["date"] = pd.to_datetime(macro_df["date"])
            for sid, grp in macro_df.groupby("series_id"):
                macro[str(sid)] = grp.set_index("date")["value"].sort_index().dropna()
        px = con.execute(
            "SELECT ticker, date, coalesce(adj_close, close) AS px FROM prices_daily "
            "WHERE coalesce(adj_close, close) IS NOT NULL"
        ).df()
        prices = pd.DataFrame()
        if not px.empty:
            px["date"] = pd.to_datetime(px["date"])
            prices = px.pivot_table(index="date", columns="ticker", values="px").sort_index()
        stocks = [
            str(t)
            for (t,) in con.execute(
                "SELECT ticker FROM universe WHERE active AND NOT is_benchmark"
            ).fetchall()
        ]
        return cls(signals=sig, macro=macro, prices=prices, stocks=stocks)


@dataclass(frozen=True)
class DriverState:
    key: str
    name: str
    state: int  # combined: -1 | 0 | +1
    news_state: int = 0
    news_net: float | None = None  # (up - down) / (up + down), weighted
    news_stories: int = 0
    news_shift: float | None = None  # net now minus net over the baseline window
    sensor_state: int | None = None  # None = no sensor or no data
    sensor_text: str | None = None
    evidence: tuple[str, ...] = ()  # a few recent story titles


@dataclass(frozen=True)
class CategoryState:
    key: str
    name: str
    proxy: str
    score: float
    state: int  # -1 negative | 0 neutral | +1 positive
    weeks_negative: int  # consecutive weekly readings at or below the block level
    blocks: bool  # negative long enough to block adds
    parts: dict[str, int]  # driver -> signed contribution (-1 | 0 | +1)
    tickers: tuple[str, ...]


@dataclass
class SwanReport:
    as_of: date
    drivers: dict[str, DriverState]
    categories: dict[str, CategoryState]
    binding: bool
    stories_in_window: int = 0

    @property
    def blocks(self) -> dict[str, str]:
        """Ticker -> reason, for every category negative long enough to block adds."""
        out: dict[str, str] = {}
        for cat in self.categories.values():
            if not cat.blocks:
                continue
            against = [d for d, part in cat.parts.items() if part < 0]
            reason = (
                f"White Swan: {cat.name} drivers negative for {cat.weeks_negative} weeks "
                f"({', '.join(against)})"
            )
            for ticker in cat.tickers:
                out.setdefault(ticker, reason)
        return out


def _asof(series: pd.Series, when: pd.Timestamp) -> float | None:
    if series.empty or when < series.index[0]:
        return None
    value = series.asof(when)
    return None if pd.isna(value) else float(value)


def sensor_reading(
    sensor: Sensor, data: SwanData, as_of: pd.Timestamp
) -> tuple[int | None, str | None]:
    """State of one market sensor on a date, using only data public by then."""
    if sensor.type == "crowding":
        return _crowding(sensor, data, as_of)
    series = data.macro.get(sensor.series or "")
    if series is None:
        return None, None
    end = as_of - timedelta(days=sensor.lag_days)
    now, then = _asof(series, end), _asof(series, end - timedelta(days=sensor.days))
    if now is None or then is None or (sensor.pct and then == 0):
        return None, None
    change = (now / then - 1) * 100 if sensor.pct else now - then
    unit = "%" if sensor.pct else ""
    text = f"{sensor.series} {change:+.2f}{unit} over {sensor.days} days (now {now:,.2f})"
    state = 0
    if sensor.up_at is not None and sensor.down_at is not None:
        state = 1 if change >= sensor.up_at else (-1 if change <= sensor.down_at else 0)
    else:
        # How unusual is this change against the same measure over the past few years?
        hist = series.loc[end - timedelta(days=sensor.history_days) : end]
        before = series.reindex(hist.index - pd.Timedelta(days=sensor.days), method="ffill")
        past = (
            (hist.to_numpy() / before.to_numpy() - 1) * 100
            if sensor.pct
            else hist.to_numpy() - before.to_numpy()
        )
        past = past[~pd.isna(past)]
        if len(past) < MIN_HISTORY or past.std() == 0:
            return None, text
        z = float((change - past.mean()) / past.std())
        state = 1 if z >= sensor.z else (-1 if z <= -sensor.z else 0)
        text += f", {z:+.1f} sd vs its {sensor.history_days // 365}-year norm"
    if sensor.invert:
        state = -state
    return state, text


def _crowding(sensor: Sensor, data: SwanData, as_of: pd.Timestamp) -> tuple[int | None, str | None]:
    px = data.prices
    if px.empty or sensor.proxy not in px.columns:
        return None, None
    hist = px.loc[:as_of]
    proxy = hist[sensor.proxy].dropna()
    if len(proxy) < SLOW_MA:
        return None, None
    stretch = float(proxy.iloc[-1] / proxy.iloc[-SLOW_MA:].mean() - 1)
    median = None
    cols = [t for t in data.stocks if t in hist.columns]
    if cols and len(hist) > TRADING_YEAR:
        rets = (
            hist[cols].ffill().iloc[-1] / hist[cols].ffill().iloc[-1 - TRADING_YEAR] - 1
        ).dropna()
        if len(rets) >= 5:
            median = float(rets.median())
    state = 0
    if stretch >= sensor.stretch or (median is not None and median >= sensor.median_52w):
        state = 1
    elif stretch <= sensor.washout:
        state = -1
    text = f"{sensor.proxy} {stretch:+.0%} vs its 200-day average"
    if median is not None:
        text += f"; median stock {median:+.0%} over 52 weeks"
    return state, text


def _news_reading(
    signals: pd.DataFrame, cfg: SwanConfig, as_of: pd.Timestamp
) -> tuple[int, float | None, int, float | None, tuple[str, ...]]:
    """(state, net, stories, shift, evidence) for one driver's signals."""
    if signals.empty:
        return 0, None, 0, None, ()
    start = as_of - timedelta(days=cfg.window_days)
    window = signals[(signals["published_at"] > start) & (signals["published_at"] <= as_of)]
    base = signals[
        (signals["published_at"] > start - timedelta(days=cfg.baseline_days))
        & (signals["published_at"] <= start)
    ]

    def net(frame: pd.DataFrame) -> float | None:
        total = float(frame["weight"].sum())
        if len(frame) < cfg.min_stories or total <= 0:
            return None
        return float((frame["weight"] * frame["direction"]).sum() / total)

    now, before = net(window), net(base)
    # The state is the SHIFT against the driver's own baseline, not the level: some
    # news flows are structurally one-sided (suppliers announce good orders far more
    # often than bad ones), so a level says nothing and only a change is information.
    shift = now - before if now is not None and before is not None else None
    state = 0
    if shift is not None and abs(shift) >= cfg.threshold:
        state = 1 if shift > 0 else -1
    latest = window.sort_values("published_at", ascending=False).head(3)
    evidence = tuple(
        f"{'↑' if d > 0 else '↓'} {t}"
        for d, t in zip(latest["direction"], latest["title"], strict=True)
    )
    return state, now, len(window), shift, evidence


def driver_states(
    data: SwanData, cfg: SwanConfig, as_of: date | datetime
) -> dict[str, DriverState]:
    when = pd.Timestamp(as_of).normalize() + pd.Timedelta(days=1) - pd.Timedelta(seconds=1)
    out: dict[str, DriverState] = {}
    by_driver = dict(tuple(data.signals.groupby("driver"))) if not data.signals.empty else {}
    for key, driver in cfg.drivers.items():
        news_state, net, count, shift, evidence = _news_reading(
            by_driver.get(key, data.signals.iloc[0:0]), cfg, when
        )
        sensor_state, sensor_text = (
            sensor_reading(driver.sensor, data, when) if driver.sensor else (None, None)
        )
        total = news_state + (sensor_state or 0)
        out[key] = DriverState(
            key=key,
            name=driver.name,
            state=(total > 0) - (total < 0),
            news_state=news_state,
            news_net=net,
            news_stories=count,
            news_shift=shift,
            sensor_state=sensor_state,
            sensor_text=sensor_text,
            evidence=evidence,
        )
    return out


def category_score(
    exposures: dict[str, int], drivers: dict[str, DriverState]
) -> tuple[float, dict[str, int]]:
    parts = {d: sign * drivers[d].state for d, sign in exposures.items() if d in drivers}
    return (sum(parts.values()) / len(parts) if parts else 0.0), parts


def assess_swan(
    con: duckdb.DuckDBPyConnection,
    cfg: SwanConfig | None = None,
    *,
    as_of: date | None = None,
    data: SwanData | None = None,
) -> SwanReport:
    """Driver and category states on ``as_of`` (default today), with persistence."""
    cfg = cfg or get_swan_config()
    data = data or SwanData.load(con, cfg)
    as_of = as_of or date.today()
    # This week plus enough earlier weekly readings to measure how long a state has held.
    history = [
        driver_states(data, cfg, as_of - timedelta(weeks=k))
        for k in range(max(cfg.persist_weeks, 1) + 6)
    ]
    drivers = history[0]
    categories: dict[str, CategoryState] = {}
    for key, cat in cfg.categories.items():
        score, parts = category_score(cat.exposures, drivers)
        weeks = 0
        for past in history:
            if category_score(cat.exposures, past)[0] > cfg.block_at:
                break
            weeks += 1
        state = -1 if score <= cfg.block_at else (1 if score >= cfg.tilt_at else 0)
        tickers = list(cat.tickers) + (data.stocks if cat.universe else [])
        categories[key] = CategoryState(
            key=key,
            name=cat.name,
            proxy=cat.proxy,
            score=score,
            state=state,
            weeks_negative=weeks,
            blocks=weeks >= cfg.persist_weeks,
            parts=parts,
            tickers=tuple(tickers),
        )
    in_window = 0
    if not data.signals.empty:
        end = pd.Timestamp(as_of) + pd.Timedelta(days=1)
        start = end - pd.Timedelta(days=cfg.window_days)
        published = data.signals["published_at"]
        inside = data.signals[(published > start) & (published <= end)]
        # Stories, not signals: one story can carry up to three.
        in_window = len(inside[["title", "published_at"]].drop_duplicates())
    return SwanReport(as_of, drivers, categories, cfg.binding, in_window)


def log_states(
    con: duckdb.DuckDBPyConnection, report: SwanReport, *, backfilled: bool = False
) -> None:
    """Record the day's states. A forward-logged row is never overwritten by a backfill."""
    now = datetime.now()
    rows: list[tuple[str, str, int, float | None, str]] = []
    for d in report.drivers.values():
        detail = "; ".join(
            x
            for x in (
                f"news {d.news_net:+.2f} from {d.news_stories} stories"
                if d.news_net is not None
                else "",
                d.sensor_text or "",
            )
            if x
        )
        rows.append(("driver", d.key, d.state, d.news_net, detail))
    for c in report.categories.values():
        detail = ", ".join(f"{k}{v:+d}" for k, v in c.parts.items() if v)
        rows.append(("category", c.key, c.state, c.score, detail))
    for scope, key, state, score, detail in rows:
        if backfilled:
            con.execute(
                "INSERT INTO swan_states VALUES (?, ?, ?, ?, ?, ?, ?, TRUE) "
                "ON CONFLICT (as_of, scope, key) DO NOTHING",
                [report.as_of, scope, key, state, score, detail, now],
            )
        else:
            con.execute(
                "INSERT OR REPLACE INTO swan_states VALUES (?, ?, ?, ?, ?, ?, ?, FALSE)",
                [report.as_of, scope, key, state, score, detail, now],
            )


def backfill_history(
    con: duckdb.DuckDBPyConnection,
    cfg: SwanConfig | None = None,
    *,
    weeks: int = 26,
    data: SwanData | None = None,
) -> int:
    """Fill in weekly states for past weeks that have no logged reading.

    Rows are marked ``backfilled``: they show how the map read past weeks with today's
    labels and settings, which is context for a chart, not a track record.
    """
    cfg = cfg or get_swan_config()
    data = data or SwanData.load(con, cfg)
    today = date.today()
    written = 0
    for k in range(1, weeks + 1):
        as_of = today - timedelta(weeks=k)
        if con.execute("SELECT 1 FROM swan_states WHERE as_of = ? LIMIT 1", [as_of]).fetchone():
            continue
        log_states(con, assess_swan(con, cfg, as_of=as_of, data=data), backfilled=True)
        written += 1
    return written


_ARROW = {1: "↑ up", 0: "→ flat", -1: "↓ down"}
_VERDICT = {1: "positive", 0: "neutral", -1: "negative"}


def render_swan(report: SwanReport, cfg: SwanConfig | None = None) -> str:
    """Markdown: category verdicts first, then the drivers behind them."""
    cfg = cfg or get_swan_config()
    mode = (
        f"**Binding:** a category negative for {cfg.persist_weeks}+ weeks blocks adding to it."
        if report.binding
        else "**Shadow mode:** logged and scored, not yet allowed to change any order."
    )
    lines = [
        f"_What moves each category, read from {report.stories_in_window} weighted news "
        f"signals in the last {cfg.window_days} days plus market sensors. {mode}_",
        "",
        "| category | verdict | score | working against it | working for it |",
        "|---|---|---|---|---|",
    ]
    ordered = sorted(report.categories.values(), key=lambda c: c.score)
    for c in ordered:
        against = ", ".join(cfg.drivers[d].name for d, p in c.parts.items() if p < 0) or "—"
        favour = ", ".join(cfg.drivers[d].name for d, p in c.parts.items() if p > 0) or "—"
        verdict = _VERDICT[c.state]
        if c.blocks:
            verdict += f" ({c.weeks_negative} wks — " + (
                "adds blocked)" if report.binding else "would block adds)"
            )
        lines.append(
            f"| {c.name} ({c.proxy}) | {verdict} | {c.score:+.2f} | {against} | {favour} |"
        )
    lines += ["", "| driver | state | news | market sensor |", "|---|---|---|---|"]
    for d in report.drivers.values():
        if d.news_net is None:
            news = f"too few stories ({d.news_stories})"
        elif d.news_shift is None:
            news = f"{d.news_net:+.2f} net from {d.news_stories} stories (no baseline yet)"
        else:
            news = (
                f"{d.news_net:+.2f} net from {d.news_stories} stories, "
                f"{d.news_shift:+.2f} vs its baseline"
            )
        lines.append(f"| {d.name} | {_ARROW[d.state]} | {news} | {d.sensor_text or '—'} |")
    moved = [d for d in report.drivers.values() if d.evidence and d.news_state != 0]
    if moved:
        lines += ["", "Latest evidence for the drivers news has moved:"]
        for d in moved:
            lines.append(f"- **{d.name}**: " + " · ".join(d.evidence))
    return "\n".join(lines)
