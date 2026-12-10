"""Stops that act without the weekly sitting: the standing approval for stop exits and
the backstop stop orders resting at the broker."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

import moi.ingest.ibkr as ibkr_mod
import moi.risk.engine as engine
import moi.risk.policy as policy_mod
from moi.config import get_settings
from moi.execute import backstop, standing
from moi.execute.executor import (
    STOP_SLIPPAGE,
    execute_approved,
    outdated_suggestions,
    set_kill_switch,
    unlock_trading,
)
from moi.execute.queue import decide
from moi.report import digest, notify
from moi.risk.policy import Cluster, ExitRules, RiskPolicy
from moi.schedule import trade

KEY = "open-sesame"
ACCOUNT = "U9999999"
NET_LIQ = 100_000.0
NOW = datetime.now().replace(microsecond=0)
MONDAY_OPEN = datetime(2026, 12, 7, 9, 40, tzinfo=ZoneInfo("America/New_York"))


class _Broker:
    """A live session that keeps its orders, so they can be cancelled and filled."""

    def __init__(self) -> None:
        self.held: dict[str, float] = {}
        self.orders: list[Any] = []
        self.clients: list[int | None] = []
        self.cancels = True  # False: the broker never confirms a cancellation
        # True: the broker refuses the cancellation and the order stays live, while the
        # client library shows it as cancelled (it does so on any error for an order).
        self.refuses = False
        self.marks: dict[str, float] = {}  # the broker's own price per share
        self.status_for_stops = "PreSubmitted"
        self._next = 1000

    def managedAccounts(self) -> list[str]:
        return [ACCOUNT]

    def accountSummary(self, account: str = "") -> list[Any]:
        return [
            SimpleNamespace(tag="NetLiquidation", value=str(NET_LIQ)),
            SimpleNamespace(tag="TotalCashValue", value=str(NET_LIQ)),
        ]

    def positions(self, account: str = "") -> list[Any]:
        return [
            SimpleNamespace(contract=SimpleNamespace(symbol=t, secType="STK"), position=q)
            for t, q in self.held.items()
        ]

    def portfolio(self) -> list[Any]:
        return [
            SimpleNamespace(
                account=ACCOUNT,
                contract=SimpleNamespace(symbol=t, secType="STK"),
                position=self.held.get(t, 0.0),
                marketPrice=price,
            )
            for t, price in self.marks.items()
        ]

    def sleep(self, _s: float) -> None:
        return None

    def reqAllOpenOrders(self) -> None:
        return None

    def trades(self) -> list[Any]:
        return list(self.orders)

    def reqCompletedOrders(self, apiOnly: bool = False) -> list[Any]:
        return []

    def placeOrder(self, contract: Any, order: Any) -> Any:
        self._next += 1
        order.orderId = order.permId = self._next
        status = self.status_for_stops if order.orderType == "TRAIL" else "Submitted"
        placed = SimpleNamespace(
            contract=contract,
            order=order,
            orderStatus=SimpleNamespace(status=status, avgFillPrice=0.0, filled=0.0),
            fills=[],
            log=[],
        )
        self.orders.append(placed)
        return placed

    def cancelOrder(self, order: Any) -> None:
        for placed in self.orders:
            if placed.order is order and self.refuses:
                placed.orderStatus.status = "Cancelled"
                placed.live = True
            elif placed.order is order and self.cancels:
                placed.orderStatus.status = "Cancelled"

    def reqOpenOrders(self) -> list[Any]:
        """What the broker itself still lists as live."""
        return [
            o
            for o in self.orders
            if getattr(o, "live", False)
            or o.orderStatus.status not in ("Cancelled", "Filled", "Inactive")
        ]

    # helpers for the tests
    def stops(self, live_only: bool = True) -> list[Any]:
        return [
            o
            for o in self.orders
            if o.order.orderType == "TRAIL"
            and (not live_only or o.orderStatus.status not in ("Cancelled", "Filled", "Inactive"))
        ]

    def fill(self, placed: Any, price: float) -> None:
        placed.orderStatus.status = "Filled"
        placed.orderStatus.avgFillPrice = price
        placed.orderStatus.filled = placed.order.totalQuantity


@pytest.fixture()
def broker(monkeypatch: pytest.MonkeyPatch) -> _Broker:
    """A live account with an unlock key, order placement on, and a 25% backstop."""
    ib = _Broker()

    @contextmanager
    def connection(
        settings: Any = None, *, client_id: int | None = None, strict: bool = False
    ) -> Any:
        ib.clients.append(client_id)
        yield ib

    s = get_settings()
    monkeypatch.setattr(ibkr_mod, "ib_connection", connection)
    monkeypatch.setattr(s.ibkr, "readonly", False)
    monkeypatch.setattr(s.ibkr, "account", None)
    monkeypatch.setattr(s, "allow_live", True)
    monkeypatch.setattr(s, "trading_unlock_key", KEY)
    rules = RiskPolicy(
        policy_start=date(2026, 1, 1),
        exit=ExitRules(broker_stop=0.25),
        clusters={"ai_tech": Cluster(proxy="SMH", universe=True, weights={"SMH": 1.0})},
    )
    monkeypatch.setattr(policy_mod, "get_policy", lambda: rules)
    monkeypatch.setattr(engine, "get_policy", lambda: rules)
    return ib


@pytest.fixture()
def sent(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    out: list[str] = []

    def capture(text: str, **_: Any) -> bool:
        out.append(text)
        return True

    monkeypatch.setattr(notify, "send", capture)
    monkeypatch.setattr(trade, "send", capture)
    monkeypatch.setattr(digest, "send", capture)
    return out


def _hold(db: Any, broker: _Broker, ticker: str, quantity: float, closes: list[float]) -> None:
    """A universe stock held for as long as ``closes`` runs, ending today."""
    db.execute(
        "INSERT OR REPLACE INTO universe (ticker, is_benchmark, active) VALUES (?, FALSE, TRUE)",
        [ticker],
    )
    start = NOW.date() - timedelta(days=len(closes) - 1)
    for i, px in enumerate(closes):
        db.execute(
            "INSERT OR REPLACE INTO prices_daily (ticker, date, close, source) "
            "VALUES (?, ?, ?, 't')",
            [ticker, start + timedelta(days=i), px],
        )
    for taken_at in (NOW - timedelta(days=len(closes) - 1), NOW - timedelta(hours=1)):
        db.execute(
            """INSERT OR REPLACE INTO portfolio_snapshots
               (taken_at, account, ticker, quantity, avg_cost, market_value, net_liquidation)
               VALUES (?, ?, ?, ?, 1, ?, ?)""",
            [taken_at, ACCOUNT, ticker, quantity, quantity * closes[-1], NET_LIQ],
        )
    broker.held[ticker] = quantity


FALLEN = [90.0, 100.0, 95.0, 78.0]  # 22% below its high: past the 20% rule
STEADY = [90.0, 100.0, 95.0, 90.0]  # 10% below its high: inside it


def _stop_rows(db: Any) -> list[tuple[Any, ...]]:
    return db.execute(
        "SELECT ticker, action, target_weight, status, thesis FROM suggestions "
        "WHERE origin = 'stop' ORDER BY created_at"
    ).fetchall()


# ---- the standing approval ----------------------------------------------------------


def test_the_standing_approval_needs_the_key_and_order_placement(
    broker: _Broker, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(standing.SafetyError, match="invalid unlock key"):
        standing.grant("wrong")
    assert standing.standing() is None
    monkeypatch.setattr(get_settings().ibkr, "readonly", True)
    with pytest.raises(standing.SafetyError, match="switched off"):
        standing.grant(KEY)
    monkeypatch.setattr(get_settings().ibkr, "readonly", False)
    assert standing.grant(KEY) == standing.standing()
    standing.revoke()
    assert standing.standing() is None


def test_an_edited_or_re_keyed_standing_file_is_not_honoured(
    broker: _Broker, monkeypatch: pytest.MonkeyPatch
) -> None:
    standing.grant(KEY)
    text = standing.STANDING_FILE.read_text()
    standing.STANDING_FILE.write_text(text.replace(str(NOW.year), str(NOW.year + 1)))
    assert standing.standing() is None
    standing.STANDING_FILE.write_text(text)
    assert standing.standing() is not None
    monkeypatch.setattr(get_settings(), "trading_unlock_key", "another key")
    assert standing.standing() is None


def test_without_the_standing_approval_a_stop_only_reports(
    db: Any, broker: _Broker, sent: list[str]
) -> None:
    _hold(db, broker, "AAA", 10, FALLEN)
    assert standing.queue_stop_exits(db) == []
    assert _stop_rows(db) == [] and sent == []


def test_a_position_past_its_stop_is_queued_approved_once(
    db: Any, broker: _Broker, sent: list[str]
) -> None:
    _hold(db, broker, "AAA", 10, FALLEN)
    _hold(db, broker, "BBB", 20, STEADY)
    standing.grant(KEY)
    assert standing.queue_stop_exits(db) == ["AAA"]
    [(ticker, action, target, status, thesis)] = _stop_rows(db)
    assert (ticker, action, target, status) == ("AAA", "SELL", 0.0, "APPROVED")
    assert "trailing stop" in thesis  # what the re-buy lockout looks for
    assert len(sent) == 1 and "SELL AAA" in sent[0]
    assert standing.queue_stop_exits(db) == []  # the next hourly run adds nothing
    assert len(_stop_rows(db)) == 1 and len(sent) == 1


def test_a_sale_already_armed_in_the_weekly_batch_is_not_queued_twice(
    db: Any, broker: _Broker, sent: list[str]
) -> None:
    from moi.execute.arming import arm

    _hold(db, broker, "AAA", 10, FALLEN)
    _hold(db, broker, "BBB", 10, FALLEN)
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action, current_weight,
           target_weight, status, decided_at)
           VALUES ('weekly-1', ?, '2026-12-04', 'AAA', 'SELL', 0.02, 0.0, 'APPROVED', ?)""",
        [NOW, NOW],
    )
    arm(db, KEY)
    standing.grant(KEY)
    assert standing.queue_stop_exits(db, NOW) == ["BBB"]  # AAA leaves with the armed batch


def test_the_kill_switch_stops_stop_exits_too(db: Any, broker: _Broker, sent: list[str]) -> None:
    _hold(db, broker, "AAA", 10, FALLEN)
    standing.grant(KEY)
    set_kill_switch(db, True)
    assert standing.queue_stop_exits(db) == []
    assert _stop_rows(db) == []


def test_a_rejected_stop_exit_is_not_queued_again(
    db: Any, broker: _Broker, sent: list[str]
) -> None:
    _hold(db, broker, "AAA", 10, FALLEN)
    standing.grant(KEY)
    standing.queue_stop_exits(db)
    (sid,) = db.execute("SELECT id FROM suggestions WHERE origin = 'stop'").fetchone()
    assert decide(db, sid, "REJECTED")
    assert standing.queue_stop_exits(db) == []
    assert [row[3] for row in _stop_rows(db)] == ["REJECTED"]


def test_a_stop_exit_is_withdrawn_when_the_stop_no_longer_holds(
    db: Any, broker: _Broker, sent: list[str]
) -> None:
    _hold(db, broker, "AAA", 10, FALLEN)
    standing.grant(KEY)
    standing.queue_stop_exits(db)
    db.execute("UPDATE prices_daily SET close = 90 WHERE ticker = 'AAA' AND date = ?", [NOW.date()])
    assert standing.queue_stop_exits(db) == []
    assert [row[3] for row in _stop_rows(db)] == ["SUPERSEDED"]


def test_the_hourly_run_sells_a_stopped_position_with_nothing_armed(
    db: Any, broker: _Broker, sent: list[str]
) -> None:
    _hold(db, broker, "AAA", 10, FALLEN)
    _hold(db, broker, "BBB", 20, STEADY)
    # An ordinary approval that was never armed must stay where it is.
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action, current_weight,
           target_weight, status, decided_at)
           VALUES ('weekly-1', ?, '2026-12-04', 'BBB', 'SELL', 0.02, 0.0, 'APPROVED', ?)""",
        [NOW, NOW],
    )
    standing.grant(KEY)
    lines = trade.run_armed(db, now=MONDAY_OPEN)
    assert [line for line in lines if line.startswith("SUBMITTED")] == [
        f"SUBMITTED SELL 10 AAA @ {78.0 * (1 - STOP_SLIPPAGE):g}"
    ]
    [order] = [o for o in broker.orders if o.order.orderType == "LMT"]
    assert (order.contract.symbol, order.order.action, order.order.tif) == ("AAA", "SELL", "DAY")
    statuses = dict(
        db.execute("SELECT id, status FROM suggestions WHERE ticker = 'BBB'").fetchall()
    )
    assert statuses == {"weekly-1": "APPROVED"}
    assert any("stop exit" in text for text in sent)


def test_a_stop_exit_neither_dates_nor_outlives_the_weekly_run(db: Any, broker: _Broker) -> None:
    _hold(db, broker, "AAA", 10, FALLEN)
    _hold(db, broker, "BBB", 20, STEADY)
    earlier = NOW - timedelta(hours=3)
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action, current_weight,
           target_weight, status, decided_at)
           VALUES ('weekly-1', ?, '2026-12-04', 'BBB', 'SELL', 0.02, 0.0, 'APPROVED', ?)""",
        [earlier, earlier],
    )
    standing.grant(KEY)
    standing.queue_stop_exits(db)
    # The stop exit is newer than the weekly approval and does not void it …
    assert outdated_suggestions(db) == set()
    # … and a weekly run after it voids last week's approvals, not the stop exit.
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action, status)
           VALUES ('weekly-2', ?, '2026-12-11', 'BBB', 'SELL', 'PENDING')""",
        [NOW + timedelta(hours=2)],
    )
    assert outdated_suggestions(db) == {"weekly-1"}


def test_a_standing_approval_never_buys(db: Any, broker: _Broker) -> None:
    _hold(db, broker, "BBB", 20, STEADY)
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action, current_weight,
           target_weight, status, decided_at, origin)
           VALUES ('forged', ?, '2026-12-04', 'BBB', 'BUY', 0.02, 0.05, 'APPROVED', ?, 'stop')""",
        [NOW, NOW],
    )
    standing.grant(KEY)
    lines = execute_approved(db, armed=True)
    assert lines == ["REFUSED BBB: a standing stop exit can only sell a whole position"]
    assert broker.orders == []


# ---- the backstop at the broker -----------------------------------------------------


def test_the_backstop_must_sit_below_the_rule() -> None:
    with pytest.raises(ValueError, match="must be wider"):
        ExitRules(trailing_stop=0.20, broker_stop=0.15)
    assert ExitRules().broker_stop == 0.0  # off unless the policy file sets it


def test_backstops_are_planned_from_the_high_and_skip_what_is_already_leaving(
    db: Any, broker: _Broker
) -> None:
    _hold(db, broker, "AAA", 10, FALLEN)  # past the rule: its exit is on the way
    _hold(db, broker, "BBB", 20.9, STEADY)
    _hold(db, broker, "CCC", 5, STEADY)
    db.execute(
        """INSERT INTO orders (order_id, suggestion_id, created_at, ticker, side, quantity, status)
           VALUES ('o1', 's1', ?, 'CCC', 'SELL', 5, 'submitted')""",
        [NOW],
    )
    broker.held["ZZZ"] = 50  # held at the broker, not something the rules manage
    plans = backstop.plan_backstops(db, broker.held, engine.assess(db), policy_mod.get_policy())
    assert plans == [backstop.StopPlan("BBB", 20, 75.0, 0.25)]


def test_nothing_rests_at_the_broker_without_the_standing_approval(
    db: Any, broker: _Broker
) -> None:
    _hold(db, broker, "BBB", 20, STEADY)
    assert backstop.maintain(db) == []
    assert broker.orders == [] and broker.clients == []


def test_maintain_places_one_trailing_stop_per_position_under_one_client_id(
    db: Any, broker: _Broker
) -> None:
    _hold(db, broker, "BBB", 20, STEADY)
    standing.grant(KEY)
    [line] = backstop.maintain(db)
    assert line.startswith("backstop placed: SELL 20 BBB if it falls to 75.00")
    [stop] = broker.stops()
    o = stop.order
    assert (o.action, o.orderType, o.totalQuantity, o.tif, o.account) == (
        "SELL",
        "TRAIL",
        20,
        "GTC",
        ACCOUNT,
    )
    assert (o.trailingPercent, o.trailStopPrice) == (25.0, 75.0)
    assert backstop.maintain(db) == []  # already in place
    assert len(broker.stops()) == 1
    fixed = get_settings().ibkr.client_id + backstop.STOP_CLIENT_OFFSET
    assert set(broker.clients) == {fixed}


def test_a_changed_position_gets_a_new_stop_for_the_new_quantity(db: Any, broker: _Broker) -> None:
    _hold(db, broker, "BBB", 20, STEADY)
    standing.grant(KEY)
    backstop.maintain(db)
    broker.held["BBB"] = 12
    lines = backstop.maintain(db)
    assert lines[0] == "cancelled the backstop for BBB"
    assert [s.order.totalQuantity for s in broker.stops()] == [12]
    assert [r[1] for r in backstop.resting(db)] == [12]


def test_a_split_the_prices_have_not_caught_up_with_touches_no_stop(
    db: Any, broker: _Broker
) -> None:
    """After a 3-for-1 split the broker holds three times the shares at a third of the
    price while the stored prices are still the old ones. A stop priced from the old
    high would sit above the market and sell at once."""
    _hold(db, broker, "BBB", 20, STEADY)
    _hold(db, broker, "CCC", 30, STEADY)
    standing.grant(KEY)
    broker.marks = {"BBB": 90.5, "CCC": 30.0}  # CCC has split; stored last close: 90
    [line] = backstop.maintain(db)
    assert "BBB" in line and [s.contract.symbol for s in broker.stops()] == ["BBB"]
    # A stop already resting on a split position is left to the broker.
    broker.held["BBB"], broker.marks["BBB"] = 60, 30.0
    assert backstop.maintain(db) == []
    assert [(s.contract.symbol, s.order.totalQuantity) for s in broker.stops()] == [("BBB", 20)]
    # Once the price history agrees with the broker again, the stops are brought up to date.
    broker.marks = {"BBB": 90.0, "CCC": 90.0}
    backstop.maintain(db)
    assert sorted((s.contract.symbol, s.order.totalQuantity) for s in broker.stops()) == [
        ("BBB", 60),
        ("CCC", 30),
    ]


def test_a_sale_waits_while_the_stored_price_is_far_from_the_brokers(
    db: Any, broker: _Broker
) -> None:
    _hold(db, broker, "BBB", 60, STEADY)
    broker.marks = {"BBB": 30.0}
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action, current_weight,
           target_weight, status, decided_at)
           VALUES ('weekly-1', ?, '2026-12-04', 'BBB', 'SELL', 0.02, 0.0, 'APPROVED', ?)""",
        [NOW, NOW],
    )
    unlock_trading(KEY)
    [line] = execute_approved(db)
    assert line.startswith("REFUSED BBB") and "far from the broker's $30.00" in line
    assert broker.orders == []
    broker.marks = {"BBB": 89.0}  # an ordinary gap between a close and a live price
    assert execute_approved(db) == ["SUBMITTED SELL 60 BBB @ 88.11"]  # priced from the 89


def test_withdrawing_the_approval_cancels_the_stops_and_the_kill_switch_touches_nothing(
    db: Any, broker: _Broker
) -> None:
    _hold(db, broker, "BBB", 20, STEADY)
    standing.grant(KEY)
    backstop.maintain(db)
    set_kill_switch(db, True)
    standing.revoke()
    assert backstop.maintain(db) == [] and len(broker.stops()) == 1  # hands off
    set_kill_switch(db, False)
    assert backstop.maintain(db) == ["cancelled the backstop for BBB"]
    assert broker.stops() == [] and backstop.resting(db) == []


def test_a_stop_that_fired_is_journaled_as_mois_own_sale_and_locks_the_name(
    db: Any, broker: _Broker
) -> None:
    _hold(db, broker, "BBB", 20, STEADY)
    standing.grant(KEY)
    backstop.maintain(db)
    broker.fill(broker.stops()[0], 74.5)
    broker.held.pop("BBB")
    assert backstop.settle(db) == ["SOLD by the backstop: 20 BBB @ 74.50"]
    side, qty, status, price = db.execute(
        "SELECT side, filled_qty, status, fill_price FROM orders WHERE ticker = 'BBB'"
    ).fetchone()
    assert (side, qty, status, price) == ("SELL", 20, "filled", 74.5)
    assert [row[3] for row in _stop_rows(db)] == ["EXECUTED"]
    assert "BBB" in engine._recently_stopped(db, 28, datetime.now())
    assert backstop.resting(db) == []
    assert backstop.maintain(db) == []  # nothing held, nothing to place


def test_a_sale_cancels_the_backstop_first(db: Any, broker: _Broker, sent: list[str]) -> None:
    _hold(db, broker, "BBB", 20, STEADY)
    standing.grant(KEY)
    backstop.maintain(db)
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action, current_weight,
           target_weight, status, decided_at)
           VALUES ('weekly-1', ?, '2026-12-04', 'BBB', 'SELL', 0.02, 0.0, 'APPROVED', ?)""",
        [NOW, NOW],
    )
    # A sale that is refused earlier (the account is locked) leaves the stop alone.
    with pytest.raises(standing.SafetyError, match="LOCKED"):
        execute_approved(db)
    assert len(broker.stops()) == 1
    unlock_trading(KEY)
    lines = execute_approved(db)
    assert lines == ["SUBMITTED SELL 20 BBB @ 89.1"]
    assert broker.stops() == []
    # While the sale is working no new stop is placed on the same shares.
    assert backstop.maintain(db) == [] and broker.stops() == []


def test_a_sale_is_held_when_the_backstop_cannot_be_confirmed_cancelled(
    db: Any, broker: _Broker
) -> None:
    _hold(db, broker, "BBB", 20, STEADY)
    standing.grant(KEY)
    backstop.maintain(db)
    broker.cancels = False
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action, current_weight,
           target_weight, status, decided_at)
           VALUES ('weekly-1', ?, '2026-12-04', 'BBB', 'SELL', 0.02, 0.0, 'APPROVED', ?)""",
        [NOW, NOW],
    )
    unlock_trading(KEY)
    [line] = execute_approved(db)
    assert line.startswith("REFUSED BBB: the backstop for BBB did not confirm its cancellation")


def test_a_refused_cancellation_of_the_backstop_also_holds_the_sale(
    db: Any, broker: _Broker
) -> None:
    """The stop is still live although the client library shows it as cancelled: selling
    now could sell the position twice."""
    _hold(db, broker, "BBB", 20, STEADY)
    standing.grant(KEY)
    backstop.maintain(db)
    broker.refuses = True
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action, current_weight,
           target_weight, status, decided_at)
           VALUES ('weekly-1', ?, '2026-12-04', 'BBB', 'SELL', 0.02, 0.0, 'APPROVED', ?)""",
        [NOW, NOW],
    )
    unlock_trading(KEY)
    [line] = execute_approved(db)
    assert line.startswith("REFUSED BBB: the backstop for BBB did not confirm its cancellation")
    assert [o.order.action for o in broker.orders if o.order.orderType != "TRAIL"] == []
    assert [o for o in broker.orders if o.order.orderType == "LMT"] == []
    assert len(backstop.resting(db)) == 1


def test_a_stop_the_broker_refused_is_not_sent_again_every_hour(db: Any, broker: _Broker) -> None:
    _hold(db, broker, "BBB", 20, STEADY)
    standing.grant(KEY)
    broker.status_for_stops = "Inactive"
    backstop.maintain(db)
    assert backstop.maintain(db) == ["REFUSED by the broker: the backstop for BBB"]
    assert backstop.maintain(db) == []
    assert len(broker.stops(live_only=False)) == 1


def test_a_trailing_stop_placed_by_hand_is_not_doubled(db: Any, broker: _Broker) -> None:
    _hold(db, broker, "BBB", 20, STEADY)
    standing.grant(KEY)
    broker.orders.append(
        SimpleNamespace(
            contract=SimpleNamespace(symbol="BBB"),
            order=SimpleNamespace(orderType="TRAIL", action="SELL", permId=77, orderId=77),
            orderStatus=SimpleNamespace(status="PreSubmitted"),
        )
    )
    assert backstop.maintain(db) == []
    assert len(broker.orders) == 1 and backstop.resting(db) == []


def test_the_hourly_run_keeps_the_backstops_and_reports_them(
    db: Any, broker: _Broker, sent: list[str]
) -> None:
    _hold(db, broker, "BBB", 20, STEADY)
    standing.grant(KEY)
    assert trade.run_armed(db, now=MONDAY_OPEN) == []
    assert len(broker.stops()) == 1
    assert any(text.startswith("moi stops at the broker") for text in sent)
    before = len(sent)
    trade.run_armed(db, now=MONDAY_OPEN)
    assert len(sent) == before  # nothing changed, nothing said
