"""The price now, for pricing an order at the moment it is sent.

The broker's portfolio feed prices the shares already held. A ticker about to be bought
for the first time has no mark there, so its last one-minute bar is read from Yahoo.
A quote is used only while it is fresh: an old one is no better than yesterday's close,
which the executor falls back to.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

from moi.logging import get_logger

log = get_logger(__name__)

QUOTE_MAX_AGE = timedelta(minutes=20)


def latest_prices(
    tickers: Iterable[str],
    *,
    max_age: timedelta = QUOTE_MAX_AGE,
    now: datetime | None = None,
) -> dict[str, float]:
    """Last traded price per ticker, for those with a bar newer than ``max_age``.

    Never raises: a ticker with no fresh bar, or a source that does not answer, simply
    has no price here.
    """
    wanted = sorted({t for t in tickers if t})
    if not wanted:
        return {}
    try:
        import yfinance as yf

        frame = yf.download(
            wanted,
            period="1d",
            interval="1m",
            progress=False,
            auto_adjust=False,
            group_by="ticker",
            threads=False,
            timeout=10,
        )
    except Exception as exc:
        log.warning("quotes_unavailable", error=str(exc)[:120])
        return {}
    moment = now or datetime.now(UTC)
    prices: dict[str, float] = {}
    for ticker in wanted:
        try:
            closes = frame[ticker]["Close"].dropna()
            if closes.empty:
                continue
            stamp = closes.index[-1].to_pydatetime()
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=UTC)
            price = float(closes.iloc[-1])
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            continue
        if moment - stamp <= max_age and price > 0 and math.isfinite(price):
            prices[ticker] = price
    log.info("quotes", asked=len(wanted), fresh=len(prices))
    return prices
