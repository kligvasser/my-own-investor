"""Order executor — the ONLY code path that can place a trade.

Hard rails, enforced in code and tested in tests/test_executor.py:
    1. Only suggestions with status = 'APPROVED' are considered (queue.approved_unexecuted).
       Approvals expire after MAX_APPROVAL_AGE_DAYS, and at once when a later weekly run
       re-evaluates the rules. One order per ticker per batch; none while an earlier
       order for that ticker may still be working.
    2. Ticker must be an active universe stock or an explicitly tradable ETF (whitelist).
    3. No shorting: sells are capped at the currently held quantity.
       No margin: buys are capped at the cash actually in the account, less buys sent
       earlier that have not filled yet — sells in the same batch do not count until
       they have filled. Sizing refuses an account not reported in USD.
    4. Per-order and per-day dollar caps from settings (day = journaled non-error orders,
       including 'unknown' outcomes, plus the current batch). A buy over a cap is
       refused, and so is any order for a held share whose stored price is far from the
       broker's own (a split the price history has not caught up with). A sell over a
       cap goes out in cap-sized parts, one per run, so a risk
       exit is never blocked by its own size; so does a purchase of the cash ETF
       (T-bills), which is bought last and only with cash already in the account.
    5. Kill switch blocks everything — a DB flag OR the data/KILL file sentinel
       (the file works even while another process holds the DB write lock).
    6. Only paper sessions (every managed account DU...) unless settings.allow_live is
       explicitly true — and live batches additionally require the owner's confirmation:
       typed at the terminal (moi execute), or given in advance: by arming the reviewed
       batch (execute/arming.py), or by the standing approval for stop exits
       (execute/standing.py), which can only sell a whole position past its stop. Those
       two are the only ways orders go out unattended. The order account must be one the
       broker session manages, and every order names it.
    7. ``ibkr.readonly`` (the default) refuses all order placement.
    8. Before a sale, the stop order resting at the broker for that ticker
       (execute/backstop.py) is cancelled, and the sale is held if that cannot be
       confirmed: two sell orders on one position could sell it twice.

Sizing is computed from LIVE broker state at execution time (held quantity times the price
now over ACCOUNT net liquidation — weights everywhere are shares of the whole account,
the basis the risk policy caps), never from the weights stored on the suggestion — a stale or
fresh-build suggestion can therefore never double-buy an existing position.

An order is priced from the price at the moment it is sent (the broker's mark for a share
held, a fresh quote otherwise; the last stored close when neither is known), and a one-day
order still unfilled at a later run is cancelled and sent again at the price then
(``reprice_working``): a limit set from an earlier price rests away from the market after
a move and does not fill.

Every order is journaled to ``orders`` before submission. A failure AFTER placement
marks the order 'unknown' (not 'error'): it keeps consuming daily-cap budget and keeps
the suggestion blocked until ``sync_fills`` resolves the true broker state.
"""

from __future__ import annotations

import contextlib
import math
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import duckdb

from moi.config import DATA_DIR, get_settings
from moi.logging import get_logger
from moi.runlog import new_run_id

log = get_logger(__name__)

SLIPPAGE_GUARD = 0.01  # limit price: the price now ±1%
# The armed run always connects under one client id: the broker lets only the client that
# placed an order cancel it, and a later run must be able to re-price an unfilled one.
TRADE_CLIENT_OFFSET = 951  # past the per-process offsets (0..899) and the stops' id (950)
CANCEL_POLLS = 20  # half-second waits for the broker to confirm a cancellation
CANCELLED = ("Cancelled", "ApiCancelled")  # the broker's two words for a cancelled order
# Written on an order before its cancellation is asked for, so that a cancellation seen
# only at a later run is known to be moi's own and not one made by hand.
CANCEL_REQUESTED = "cancel requested for a new price"
RECONNECT_WAIT = 2.0  # seconds before the one retry of the trading connection
# What the broker's first answer to an order can be. No durable id and still pending:
# TWS has not passed it on (it may be holding it behind a dialog, or the login cannot
# trade). No durable id and already ended: the broker turned it down.
UNACKNOWLEDGED = ("", "PendingSubmit", "ApiPending")
TURNED_DOWN = ("Cancelled", "ApiCancelled", "Inactive")
STOP_SLIPPAGE = 0.05  # a stop exit must fill: its limit sits this far under the last close
MAX_PRICE_AGE_DAYS = 7  # refuse to size an order from a close older than this
# The stored close against the broker's own price for a position: further apart than
# this is a split the price history has not caught up with, or bad data.
PRICE_TOLERANCE = 0.25
PRICE_DISPUTE = "is far from the broker's"  # marks the refusal; the trade job reads it
MAX_APPROVAL_AGE_DAYS = 7  # refuse approvals older than this (stale thesis/weights)
KILL_FILE = DATA_DIR / "KILL"
NOTHING_ARMED = "nothing armed to send"


class SafetyError(RuntimeError):
    """Raised when a planned order violates a hard rail. Never bypassed."""


# --------------------------------------------------------------------------- #
# Controls
# --------------------------------------------------------------------------- #
def kill_switch_on(con: duckdb.DuckDBPyConnection) -> bool:
    """Kill switch state: the file sentinel OR the DB flag — either one blocks."""
    if KILL_FILE.exists():
        return True
    row = con.execute("SELECT value FROM controls WHERE key = 'kill_switch'").fetchone()
    return row is not None and row[0] == "on"


def set_kill_file(on: bool) -> None:
    """Set/clear the filesystem kill sentinel — works even when the DB is locked."""
    if on:
        KILL_FILE.parent.mkdir(parents=True, exist_ok=True)
        KILL_FILE.touch()
    else:
        KILL_FILE.unlink(missing_ok=True)


def set_kill_switch(con: duckdb.DuckDBPyConnection, on: bool) -> None:
    set_kill_file(on)
    con.execute(
        "INSERT OR REPLACE INTO controls (key, value, updated_at) VALUES ('kill_switch', ?, ?)",
        ["on" if on else "off", datetime.now()],
    )
    log.warning("kill_switch_set", on=on)


# --------------------------------------------------------------------------- #
# Trading unlock (arming window)
# --------------------------------------------------------------------------- #
UNLOCK_FILE = DATA_DIR / "UNLOCK"


def unlock_trading(key: str) -> datetime:
    """Validate the unlock key and open a timed execution window.

    File-based so it works regardless of DB locks. Raises SafetyError on a bad key
    or when no key is configured.
    """
    import hmac

    s = get_settings()
    if not s.trading_unlock_key:
        raise SafetyError("MOI_TRADING_UNLOCK_KEY is not configured — cannot unlock")
    if not hmac.compare_digest(key.strip(), s.trading_unlock_key):
        log.warning("trading_unlock_rejected")
        raise SafetyError("invalid unlock key")
    until = datetime.now() + timedelta(minutes=s.trading_unlock_minutes)
    UNLOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    UNLOCK_FILE.write_text(until.isoformat())
    log.warning("trading_unlocked", until=until.isoformat(timespec="seconds"))
    return until


def lock_trading() -> None:
    """Close the execution window immediately."""
    UNLOCK_FILE.unlink(missing_ok=True)
    log.warning("trading_locked")


def trading_unlocked_until() -> datetime | None:
    """Window expiry if trading is currently unlocked, else None."""
    if not UNLOCK_FILE.exists():
        return None
    try:
        until = datetime.fromisoformat(UNLOCK_FILE.read_text().strip())
    except ValueError:
        return None
    return until if until > datetime.now() else None


# --------------------------------------------------------------------------- #
# Planning (pure decision logic — fully unit-tested, no broker needed)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class PlannedOrder:
    suggestion_id: str
    ticker: str
    side: str  # BUY | SELL
    quantity: int
    limit_price: float
    est_value: float
    partial: bool = False  # one cap-sized part of a larger order: the rest follows later


def plan_order(
    con: duckdb.DuckDBPyConnection,
    *,
    suggestion_id: str,
    ticker: str,
    action: str,
    target_weight: float,
    net_liquidation: float,
    held_quantity: float,
    spent_today: float | None = None,
    slippage: float = SLIPPAGE_GUARD,
    cash: float | None = None,
    broker_price: float | None = None,
) -> PlannedOrder:
    """Validate a single approved suggestion against every rail and size the order.

    ``net_liquidation`` is the whole account's net liquidation value;
    the current weight is derived live from ``held_quantity`` — stored suggestion
    weights are display-only and never size an order. ``spent_today`` is what today's
    orders (and the batch so far) already used of the daily cap; read from the journal
    when not given. ``cash`` is the cash free for this order; it sizes a purchase of
    the cash ETF, which takes what is there and comes back for the rest.
    ``broker_price`` is the price now: the broker's own mark for a share already held,
    or a fresh quote. When it is known the order is sized and priced from it; an order
    is never sized or priced from a stored close that disagrees with it.
    """
    settings = get_settings()

    if kill_switch_on(con):
        raise SafetyError("kill switch is ON — all trading blocked")

    row = con.execute(
        "SELECT status, decided_at FROM suggestions WHERE id = ?", [suggestion_id]
    ).fetchone()
    if row is None or row[0] != "APPROVED":
        raise SafetyError(f"suggestion {suggestion_id} is not APPROVED")
    decided_at = row[1]
    if decided_at is not None and datetime.now() - decided_at > timedelta(
        days=MAX_APPROVAL_AGE_DAYS
    ):
        raise SafetyError(
            f"approval is {(datetime.now() - decided_at).days} days old "
            f"(max {MAX_APPROVAL_AGE_DAYS}) — re-approve a fresh suggestion"
        )

    # A stock taken out of the universe can still be sold (that is how it leaves the
    # book), never bought.
    selling = action in ("SELL", "TRIM")
    whitelisted = con.execute(
        "SELECT 1 FROM universe WHERE ticker = ? AND (active OR ?) "
        "AND (NOT is_benchmark OR (coalesce(tradable_etf, FALSE) AND active))",
        [ticker, selling],
    ).fetchone()
    if not whitelisted:
        raise SafetyError(f"{ticker} is not in the tradable universe whitelist")

    price_row = con.execute(
        "SELECT close, date FROM prices_daily WHERE ticker = ? ORDER BY date DESC LIMIT 1",
        [ticker],
    ).fetchone()
    if not price_row or not price_row[0]:
        raise SafetyError(f"no price on file for {ticker}")
    price = float(price_row[0])
    price_date: date = price_row[1]
    if (date.today() - price_date).days > MAX_PRICE_AGE_DAYS:
        raise SafetyError(
            f"{ticker}: latest stored price is from {price_date} "
            f"(> {MAX_PRICE_AGE_DAYS} days old) — refresh prices before trading"
        )

    if prices_disagree(price, broker_price):
        raise SafetyError(
            f"{ticker}: the stored price ${price:,.2f} {PRICE_DISPUTE} "
            f"${broker_price:,.2f} (a split, or bad data) — the order waits until prices "
            "are refreshed (`moi collect prices`)"
        )

    # The price now, when it is known: a limit set from yesterday's close rests away
    # from the market after a gap, and the order does not fill.
    if broker_price is not None and broker_price > 0 and math.isfinite(broker_price):
        price = float(broker_price)

    if net_liquidation <= 0:
        raise SafetyError("net liquidation is not positive — refusing to size orders")

    if action in ("BUY", "ADD"):
        side = "BUY"
    elif action in ("SELL", "TRIM"):
        side = "SELL"
    else:
        raise SafetyError(f"{ticker}: unknown action {action!r}")

    current_weight = max(held_quantity, 0.0) * price / net_liquidation
    delta_value = (target_weight - current_weight) * net_liquidation
    if side == "BUY" and delta_value <= 0:
        raise SafetyError(
            f"{ticker}: already at/above target ({current_weight:.1%} vs "
            f"{target_weight:.1%}) — nothing to buy"
        )
    if side == "SELL" and delta_value >= 0:
        raise SafetyError(
            f"{ticker}: at/below target ({current_weight:.1%} vs "
            f"{target_weight:.1%}) — nothing to sell"
        )

    # The weight arithmetic is in floats: 20 shares must not come out as 19.999… and
    # be rounded down to 19.
    quantity = math.floor(abs(delta_value) / price + 1e-6)
    if side == "SELL" and target_weight <= 0:
        quantity = math.floor(held_quantity)  # a full exit sells every whole share held
    if quantity < 1:
        raise SafetyError(f"{ticker}: computed quantity is zero (delta ${delta_value:.0f})")

    if side == "SELL":
        if held_quantity <= 0:
            raise SafetyError(f"{ticker}: nothing held — shorting is not allowed")
        quantity = min(quantity, math.floor(held_quantity))  # never below zero position

    limit = price * (1 + slippage) if side == "BUY" else price * (1 - slippage)
    spent = journaled_today(con) if spent_today is None else spent_today
    room_today = settings.max_daily_usd - spent
    partial = False
    # A sell is never refused for its size: it goes in parts, each within both caps.
    # So does a purchase of the cash ETF: parking idle money in T-bills adds no market
    # risk, and it is the one buy that is large by design. Every other buy over a cap
    # is refused whole.
    parking = side == "BUY" and is_cash_etf(con, ticker)
    if side == "SELL" or parking:
        fits = math.floor(min(settings.max_order_usd, room_today) / price)
        if fits < 1:
            raise SafetyError(
                f"{ticker}: today's orders reached max_daily_usd "
                f"${settings.max_daily_usd:,.0f} — the {'purchase' if parking else 'sell'} "
                "continues tomorrow"
            )
        if parking and cash is not None:
            affordable = math.floor(max(cash, 0.0) / (price * (1 + slippage)))
            if affordable < 1:
                raise SafetyError(
                    f"{ticker}: no free cash to park yet — sells must fill first (no margin)"
                )
            fits = min(fits, affordable)
        if fits < quantity:
            quantity, partial = fits, True
    est_value = quantity * price
    if side == "BUY" and est_value > settings.max_order_usd:
        raise SafetyError(
            f"{ticker}: order ${est_value:,.0f} exceeds max_order_usd "
            f"${settings.max_order_usd:,.0f}"
        )
    if side == "BUY" and est_value > room_today:
        raise SafetyError(
            f"daily total ${spent + est_value:,.0f} would exceed "
            f"max_daily_usd ${settings.max_daily_usd:,.0f}"
        )

    return PlannedOrder(
        suggestion_id=suggestion_id,
        ticker=ticker,
        side=side,
        quantity=quantity,
        limit_price=round(limit, 2),
        est_value=est_value,
        partial=partial,
    )


def prices_disagree(stored: float | None, broker: float | None) -> bool:
    """Whether a stored close and the broker's price for the same share are too far
    apart to trade on (``PRICE_TOLERANCE``). Unknown on either side is not a disagreement."""
    if not stored or not broker or stored <= 0 or broker <= 0:
        return False
    return abs(stored / broker - 1) > PRICE_TOLERANCE


def broker_marks(ib: Any, account: str) -> dict[str, float]:
    """The broker's own price per share for the stocks held in ``account``.

    From the portfolio feed, which may be partial: a missing ticker simply has no mark.
    """
    portfolio = getattr(ib, "portfolio", None)
    if not callable(portfolio):
        return {}
    marks: dict[str, float] = {}
    for item in portfolio():
        contract = getattr(item, "contract", None)
        if getattr(item, "account", account) != account or contract is None:
            continue
        if getattr(contract, "secType", "STK") != "STK" or not getattr(item, "position", 0):
            continue
        price = getattr(item, "marketPrice", None)
        if isinstance(price, (int, float)) and price > 0 and math.isfinite(price):
            marks[contract.symbol] = float(price)
    return marks


def is_cash_etf(con: duckdb.DuckDBPyConnection, ticker: str) -> bool:
    """Whether ``ticker`` is the ETF idle cash is parked in (role ``cash``)."""
    return (
        con.execute(
            "SELECT 1 FROM universe WHERE ticker = ? AND active "
            "AND coalesce(tradable_etf, FALSE) AND etf_role = 'cash'",
            [ticker],
        ).fetchone()
        is not None
    )


def check_cash(plan: PlannedOrder, *, cash: float, already_buying: float) -> None:
    """No-margin rail: a buy must be covered by cash already in the account.

    Proceeds from sells in the same batch are deliberately NOT counted — they are not
    cash until they fill. Run ``moi execute`` again once the sells have settled.
    """
    if plan.side != "BUY":
        return
    needed = already_buying + plan.est_value * (1 + SLIPPAGE_GUARD)
    if needed > cash:
        raise SafetyError(
            f"{plan.ticker}: buy ${plan.est_value:,.0f} needs ${needed:,.0f} with the batch "
            f"so far, but the account holds ${max(cash, 0):,.0f} cash — sells must fill first "
            "(no margin)"
        )


def journaled_today(con: duckdb.DuckDBPyConnection) -> float:
    """Dollar total of today's journaled orders (everything except confirmed errors).

    An order that ended unfilled (cancelled, or re-priced and sent again) moved no money:
    only its filled share counts. One that may still be live counts in full.
    """
    from moi.db import scalar

    return float(
        scalar(
            con,
            """SELECT coalesce(sum(CASE WHEN status IN ('expired', 'cancelled')
                                        THEN est_value * coalesce(filled_qty, 0)
                                             / nullif(quantity, 0)
                                        ELSE est_value END), 0)
               FROM orders
               WHERE created_at >= current_date AND status != 'error'""",
        )
    )


def journal_order(
    con: duckdb.DuckDBPyConnection,
    plan: PlannedOrder,
    account: str,
    status: str,
    detail: str = "",
    tif: str | None = None,
) -> str:
    order_id = new_run_id()
    con.execute(
        """INSERT INTO orders (order_id, suggestion_id, created_at, account, ticker, side,
                               quantity, limit_price, est_value, status, detail, part, tif)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [
            order_id,
            plan.suggestion_id,
            datetime.now(),
            account,
            plan.ticker,
            plan.side,
            plan.quantity,
            plan.limit_price,
            plan.est_value,
            status,
            detail,
            plan.partial,
            tif,
        ],
    )
    return order_id


def sync_fills(
    con: duckdb.DuckDBPyConnection,
    *,
    retry: Collection[str] = (),
    session_end: datetime | None = None,
) -> list[str]:
    """Reconcile journaled orders with IBKR state.

    Looks at open orders, this session's trades, AND completed orders (so GTC fills
    from earlier sessions are found). Matches on ``perm_id``, falling back to
    ``ib_order_id`` for orders journaled before their permId was known. Read-only
    against the broker — safe to run any time a gateway is up.

    ``retry`` and ``session_end`` serve the unattended routine, whose orders last one
    day. An order for a suggestion in ``retry`` that was placed before ``session_end``
    and is now cancelled lapsed unfilled at the close: it is marked ``expired`` and its
    suggestion goes back on the work list, to be re-priced at the next open. An order
    cancelled during its own session was cancelled by hand and stays cancelled. A
    one-day order from before ``session_end`` that the broker no longer lists at all (it
    forgets a day's orders when it restarts) ended with its session and is treated the
    same way.
    """
    from moi.ingest.ibkr import ib_connection

    open_rows = con.execute(
        """SELECT order_id, perm_id, ib_order_id, ticker, created_at, suggestion_id, quantity,
                  tif, detail
           FROM orders WHERE status IN ('submitted', 'unknown')"""
    ).fetchall()
    if not open_rows:
        return ["no submitted orders to sync"]

    results: list[str] = []
    with ib_connection() as ib:
        ib.reqAllOpenOrders()
        ib.sleep(1)
        trades = list(ib.trades())
        listed = True  # whether the broker's list of ended orders came back
        try:
            trades += list(ib.reqCompletedOrders(apiOnly=False))
        except Exception as exc:  # older gateways may not support it — degrade
            listed = False
            log.warning("completed_orders_unavailable", error=str(exc)[:120])
        by_perm = {t.order.permId: t for t in trades if t.order.permId}
        by_order_id = {t.order.orderId: t for t in trades if t.order.orderId}
        executed = _executions(ib)
        executed_by_order = {(e.symbol, e.order_id): e for e in executed.values() if e.order_id}

        for row in open_rows:
            (order_id, perm_id, ib_order_id, ticker, created_at, suggestion_id, qty, tif) = row[:8]
            asked_to_cancel = row[8] == CANCEL_REQUESTED
            trade = by_perm.get(perm_id) if perm_id else None
            if trade is None and ib_order_id:
                # Order ids are per client session and repeat across sessions: accept a
                # match only for the same symbol.
                candidate = by_order_id.get(ib_order_id)
                contract = getattr(candidate, "contract", None)
                if candidate is not None and getattr(contract, "symbol", ticker) == ticker:
                    trade = candidate
            if trade is None and ib_order_id and not perm_id:
                # A completed order comes back without its order id. One journaled before
                # its permId was known is found through its executions, which carry both.
                done = executed_by_order.get((ticker, ib_order_id))
                trade = by_perm.get(done.perm_id) if done is not None else None
            if trade is None and listed and _ended_unseen(tif, perm_id, created_at, session_end):
                # The broker acknowledged it, its session is over and it is not listed any
                # more: it cannot be live. Its executions, when the broker still has them,
                # say what it filled; the next order is sized from the live position
                # either way, so nothing is sold or bought twice.
                done = executed.get(perm_id)
                shares = float(done.shares) if done is not None else 0.0
                if done is not None and shares >= float(qty or 0) > 0:
                    con.execute(
                        """UPDATE orders SET status = 'filled', filled_at = ?, fill_price = ?,
                           filled_qty = ?, detail = ? WHERE order_id = ?""",
                        [datetime.now(), done.price, shares, "Filled", order_id],
                    )
                    results.append(
                        f"{ticker}: FILLED @ {done.price if done.price is not None else '?'}"
                    )
                    continue
                part_fill = f" after {shares:g} of {qty:g} shares" if shares else ""
                con.execute(
                    """UPDATE orders SET status = 'expired', detail = ?, filled_qty = ?,
                       fill_price = ?, filled_at = ? WHERE order_id = ?""",
                    [
                        "its session ended; the broker no longer lists it" + part_fill,
                        shares or None,
                        done.price if done is not None and shares else None,
                        datetime.now() if shares else None,
                        order_id,
                    ],
                )
                if suggestion_id in retry:
                    con.execute(
                        "UPDATE suggestions SET status = 'APPROVED' "
                        "WHERE id = ? AND status = 'EXECUTED'",
                        [suggestion_id],
                    )
                results.append(
                    f"{ticker}: EXPIRED{part_fill} — a one-day order from a session that has "
                    "ended; the broker no longer lists it. What is left is re-priced at the "
                    "next open"
                )
                continue
            if trade is None:
                age_h = (datetime.now() - created_at).total_seconds() / 3600
                stuck = " — STUCK: check TWS, then `moi orders --resolve` it" if age_h > 24 else ""
                results.append(
                    f"{ticker}: no broker state found (perm_id={perm_id}, age {age_h:.0f}h){stuck}"
                )
                continue
            if not perm_id and trade.order.permId:
                con.execute(
                    "UPDATE orders SET perm_id = ? WHERE order_id = ?",
                    [trade.order.permId, order_id],
                )
            st = trade.orderStatus
            filled = float(getattr(st, "filled", 0) or 0)
            price = st.avgFillPrice or None
            # A completed order reports neither its shares nor its price: its executions do.
            fills = executed.get(trade.order.permId)
            if fills is not None:
                filled = filled or fills.shares
                price = price or fills.price
            if st.status == "Filled":
                con.execute(
                    """UPDATE orders SET status = 'filled', filled_at = ?, fill_price = ?,
                       filled_qty = ?, detail = ? WHERE order_id = ?""",
                    [datetime.now(), price, filled or qty, st.status, order_id],
                )
                results.append(f"{ticker}: FILLED @ {price if price is not None else '?'}")
                continue
            if st.status not in ("Cancelled", "ApiCancelled", "Inactive"):
                results.append(f"{ticker}: still {st.status}")
                continue
            # Shares filled before the order ended are moi's own trade: record them, so
            # they are neither taken for a trade made by hand nor bought again.
            part_fill = f" after {filled:g} of {qty:g} shares" if filled else ""
            if filled:
                con.execute(
                    "UPDATE orders SET filled_qty = ?, filled_at = ?, fill_price = ? "
                    "WHERE order_id = ?",
                    [filled, datetime.now(), price, order_id],
                )
            # A cancellation moi asked for (to re-price the order) and saw confirmed only
            # now is not a cancel by hand: what is left goes back on the list too.
            repriced = asked_to_cancel and st.status in CANCELLED
            lapsed = _lapsed(st.status, trade, created_at, session_end)
            if (lapsed or repriced) and suggestion_id in retry:
                reason = (
                    "unfilled at the close" if lapsed else "re-priced: cancelled for a new price"
                )
                con.execute(
                    "UPDATE orders SET status = 'expired', detail = ? WHERE order_id = ?",
                    [reason + part_fill, order_id],
                )
                con.execute(
                    "UPDATE suggestions SET status = 'APPROVED' "
                    "WHERE id = ? AND status = 'EXECUTED'",
                    [suggestion_id],
                )
                when = "at the next open" if lapsed else "at the price now"
                results.append(
                    f"{ticker}: EXPIRED{part_fill or ' unfilled'} — the rest is re-priced "
                    f"{when} (revoke it on the approval page to stop it)"
                )
                continue
            con.execute(
                "UPDATE orders SET status = 'cancelled', detail = ? WHERE order_id = ?",
                [st.status + part_fill, order_id],
            )
            results.append(
                f"{ticker}: {st.status}{part_fill} — suggestion {suggestion_id} is not "
                "sent again; review it"
            )
    return results


# --------------------------------------------------------------------------- #
# Execution (broker side)
# --------------------------------------------------------------------------- #
def resolve_order(con: duckdb.DuckDBPyConnection, order_id: str, outcome: str) -> str:
    """Settle by hand an order the broker has no record of, after checking TWS.

    Without this, an order journaled as sent that never reached the broker (or whose
    record TWS no longer returns) blocks its ticker for every later week.

    ``unsent`` is for an order that never reached the broker while its approval still
    stands: the order is closed as an ``error`` (it frees the daily cap) and its
    suggestion goes back to approved, so the next run sends it. ``cancelled`` closes the
    order and sends nothing again.
    """
    outcome = outcome.strip().lower()
    if outcome not in ("cancelled", "filled", "unsent"):
        raise SafetyError("an order can be resolved as 'cancelled', 'filled' or 'unsent'")
    row = con.execute("SELECT ticker, status FROM orders WHERE order_id = ?", [order_id]).fetchone()
    if row is None:
        raise SafetyError(f"no order {order_id!r}")
    ticker, status = str(row[0]), str(row[1])
    if status not in ("submitted", "unknown"):
        raise SafetyError(f"order {order_id} is already {status}")
    stored = "error" if outcome == "unsent" else outcome
    con.execute(
        """UPDATE orders SET status = ?, detail = ?,
           filled_at = CASE WHEN ? = 'filled' THEN ? ELSE filled_at END
           WHERE order_id = ?""",
        [
            stored,
            "resolved by hand" + (": never reached the broker" if outcome == "unsent" else ""),
            outcome,
            datetime.now(),
            order_id,
        ],
    )
    again = ""
    if outcome == "unsent":
        con.execute(
            """UPDATE suggestions SET status = 'APPROVED'
               WHERE status = 'EXECUTED'
                 AND id = (SELECT suggestion_id FROM orders WHERE order_id = ?)""",
            [order_id],
        )
        again = "; its suggestion is approved again and goes out at the next run"
    log.warning("order_resolved_by_hand", order_id=order_id, ticker=ticker, outcome=outcome)
    said = "never sent" if outcome == "unsent" else stored
    return f"{ticker}: order {order_id} marked {said}{again}"


@dataclass(frozen=True)
class Executed:
    """What the broker executed of one order: its ids, the shares and their average price."""

    symbol: str
    order_id: int
    perm_id: int
    shares: float
    price: float | None


def _executions(ib: Any) -> dict[int, Executed]:
    """This session's executions, summed per order and keyed by permId.

    Empty when the broker cannot list them: the caller then matches on what it has.
    """
    try:
        fills = list(ib.reqExecutions())
    except Exception as exc:
        log.warning("executions_unavailable", error=str(exc)[:120])
        return {}
    totals: dict[int, tuple[str, int, float, float]] = {}
    for fill in fills:
        ex = fill.execution
        if not ex.permId:
            continue
        _, _, shares, cost = totals.get(ex.permId, ("", 0, 0.0, 0.0))
        totals[ex.permId] = (
            str(fill.contract.symbol),
            int(ex.orderId or 0),
            shares + float(ex.shares),
            cost + float(ex.shares) * float(ex.price),
        )
    return {
        perm: Executed(symbol, order_id, perm, shares, cost / shares if shares else None)
        for perm, (symbol, order_id, shares, cost) in totals.items()
    }


LATE_CANCEL = timedelta(minutes=2)  # a cancel this close to the bell is the close itself


def _cancelled_at(trade: object) -> datetime | None:
    """When the broker logged the cancellation, as local time; None when not known."""
    for entry in reversed(list(getattr(trade, "log", None) or [])):
        if getattr(entry, "status", "") in ("Cancelled", "ApiCancelled") and entry.time:
            stamp: datetime = entry.time
            return stamp.astimezone().replace(tzinfo=None) if stamp.tzinfo else stamp
    return None


def _lapsed(status: str, trade: object, created_at: datetime, session_end: datetime | None) -> bool:
    """A one-day order the market closed on, as opposed to one cancelled by hand.

    It was sent before the session that just ended closed, and the broker cancelled it
    at the close. When the broker's log gives the cancel time, a cancel well before the
    close was a person's; without a log the close is assumed.
    """
    if status != "Cancelled" or session_end is None or created_at >= session_end:
        return False
    cancelled = _cancelled_at(trade)
    return cancelled is None or cancelled >= session_end - LATE_CANCEL


def _ended_unseen(
    tif: str | None, perm_id: int | None, created_at: datetime, session_end: datetime | None
) -> bool:
    """A one-day order the broker took (it has a permId) before a close that has passed.

    Such an order cannot be live any more. One sent on another footing (good till
    cancelled, or journaled before its lifetime was recorded) is left to be looked at.
    """
    return bool(tif == "DAY" and perm_id and session_end is not None and created_at < session_end)


def _pick_account(configured: str | None, accounts: list[str]) -> str:
    """The account orders go to: it must be one this broker session actually manages."""
    if not accounts:
        raise SafetyError("the broker session reports no managed accounts")
    if configured:
        if configured not in accounts:
            raise SafetyError(
                f"configured account {configured!r} is not managed by this broker session "
                "— check MOI_IBKR__ACCOUNT against the account TWS is logged in to"
            )
        return configured
    if len(accounts) > 1:
        raise SafetyError(
            f"this login manages {len(accounts)} accounts — set MOI_IBKR__ACCOUNT to choose one"
        )
    return accounts[0]


def _working_tickers(con: duckdb.DuckDBPyConnection) -> set[str]:
    """Tickers with an order that may still be live at the broker."""
    return {
        str(t)
        for (t,) in con.execute(
            "SELECT DISTINCT ticker FROM orders WHERE status IN ('submitted', 'unknown')"
        ).fetchall()
    }


def outdated_suggestions(con: duckdb.DuckDBPyConnection) -> set[str]:
    """Approved suggestions from before the latest weekly run.

    The risk rules bind when a suggestion is created. A later run re-evaluates them
    (a stop may have hit, the drawdown ladder may have engaged), so an approval given
    against an earlier run no longer says what the rules allow. That holds for a run
    that proposed nothing, too: the latest run is when the report was last built on a
    live book, not when the newest suggestion was made.

    Stop exits queued under the standing approval are not part of any weekly run: they
    neither date the latest run nor go out of date with it (their rule is re-read every
    day, see ``standing.queue_stop_exits``).
    """
    from moi.db import get_control
    from moi.schedule.sitting import READY_KEY

    latest = con.execute(
        "SELECT max(created_at) FROM suggestions WHERE coalesce(origin, 'weekly') != 'stop'"
    ).fetchone()
    runs = [latest[0]] if latest and latest[0] else []
    raw = get_control(con, READY_KEY)
    if raw:
        with contextlib.suppress(ValueError):
            runs.append(datetime.fromisoformat(raw))
    if not runs:
        return set()
    return {
        str(i)
        for (i,) in con.execute(
            """SELECT id FROM suggestions
               WHERE status = 'APPROVED' AND coalesce(origin, 'weekly') != 'stop'
                 AND created_at < ? - INTERVAL 1 HOUR""",
            [max(runs)],
        ).fetchall()
    }


def pending_buys(con: duckdb.DuckDBPyConnection) -> float:
    """Cash already promised to buys that were sent and have not filled yet."""
    row = con.execute(
        """SELECT coalesce(sum(est_value), 0) FROM orders
           WHERE side = 'BUY' AND status IN ('submitted', 'unknown')"""
    ).fetchone()
    return float(row[0]) * (1 + SLIPPAGE_GUARD) if row else 0.0


def _quotes(tickers: Collection[str]) -> dict[str, float]:
    """Fresh quotes for ``tickers``; empty when the source does not answer."""
    try:
        from moi.ingest.quotes import latest_prices

        return latest_prices(tickers)
    except Exception as exc:  # pricing falls back to the broker's mark or the stored close
        log.warning("quotes_unavailable", error=str(exc)[:120])
        return {}


@contextlib.contextmanager
def _trading_connection(armed: bool) -> Any:
    """The broker session orders are placed in. The armed run always uses one client id,
    so a later run can cancel and re-price what an earlier one sent."""
    from moi.ingest.ibkr import ib_connection

    # ``strict``: a session whose start-up requests (positions, orders) did not all come
    # back is refused. Orders are sized from the positions, and an empty list read as
    # "nothing held" would buy a position a second time.
    client_id = get_settings().ibkr.client_id + TRADE_CLIENT_OFFSET if armed else None
    with contextlib.ExitStack() as stack:
        try:
            ib = stack.enter_context(ib_connection(client_id=client_id, strict=True))
        except ConnectionError:
            if not armed:
                raise
            # The broker frees a client id a moment after the last session under it ends
            # (the re-pricing step, just before the send): try once more.
            time.sleep(RECONNECT_WAIT)
            ib = stack.enter_context(ib_connection(client_id=client_id, strict=True))
        yield ib


def reprice_working(
    con: duckdb.DuckDBPyConnection,
    retry: Collection[str],
    *,
    wide: Collection[str] = (),
) -> list[str]:
    """Check every one-day order still live against the price now.

    An order of the armed batch (``retry``) that has not filled since an earlier run,
    and whose limit is on the wrong side of the price now (a sell above it, a buy below
    it), will not fill where it is. It is cancelled, and once the broker confirms the
    cancellation it is marked ``expired`` with its suggestion back on the work list:
    the send that follows sizes it from the live position and prices it from the price
    now. Shares it filled before the cancellation are recorded. An order whose limit
    can still fill is left alone, and so is one whose cancellation the broker has not
    confirmed (it keeps blocking its ticker; the fill sync settles it when the broker
    does). Nothing is sent here, and nothing is cancelled where the send that follows is
    not allowed (kill switch, order placement off). ``wide`` names the stop exits, which
    carry the wider slippage.
    """
    rows = [
        row
        for row in con.execute(
            """SELECT order_id, perm_id, ticker, side, quantity, limit_price, suggestion_id
               FROM orders
               WHERE status = 'submitted' AND tif = 'DAY' AND perm_id IS NOT NULL"""
        ).fetchall()
        if row[6] in retry
    ]
    settings = get_settings()
    if not rows or kill_switch_on(con) or settings.ibkr.readonly:
        return []  # where nothing may be sent, nothing at the broker is touched
    quotes = _quotes([row[2] for row in rows])
    results: list[str] = []
    with _trading_connection(True) as ib:
        account = _pick_account(settings.ibkr.account, list(ib.managedAccounts()))
        price_now = {**quotes, **broker_marks(ib, account)}
        ib.reqOpenOrders()  # this client's own orders: the only ones it may cancel
        ib.sleep(1)
        own = settings.ibkr.client_id + TRADE_CLIENT_OFFSET
        mine = {
            t.order.permId: t
            for t in ib.openTrades()
            if t.order.permId and getattr(t.order, "clientId", own) == own
        }
        for order_id, perm_id, ticker, side, qty, limit, suggestion_id in rows:
            trade = mine.get(perm_id)
            if trade is None:
                continue  # filled, ended, or sent by another session: sync_fills settles it
            now = price_now.get(ticker)
            if not now or not limit:
                results.append(f"{ticker}: still working; no price now to check it against")
                continue
            if (side == "SELL" and limit <= now) or (side == "BUY" and limit >= now):
                continue  # the limit can fill at the price now
            slippage = STOP_SLIPPAGE if suggestion_id in wide else SLIPPAGE_GUARD
            fresh = round(now * (1 - slippage) if side == "SELL" else now * (1 + slippage), 2)
            # Stamped first: if this run ends before the broker answers, the next fill
            # sync still knows the cancellation was moi's own.
            con.execute(
                "UPDATE orders SET detail = ? WHERE order_id = ?", [CANCEL_REQUESTED, order_id]
            )
            status = _cancel_and_wait(ib, trade)
            filled = _filled_shares(trade)
            price = getattr(trade.orderStatus, "avgFillPrice", None) or None
            if status == "Filled" or filled >= float(qty) > 0:
                con.execute(
                    """UPDATE orders SET status = 'filled', filled_at = ?, fill_price = ?,
                       filled_qty = ?, detail = ? WHERE order_id = ?""",
                    [datetime.now(), price, filled or qty, "Filled", order_id],
                )
                results.append(f"{ticker}: FILLED @ {price if price is not None else '?'}")
                continue
            if status != "Cancelled":
                results.append(
                    f"{ticker}: still working at {limit:g} against {now:.2f} now; its "
                    "cancellation is not confirmed yet, so nothing new is sent for it. It "
                    "is checked again at the next run"
                )
                continue
            part_fill = f" after {filled:g} of {qty:g} shares" if filled else ""
            con.begin()
            try:
                con.execute(
                    """UPDATE orders SET status = 'expired', detail = ?, filled_qty = ?,
                       fill_price = ?, filled_at = ? WHERE order_id = ?""",
                    [
                        f"re-priced: limit {limit:g} against {now:.2f} now" + part_fill,
                        filled or None,
                        price if filled else None,
                        datetime.now() if filled else None,
                        order_id,
                    ],
                )
                con.execute(
                    "UPDATE suggestions SET status = 'APPROVED' "
                    "WHERE id = ? AND status = 'EXECUTED'",
                    [suggestion_id],
                )
                con.commit()
            except Exception:
                con.rollback()
                raise
            results.append(
                f"{ticker}: RE-PRICED — {side.lower()} limit {limit:g} was not reachable at "
                f"{now:.2f}{part_fill}; cancelled, and sent again at about {fresh:g}"
            )
            log.info("order_repriced", ticker=ticker, old=limit, now=now)
    return results


def _filled_shares(trade: Any) -> float:
    """Shares an order has filled: the larger of its status and its own executions."""
    reported = float(getattr(trade.orderStatus, "filled", 0) or 0)
    fills = getattr(trade, "fills", None) or []
    return max(reported, sum(float(f.execution.shares) for f in fills))


def cancel_confirmed(ib: Any, trade: Any) -> bool:
    """Whether the broker itself says this order is cancelled.

    The client library marks an order cancelled on any error the broker returns for it,
    and that includes a refused cancellation of an order that is still live. So the
    status alone is not trusted: the open orders are asked for again, and an order still
    on that list is not cancelled.
    """
    if str(trade.orderStatus.status or "") not in CANCELLED:
        return False
    perm, number = trade.order.permId, getattr(trade.order, "orderId", None)
    for other in ib.reqOpenOrders() or []:
        if (perm and other.order.permId == perm) or (
            not perm and number and getattr(other.order, "orderId", None) == number
        ):
            return False
    return True


def _cancel_and_wait(ib: Any, trade: Any) -> str:
    """Ask the broker to cancel one live order.

    Returns ``Filled``, ``Cancelled`` (the broker confirms it is gone) or an empty string:
    not confirmed, the order may still be live.
    """
    status = str(trade.orderStatus.status or "")
    if status == "Filled":
        return status
    if status != "PendingCancel":  # one already being cancelled is not asked twice
        ib.cancelOrder(trade.order)
    for _ in range(CANCEL_POLLS):
        status = str(trade.orderStatus.status or "")
        if status == "Filled" or status in CANCELLED:
            break
        ib.sleep(0.5)
    status = str(trade.orderStatus.status or "")
    if status == "Filled":
        return status
    return "Cancelled" if cancel_confirmed(ib, trade) else ""


def execute_approved(
    con: duckdb.DuckDBPyConnection,
    confirm: Callable[[str, list[PlannedOrder]], bool] | None = None,
    *,
    armed: bool = False,
) -> list[str]:
    """Plan every approved-unexecuted suggestion, then submit. Returns summary lines.

    Two phases: all orders are planned first (so ``confirm`` — if given — sees the
    complete batch: account + orders + total dollars before anything is sent), then
    placed one by one with a kill-switch re-check before each submission.

    ``armed=True`` is the unattended path: only suggestions in the batch the owner
    armed, and stop exits under the owner's standing approval, are considered. That
    advance confirmation stands in for the unlock window, and orders last one day so an
    unfilled one is re-priced instead of lingering.
    """
    from ib_async import LimitOrder, Stock

    from moi.execute.backstop import release
    from moi.execute.queue import approved_unexecuted
    from moi.execute.standing import open_stop_ids, standing

    settings = get_settings()
    work = approved_unexecuted(con)
    stop_ids = open_stop_ids(con)
    if armed:
        from moi.execute.arming import armed_batch

        batch = armed_batch()
        allowed = set(batch.ids) if batch is not None else set()
        if standing() is not None:
            allowed |= stop_ids
        work = [row for row in work if row[0] in allowed]
        if not work:
            return [NOTHING_ARMED]
    if not work:
        return ["nothing approved to execute"]
    if kill_switch_on(con):
        raise SafetyError("kill switch is ON — all trading blocked")
    if settings.ibkr.readonly:
        raise SafetyError(
            "ibkr.readonly is true — set MOI_IBKR__READONLY=false to let moi place orders"
        )

    results: list[str] = []
    tif = "DAY" if armed else "GTC"
    quotes = _quotes([ticker for _sid, ticker, *_ in work])
    with _trading_connection(armed) as ib:
        accounts = list(ib.managedAccounts())
        account = _pick_account(settings.ibkr.account, accounts)
        # Paper is a property of the broker session, never of a label in the config: a
        # leftover DU... account name must not wave a live login past the live rails.
        paper = all(a.startswith("DU") for a in accounts)
        if not paper and not settings.allow_live:
            raise SafetyError(
                f"account {account!r} is not a paper account (DU...) and allow_live is false"
            )
        if not paper and settings.trading_unlock_key and not armed:
            until = trading_unlocked_until()
            if until is None:
                raise SafetyError(
                    "trading is LOCKED — run `moi unlock` (or use the dashboard sidebar) "
                    f"to open a {settings.trading_unlock_minutes}-minute execution window"
                )
            log.info("trading_window_open", until=until.isoformat(timespec="seconds"))
        # Everything is read for the one account the orders go to; options and other
        # non-stock positions on the same symbol must not be mistaken for shares.
        rows = list(ib.accountSummary(account))
        summary = {r.tag: r.value for r in rows}
        # Prices are in USD: an account reported in another currency would size every
        # order wrong by the exchange rate.
        currencies = {
            getattr(r, "currency", "USD") or "USD"
            for r in rows
            if r.tag in ("NetLiquidation", "TotalCashValue")
        }
        if currencies - {"USD"}:
            raise SafetyError(
                f"the account reports its value in {', '.join(sorted(currencies))}, not USD "
                "— moi sizes orders in USD and refuses to guess an exchange rate"
            )
        net_liq = float(summary.get("NetLiquidation", 0) or 0)
        held: dict[str, float] = {}
        for p in ib.positions(account):
            if getattr(p.contract, "secType", "STK") == "STK":
                held[p.contract.symbol] = held.get(p.contract.symbol, 0.0) + float(p.position)
        # A buy sent an hour ago that has not filled has not left the cash balance yet.
        cash = float(summary.get("TotalCashValue", 0) or 0) - pending_buys(con)
        # The price now: the broker's mark for a share held, a fresh quote otherwise.
        price_now = {**quotes, **broker_marks(ib, account)}

        # One order per ticker: sizing reads the holdings once, so a second approved
        # suggestion for the same name (last week's, or a rerun) would buy the full
        # delta again. The newest approval wins; an order still working blocks both.
        newest = {ticker: suggestion_id for suggestion_id, ticker, *_ in work}
        working = _working_tickers(con)
        outdated = outdated_suggestions(con)

        # Phase 1: plan the whole batch (nothing journaled or sent yet). Sells first,
        # so a reader of the confirmation sees what is being raised before what is spent.
        # The cash ETF is bought last: it parks what the other buys leave.
        def order_of(row: tuple[Any, ...]) -> int:
            if row[2] in ("SELL", "TRIM"):
                return 0
            return 2 if is_cash_etf(con, row[1]) else 1

        work = sorted(work, key=order_of)
        plans: list[PlannedOrder] = []
        batch_total = journaled_today(con)
        buy_total = 0.0
        for suggestion_id, ticker, action, _cw, tw in work:
            try:
                if ticker in working:
                    raise SafetyError(
                        "an earlier order for this ticker is still working — "
                        "run `moi orders --sync` first"
                    )
                if suggestion_id in outdated:
                    raise SafetyError(
                        "the weekly report ran again after this suggestion was made, so the "
                        "rules have been re-evaluated — approve from the current queue instead"
                    )
                if newest[ticker] != suggestion_id:
                    raise SafetyError(
                        "a newer approved suggestion exists for this ticker — reject this one"
                    )
                is_stop = suggestion_id in stop_ids
                if is_stop and (action != "SELL" or (tw or 0.0) > 0):
                    raise SafetyError("a standing stop exit can only sell a whole position")
                plan = plan_order(
                    con,
                    suggestion_id=suggestion_id,
                    ticker=ticker,
                    action=action,
                    target_weight=tw or 0.0,
                    net_liquidation=net_liq,
                    held_quantity=held.get(ticker, 0.0),
                    spent_today=batch_total,
                    slippage=STOP_SLIPPAGE if is_stop else SLIPPAGE_GUARD,
                    cash=cash - buy_total,
                    broker_price=price_now.get(ticker),
                )
                check_cash(plan, cash=cash, already_buying=buy_total)
                batch_total += plan.est_value
                if plan.side == "BUY":
                    buy_total += plan.est_value
                plans.append(plan)
            except SafetyError as exc:
                log.warning("order_refused", ticker=ticker, reason=str(exc))
                results.append(f"REFUSED {ticker}: {exc}")

        if not plans:
            return results or ["nothing to execute"]
        if confirm is not None and not confirm(account, plans):
            results.append("aborted before submission — no orders sent")
            return results

        # Rail 8, at the last moment: the stop order resting at the broker for a ticker
        # about to be sold is cancelled first, and its sale waits if that is not certain.
        held_up = release(con, sorted({p.ticker for p in plans if p.side == "SELL"}))
        for plan in plans:
            if plan.ticker in held_up:
                log.warning("order_refused", ticker=plan.ticker, reason=held_up[plan.ticker])
                results.append(f"REFUSED {plan.ticker}: {held_up[plan.ticker]}")
        plans = [p for p in plans if p.ticker not in held_up]

        # What the broker says about an order arrives on its error channel, keyed by the
        # order's id: kept, so a refusal is journaled with its reason.
        said: dict[int, str] = {}

        def heard(req_id: int, code: int, message: str, *_rest: object) -> None:
            said[int(req_id)] = f"{code}: {message}"[:200]

        errors = getattr(ib, "errorEvent", None)
        if errors is not None:
            errors += heard

        # Phase 2: journal + place, re-checking the kill switch before every order.
        for plan in plans:
            if kill_switch_on(con):
                results.append(f"HALTED before {plan.ticker}: kill switch flipped ON")
                break
            order_id = journal_order(con, plan, account, "submitted", tif=tif)
            placed = False
            try:
                contract = Stock(plan.ticker, "SMART", "USD")
                order = LimitOrder(
                    plan.side,
                    plan.quantity,
                    plan.limit_price,
                    tif=tif,
                    account=account,
                )
                # Conservative: once placeOrder is invoked the order may have reached
                # the broker even if the call itself raises mid-transmit.
                placed = True
                trade = ib.placeOrder(contract, order)
                for _ in range(10):  # wait for the broker to assign a durable permId
                    if trade.order.permId:
                        break
                    ib.sleep(0.5)
                answer = str(trade.orderStatus.status or "")
                reason = said.get(int(trade.order.orderId or 0), "")
                if not trade.order.permId and answer in TURNED_DOWN:
                    # Nothing is live at the broker, so this is a clean 'error': the
                    # suggestion stays approved and is tried again at the next run. The
                    # rest of the batch would meet the same refusal, so it waits too.
                    con.execute(
                        "UPDATE orders SET status = 'error', ib_order_id = ?, detail = ? "
                        "WHERE order_id = ?",
                        [
                            trade.order.orderId,
                            f"turned down by the broker: {reason or answer}",
                            order_id,
                        ],
                    )
                    results.append(
                        f"ERROR {plan.ticker}: the broker turned the order down "
                        f"({reason or answer}) — nothing was sent, and the batch stops here"
                    )
                    log.warning("order_turned_down", ticker=plan.ticker, reason=reason or answer)
                    break
                if not trade.order.permId and answer in UNACKNOWLEDGED:
                    # It may still be sitting in TWS: 'unknown' keeps it counted and keeps
                    # its ticker from being sent twice. No further order goes to a broker
                    # that is not answering.
                    con.execute(
                        "UPDATE orders SET status = 'unknown', ib_order_id = ?, detail = ? "
                        "WHERE order_id = ?",
                        [
                            trade.order.orderId,
                            "not acknowledged by the broker" + (f" ({reason})" if reason else ""),
                            order_id,
                        ],
                    )
                    results.append(
                        f"UNKNOWN {plan.ticker}: TWS did not acknowledge the order"
                        + (f" ({reason})" if reason else "")
                        + " — it is not at the broker unless TWS is holding it for you. Check "
                        "TWS (a dialog, a read-only login, the API settings), then "
                        "`moi orders --resolve`. The batch stops here"
                    )
                    log.warning("order_unacknowledged", ticker=plan.ticker, reason=reason)
                    break
                con.execute(
                    "UPDATE orders SET ib_order_id = ?, perm_id = ?, detail = ? WHERE order_id = ?",
                    [
                        trade.order.orderId,
                        trade.order.permId or None,
                        trade.orderStatus.status,
                        order_id,
                    ],
                )
                # A part of a larger order leaves its suggestion open: the next run sends
                # the next part once this one has filled.
                if not plan.partial:
                    con.execute(
                        "UPDATE suggestions SET status = 'EXECUTED' WHERE id = ?",
                        [plan.suggestion_id],
                    )
                results.append(
                    f"SUBMITTED {plan.side} {plan.quantity} {plan.ticker} @ {plan.limit_price}"
                    + (" (part of a larger order; the rest follows)" if plan.partial else "")
                )
                log.info("order_submitted", ticker=plan.ticker, qty=plan.quantity)
            except Exception as exc:
                # After placeOrder the order may be live at the broker: 'unknown' keeps
                # it counted against the daily cap and blocks re-queue until sync_fills
                # resolves it. Only a pre-placement failure is a clean 'error'.
                status = "unknown" if placed else "error"
                con.execute(
                    "UPDATE orders SET status = ?, detail = ? WHERE order_id = ?",
                    [status, str(exc)[:300], order_id],
                )
                tag = "UNKNOWN (order may be live — run `moi orders --sync`)" if placed else "ERROR"
                results.append(f"{tag} {plan.ticker}: {exc}")
        if errors is not None:
            errors -= heard
    return results
