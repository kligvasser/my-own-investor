"""Interactive Brokers connectivity via ib_async.

Phase 0 scope: connect to a running TWS/IB Gateway (paper), read account summary and
positions, and fetch historical daily bars. No order placement lives here — execution
is a separate, deliberately isolated module (Phase 4).

ib_async runs its own asyncio event loop. We expose small synchronous helpers so the
rest of the app (CLI, collectors) does not need to be async-aware yet.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from moi.config import IBKRSettings, get_settings
from moi.logging import get_logger

if TYPE_CHECKING:
    from ib_async import IB

log = get_logger(__name__)


@dataclass
class AccountInfo:
    account: str
    net_liquidation: float | None
    total_cash: float | None
    positions: list[tuple[str, float, float]]  # (symbol, position, avg_cost)
    # Live market value per symbol from the broker's portfolio feed (may be partial).
    market_values: dict[str, float] = field(default_factory=dict)


@contextmanager
def ib_connection(
    settings: IBKRSettings | None = None,
    *,
    client_id: int | None = None,
    strict: bool = False,
) -> Iterator[IB]:
    """Yield a connected ib_async ``IB`` instance, disconnecting on exit.

    Raises a clear error if IB Gateway/TWS is not reachable so the CLI can print a hint.
    ``client_id`` fixes the API client id. The broker lets only the client that placed
    an order cancel it, so orders that a later run must cancel (the backstop stops) are
    always handled under one fixed id. ``strict`` refuses a session whose start-up
    requests (positions, open orders, account values) did not all come back: without it
    such a session connects with an incomplete picture, which is fine for a status page
    and not for sizing an order.
    """
    from ib_async import IB  # imported lazily so unit tests don't require the package

    cfg = settings or get_settings().ibkr
    ib = IB()
    # Per-process offset: two moi processes (e.g. a dashboard job overlapping the
    # nightly collect) would otherwise both claim the same clientId and get IB
    # error 326 ("client id already in use").
    if client_id is None:
        client_id = cfg.client_id + os.getpid() % 900
    log.info("ibkr_connecting", host=cfg.host, port=cfg.port, client_id=client_id)
    try:
        ib.connect(
            cfg.host,
            cfg.port,
            clientId=client_id,
            readonly=cfg.readonly,
            timeout=10,
            raiseSyncErrors=strict,
        )
    except (ConnectionRefusedError, TimeoutError, OSError) as exc:
        if strict and "request timed out" in str(exc):
            raise ConnectionError(
                "TWS accepted the connection but did not answer its start-up requests "
                "(positions, orders, account values), so nothing is sized from it."
            ) from exc
        raise ConnectionError(
            f"Could not reach IB Gateway/TWS at {cfg.host}:{cfg.port}. "
            "Is it running with the API enabled? See docs/SETUP.md."
        ) from exc
    ib.RequestTimeout = cfg.request_timeout
    try:
        yield ib
    finally:
        if ib.isConnected():
            ib.disconnect()
        log.info("ibkr_disconnected")


def _to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def ping(settings: IBKRSettings | None = None) -> AccountInfo:
    """Connect, read account summary + positions, disconnect. Proves connectivity."""
    cfg = settings or get_settings().ibkr
    with ib_connection(cfg) as ib:
        summary = {row.tag: row.value for row in ib.accountSummary()}
        account = cfg.account or (ib.managedAccounts()[0] if ib.managedAccounts() else "unknown")
        positions = [
            (p.contract.symbol, float(p.position), float(p.avgCost)) for p in ib.positions()
        ]
        market_values: dict[str, float] = {}
        try:
            for item in ib.portfolio():
                value = _to_float(getattr(item, "marketValue", None))
                if value:
                    market_values[item.contract.symbol] = value
        except Exception as exc:  # the feed is a nicety; closes are the fallback
            log.warning("ibkr_portfolio_values_unavailable", error=type(exc).__name__)
        info = AccountInfo(
            account=account,
            net_liquidation=_to_float(summary.get("NetLiquidation")),
            total_cash=_to_float(summary.get("TotalCashValue")),
            positions=positions,
            market_values=market_values,
        )
    # Job logs are files anyone at the Mac can read: the account number stays out.
    kind = "paper" if str(info.account).startswith(("DU", "DF")) else "live"
    log.info("ibkr_ping_ok", account=kind, positions=len(info.positions))
    return info
