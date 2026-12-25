"""Daily OHLCV collector.

Sources: yfinance (free, reliable for backfill) and IBKR historical bars (when a gateway
is connected). Both normalize to the same :class:`PriceRow` shape and upsert idempotently
into ``prices_daily`` keyed by ``(ticker, date)`` — re-running never duplicates rows.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import duckdb

from moi.logging import get_logger
from moi.runlog import track_run
from moi.universe import all_tickers

log = get_logger(__name__)


@dataclass(frozen=True)
class PriceRow:
    ticker: str
    date: date
    open: float | None
    high: float | None
    low: float | None
    close: float | None
    adj_close: float | None
    volume: int | None
    source: str


# --------------------------------------------------------------------------- #
# Normalization (pure, unit-testable without network)
# --------------------------------------------------------------------------- #
def normalize_yf_frame(ticker: str, frame: object) -> list[PriceRow]:
    """Convert a single-ticker yfinance/pandas DataFrame into PriceRows.

    Expects columns Open/High/Low/Close and optionally Adj Close/Volume, indexed by date.
    """
    import math

    import pandas as pd  # local import keeps module import light

    if not isinstance(frame, pd.DataFrame) or frame.empty:
        return []

    def cell(row: pd.Series, *names: str) -> float | None:
        for n in names:
            if n in row and not (isinstance(row[n], float) and math.isnan(row[n])):
                return float(row[n])
        return None

    rows: list[PriceRow] = []
    for idx, r in frame.iterrows():
        d = idx.date() if hasattr(idx, "date") else pd.Timestamp(idx).date()
        close = cell(r, "Close")
        vol = cell(r, "Volume")
        rows.append(
            PriceRow(
                ticker=ticker,
                date=d,
                open=cell(r, "Open"),
                high=cell(r, "High"),
                low=cell(r, "Low"),
                close=close,
                adj_close=cell(r, "Adj Close") or close,
                volume=int(vol) if vol is not None else None,
                source="yfinance",
            )
        )
    return rows


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #
def fetch_yfinance(tickers: list[str], start: date, end: date) -> tuple[list[PriceRow], list[str]]:
    """Fetch daily bars via yfinance. Returns (rows, failed_tickers)."""
    import yfinance as yf

    rows: list[PriceRow] = []
    failed: list[str] = []
    # per-ticker loop: robust column handling and isolates a bad symbol
    for ticker in tickers:
        try:
            frame = yf.download(
                ticker,
                start=start.isoformat(),
                end=(end + timedelta(days=1)).isoformat(),
                auto_adjust=False,
                progress=False,
                threads=False,
            )
            # yf may return MultiIndex columns for a single ticker; flatten them.
            if hasattr(frame, "columns") and getattr(frame.columns, "nlevels", 1) > 1:
                frame = frame.droplevel(1, axis=1)
            fetched = normalize_yf_frame(ticker, frame)
            if not fetched:
                failed.append(ticker)
            rows.extend(fetched)
            log.info("yf_fetched", ticker=ticker, rows=len(fetched))
        except Exception as exc:
            failed.append(ticker)
            log.warning("yf_fetch_failed", ticker=ticker, error=str(exc))
    return rows, failed


def fetch_ibkr(ib: object, tickers: list[str], years: int) -> tuple[list[PriceRow], list[str]]:
    """Fetch daily bars from IBKR historical data. Returns (rows, failed_tickers)."""
    from ib_async import Stock

    rows: list[PriceRow] = []
    failed: list[str] = []
    for ticker in tickers:
        try:
            contract = Stock(ticker, "SMART", "USD")
            bars = ib.reqHistoricalData(  # type: ignore[attr-defined]
                contract,
                endDateTime="",
                durationStr=f"{years} Y",
                barSizeSetting="1 day",
                whatToShow="TRADES",
                useRTH=True,
                formatDate=1,
            )
            for b in bars:
                d = (
                    b.date
                    if isinstance(b.date, date)
                    else datetime.strptime(str(b.date), "%Y%m%d").date()
                )
                rows.append(
                    PriceRow(
                        ticker=ticker,
                        date=d,
                        open=float(b.open),
                        high=float(b.high),
                        low=float(b.low),
                        close=float(b.close),
                        # TRADES bars are split- but not dividend-adjusted: storing them
                        # as adj_close would mix adjustment bases with yfinance rows.
                        adj_close=None,
                        volume=int(b.volume) if b.volume and b.volume > 0 else None,
                        source="ibkr",
                    )
                )
            log.info("ibkr_fetched", ticker=ticker)
        except Exception as exc:
            failed.append(ticker)
            log.warning("ibkr_fetch_failed", ticker=ticker, error=str(exc))
    return rows, failed


# --------------------------------------------------------------------------- #
# Persistence (idempotent)
# --------------------------------------------------------------------------- #
def upsert_prices(con: duckdb.DuckDBPyConnection, rows: list[PriceRow]) -> int:
    """Idempotently upsert price rows by (ticker, date). Returns rows processed."""
    if not rows:
        return 0
    con.executemany(
        """
        INSERT INTO prices_daily
            (ticker, date, open, high, low, close, adj_close, volume, source)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (ticker, date) DO UPDATE SET
            open = excluded.open,
            high = excluded.high,
            low = excluded.low,
            close = excluded.close,
            adj_close = excluded.adj_close,
            volume = excluded.volume,
            source = excluded.source
        """,
        [
            (r.ticker, r.date, r.open, r.high, r.low, r.close, r.adj_close, r.volume, r.source)
            for r in rows
        ],
    )
    return len(rows)


def tracked_tickers(con: duckdb.DuckDBPyConnection) -> list[str]:
    """Universe + benchmarks + anything actually held in the account.

    Held non-universe tickers (from portfolio snapshots) get price history too so the
    dashboard can chart the real portfolio's performance.
    """
    held = [r[0] for r in con.execute("SELECT DISTINCT ticker FROM portfolio_snapshots").fetchall()]
    return sorted(set(all_tickers()) | set(held))


DIVERGENCE_TOLERANCE = 0.005  # overlap close mismatch beyond 0.5% → retro-adjustment
# A dividend restates every earlier adjusted close by its yield and leaves the closes
# alone. The smallest that matters here is a T-bill fund's monthly payment (about 0.3%).
ADJUSTED_TOLERANCE = 0.0005
SHORT_HISTORY = 0.9  # a refetch with under 90% of the stored bars is not a full history
NEW_YORK = ZoneInfo("America/New_York")
SESSION_SETTLED = time(16, 30)  # New York: from here today's bar is a close


def unfinished_session(now: datetime | None = None) -> date | None:
    """Today's New York date while its bar is still forming, else None.

    A bar fetched during the session is a price, not a close: stored, it would move the
    stops and the momentum figures, and the next refresh would read the real close as a
    restated history.
    """
    now = (now or datetime.now(NEW_YORK)).astimezone(NEW_YORK)
    return now.date() if now.time() < SESSION_SETTLED else None


def split_factor(old_new: list[tuple[float, float]]) -> float | None:
    """The one factor a split would put between stored and refetched closes, else None.

    Every overlapping close must move by the same factor, and the factor must be a
    split's: a whole number or a half (2, 3, 1.5, ...), forward or reverse.
    """
    ratios = sorted(new / old for old, new in old_new if old and new)
    if not ratios:
        return None
    factor = ratios[len(ratios) // 2]
    if any(abs(r / factor - 1) > DIVERGENCE_TOLERANCE for r in ratios):
        return None
    size = max(factor, 1 / factor)
    nearest = round(size * 2) / 2
    if nearest < 1.5 or abs(size / nearest - 1) > DIVERGENCE_TOLERANCE:
        return None
    return factor


def rescale_history(con: duckdb.DuckDBPyConnection, ticker: str, factor: float) -> None:
    """Restate a stored history for a split: prices by the factor, volume against it."""
    con.execute(
        "UPDATE prices_daily SET open = open * ?, high = high * ?, low = low * ?, "
        "close = close * ?, adj_close = adj_close * ?, volume = CAST(volume / ? AS BIGINT) "
        "WHERE ticker = ?",
        [factor, factor, factor, factor, factor, factor, ticker],
    )


def heal_diverged(
    con: duckdb.DuckDBPyConnection,
    rows: list[PriceRow],
    healed: list[PriceRow],
    diverged: set[str],
) -> tuple[list[PriceRow], list[str]]:
    """Bring restated tickers in line. Returns (rows to upsert, tickers left as they were).

    A full refetch replaces the stored history. A source that is still restating a split
    can answer with a few days only: replacing would throw the history away, so the
    stored bars are rescaled by the split's factor instead and only new dates are added.
    When the mismatch is not a split's, the ticker is left untouched and reported.
    """
    out = [r for r in rows if r.ticker not in diverged]
    unhealed: list[str] = []
    for ticker in sorted(diverged):
        full = [r for r in healed if r.ticker == ticker]
        stored: dict[date, float] = dict(
            con.execute(
                "SELECT date, close FROM prices_daily WHERE ticker = ? AND close IS NOT NULL",
                [ticker],
            ).fetchall()
        )
        if len(full) >= SHORT_HISTORY * len(stored):
            con.execute("DELETE FROM prices_daily WHERE ticker = ?", [ticker])
            out += full
            continue
        fresh = [r for r in rows if r.ticker == ticker]
        factor = split_factor(
            [(stored[r.date], r.close) for r in fresh if r.date in stored and r.close]
        )
        if factor is None:
            log.warning(
                "price_history_unhealed", ticker=ticker, refetched=len(full), stored=len(stored)
            )
            unhealed.append(ticker)
            continue
        log.warning("price_history_rescaled", ticker=ticker, factor=round(factor, 4))
        rescale_history(con, ticker, factor)
        out += [r for r in fresh if r.date not in stored]
    return out, unhealed


def full_window_start(years: int, today: date | None = None) -> date:
    today = today or date.today()
    return today - timedelta(days=int(years * 365.25) + 5)


def incremental_starts(
    con: duckdb.DuckDBPyConnection, years: int, tickers: list[str], today: date | None = None
) -> dict[str, date]:
    """Per-ticker refresh start: 7 days before THAT ticker's latest stored bar.

    Per-ticker (not a global max) so a symbol that failed for a while, or one newly
    added to the universe, is healed automatically instead of gaining a permanent gap.
    """
    full_start = full_window_start(years, today)
    latest: dict[str, date] = dict(
        con.execute("SELECT ticker, max(date) FROM prices_daily GROUP BY ticker").fetchall()
    )
    return {
        t: max(full_start, latest[t] - timedelta(days=7)) if t in latest else full_start
        for t in tickers
    }


def diverged_tickers(con: duckdb.DuckDBPyConnection, rows: list[PriceRow]) -> set[str]:
    """Tickers whose refetched bars disagree with what is stored on overlapping dates.

    yfinance retro-adjusts the whole history on splits, and the adjusted close on every
    dividend. A mismatch inside the overlap window means everything older is stale too,
    so the caller should full-refetch these tickers. The adjusted close is compared as
    well as the close: after a dividend only it moves, and a history whose older bars
    are adjusted for fewer dividends than its newer ones loses each payment from every
    return measured across it.
    """
    if not rows:
        return set()
    tickers = sorted({r.ticker for r in rows})
    min_date = min(r.date for r in rows)
    placeholders = ", ".join("?" for _ in tickers)
    stored = {
        (t, d): (float(c), float(a) if a is not None else None)
        for t, d, c, a in con.execute(
            f"SELECT ticker, date, close, adj_close FROM prices_daily "
            f"WHERE date >= ? AND close IS NOT NULL AND ticker IN ({placeholders})",
            [min_date, *tickers],
        ).fetchall()
    }
    out: set[str] = set()
    for r in rows:
        old = stored.get((r.ticker, r.date))
        if not old:
            continue
        close, adjusted = old
        if (close and r.close and abs(r.close / close - 1) > DIVERGENCE_TOLERANCE) or (
            adjusted and r.adj_close and abs(r.adj_close / adjusted - 1) > ADJUSTED_TOLERANCE
        ):
            out.add(r.ticker)
    return out


def collect_prices(
    con: duckdb.DuckDBPyConnection,
    *,
    years: int,
    tickers: list[str] | None = None,
    source: str = "yfinance",
    full: bool = False,
) -> int:
    """Fetch and upsert daily prices for the universe. Returns NEW rows stored.

    Incremental by default with a per-ticker 7-day overlap; when the overlap disagrees
    with stored closes (split/dividend restatement) the ticker's whole history is
    refetched and replaced, or rescaled when the source has only a few days to give
    (:func:`heal_diverged`). ``full=True`` refetches everything. A bar for a session
    that has not closed is never stored.

    Args:
        source: "yfinance" (default, no gateway needed) or "ibkr" (requires connection).
    """
    from moi.db import scalar

    syms = tickers if tickers is not None else tracked_tickers(con)
    end = date.today()
    full_start = full_window_start(years, end)

    forming = unfinished_session()
    with track_run(con, job="collect.prices") as run:
        if source == "ibkr":
            from moi.ingest.ibkr import ib_connection

            with ib_connection() as ib:
                rows, failed = fetch_ibkr(ib, syms, years)
        elif full:
            rows, failed = fetch_yfinance(syms, full_start, end)
        else:
            starts = incremental_starts(con, years, syms, end)
            buckets: dict[date, list[str]] = {}
            for t, s in starts.items():
                buckets.setdefault(s, []).append(t)
            rows, failed = [], []
            for start_d, group in sorted(buckets.items()):
                r, f = fetch_yfinance(group, start_d, end)
                rows += r
                failed += f
            # Heal retroactive adjustments: replace the full history of any ticker
            # whose overlap window no longer matches what we stored.
            rows = [r for r in rows if r.date != forming]
            diverged = diverged_tickers(con, rows)
            if diverged:
                log.warning("price_series_diverged", tickers=sorted(diverged))
                healed, _ = fetch_yfinance(sorted(diverged), full_start, end)
                healed = [r for r in healed if r.date != forming]
                rows, unhealed = heal_diverged(con, rows, healed, diverged)
                failed += unhealed

        rows = [r for r in rows if r.date != forming]
        before = int(scalar(con, "SELECT count(*) FROM prices_daily"))
        processed = upsert_prices(con, rows)
        new_rows = int(scalar(con, "SELECT count(*) FROM prices_daily")) - before
        run.add_rows(new_rows)
        run.add_failures(len(set(failed)))
        run.detail = f"source={source} tickers={len(syms)} processed={processed}"
        if failed:
            run.detail += f" failed={','.join(sorted(set(failed))[:8])}"
    log.info("collect_prices_done", new=new_rows, processed=processed, source=source)
    return new_rows
