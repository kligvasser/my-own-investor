"""Backstop stops: a trailing stop order resting at the broker for each managed position.

The trailing stop in ``risk/engine.py`` is a rule moi checks once a day on closing
prices, and its sale still has to be sent by this Mac. The backstop is the same idea
held by the broker: a GTC trailing stop order, ``exit.broker_stop`` below the high
(wider than the rule, so the rule normally acts first), that sells with the Mac off.

Only under the owner's standing approval (``execute/standing.py``), and only for what
the stop rule covers: universe stocks and theme ETFs. Run every hour in market hours by
the trading job, ``maintain`` keeps one stop per position:

- a position with no stop gets one, starting at its highest close since entry less the
  backstop distance; from there the broker trails it up with the price;
- a stop whose quantity no longer matches the position is cancelled and replaced;
- a position past the rule's stop, or with a sale of moi's working, gets none: the exit
  is already on its way, and two sell orders on one position could sell it twice;
- with the standing approval withdrawn (or the backstop set to 0) every stop is
  cancelled. With the kill switch on or order placement off nothing is touched.

Before the executor sells a ticker it calls ``release`` to cancel that ticker's stop,
and holds the sale if the cancellation cannot be confirmed. That is the no-shorting rail
for stops. It cannot cover a sale made by hand in TWS: cancel the stop there too, or the
next hourly run does it.

The broker lets only the API client that placed an order cancel it, so every call here
connects under one fixed client id.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import duckdb

from moi.config import get_settings
from moi.execute.executor import (
    SafetyError,
    _pick_account,
    _working_tickers,
    broker_marks,
    cancel_confirmed,
    kill_switch_on,
    prices_disagree,
)
from moi.logging import get_logger
from moi.runlog import new_run_id

if TYPE_CHECKING:
    from moi.risk.engine import RiskReport
    from moi.risk.policy import RiskPolicy

log = get_logger(__name__)

STOP_CLIENT_OFFSET = 950  # past the per-process offsets other connections use (0..899)
LIVE = ("working", "unknown")  # rows whose order may be resting at the broker
ENDED = ("Cancelled", "ApiCancelled", "Inactive")
CANCEL_POLLS = 20  # half-second waits for the broker to confirm a cancellation
RETRY_AFTER = timedelta(hours=20)  # a stop the broker refused is not re-sent every hour
MIN_GAP = 0.01  # a stop this close to the price (or above it) would fire at once


@dataclass(frozen=True)
class StopPlan:
    ticker: str
    quantity: int
    stop_price: float
    trailing_pct: float  # as a fraction: 0.25


@dataclass(frozen=True)
class _Row:
    stop_id: str
    ticker: str
    quantity: float
    stop_price: float
    perm_id: int | None
    ib_order_id: int | None
    created_at: datetime
    account: str | None


def _rows(con: duckdb.DuckDBPyConnection, tickers: list[str] | None = None) -> list[_Row]:
    rows = con.execute(
        f"""SELECT stop_id, ticker, quantity, stop_price, perm_id, ib_order_id, created_at,
                   account
            FROM broker_stops WHERE status IN ({", ".join("?" for _ in LIVE)})
            ORDER BY created_at""",
        list(LIVE),
    ).fetchall()
    out = [_Row(*r) for r in rows]
    return [r for r in out if tickers is None or r.ticker in tickers]


def resting(con: duckdb.DuckDBPyConnection) -> list[tuple[str, float, float, float, datetime]]:
    """Stops believed to be at the broker: (ticker, quantity, stop price, trail, placed)."""
    return [
        (str(t), float(q), float(p), float(pct), at)
        for t, q, p, pct, at in con.execute(
            f"""SELECT ticker, quantity, stop_price, trailing_pct, created_at FROM broker_stops
                WHERE status IN ({", ".join("?" for _ in LIVE)}) ORDER BY ticker""",
            list(LIVE),
        ).fetchall()
    ]


def plan_backstops(
    con: duckdb.DuckDBPyConnection,
    held: dict[str, float],
    report: RiskReport,
    policy: RiskPolicy,
    disputed: Collection[str] = (),
) -> list[StopPlan]:
    """The stops that should be resting, from live quantities and the rule's own highs.

    Pure decision logic: no broker call. ``disputed`` names positions whose stored
    prices disagree with the broker's (a split not yet in the history): a stop priced
    from the old high would sit above the market and sell at once, so they get none.
    """
    distance = policy.exit.broker_stop
    if distance <= 0:
        return []
    selling = _working_tickers(con)
    plans: list[StopPlan] = []
    for p in report.positions:
        quantity = math.floor(held.get(p.ticker, 0.0))
        if quantity < 1 or not (p.in_universe or p.is_theme_etf) or p.ticker in disputed:
            continue
        if p.stop_hit or p.stale or p.ticker in selling or not p.high or not p.last:
            continue
        sellable = con.execute(
            "SELECT 1 FROM universe WHERE ticker = ? "
            "AND (NOT is_benchmark OR (coalesce(tradable_etf, FALSE) AND active))",
            [p.ticker],
        ).fetchone()
        if not sellable:
            continue
        stop_price = round(p.high * (1 - distance), 2)
        if stop_price >= p.last * (1 - MIN_GAP):
            continue
        plans.append(StopPlan(p.ticker, quantity, stop_price, distance))
    return plans


# --------------------------------------------------------------------------- #
# broker side
# --------------------------------------------------------------------------- #
@contextmanager
def _connection() -> Iterator[Any]:
    from moi.ingest.ibkr import ib_connection

    cfg = get_settings().ibkr
    with ib_connection(client_id=cfg.client_id + STOP_CLIENT_OFFSET) as ib:
        yield ib


def _broker_orders(ib: Any) -> tuple[dict[int, Any], dict[str, Any]]:
    """What the broker knows: every trade by permId, and this client's open sell stops
    by symbol (the fallback for a stop journaled before its permId was known)."""
    ib.reqAllOpenOrders()
    ib.sleep(1)
    trades = list(ib.trades())
    try:
        trades += list(ib.reqCompletedOrders(apiOnly=False))
    except Exception as exc:  # older gateways may not support it
        log.warning("completed_orders_unavailable", error=str(exc)[:120])
    by_perm = {t.order.permId: t for t in trades if getattr(t.order, "permId", None)}
    by_symbol: dict[str, Any] = {}
    for t in trades:
        order, status = t.order, t.orderStatus.status
        symbol = getattr(getattr(t, "contract", None), "symbol", None)
        if (
            symbol
            and getattr(order, "orderType", "") == "TRAIL"
            and getattr(order, "action", "") == "SELL"
            and status not in (*ENDED, "Filled")
        ):
            by_symbol[symbol] = t
    return by_perm, by_symbol


def _lookup(row: _Row, by_perm: dict[int, Any], by_symbol: dict[str, Any]) -> Any | None:
    if row.perm_id:
        return by_perm.get(row.perm_id)
    return by_symbol.get(row.ticker)


def _resting(trade: Any | None) -> bool:
    return trade is not None and trade.orderStatus.status not in (*ENDED, "Filled")


def _filled_at(trade: Any) -> datetime:
    """When the broker filled it, as local time; now when it does not say."""
    stamps = [
        getattr(getattr(f, "execution", None), "time", None)
        for f in getattr(trade, "fills", None) or []
    ]
    stamps += [
        e.time for e in getattr(trade, "log", None) or [] if getattr(e, "status", "") == "Filled"
    ]
    known = [s for s in stamps if isinstance(s, datetime)]
    if not known:
        return datetime.now()
    stamp = known[-1]
    return stamp.astimezone().replace(tzinfo=None) if stamp.tzinfo else stamp


def _mark(con: duckdb.DuckDBPyConnection, row: _Row, status: str, detail: str) -> None:
    con.execute(
        "UPDATE broker_stops SET status = ?, detail = ?, updated_at = ? WHERE stop_id = ?",
        [status, detail[:300], datetime.now(), row.stop_id],
    )


def _record_sale(con: duckdb.DuckDBPyConnection, row: _Row, trade: Any) -> str:
    """A stop that fired is a trade of moi's own: journal it like one.

    The suggestion and the filled order are what the decision journal, the
    outside-trade detector and the re-buy lockout read.
    """
    st = trade.orderStatus
    price = float(getattr(st, "avgFillPrice", 0) or 0) or None
    quantity = float(getattr(st, "filled", 0) or 0) or row.quantity
    filled_at = _filled_at(trade)
    sid = new_run_id()
    con.execute(
        """INSERT INTO suggestions
           (id, created_at, week_end, ticker, action, target_weight, thesis, status,
            decided_at, origin)
           VALUES (?, ?, ?, ?, 'SELL', 0.0, ?, 'EXECUTED', ?, 'stop')""",
        [
            sid,
            filled_at,
            filled_at.date() - timedelta(days=(filled_at.weekday() - 4) % 7),
            row.ticker,
            "[broker backstop; standing approval] trailing stop: sold by the stop order "
            "resting at the broker",
            filled_at,
        ],
    )
    con.execute(
        """INSERT INTO orders
           (order_id, suggestion_id, created_at, account, ticker, side, quantity, limit_price,
            status, ib_order_id, perm_id, filled_at, fill_price, filled_qty, detail)
           VALUES (?, ?, ?, ?, ?, 'SELL', ?, ?, 'filled', ?, ?, ?, ?, ?, 'broker backstop')""",
        [
            f"stop-{row.stop_id}",
            sid,
            row.created_at,
            row.account,
            row.ticker,
            quantity,
            row.stop_price,
            getattr(trade.order, "orderId", None),
            getattr(trade.order, "permId", None),
            filled_at,
            price,
            quantity,
        ],
    )
    con.execute(
        """UPDATE broker_stops SET status = 'filled', filled_at = ?, fill_price = ?,
           updated_at = ?, detail = 'Filled' WHERE stop_id = ?""",
        [filled_at, price, datetime.now(), row.stop_id],
    )
    at = f" @ {price:,.2f}" if price else ""
    log.warning("backstop_filled", ticker=row.ticker, quantity=quantity)
    return f"SOLD by the backstop: {quantity:g} {row.ticker}{at}"


def _settle(
    con: duckdb.DuckDBPyConnection, row: _Row, by_perm: dict[int, Any], by_symbol: dict[str, Any]
) -> str | None:
    """Bring one journaled stop in line with the broker. Returns a line worth reporting."""
    trade = _lookup(row, by_perm, by_symbol)
    if trade is None:
        return None
    if not row.perm_id and getattr(trade.order, "permId", None):
        con.execute(
            "UPDATE broker_stops SET perm_id = ?, ib_order_id = ?, status = 'working' "
            "WHERE stop_id = ?",
            [trade.order.permId, getattr(trade.order, "orderId", None), row.stop_id],
        )
    status = trade.orderStatus.status
    if status == "Filled":
        return _record_sale(con, row, trade)
    if status == "Inactive":
        _mark(con, row, "rejected", "the broker refused the order")
        return f"REFUSED by the broker: the backstop for {row.ticker}"
    if status in ENDED:
        _mark(con, row, "cancelled", f"{status} at the broker")
        return f"backstop for {row.ticker} was cancelled at the broker"
    return None


def _cancel(
    con: duckdb.DuckDBPyConnection,
    ib: Any,
    row: _Row,
    by_perm: dict[int, Any],
    by_symbol: dict[str, Any],
) -> tuple[bool, str]:
    """Cancel one resting stop. (gone, line): ``gone`` is False when the stop may still
    be live, or when it has sold the position."""
    trade = _lookup(row, by_perm, by_symbol)
    if trade is None:
        _mark(con, row, "cancelled", "not at the broker")
        return True, f"backstop for {row.ticker} was no longer at the broker"
    for attempt in range(CANCEL_POLLS + 1):
        status = trade.orderStatus.status
        if status == "Filled":
            return False, _record_sale(con, row, trade)
        if status in ENDED:
            # After a cancel request the status alone is not the broker's word (the
            # client library sets it on any error for the order): ask for the list again.
            if attempt > 0 and not cancel_confirmed(ib, trade):
                break
            _mark(con, row, "cancelled", "cancelled by moi")
            return True, f"cancelled the backstop for {row.ticker}"
        if attempt == 0:
            ib.cancelOrder(trade.order)
        ib.sleep(0.5)
    return False, f"the backstop for {row.ticker} did not confirm its cancellation"


def _place(con: duckdb.DuckDBPyConnection, ib: Any, account: str, plan: StopPlan) -> str:
    from ib_async import Order, Stock

    stop_id = new_run_id()
    now = datetime.now()
    con.execute(
        """INSERT INTO broker_stops
           (stop_id, created_at, updated_at, account, ticker, quantity, stop_price,
            trailing_pct, status, detail)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'working', 'placing')""",
        [
            stop_id,
            now,
            now,
            account,
            plan.ticker,
            plan.quantity,
            plan.stop_price,
            plan.trailing_pct,
        ],
    )
    placed = False
    try:
        contract = Stock(plan.ticker, "SMART", "USD")
        order = Order(
            action="SELL",
            orderType="TRAIL",
            totalQuantity=plan.quantity,
            trailingPercent=round(plan.trailing_pct * 100, 2),
            trailStopPrice=plan.stop_price,
            tif="GTC",
            account=account,
        )
        # Once placeOrder is invoked the order may have reached the broker even if the
        # call itself raises: 'unknown' keeps it counted as resting.
        placed = True
        trade = ib.placeOrder(contract, order)
        for _ in range(10):
            if trade.order.permId:
                break
            ib.sleep(0.5)
        con.execute(
            "UPDATE broker_stops SET ib_order_id = ?, perm_id = ?, detail = ? WHERE stop_id = ?",
            [trade.order.orderId, trade.order.permId or None, trade.orderStatus.status, stop_id],
        )
        log.info("backstop_placed", ticker=plan.ticker, quantity=plan.quantity)
        return (
            f"backstop placed: SELL {plan.quantity} {plan.ticker} if it falls to "
            f"{plan.stop_price:,.2f} (trails {plan.trailing_pct:.0%} below the high)"
        )
    except Exception as exc:
        status = "unknown" if placed else "error"
        con.execute(
            "UPDATE broker_stops SET status = ?, detail = ? WHERE stop_id = ?",
            [status, str(exc)[:300], stop_id],
        )
        return f"PROBLEM placing the backstop for {plan.ticker}: {exc}"


def _recently_refused(con: duckdb.DuckDBPyConnection) -> set[str]:
    return {
        str(t)
        for (t,) in con.execute(
            "SELECT DISTINCT ticker FROM broker_stops "
            "WHERE status IN ('rejected', 'error') AND updated_at >= ?",
            [datetime.now() - RETRY_AFTER],
        ).fetchall()
    }


def _wanted() -> bool:
    from moi.execute.standing import standing
    from moi.risk.policy import get_policy

    return get_policy().exit.broker_stop > 0 and standing() is not None


def settle(con: duckdb.DuckDBPyConnection) -> list[str]:
    """Record stops that fired or were cancelled, placing and cancelling nothing.

    Run before the nightly account snapshot, so a position the backstop sold is on file
    as moi's own sale before the snapshot shows it missing.
    """
    rows = _rows(con)
    if not rows:
        return []
    with _connection() as ib:
        by_perm, by_symbol = _broker_orders(ib)
        lines = [_settle(con, row, by_perm, by_symbol) for row in rows]
    return [line for line in lines if line]


def release(con: duckdb.DuckDBPyConnection, tickers: list[str]) -> dict[str, str]:
    """Cancel the stops on tickers about to be sold. Returns ticker -> why its sale must
    wait, for each stop that could not be confirmed cancelled (or that already sold).

    No broker call is made when none of the tickers has a stop resting.
    """
    rows = _rows(con, tickers)
    if not rows:
        return {}
    held_up: dict[str, str] = {}
    try:
        with _connection() as ib:
            by_perm, by_symbol = _broker_orders(ib)
            for row in rows:
                gone, line = _cancel(con, ib, row, by_perm, by_symbol)
                log.info("backstop_release", ticker=row.ticker, line=line)
                if not gone:
                    held_up[row.ticker] = f"{line} — the sale is held so the two cannot both fill"
    except ConnectionError as exc:
        for row in rows:
            held_up[row.ticker] = f"its backstop could not be cancelled ({exc})"
    return held_up


def maintain(con: duckdb.DuckDBPyConnection) -> list[str]:
    """One pass: settle, cancel what no longer fits, place what is missing.

    Returns the lines worth telling the owner. Raises ConnectionError when the broker is
    not reachable (stops already resting stay where they are) and SafetyError when the
    session is not one moi may trade.
    """
    from moi.risk.engine import assess
    from moi.risk.policy import get_policy

    s = get_settings()
    rows = _rows(con)
    wanted = _wanted()
    if not rows and not wanted:
        return []
    if s.ibkr.readonly or kill_switch_on(con):
        return []  # hands off: nothing placed, nothing cancelled
    lines: list[str] = []
    with _connection() as ib:
        accounts = list(ib.managedAccounts())
        account = _pick_account(s.ibkr.account, accounts)
        paper = all(a.startswith("DU") for a in accounts)
        if not paper and not s.allow_live:
            raise SafetyError(
                f"account {account!r} is not a paper account (DU...) and allow_live is false"
            )
        by_perm, by_symbol = _broker_orders(ib)
        lines += [line for row in rows if (line := _settle(con, row, by_perm, by_symbol))]

        held: dict[str, float] = {}
        for p in ib.positions(account):
            if getattr(p.contract, "secType", "STK") == "STK":
                held[p.contract.symbol] = held.get(p.contract.symbol, 0.0) + float(p.position)
        report = assess(con)
        marks = broker_marks(ib, account)
        disputed = {
            p.ticker for p in report.positions if prices_disagree(p.last, marks.get(p.ticker))
        }
        if disputed:
            # The broker adjusts its own resting orders for a split; moi neither cancels
            # nor re-prices anything here until its price history agrees again.
            log.warning("backstop_prices_disputed", tickers=sorted(disputed))
        desired = (
            {p.ticker: p for p in plan_backstops(con, held, report, get_policy(), disputed)}
            if wanted
            else {}
        )
        for row in _rows(con):
            if row.ticker in disputed and wanted:
                continue
            want = desired.get(row.ticker)
            at_broker = _resting(_lookup(row, by_perm, by_symbol))
            if at_broker and want is not None and want.quantity == int(row.quantity):
                del desired[row.ticker]  # already in place: the broker trails the price
                continue
            gone, line = _cancel(con, ib, row, by_perm, by_symbol)
            lines.append(line)
            if not gone:
                desired.pop(row.ticker, None)  # never two stops on one position
        refused = _recently_refused(con)
        for plan in desired.values():
            if plan.ticker in refused:
                continue
            if _resting(by_symbol.get(plan.ticker)):
                # A trailing stop moi did not journal (placed by hand in TWS, perhaps)
                # already rests on this position: a second one could sell it twice.
                log.info("backstop_skipped", ticker=plan.ticker, reason="one already rests")
                continue
            lines.append(_place(con, ib, account, plan))
    return lines
