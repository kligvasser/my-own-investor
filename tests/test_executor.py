"""Executor safety rails — each one must refuse, loudly."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import moi.ingest.ibkr as ibkr_mod
from moi.config import get_settings
from moi.execute.executor import (
    SafetyError,
    check_cash,
    execute_approved,
    journaled_today,
    kill_switch_on,
    plan_order,
    set_kill_file,
    set_kill_switch,
)
from moi.execute.queue import decide

NET_LIQ = 100_000.0


@pytest.fixture(autouse=True)
def _no_kill_file():
    set_kill_file(False)
    yield
    set_kill_file(False)


def _seed(db, *, ticker="ALAB", status="APPROVED", benchmark=False, price=100.0) -> str:
    db.execute(
        "INSERT OR REPLACE INTO universe (ticker, is_benchmark, active) VALUES (?, ?, TRUE)",
        [ticker, benchmark],
    )
    db.execute(
        "INSERT INTO prices_daily (ticker, date, close, source) VALUES (?, current_date, ?, 't')",
        [ticker, price],
    )
    sid = f"sug-{ticker}"
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action,
           current_weight, target_weight, status)
           VALUES (?, ?, '2026-07-10', ?, 'BUY', 0.0, 0.05, ?)""",
        [sid, datetime.now(), ticker, status],
    )
    return sid


def _plan(db, sid, **overrides):
    kwargs = dict(
        suggestion_id=sid,
        ticker="ALAB",
        action="BUY",
        target_weight=0.05,
        net_liquidation=NET_LIQ,
        held_quantity=0.0,
    )
    kwargs.update(overrides)
    return plan_order(db, **kwargs)


def test_happy_path_sizes_correctly(db) -> None:
    sid = _seed(db)
    plan = _plan(db, sid)
    assert plan.side == "BUY"
    assert plan.quantity == 50  # 5% of 100k = $5,000 at $100
    assert plan.limit_price == pytest.approx(101.0)  # +1% slippage guard


def test_buy_sized_from_live_holdings_not_stored_weight(db) -> None:
    """A fresh-build BUY (stored current 0%) must shrink to the live delta."""
    sid = _seed(db)
    # Already hold 30 shares = $3,000 = 3%; target 5% → only $2,000 more.
    plan = _plan(db, sid, held_quantity=30.0)
    assert plan.quantity == 20


def test_refuses_buy_already_at_target(db) -> None:
    sid = _seed(db)
    with pytest.raises(SafetyError, match="already at/above target"):
        _plan(db, sid, held_quantity=60.0)  # 6% held vs 5% target


def test_refuses_unapproved(db) -> None:
    sid = _seed(db, status="PENDING")
    with pytest.raises(SafetyError, match="not APPROVED"):
        _plan(db, sid)


def test_refuses_stale_approval(db) -> None:
    sid = _seed(db)
    db.execute(
        "UPDATE suggestions SET decided_at = ? WHERE id = ?",
        [datetime.now() - timedelta(days=10), sid],
    )
    with pytest.raises(SafetyError, match="days old"):
        _plan(db, sid)


def test_refuses_stale_price(db) -> None:
    sid = _seed(db, ticker="OLDP")
    db.execute("DELETE FROM prices_daily WHERE ticker = 'OLDP'")
    db.execute(
        "INSERT INTO prices_daily (ticker, date, close, source) "
        "VALUES ('OLDP', current_date - INTERVAL 30 DAY, 100.0, 't')"
    )
    with pytest.raises(SafetyError, match="days old"):
        _plan(db, sid, ticker="OLDP")


def test_refuses_non_whitelisted_ticker(db) -> None:
    sid = _seed(db)  # approves ALAB
    with pytest.raises(SafetyError, match="whitelist"):
        _plan(db, sid, ticker="GME")  # not in universe at all


def test_refuses_benchmark_ticker(db) -> None:
    sid = _seed(db, ticker="SPY", benchmark=True)
    with pytest.raises(SafetyError, match="whitelist"):
        _plan(db, sid, ticker="SPY")


def test_allows_tradable_etf(db) -> None:
    """Core/theme ETFs are benchmarks for the stock logic but tradable by the executor."""
    sid = _seed(db, ticker="XLE", benchmark=True)
    db.execute("UPDATE universe SET tradable_etf = TRUE, etf_role = 'core' WHERE ticker = 'XLE'")
    plan = _plan(db, sid, ticker="XLE")
    assert plan.side == "BUY" and plan.quantity == 50


def test_buy_needs_cash_already_in_the_account(db) -> None:
    """No margin: sells in the same batch are not cash until they fill."""
    sid = _seed(db)
    plan = _plan(db, sid)  # $5,000 buy
    with pytest.raises(SafetyError, match="no margin"):
        check_cash(plan, cash=1_000.0, already_buying=0.0)
    with pytest.raises(SafetyError, match="no margin"):
        check_cash(plan, cash=8_000.0, already_buying=4_000.0)
    check_cash(plan, cash=6_000.0, already_buying=0.0)  # covered, incl. slippage guard


def test_refuses_oversized_order(db) -> None:
    sid = _seed(db)
    with pytest.raises(SafetyError, match="max_order_usd"):
        _plan(db, sid, target_weight=0.20)  # $20k > $8k default cap


def test_refuses_when_kill_switch_on(db) -> None:
    sid = _seed(db)
    set_kill_switch(db, True)
    assert kill_switch_on(db)
    with pytest.raises(SafetyError, match="kill switch"):
        _plan(db, sid)
    set_kill_switch(db, False)
    assert _plan(db, sid).quantity > 0  # recovers when switched off


def test_kill_file_sentinel_blocks_without_db_flag(db) -> None:
    sid = _seed(db)
    set_kill_file(True)  # file only — no controls row
    assert kill_switch_on(db)
    with pytest.raises(SafetyError, match="kill switch"):
        _plan(db, sid)
    set_kill_file(False)
    assert not kill_switch_on(db)


def test_refuses_short_sell(db) -> None:
    sid = _seed(db)
    db.execute("UPDATE suggestions SET action = 'SELL' WHERE id = ?", [sid])
    with pytest.raises(SafetyError, match=r"nothing to sell|short"):
        _plan(db, sid, action="SELL", target_weight=0.0, held_quantity=0.0)


def test_sell_capped_at_held_quantity(db) -> None:
    sid = _seed(db)
    db.execute("UPDATE suggestions SET action = 'SELL' WHERE id = ?", [sid])
    plan = _plan(db, sid, action="SELL", target_weight=0.0, held_quantity=30.7)
    assert plan.side == "SELL"
    assert plan.quantity == 30  # never sells more than (whole) held shares


def test_a_full_exit_sells_every_share_despite_float_rounding(db) -> None:
    """20 shares at $90 in a $100k account: 0.018 * 100000 / 90 is 19.999… in floats."""
    sid = _seed(db, price=90.0)
    db.execute("UPDATE suggestions SET action = 'SELL' WHERE id = ?", [sid])
    plan = _plan(db, sid, action="SELL", target_weight=0.0, held_quantity=20.0)
    assert plan.quantity == 20
    # A trim to a weight is exact too: 1.8% → 0.9% is 10 shares.
    trim = _plan(db, sid, action="TRIM", target_weight=0.009, held_quantity=20.0)
    assert trim.quantity == 10


def test_an_order_is_not_priced_from_a_close_the_broker_disagrees_with(db) -> None:
    """A split shows at the broker before the price history is restated: the shares
    held are the new count, the stored close is the old price."""
    sid = _seed(db)  # stored close: $100
    _sell(db, sid)
    with pytest.raises(SafetyError, match="far from the broker's"):
        _plan(db, sid, action="SELL", target_weight=0.0, held_quantity=45.0, broker_price=33.4)
    with pytest.raises(SafetyError, match="far from the broker's"):
        _plan(db, sid, action="SELL", target_weight=0.0, held_quantity=5.0, broker_price=300.0)
    plan = _plan(db, sid, action="SELL", target_weight=0.0, held_quantity=45.0, broker_price=96.0)
    assert plan.quantity == 45  # an ordinary day's move is no disagreement
    assert _plan(db, sid, action="SELL", target_weight=0.0, held_quantity=45.0).quantity == 45


def test_refuses_unknown_action(db) -> None:
    sid = _seed(db)
    with pytest.raises(SafetyError, match="unknown action"):
        _plan(db, sid, action="HEDGE")


def test_refuses_daily_cap_and_counts_unknown_orders(db) -> None:
    sid = _seed(db)
    # An 'unknown' outcome (possibly live at the broker) must consume budget.
    db.execute(
        """INSERT INTO orders (order_id, suggestion_id, created_at, ticker, side, quantity,
           est_value, status) VALUES ('o1', 's1', ?, 'X', 'BUY', 1, 29000, 'unknown')""",
        [datetime.now()],
    )
    assert journaled_today(db) == pytest.approx(29000)
    with pytest.raises(SafetyError, match="max_daily_usd"):
        _plan(db, sid)  # $5k more would exceed the $30k daily cap
    # A confirmed error frees the budget.
    db.execute("UPDATE orders SET status = 'error' WHERE order_id = 'o1'")
    assert _plan(db, sid).quantity == 50


def test_decide_transitions(db) -> None:
    sid = _seed(db, status="PENDING")
    assert decide(db, sid, "approved")
    assert (
        db.execute("SELECT status FROM suggestions WHERE id=?", [sid]).fetchone()[0] == "APPROVED"
    )
    assert not decide(db, sid, "SNOOZED")  # approved → snoozed is not a thing
    assert not decide(db, "missing", "APPROVED")
    with pytest.raises(ValueError, match="Invalid decision"):
        decide(db, sid, "EXECUTE")


def test_decide_revoke_approval_before_any_order(db) -> None:
    sid = _seed(db, status="PENDING")
    assert decide(db, sid, "APPROVED")
    assert decide(db, sid, "REJECTED")  # revocable while nothing was sent
    assert (
        db.execute("SELECT status FROM suggestions WHERE id=?", [sid]).fetchone()[0] == "REJECTED"
    )


def test_decide_revoke_blocked_once_order_exists(db) -> None:
    sid = _seed(db, status="PENDING")
    assert decide(db, sid, "APPROVED")
    db.execute(
        """INSERT INTO orders (order_id, suggestion_id, created_at, ticker, side, quantity,
           est_value, status) VALUES ('o2', ?, ?, 'ALAB', 'BUY', 1, 100, 'submitted')""",
        [sid, datetime.now()],
    )
    assert not decide(db, sid, "REJECTED")


# --------------------------------------------------------------------------- #
# execute_approved end-to-end (broker mocked)
# --------------------------------------------------------------------------- #
class _FakeIB:
    def __init__(self, *, explode_after_place: bool = False, answer: str = "Submitted") -> None:
        self.explode_after_place = explode_after_place
        self.answer = answer  # the broker's first word on an order
        self.placed: list = []
        self.accounts_used: list = []

    def managedAccounts(self):
        return ["DU111111"]

    def accountSummary(self, account=""):
        return [
            SimpleNamespace(tag="NetLiquidation", value=str(NET_LIQ)),
            SimpleNamespace(tag="TotalCashValue", value=str(NET_LIQ)),
        ]

    def positions(self, account=""):
        return []

    def sleep(self, _s):
        return None

    def placeOrder(self, contract, order):
        self.placed.append((contract.symbol, order.action, order.totalQuantity))
        self.accounts_used.append(order.account)
        if self.explode_after_place:
            raise RuntimeError("socket dropped after transmit")
        return SimpleNamespace(
            order=SimpleNamespace(orderId=7, permId=4242 if self.answer == "Submitted" else 0),
            orderStatus=SimpleNamespace(status=self.answer),
        )


@pytest.fixture()
def fake_ib(monkeypatch):
    holder: dict = {"ib": _FakeIB()}

    @contextmanager
    def fake_connection(settings=None, *, client_id=None, strict=False):
        yield holder["ib"]

    monkeypatch.setattr(ibkr_mod, "ib_connection", fake_connection)
    monkeypatch.setattr(get_settings().ibkr, "readonly", False)
    monkeypatch.setattr(get_settings().ibkr, "account", None)
    return holder


def test_execute_approved_submits_and_journals(db, fake_ib) -> None:
    sid = _seed(db, status="PENDING")
    assert decide(db, sid, "APPROVED")
    results = execute_approved(db)
    assert any(r.startswith("SUBMITTED BUY 50 ALAB") for r in results)
    status, perm = db.execute(
        "SELECT status, perm_id FROM orders WHERE suggestion_id = ?", [sid]
    ).fetchone()
    assert (status, perm) == ("submitted", 4242)
    assert (
        db.execute("SELECT status FROM suggestions WHERE id=?", [sid]).fetchone()[0] == "EXECUTED"
    )
    # Re-run: nothing left to do — no duplicate submission.
    assert execute_approved(db) == ["nothing approved to execute"]


def test_execute_approved_confirm_abort_sends_nothing(db, fake_ib) -> None:
    sid = _seed(db, status="PENDING")
    assert decide(db, sid, "APPROVED")
    results = execute_approved(db, confirm=lambda account, plans: False)
    assert any("aborted before submission" in r for r in results)
    assert db.execute("SELECT count(*) FROM orders").fetchone()[0] == 0
    assert fake_ib["ib"].placed == []


def test_execute_approved_post_placement_failure_is_unknown(db, fake_ib) -> None:
    """A crash after placeOrder must NOT free the cap or re-queue the suggestion."""
    fake_ib["ib"] = _FakeIB(explode_after_place=True)
    sid = _seed(db, status="PENDING")
    assert decide(db, sid, "APPROVED")
    results = execute_approved(db)
    assert any(r.startswith("UNKNOWN") for r in results)
    (status,) = db.execute("SELECT status FROM orders WHERE suggestion_id = ?", [sid]).fetchone()
    assert status == "unknown"
    assert journaled_today(db) > 0  # still consumes daily budget
    # The suggestion stays APPROVED but is blocked from the work list.
    assert execute_approved(db) == ["nothing approved to execute"]


def test_an_order_tws_never_acknowledged_is_not_recorded_as_sent(db, fake_ib) -> None:
    """TWS can take an order and pass nothing on (a dialog, a login that cannot trade)."""
    fake_ib["ib"] = _FakeIB(answer="PendingSubmit")
    first = _seed(db, status="PENDING")
    second = _seed(db, ticker="CRDO", status="PENDING")
    assert decide(db, first, "APPROVED") and decide(db, second, "APPROVED")

    results = execute_approved(db)

    assert sum(r.startswith("UNKNOWN") for r in results) == 1
    assert not any(r.startswith("SUBMITTED") for r in results)
    assert len(fake_ib["ib"].placed) == 1  # no second order to a broker that is not answering
    rows = db.execute("SELECT status, detail FROM orders").fetchall()
    assert rows == [("unknown", "not acknowledged by the broker")]
    assert {s for (s,) in db.execute("SELECT status FROM suggestions").fetchall()} == {
        "APPROVED"
    }  # nothing is marked as done
    assert journaled_today(db) > 0  # counted, and its ticker is not sent twice


def test_an_order_the_broker_turns_down_is_tried_again(db, fake_ib) -> None:
    fake_ib["ib"] = _FakeIB(answer="Cancelled")
    sid = _seed(db, status="PENDING")
    assert decide(db, sid, "APPROVED")

    results = execute_approved(db)

    assert any(r.startswith("ERROR ALAB: the broker turned the order down") for r in results)
    assert db.execute("SELECT status FROM orders").fetchall() == [("error",)]
    assert db.execute("SELECT status FROM suggestions").fetchone()[0] == "APPROVED"
    assert journaled_today(db) == 0  # nothing went out: the daily cap is untouched
    fake_ib["ib"] = _FakeIB()  # the cause is fixed: the next run sends it
    assert any(r.startswith("SUBMITTED BUY 50 ALAB") for r in execute_approved(db))


def test_an_order_that_never_reached_the_broker_can_go_out_again(db, fake_ib) -> None:
    from moi.execute.executor import resolve_order

    sid = _seed(db, status="PENDING")
    assert decide(db, sid, "APPROVED")
    execute_approved(db)  # journaled as sent, suggestion EXECUTED
    (order_id,) = db.execute("SELECT order_id FROM orders").fetchone()

    said = resolve_order(db, order_id, "unsent")

    assert "marked never sent" in said and "approved again" in said
    assert db.execute("SELECT status FROM suggestions").fetchone()[0] == "APPROVED"
    assert any(r.startswith("SUBMITTED BUY 50 ALAB") for r in execute_approved(db))


def test_readonly_setting_blocks_execution(db, fake_ib, monkeypatch) -> None:
    monkeypatch.setattr(get_settings().ibkr, "readonly", True)
    sid = _seed(db, status="PENDING")
    assert decide(db, sid, "APPROVED")
    with pytest.raises(SafetyError, match="readonly"):
        execute_approved(db)
    assert fake_ib["ib"].placed == []


def test_paper_label_does_not_wave_a_live_session_through(db, fake_ib, monkeypatch) -> None:
    """A leftover DU... account name in the config while TWS is logged in live."""
    monkeypatch.setattr(get_settings(), "allow_live", False)
    monkeypatch.setattr(get_settings().ibkr, "account", "DU111111")
    fake_ib["ib"].managedAccounts = lambda: ["U9999999"]
    sid = _seed(db, status="PENDING")
    assert decide(db, sid, "APPROVED")
    with pytest.raises(SafetyError, match="not managed by this broker session"):
        execute_approved(db)
    # And with no account configured, the live session itself is refused.
    monkeypatch.setattr(get_settings().ibkr, "account", None)
    with pytest.raises(SafetyError, match="not a paper account"):
        execute_approved(db)
    assert fake_ib["ib"].placed == []


def test_several_accounts_need_an_explicit_choice(db, fake_ib) -> None:
    fake_ib["ib"].managedAccounts = lambda: ["DU111111", "DU222222"]
    sid = _seed(db, status="PENDING")
    assert decide(db, sid, "APPROVED")
    with pytest.raises(SafetyError, match="manages 2 accounts"):
        execute_approved(db)


def test_orders_name_the_account_and_ignore_option_positions(db, fake_ib) -> None:
    fake_ib["ib"].positions = lambda account="": [
        SimpleNamespace(contract=SimpleNamespace(symbol="ALAB", secType="OPT"), position=40.0)
    ]
    sid = _seed(db, status="PENDING")
    assert decide(db, sid, "APPROVED")
    results = execute_approved(db)
    # 40 option contracts are not 40 shares: the full 5% is still bought.
    assert any(r.startswith("SUBMITTED BUY 50 ALAB") for r in results)
    assert fake_ib["ib"].accounts_used == ["DU111111"]


def test_two_approvals_for_one_ticker_send_one_order(db, fake_ib) -> None:
    """Last week's approval plus this week's must not each buy the full delta."""
    old = _seed(db, status="PENDING")
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action,
           current_weight, target_weight, status)
           VALUES ('sug-new', ?, '2026-07-17', 'ALAB', 'BUY', 0.0, 0.05, 'PENDING')""",
        [datetime.now() + timedelta(seconds=1)],
    )
    assert decide(db, old, "APPROVED") and decide(db, "sug-new", "APPROVED")
    results = execute_approved(db)
    assert len(fake_ib["ib"].placed) == 1
    assert any(r.startswith("REFUSED ALAB") and "newer approved" in r for r in results)
    # The surviving order is still working: a rerun must not send the older one either.
    results = execute_approved(db)
    assert len(fake_ib["ib"].placed) == 1
    assert any("still working" in r for r in results)


def test_approval_from_before_the_latest_weekly_run_is_refused(db, fake_ib) -> None:
    """A rerun re-evaluates the rules: yesterday's approval no longer speaks for them."""
    sid = _seed(db, status="PENDING")
    assert decide(db, sid, "APPROVED")
    db.execute(
        "UPDATE suggestions SET created_at = ? WHERE id = ?",
        [datetime.now() - timedelta(days=2), sid],
    )
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action,
           current_weight, target_weight, status)
           VALUES ('sug-rerun', ?, '2026-07-17', 'XLE', 'BUY', 0.0, 0.05, 'PENDING')""",
        [datetime.now()],
    )
    results = execute_approved(db)
    assert fake_ib["ib"].placed == []
    assert any("ran again" in r for r in results)


# --------------------------------------------------------------------------- #
# Trading unlock window (arming rail)
# --------------------------------------------------------------------------- #
@pytest.fixture()
def unlock_key(monkeypatch):
    from moi.config import get_settings
    from moi.execute.executor import lock_trading

    monkeypatch.setattr(get_settings(), "trading_unlock_key", "open-sesame")
    lock_trading()
    yield "open-sesame"
    lock_trading()


def test_unlock_rejects_bad_key(unlock_key) -> None:
    from moi.execute.executor import SafetyError, trading_unlocked_until, unlock_trading

    with pytest.raises(SafetyError, match="invalid unlock key"):
        unlock_trading("wrong")
    assert trading_unlocked_until() is None


def test_unlock_opens_and_lock_closes_window(unlock_key) -> None:
    from moi.execute.executor import lock_trading, trading_unlocked_until, unlock_trading

    until = unlock_trading("open-sesame")
    assert trading_unlocked_until() == until
    lock_trading()
    assert trading_unlocked_until() is None


def test_expired_window_reads_locked(unlock_key) -> None:
    from moi.execute.executor import UNLOCK_FILE, trading_unlocked_until

    UNLOCK_FILE.write_text((datetime.now() - timedelta(minutes=1)).isoformat())
    assert trading_unlocked_until() is None


def test_execute_refuses_live_account_while_locked(db, fake_ib, monkeypatch, unlock_key) -> None:
    from moi.config import get_settings
    from moi.execute.executor import SafetyError, unlock_trading

    monkeypatch.setattr(get_settings(), "allow_live", True)
    fake_ib["ib"].managedAccounts = lambda: ["U9999999"]  # live account
    sid = _seed(db, status="PENDING")
    assert decide(db, sid, "APPROVED")
    with pytest.raises(SafetyError, match="LOCKED"):
        execute_approved(db)
    # Unlock → same batch goes through.
    unlock_trading("open-sesame")
    results = execute_approved(db)
    assert any(r.startswith("SUBMITTED") for r in results)


# ---- sells in parts, cash, currency, lapsed and stuck orders ------------------------


def _sell(db, sid):
    db.execute("UPDATE suggestions SET action = 'SELL', target_weight = 0 WHERE id = ?", [sid])


def test_a_sell_over_the_order_cap_goes_out_in_parts(db) -> None:
    """A risk exit must not be refused for its size: it is sent a cap-sized part at a time."""
    sid = _seed(db)
    _sell(db, sid)
    plan = _plan(db, sid, action="SELL", target_weight=0.0, held_quantity=200.0)  # $20k
    assert plan.partial and plan.quantity == 80  # $8k cap at $100


def test_a_sell_that_fits_is_not_a_part(db) -> None:
    sid = _seed(db)
    _sell(db, sid)
    plan = _plan(db, sid, action="SELL", target_weight=0.0, held_quantity=30.0)
    assert not plan.partial and plan.quantity == 30


def test_a_sell_waits_for_tomorrow_once_the_day_is_spent(db) -> None:
    sid = _seed(db)
    _sell(db, sid)
    with pytest.raises(SafetyError, match="continues tomorrow"):
        _plan(db, sid, action="SELL", target_weight=0.0, held_quantity=200.0, spent_today=30_000)
    plan = _plan(db, sid, action="SELL", target_weight=0.0, held_quantity=200.0, spent_today=27_000)
    assert plan.partial and plan.quantity == 30  # the $3k left today


def _tbills(db) -> str:
    sid = _seed(db, ticker="BIL", benchmark=True)
    db.execute("UPDATE universe SET tradable_etf = TRUE, etf_role = 'cash' WHERE ticker = 'BIL'")
    return sid


def test_a_tbill_purchase_over_the_order_cap_goes_out_in_parts(db) -> None:
    """Parking idle cash is the one buy that is large by design: it is never refused
    for its size, and every part stays inside both caps."""
    sid = _tbills(db)
    plan = _plan(db, sid, ticker="BIL", target_weight=0.40)  # $40k wanted
    assert plan.side == "BUY" and plan.partial and plan.quantity == 80  # $8k cap at $100
    # The next part, once the first has filled.
    plan = _plan(db, sid, ticker="BIL", target_weight=0.40, held_quantity=80.0)
    assert plan.partial and plan.quantity == 80
    # The last part is the remainder and closes the suggestion.
    plan = _plan(db, sid, ticker="BIL", target_weight=0.40, held_quantity=360.0)
    assert not plan.partial and plan.quantity == 40
    # The daily cap still binds.
    plan = _plan(db, sid, ticker="BIL", target_weight=0.40, spent_today=27_000)
    assert plan.partial and plan.quantity == 30
    with pytest.raises(SafetyError, match="continues tomorrow"):
        _plan(db, sid, ticker="BIL", target_weight=0.40, spent_today=30_000)


def test_a_tbill_part_takes_only_cash_that_is_there(db) -> None:
    sid = _tbills(db)
    plan = _plan(db, sid, ticker="BIL", target_weight=0.40, cash=3_100.0)
    assert plan.partial and plan.quantity == 30  # 30 x $101 limit fits in $3,100
    check_cash(plan, cash=3_100.0, already_buying=0.0)
    with pytest.raises(SafetyError, match="no free cash to park"):
        _plan(db, sid, ticker="BIL", target_weight=0.40, cash=50.0)


def test_only_the_cash_etf_is_bought_in_parts(db) -> None:
    sid = _seed(db, ticker="XLE", benchmark=True)
    db.execute("UPDATE universe SET tradable_etf = TRUE, etf_role = 'core' WHERE ticker = 'XLE'")
    with pytest.raises(SafetyError, match="max_order_usd"):
        _plan(db, sid, ticker="XLE", target_weight=0.20)


def test_tbills_are_bought_last_with_what_the_other_buys_leave(db, fake_ib) -> None:
    _tbills(db)
    db.execute("UPDATE suggestions SET target_weight = 0.40 WHERE ticker = 'BIL'")
    _seed(db)  # ALAB, a $5,000 buy, queued after the T-bills
    results = execute_approved(db)
    sent = [r for r in results if r.startswith("SUBMITTED")]
    assert sent[0].startswith("SUBMITTED BUY 50 ALAB")
    assert sent[1].startswith("SUBMITTED BUY") and "BIL" in sent[1]
    assert "part of a larger order" in sent[1]
    statuses = dict(db.execute("SELECT ticker, status FROM suggestions").fetchall())
    assert statuses == {"ALAB": "EXECUTED", "BIL": "APPROVED"}  # the rest follows


def test_buys_sent_but_unfilled_hold_their_cash(db) -> None:
    from moi.execute.executor import pending_buys

    db.execute(
        """INSERT INTO orders (order_id, suggestion_id, created_at, ticker, side, quantity,
           est_value, status) VALUES
           ('b1', 's1', now(), 'X', 'BUY', 1, 1000, 'submitted'),
           ('b2', 's2', now(), 'Y', 'BUY', 1, 500, 'filled'),
           ('s3', 's3', now(), 'Z', 'SELL', 1, 9000, 'submitted')"""
    )
    assert pending_buys(db) == pytest.approx(1000 * 1.01)


def test_an_account_not_in_usd_is_refused(db, fake_ib, monkeypatch) -> None:
    sid = _seed(db, status="PENDING")
    assert decide(db, sid, "APPROVED")
    monkeypatch.setattr(
        fake_ib["ib"],
        "accountSummary",
        lambda account="": [
            SimpleNamespace(tag="NetLiquidation", value=str(NET_LIQ), currency="EUR"),
            SimpleNamespace(tag="TotalCashValue", value=str(NET_LIQ), currency="EUR"),
        ],
    )
    with pytest.raises(SafetyError, match="not USD"):
        execute_approved(db)
    assert fake_ib["ib"].placed == []


def test_a_day_order_cancelled_at_the_close_lapsed_one_cancelled_by_hand_did_not() -> None:
    from moi.execute.executor import _lapsed

    close = datetime(2026, 12, 3, 22, 0)
    sent = close - timedelta(hours=5)

    def trade(at):
        return SimpleNamespace(log=[SimpleNamespace(status="Cancelled", time=at)])

    assert _lapsed("Cancelled", trade(close + timedelta(seconds=5)), sent, close)
    assert not _lapsed("Cancelled", trade(close - timedelta(hours=2)), sent, close)
    assert _lapsed("Cancelled", SimpleNamespace(log=[]), sent, close)  # no log: the close
    assert not _lapsed("ApiCancelled", trade(close), sent, close)
    assert not _lapsed("Cancelled", trade(close), close + timedelta(hours=1), close)


def test_an_order_the_broker_never_saw_can_be_resolved_by_hand(db) -> None:
    from moi.execute.executor import resolve_order

    db.execute(
        """INSERT INTO orders (order_id, suggestion_id, created_at, ticker, side, quantity,
           est_value, status) VALUES ('o9', 's9', now(), 'X', 'BUY', 1, 100, 'unknown')"""
    )
    with pytest.raises(SafetyError, match="'cancelled', 'filled' or 'unsent'"):
        resolve_order(db, "o9", "gone")
    assert "marked cancelled" in resolve_order(db, "o9", "cancelled")
    with pytest.raises(SafetyError, match="already cancelled"):
        resolve_order(db, "o9", "filled")
    with pytest.raises(SafetyError, match="no order"):
        resolve_order(db, "nope", "filled")


def test_broker_requests_have_a_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """ib_async waits forever by default: a stalled TWS would hold the database forever."""
    import ib_async

    from moi.config import IBKRSettings
    from moi.ingest.ibkr import ib_connection

    class FakeIB:
        RequestTimeout = 0.0

        def connect(self, *args: object, **kwargs: object) -> None:
            return None

        def isConnected(self) -> bool:
            return False

    monkeypatch.setattr(ib_async, "IB", FakeIB)
    with ib_connection(IBKRSettings(request_timeout=45)) as ib:
        assert ib.RequestTimeout == 45
