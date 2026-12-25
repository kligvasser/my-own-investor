"""Where the account's return came from, and what following the rules would have done.

Attribution splits the account's change between two snapshots into four parts:

* market      what the same money would have made in the S&P 500
* category    the extra gain or loss from WHICH categories were held (theme ETF or
              sector ETF versus the S&P 500)
* selection   the extra gain or loss from WHICH stocks were held inside a theme
              (stock versus its theme ETF)
* other       cash, trades made during the period, fees, deposits and withdrawals

It is holdings-based: start-of-period weights times each holding's return, which is
exact for buy-and-hold and approximate when trades happen inside a period, so the
remainder is reported instead of hidden.

The shadow book replays the weekly target weights (``target_books``). Shadow minus
actual is the measured effect of not following the rules, or of following them late.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from itertools import pairwise
from zoneinfo import ZoneInfo

import duckdb
import pandas as pd

from moi.risk.policy import RiskPolicy, get_policy

MARKET = "SPY"
LONG_GAP_DAYS = 10
CASH = "CASH"  # marker row for a week in which the rules asked for no positions


@dataclass(frozen=True)
class Attribution:
    label: str
    start: date
    end: date
    account: float
    market: float
    category: float
    selection: float
    other: float
    long_gaps: int  # periods between snapshots longer than LONG_GAP_DAYS


@dataclass(frozen=True)
class Shadow:
    start: date
    end: date
    weeks: int
    shadow: float
    actual: float | None


def _prices(con: duckdb.DuckDBPyConnection, tickers: set[str]) -> pd.DataFrame:
    if not tickers:
        return pd.DataFrame()
    marks = ", ".join("?" for _ in tickers)
    df = con.execute(
        f"SELECT ticker, date, coalesce(adj_close, close) AS px FROM prices_daily "
        f"WHERE ticker IN ({marks}) AND coalesce(adj_close, close) IS NOT NULL",
        sorted(tickers),
    ).df()
    if df.empty:
        return pd.DataFrame()
    df["date"] = pd.to_datetime(df["date"])
    return df.pivot_table(index="date", columns="ticker", values="px").sort_index().ffill()


def _ret(px: pd.DataFrame, ticker: str, start: date, end: date) -> float | None:
    if ticker not in px.columns:
        return None
    series = px[ticker].dropna()
    a, b = series.asof(pd.Timestamp(start)), series.asof(pd.Timestamp(end))
    if pd.isna(a) or pd.isna(b) or a == 0:
        return None
    return float(b / a - 1)


def _held_ret(
    span: tuple[pd.DataFrame, dict[str, float], dict[str, float], date, date], ticker: str
) -> float | None:
    """A holding in both books is measured at the prices the snapshots valued it at:
    exact even when a snapshot was taken mid-session. Anything else (the S&P 500, a
    theme ETF not held) falls back to the closes of the sessions the books reflect."""
    px, marks0, marks1, d0, d1 = span
    a, b = marks0.get(ticker), marks1.get(ticker)
    if a and b:
        return b / a - 1
    return _ret(px, ticker, d0, d1)


US_MARKET = ZoneInfo("America/New_York")
US_CLOSE = time(16, 0)


def session_of(taken_at: datetime) -> date:
    """The last US session whose close a snapshot already reflects.

    Snapshots carry local wall-clock time. One taken before the close (or on a weekend
    morning) holds the previous session's prices, so its returns must be measured from
    that close, not from the calendar day's: an intraday snapshot read against the same
    day's close made a day's whole move look like it came from nowhere.
    """
    local = taken_at if taken_at.tzinfo else taken_at.astimezone()
    ny = local.astimezone(US_MARKET)
    day = ny.date() if ny.time() >= US_CLOSE else ny.date() - timedelta(days=1)
    while day.weekday() >= 5:  # holidays fall through to the price lookup's asof
        day -= timedelta(days=1)
    return day


Book = tuple[date, date, float, dict[str, float], dict[str, float]]


def _daily_books(con: duckdb.DuckDBPyConnection) -> list[Book]:
    """One book per US session (its last snapshot): (snapshot day, session priced,
    net liquidation, {ticker: value}, {ticker: price the snapshot valued it at})."""
    df = con.execute(
        """SELECT taken_at, ticker, quantity, market_value, net_liquidation
           FROM portfolio_snapshots
           WHERE net_liquidation > 0
           ORDER BY taken_at"""
    ).df()
    if df.empty:
        return []
    df["session"] = [session_of(pd.Timestamp(ts).to_pydatetime()) for ts in df["taken_at"]]
    last = df.groupby("session")["taken_at"].transform("max")
    df = df[df["taken_at"] == last]
    books: list[Book] = []
    for (session, taken_at), grp in df.groupby(["session", "taken_at"]):
        held: dict[str, float] = {}
        marks: dict[str, float] = {}
        for ticker, qty, value in zip(
            grp["ticker"], grp["quantity"], grp["market_value"], strict=True
        ):
            if value and value > 0:
                held[str(ticker)] = float(value)
                if qty and qty > 0:
                    marks[str(ticker)] = float(value) / float(qty)
        books.append(
            (
                pd.Timestamp(taken_at).date(),
                session,
                float(grp["net_liquidation"].iloc[0]),
                held,
                marks,
            )
        )
    return books


def attribute(
    con: duckdb.DuckDBPyConnection,
    *,
    since: date | None = None,
    label: str = "",
    policy: RiskPolicy | None = None,
) -> Attribution | None:
    """Attribution from the first snapshot on or after ``since`` to the latest one."""
    policy = policy or get_policy()
    books = _daily_books(con)
    if since is not None:
        books = [b for b in books if b[0] >= since]
    if len(books) < 2:
        return None
    meta = {
        str(t): (bool(bench), role)
        for t, bench, role in con.execute(
            "SELECT ticker, is_benchmark, etf_role FROM universe"
        ).fetchall()
    }
    theme_proxy = next((c.proxy for c in policy.clusters.values() if c.universe), None)
    tickers = {t for _, _, _, held, _ in books for t in held} | {MARKET}
    if theme_proxy:
        tickers.add(theme_proxy)
    px = _prices(con, tickers)
    base = books[0][2]
    market = category = selection = 0.0
    gaps = 0
    for (_, d0, nlv0, held, marks0), (_, d1, _, _, marks1) in pairwise(books):
        if (d1 - d0).days > LONG_GAP_DAYS:
            gaps += 1
        scale = nlv0 / base  # contributions are expressed against the starting account

        span = (px, marks0, marks1, d0, d1)
        r_market = _held_ret(span, MARKET) or 0.0
        for ticker, value in held.items():
            weight = value / nlv0
            r = _held_ret(span, ticker)
            is_bench, role = meta.get(ticker, (False, None))
            if r is None or role == "cash":
                continue  # unpriced or cash-like: lands in "other"
            if not is_bench and ticker in meta and theme_proxy:
                r_cat = _held_ret(span, theme_proxy)
                r_cat = r if r_cat is None else r_cat
            else:
                r_cat = r  # an ETF (or an outside holding) is its own category
            market += scale * weight * r_market
            category += scale * weight * (r_cat - r_market)
            selection += scale * weight * (r - r_cat)
    # Money moved in or out between the two snapshots is not performance.
    added = policy.net_flows(books[-1][0]) - policy.net_flows(books[0][0])
    account = (books[-1][2] - added) / base - 1
    return Attribution(
        label=label,
        start=books[0][0],
        end=books[-1][0],
        account=account,
        market=market,
        category=category,
        selection=selection,
        other=account - market - category - selection,
        long_gaps=gaps,
    )


def store_target_book(
    con: duckdb.DuckDBPyConnection, week_end: date, weights: dict[str, float]
) -> None:
    """Record the full book the rules asked for this week.

    The first book of a week stands. A rerun later in the week sees later prices; if it
    replaced the book, the shadow return would be earned with hindsight.
    """
    if con.execute("SELECT 1 FROM target_books WHERE week_end = ? LIMIT 1", [week_end]).fetchone():
        return
    rows = [(week_end, t, float(w)) for t, w in weights.items() if w > 1e-6]
    # An all-cash week is still a week: without a row the previous book would carry on.
    con.executemany("INSERT INTO target_books VALUES (?, ?, ?)", rows or [(week_end, CASH, 0.0)])


def shadow_book(con: duckdb.DuckDBPyConnection) -> Shadow | None:
    """Return of the rule-following book since its first week, next to the real account."""
    df = con.execute("SELECT week_end, ticker, weight FROM target_books ORDER BY week_end").df()
    if df.empty:
        return None
    df["week_end"] = pd.to_datetime(df["week_end"])
    weeks = sorted(df["week_end"].unique())
    px = _prices(con, set(df["ticker"]))
    if px.empty:
        return None
    last = px.index[-1]
    nav = 1.0
    for i, week in enumerate(weeks):
        stop = weeks[i + 1] if i + 1 < len(weeks) else last
        if stop <= week:
            continue
        book = df[df["week_end"] == week]
        period = 0.0
        for ticker, weight in zip(book["ticker"], book["weight"], strict=True):
            r = _ret(px, str(ticker), pd.Timestamp(week).date(), pd.Timestamp(stop).date())
            period += float(weight) * (r or 0.0)  # the uninvested remainder earns nothing
        nav *= 1 + period
    start, end = pd.Timestamp(weeks[0]).date(), pd.Timestamp(last).date()
    actual = None
    books = [b for b in _daily_books(con) if b[0] >= start]
    if len(books) >= 2:
        policy = get_policy()
        added = policy.net_flows(books[-1][0]) - policy.net_flows(books[0][0])
        actual = (books[-1][2] - added) / books[0][2] - 1
    return Shadow(start=start, end=end, weeks=len(weeks), shadow=nav - 1, actual=actual)
