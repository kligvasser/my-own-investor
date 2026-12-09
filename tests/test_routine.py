"""The weekly routine: arming, the unattended order run, the scheduled report, launchd.

No broker and no network: the IB session is a fake, and notifications are captured.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import moi.ingest.ibkr as ibkr_mod
from moi.config import get_settings
from moi.db import get_control
from moi.execute import arming
from moi.execute.arming import arm, armed_batch, disarm
from moi.execute.executor import SafetyError, execute_approved, sync_fills
from moi.execute.queue import approve_all, approved_unexecuted, decide
from moi.report import digest, notify
from moi.schedule import launchd, sitting, trade
from moi.schedule.trade import NEW_YORK, last_close, market_phase, run_armed

KEY = "open-sesame"
NET_LIQ = 100_000.0
MONDAY_OPEN = datetime(2026, 12, 7, 9, 40, tzinfo=NEW_YORK)
MONDAY_AFTER = datetime(2026, 12, 7, 16, 40, tzinfo=NEW_YORK)
TUESDAY_OPEN = datetime(2026, 12, 8, 9, 40, tzinfo=NEW_YORK)


class _FakeIB:
    """A live (non-paper) session that records what was placed."""

    def __init__(self) -> None:
        self.placed: list[tuple[str, str, float, str]] = []
        self.cash = NET_LIQ
        self.statuses: dict[int, str] = {}  # permId -> broker status
        self.completed: list[Any] = []
        self.executions: list[Any] = []

    def managedAccounts(self) -> list[str]:
        return ["U9999999"]

    def accountSummary(self, account: str = "") -> list[Any]:
        return [
            SimpleNamespace(tag="NetLiquidation", value=str(NET_LIQ)),
            SimpleNamespace(tag="TotalCashValue", value=str(self.cash)),
        ]

    def positions(self, account: str = "") -> list[Any]:
        return []

    def sleep(self, _s: float) -> None:
        return None

    def placeOrder(self, contract: Any, order: Any) -> Any:
        perm = 1000 + len(self.placed)
        self.placed.append((contract.symbol, order.action, order.totalQuantity, order.tif))
        self.statuses[perm] = "Submitted"
        return SimpleNamespace(
            order=SimpleNamespace(orderId=perm, permId=perm),
            orderStatus=SimpleNamespace(status="Submitted"),
        )

    def reqAllOpenOrders(self) -> None:
        return None

    def trades(self) -> list[Any]:
        return [
            SimpleNamespace(
                order=SimpleNamespace(orderId=perm, permId=perm),
                orderStatus=SimpleNamespace(status=status, avgFillPrice=100.0),
            )
            for perm, status in self.statuses.items()
        ]

    def reqCompletedOrders(self, apiOnly: bool = False) -> list[Any]:
        return self.completed

    def reqExecutions(self) -> list[Any]:
        return self.executions


@pytest.fixture()
def live(monkeypatch: pytest.MonkeyPatch) -> _FakeIB:
    """A live account with an unlock key set and order placement switched on."""
    ib = _FakeIB()

    @contextmanager
    def connection(settings: Any = None) -> Any:
        yield ib

    s = get_settings()
    monkeypatch.setattr(ibkr_mod, "ib_connection", connection)
    monkeypatch.setattr(s.ibkr, "readonly", False)
    monkeypatch.setattr(s.ibkr, "account", None)
    monkeypatch.setattr(s, "allow_live", True)
    monkeypatch.setattr(s, "trading_unlock_key", KEY)
    return ib


@pytest.fixture()
def sent(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every notification, captured instead of delivered."""
    out: list[str] = []

    def capture(text: str, **_: Any) -> bool:
        out.append(text)
        return True

    monkeypatch.setattr(notify, "send", capture)
    monkeypatch.setattr(trade, "send", capture)
    monkeypatch.setattr(digest, "send", capture)
    return out


def _suggest(db: Any, ticker: str, *, status: str = "APPROVED", price: float = 100.0) -> str:
    db.execute(
        "INSERT OR REPLACE INTO universe (ticker, is_benchmark, active) VALUES (?, FALSE, TRUE)",
        [ticker],
    )
    db.execute(
        "INSERT OR REPLACE INTO prices_daily (ticker, date, close, source) "
        "VALUES (?, current_date, ?, 't')",
        [ticker, price],
    )
    sid = f"sug-{ticker}"
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action,
           current_weight, target_weight, status, decided_at)
           VALUES (?, ?, '2026-12-04', ?, 'BUY', 0.0, 0.05, ?, ?)""",
        [sid, datetime.now(), ticker, status, datetime.now()],
    )
    return sid


# --------------------------------------------------------------------------- #
# Arming
# --------------------------------------------------------------------------- #
def test_arming_needs_the_key_and_something_approved(db: Any, live: _FakeIB) -> None:
    with pytest.raises(SafetyError, match="invalid unlock key"):
        arm(db, "wrong")
    with pytest.raises(SafetyError, match="invalid unlock key"):
        arm(db, None)
    with pytest.raises(SafetyError, match="nothing approved"):
        arm(db, KEY)
    assert armed_batch() is None


def test_arming_is_refused_while_order_placement_is_off(
    db: Any, live: _FakeIB, monkeypatch: pytest.MonkeyPatch
) -> None:
    _suggest(db, "AAA")
    monkeypatch.setattr(get_settings().ibkr, "readonly", True)
    with pytest.raises(SafetyError, match="READONLY"):
        arm(db, KEY)
    assert armed_batch() is None


def test_a_live_account_cannot_be_armed_without_an_unlock_key(
    db: Any, live: _FakeIB, monkeypatch: pytest.MonkeyPatch
) -> None:
    _suggest(db, "AAA")
    monkeypatch.setattr(get_settings(), "trading_unlock_key", None)
    with pytest.raises(SafetyError, match="UNLOCK_KEY"):
        arm(db, None)
    assert armed_batch() is None


def test_armed_batch_holds_what_was_approved_and_lapses(db: Any, live: _FakeIB) -> None:
    a, b = _suggest(db, "AAA"), _suggest(db, "BBB")
    _suggest(db, "CCC", status="PENDING")
    batch = arm(db, KEY)
    assert set(batch.ids) == {a, b}
    assert armed_batch() == batch
    assert armed_batch(now=batch.expires_at + timedelta(seconds=1)) is None
    disarm()
    assert armed_batch() is None


def test_an_edited_armed_file_is_not_honoured(db: Any, live: _FakeIB) -> None:
    _suggest(db, "AAA")
    arm(db, KEY)
    raw = json.loads(arming.ARMED_FILE.read_text())
    raw["ids"].append("sug-ZZZ")
    arming.ARMED_FILE.write_text(json.dumps(raw))
    assert armed_batch() is None

    arm(db, KEY)
    raw = json.loads(arming.ARMED_FILE.read_text())
    raw["expires_at"] = (datetime.now() + timedelta(days=300)).isoformat()
    arming.ARMED_FILE.write_text(json.dumps(raw))
    assert armed_batch() is None

    arming.ARMED_FILE.write_text("not json")
    assert armed_batch() is None


def test_changing_the_key_disarms(db: Any, live: _FakeIB, monkeypatch: pytest.MonkeyPatch) -> None:
    _suggest(db, "AAA")
    arm(db, KEY)
    monkeypatch.setattr(get_settings(), "trading_unlock_key", "another-key")
    assert armed_batch() is None


def test_approve_all_approves_only_what_is_pending(db: Any) -> None:
    _suggest(db, "AAA", status="PENDING")
    _suggest(db, "BBB", status="PENDING")
    rejected = _suggest(db, "CCC", status="REJECTED")
    assert approve_all(db) == 2
    assert {row[1] for row in approved_unexecuted(db)} == {"AAA", "BBB"}
    assert db.execute("SELECT status FROM suggestions WHERE id = ?", [rejected]).fetchone() == (
        "REJECTED",
    )


# --------------------------------------------------------------------------- #
# The armed path through the executor
# --------------------------------------------------------------------------- #
def test_armed_run_sends_without_the_unlock_window(db: Any, live: _FakeIB) -> None:
    _suggest(db, "AAA")
    with pytest.raises(SafetyError, match="LOCKED"):
        execute_approved(db)  # the attended path still needs the window
    assert execute_approved(db, armed=True) == ["nothing armed to send"]

    arm(db, KEY)
    lines = execute_approved(db, armed=True)
    assert lines == ["SUBMITTED BUY 50 AAA @ 101.0"]
    assert live.placed == [("AAA", "BUY", 50, "DAY")]  # one-day order, not GTC
    assert execute_approved(db, armed=True) == ["nothing armed to send"]


def test_an_approval_given_after_arming_is_not_sent(db: Any, live: _FakeIB) -> None:
    _suggest(db, "AAA")
    arm(db, KEY)
    _suggest(db, "BBB")  # approved later: the owner never armed this one
    execute_approved(db, armed=True)
    assert [p[0] for p in live.placed] == ["AAA"]
    assert [row[1] for row in approved_unexecuted(db)] == ["BBB"]


def test_armed_run_still_obeys_the_kill_switch_and_the_caps(
    db: Any, live: _FakeIB, monkeypatch: pytest.MonkeyPatch
) -> None:
    from moi.execute.executor import set_kill_file

    _suggest(db, "AAA")
    arm(db, KEY)
    set_kill_file(True)
    with pytest.raises(SafetyError, match="kill switch"):
        execute_approved(db, armed=True)
    set_kill_file(False)

    monkeypatch.setattr(get_settings(), "max_order_usd", 1_000.0)
    lines = execute_approved(db, armed=True)
    assert lines and lines[0].startswith("REFUSED AAA") and "max_order_usd" in lines[0]
    assert live.placed == []


def test_a_revoked_approval_is_not_sent_even_though_it_was_armed(db: Any, live: _FakeIB) -> None:
    sid = _suggest(db, "AAA")
    arm(db, KEY)
    assert decide(db, sid, "REJECTED")
    assert execute_approved(db, armed=True) == ["nothing armed to send"]
    assert live.placed == []


# --------------------------------------------------------------------------- #
# Orders that lapse unfilled
# --------------------------------------------------------------------------- #
def _status(db: Any, sid: str) -> tuple[str, str]:
    order = db.execute(
        "SELECT status FROM orders WHERE suggestion_id = ? ORDER BY created_at DESC LIMIT 1",
        [sid],
    ).fetchone()
    suggestion = db.execute("SELECT status FROM suggestions WHERE id = ?", [sid]).fetchone()
    return order[0], suggestion[0]


def test_an_order_that_lapsed_at_the_close_goes_back_on_the_list(db: Any, live: _FakeIB) -> None:
    sid = _suggest(db, "AAA")
    batch = arm(db, KEY)
    execute_approved(db, armed=True)
    live.statuses = {perm: "Cancelled" for perm in live.statuses}

    after_close = datetime.now() + timedelta(hours=1)
    lines = sync_fills(db, retry=batch.ids, session_end=after_close)
    assert any("EXPIRED" in line for line in lines)
    assert _status(db, sid) == ("expired", "APPROVED")
    assert [row[0] for row in approved_unexecuted(db)] == [sid]

    execute_approved(db, armed=True)  # next open: sent again
    assert [p[0] for p in live.placed] == ["AAA", "AAA"]


def test_an_order_cancelled_by_hand_during_its_session_stays_cancelled(
    db: Any, live: _FakeIB
) -> None:
    sid = _suggest(db, "AAA")
    batch = arm(db, KEY)
    execute_approved(db, armed=True)
    live.statuses = {perm: "Cancelled" for perm in live.statuses}

    yesterdays_close = datetime.now() - timedelta(hours=18)
    sync_fills(db, retry=batch.ids, session_end=yesterdays_close)
    assert _status(db, sid) == ("cancelled", "EXECUTED")
    assert approved_unexecuted(db) == []


def test_a_lapsed_order_outside_the_armed_batch_is_not_retried(db: Any, live: _FakeIB) -> None:
    sid = _suggest(db, "AAA")
    arm(db, KEY)
    execute_approved(db, armed=True)
    live.statuses = {perm: "Cancelled" for perm in live.statuses}
    sync_fills(db, retry=(), session_end=datetime.now() + timedelta(hours=1))
    assert _status(db, sid) == ("cancelled", "EXECUTED")


def test_an_order_released_late_and_filled_is_found_by_its_executions(
    db: Any, live: _FakeIB
) -> None:
    """TWS held the order, so the journal has no permId; it was released by hand and
    filled. The completed order carries no order id, shares or price: its executions do."""
    sid = _suggest(db, "AAA")
    arm(db, KEY)
    execute_approved(db, armed=True)
    order_id, perm = db.execute("SELECT ib_order_id, perm_id FROM orders").fetchone()
    db.execute("UPDATE orders SET perm_id = NULL, status = 'unknown'")
    live.statuses = {}
    live.completed = [
        SimpleNamespace(
            order=SimpleNamespace(orderId=0, permId=perm),
            orderStatus=SimpleNamespace(status="Filled", filled=0.0, avgFillPrice=0.0),
        )
    ]
    live.executions = [
        SimpleNamespace(
            contract=SimpleNamespace(symbol="AAA"),
            execution=SimpleNamespace(orderId=order_id, permId=perm, shares=shares, price=price),
        )
        for shares, price in ((2.0, 91.0), (2.0, 92.0))
    ]

    lines = sync_fills(db)
    assert lines == ["AAA: FILLED @ 91.5"]
    row = db.execute("SELECT status, perm_id, filled_qty, fill_price FROM orders").fetchone()
    assert row == ("filled", perm, 4.0, 91.5)
    assert _status(db, sid)[0] == "filled"


def test_an_execution_for_another_symbol_is_not_this_order(db: Any, live: _FakeIB) -> None:
    _suggest(db, "AAA")
    arm(db, KEY)
    execute_approved(db, armed=True)
    order_id, perm = db.execute("SELECT ib_order_id, perm_id FROM orders").fetchone()
    db.execute("UPDATE orders SET perm_id = NULL, status = 'unknown'")
    live.statuses = {}
    live.completed = [
        SimpleNamespace(
            order=SimpleNamespace(orderId=0, permId=perm),
            orderStatus=SimpleNamespace(status="Filled", filled=0.0, avgFillPrice=0.0),
        )
    ]
    live.executions = [
        SimpleNamespace(
            contract=SimpleNamespace(symbol="ZZZ"),
            execution=SimpleNamespace(orderId=order_id, permId=perm, shares=1.0, price=10.0),
        )
    ]
    assert "no broker state found" in sync_fills(db)[0]
    assert db.execute("SELECT status FROM orders").fetchone() == ("unknown",)


def test_a_broker_rejection_is_not_retried(db: Any, live: _FakeIB) -> None:
    sid = _suggest(db, "AAA")
    batch = arm(db, KEY)
    execute_approved(db, armed=True)
    live.statuses = {perm: "Inactive" for perm in live.statuses}
    sync_fills(db, retry=batch.ids, session_end=datetime.now() + timedelta(hours=1))
    assert _status(db, sid) == ("cancelled", "EXECUTED")


# --------------------------------------------------------------------------- #
# The hourly run
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("when", "phase"),
    [
        (datetime(2026, 12, 7, 9, 30, tzinfo=NEW_YORK), "closed"),  # the opening minutes
        (MONDAY_OPEN, "open"),
        (datetime(2026, 12, 7, 15, 49, tzinfo=NEW_YORK), "open"),
        (datetime(2026, 12, 7, 15, 55, tzinfo=NEW_YORK), "closed"),  # too late to send
        (MONDAY_AFTER, "after"),
        (datetime(2026, 12, 7, 21, 0, tzinfo=NEW_YORK), "closed"),
        (datetime(2026, 12, 5, 11, 0, tzinfo=NEW_YORK), "closed"),  # Saturday
        (datetime(2026, 7, 6, 9, 40, tzinfo=NEW_YORK), "open"),  # summer time
    ],
)
def test_market_phase_follows_the_new_york_clock(when: datetime, phase: str) -> None:
    assert market_phase(when) == phase


def test_market_phase_reads_other_time_zones(monkeypatch: pytest.MonkeyPatch) -> None:
    from zoneinfo import ZoneInfo

    jerusalem = ZoneInfo("Asia/Jerusalem")
    assert market_phase(datetime(2026, 12, 7, 16, 40, tzinfo=jerusalem)) == "open"
    assert market_phase(datetime(2026, 12, 7, 15, 40, tzinfo=jerusalem)) == "closed"
    # Mid-March: New York has moved its clocks, Jerusalem has not.
    assert market_phase(datetime(2026, 3, 16, 15, 40, tzinfo=jerusalem)) == "open"


def test_last_close_skips_the_weekend() -> None:
    def new_york(moment: datetime) -> datetime:
        return last_close(moment).astimezone(NEW_YORK)

    assert new_york(MONDAY_OPEN).strftime("%a %H:%M") == "Fri 16:00"
    assert new_york(MONDAY_AFTER).strftime("%a %H:%M") == "Mon 16:00"
    assert new_york(TUESDAY_OPEN).strftime("%a %H:%M") == "Mon 16:00"


def test_closed_market_run_touches_nothing(db: Any, live: _FakeIB, sent: list[str]) -> None:
    _suggest(db, "AAA")
    arm(db, KEY)
    assert run_armed(db, datetime(2026, 12, 5, 11, 0, tzinfo=NEW_YORK)) == []
    assert live.placed == [] and sent == []


def test_open_market_run_sends_the_batch_and_says_so_once(
    db: Any, live: _FakeIB, sent: list[str]
) -> None:
    _suggest(db, "AAA")
    _suggest(db, "BBB")
    arm(db, KEY)
    lines = run_armed(db, MONDAY_OPEN)
    assert len([line for line in lines if line.startswith("SUBMITTED")]) == 2
    assert len(sent) == 1 and "placed 2 order(s)" in sent[0]

    live.statuses = {perm: "Filled" for perm in live.statuses}
    assert run_armed(db, MONDAY_OPEN + timedelta(hours=1)) == []
    assert len(sent) == 1  # an hour later: nothing left, nothing said
    assert db.execute("SELECT count(*) FROM orders WHERE status = 'filled'").fetchone() == (2,)


def test_a_buy_waits_for_cash_and_goes_out_an_hour_later(
    db: Any, live: _FakeIB, sent: list[str]
) -> None:
    _suggest(db, "AAA")
    arm(db, KEY)
    live.cash = 0.0
    lines = run_armed(db, MONDAY_OPEN)
    assert lines and lines[0].startswith("REFUSED AAA") and "no margin" in lines[0]
    assert sent == []  # waiting for cash is expected, not news
    assert "REFUSED AAA" in (get_control(db, trade.REFUSALS_KEY) or "")

    live.cash = NET_LIQ  # the sells filled
    lines = run_armed(db, MONDAY_OPEN + timedelta(hours=1))
    assert lines == ["SUBMITTED BUY 50 AAA @ 101.0"]
    assert len(sent) == 1


def test_an_order_held_by_a_price_disagreement_gets_its_prices_refetched(
    db: Any, live: _FakeIB, sent: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a split the stored price is the old one until the history is restated: the
    order waits, and the run asks for that ticker's prices again."""
    import moi.ingest.prices as prices

    _suggest(db, "AAA")
    _suggest(db, "BBB")
    arm(db, KEY)
    refetched: list[list[str]] = []

    def fake_execute(con: Any, **kwargs: Any) -> list[str]:
        return [
            "REFUSED AAA: AAA: the stored price $100.00 is far from the broker's $33.40 "
            "(a split, or bad data)",
            "REFUSED BBB: BBB: buy $5,000 needs $5,050 (no margin)",
        ]

    def fake_collect(con: Any, *, years: int, tickers: list[str]) -> int:
        refetched.append(tickers)
        return 0

    monkeypatch.setattr(trade, "execute_approved", fake_execute)
    monkeypatch.setattr(prices, "collect_prices", fake_collect)
    run_armed(db, MONDAY_OPEN)
    assert refetched == [["AAA"]]
    assert sent == []  # a held order is not news; the day's summary lists it


def test_a_blocked_run_is_reported_once_a_day(
    db: Any, live: _FakeIB, sent: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from moi.execute.executor import set_kill_file

    _suggest(db, "AAA")
    arm(db, KEY)
    set_kill_file(True)
    for hour in range(3):
        assert run_armed(db, MONDAY_OPEN + timedelta(hours=hour)) == []
    assert len(sent) == 1 and "kill switch" in sent[0]
    assert live.placed == []


def test_unarmed_suggestions_get_one_reminder(db: Any, live: _FakeIB, sent: list[str]) -> None:
    _suggest(db, "AAA", status="PENDING")
    _suggest(db, "BBB")
    assert run_armed(db, MONDAY_OPEN) == []
    assert sent == []  # no report this week: an old queue earns no reminder
    sitting.mark(db, sitting.READY_KEY)
    for hour in range(3):
        assert run_armed(db, MONDAY_OPEN + timedelta(hours=hour)) == []
    assert len(sent) == 1
    assert "1 waiting for your decision" in sent[0] and "1 approved but not armed" in sent[0]
    assert live.placed == []


def test_nothing_to_do_means_no_reminder(db: Any, live: _FakeIB, sent: list[str]) -> None:
    _suggest(db, "AAA", status="REJECTED")
    assert run_armed(db, MONDAY_OPEN) == []
    assert sent == []


def test_after_the_close_one_summary_and_the_unfilled_order_returns(
    db: Any, live: _FakeIB, sent: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = _suggest(db, "AAA")
    arm(db, KEY)
    run_armed(db, MONDAY_OPEN)
    sent.clear()
    live.statuses = {perm: "Cancelled" for perm in live.statuses}
    # The order above is stamped with the real clock; place the close after it.
    monkeypatch.setattr(trade, "last_close", lambda now=None: datetime.now() + timedelta(hours=1))

    assert run_armed(db, MONDAY_AFTER) == []
    assert run_armed(db, MONDAY_AFTER + timedelta(hours=1)) == []
    assert len(sent) == 1
    assert "after the close" in sent[0] and "BUY AAA" in sent[0]
    assert _status(db, sid) == ("expired", "APPROVED")

    lines = run_armed(db, TUESDAY_OPEN)
    assert lines == ["SUBMITTED BUY 50 AAA @ 101.0"]


def test_a_quiet_day_has_no_summary(db: Any, live: _FakeIB, sent: list[str]) -> None:
    assert run_armed(db, MONDAY_AFTER) == []
    assert sent == []


# --------------------------------------------------------------------------- #
# The scheduled report
# --------------------------------------------------------------------------- #
def test_window_starts_at_midnight_of_the_sitting_day() -> None:
    sunday = sitting.weekday_index("Sunday")
    assert sitting.window_start(datetime(2026, 12, 6, 9, 0), sunday) == datetime(2026, 12, 6)
    assert sitting.window_start(datetime(2026, 12, 7, 8, 0), sunday) == datetime(2026, 12, 6)
    assert sitting.window_start(datetime(2026, 12, 12, 23, 0), sunday) == datetime(2026, 12, 6)
    with pytest.raises(ValueError, match="day name"):
        sitting.weekday_index("someday")


@pytest.fixture()
def sitting_env(db: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    """Stub the broker probe, the collectors and the report; keep the real control flow."""
    import moi.ingest.runner as runner
    import moi.ops as ops
    import moi.report.weekly as weekly

    env: dict[str, Any] = {"reachable": False, "collected": 0, "reports": 0, "blind": False}

    def collect(con: Any) -> list[tuple[str, str]]:
        env["collected"] += 1
        sitting.mark(con, sitting.COLLECTED_KEY)
        return [("prices", "ok (1 rows)")]

    def report(con: Any, **kwargs: Any) -> Path:
        assert kwargs["require_broker"] is True
        if env["blind"]:
            raise sitting.BrokerUnavailable("no positions")
        env["reports"] += 1
        _suggest(con, f"T{env['reports']}", status="PENDING")
        sitting.mark(con, sitting.READY_KEY)
        return tmp_path / "report.md"

    monkeypatch.setattr(ops, "tws_reachable", lambda timeout=0.5: env["reachable"])
    monkeypatch.setattr(runner, "collect_everything", collect)
    monkeypatch.setattr(weekly, "run_weekly", report)
    monkeypatch.setattr(sitting, "_dashboard_up", lambda: False)
    # The desk agent has its own tests (test_desk): here the report is the stub above.
    from moi.config import get_settings

    monkeypatch.setattr(get_settings().desk, "enabled", False)
    # run_sitting closes its connection between phases; hand it one it cannot close.
    env["connect"] = lambda: _Unclosable(db)
    return env


class _Unclosable:
    def __init__(self, con: Any) -> None:
        self._con = con

    def __getattr__(self, name: str) -> Any:
        return getattr(self._con, name)

    def close(self) -> None:
        return None


SITTING_DAY = datetime(2026, 11, 29, 10, 0)  # a Sunday morning
LAST_RUN = datetime(2026, 11, 30, sitting.LAST_HOUR, 0)  # the Monday afternoon after


def _sit(env: dict[str, Any], now: datetime = SITTING_DAY) -> str:
    return sitting.run_sitting(env["connect"], wait_minutes=0, poll_seconds=0, now=now)


def test_sitting_waits_for_the_login_and_says_so_once(
    sitting_env: dict[str, Any], sent: list[str]
) -> None:
    assert _sit(sitting_env) == "waiting"
    assert _sit(sitting_env) == "waiting"
    assert sitting_env["collected"] == 1  # the data is fetched once, not every hour
    assert sitting_env["reports"] == 0
    assert len(sent) == 1 and "Waiting for TWS" in sent[0]


def test_sitting_builds_the_report_once_and_announces_it(
    sitting_env: dict[str, Any], sent: list[str]
) -> None:
    sitting_env["reachable"] = True
    assert _sit(sitting_env) == "ready"
    assert len(sent) == 1 and "Weekly report ready" in sent[0]
    assert "BUY T1 0.0% → 5.0%" in sent[0] and "/queue" in sent[0]

    assert _sit(sitting_env) == "done"
    assert sitting_env["reports"] == 1 and len(sent) == 1


def test_a_report_built_a_day_early_stands_in_for_one_sitting_only(
    sitting_env: dict[str, Any], sent: list[str], db: Any
) -> None:
    """The owner sat down on Saturday: Sunday's routine must not rebuild the report and
    void the approvals. The week after runs as usual."""
    from moi.db import set_control

    sitting_env["reachable"] = True
    saturday = SITTING_DAY - timedelta(days=1)
    with pytest.raises(ValueError, match="no report built"):
        sitting.hold_early(db, now=saturday)  # nothing built yet
    set_control(db, sitting.READY_KEY, (saturday - timedelta(days=5)).isoformat())
    with pytest.raises(ValueError, match="no report built"):
        sitting.hold_early(db, now=saturday)  # last week's report does not count
    set_control(db, sitting.READY_KEY, saturday.isoformat())
    assert sitting.hold_early(db, now=saturday + timedelta(hours=2)) == datetime(2026, 11, 29)

    assert _sit(sitting_env) == "done"  # Sunday morning
    assert _sit(sitting_env, now=LAST_RUN) == "done"  # and the Monday after
    assert sitting_env["reports"] == 0 and not any("Not built" in m for m in sent)
    assert _sit(sitting_env, now=SITTING_DAY + timedelta(days=7)) == "ready"  # next week
    assert sitting_env["reports"] == 1


def test_sitting_retries_when_the_account_could_not_be_read(
    sitting_env: dict[str, Any], sent: list[str]
) -> None:
    sitting_env["reachable"] = True
    sitting_env["blind"] = True
    assert _sit(sitting_env) == "waiting"
    assert _sit(sitting_env) == "waiting"
    assert len(sent) == 1 and "could not be read" in sent[0]  # said once, not hourly
    sitting_env["blind"] = False
    assert _sit(sitting_env) == "ready"


def test_a_week_without_a_report_ends_with_an_sos(
    sitting_env: dict[str, Any], sent: list[str]
) -> None:
    assert _sit(sitting_env, now=LAST_RUN - timedelta(hours=1)) == "waiting"
    assert not any("Not built" in m for m in sent)
    assert _sit(sitting_env, now=LAST_RUN) == "waiting"
    assert _sit(sitting_env, now=LAST_RUN) == "waiting"
    assert sum("Not built this week" in m for m in sent) == 1


def test_a_report_built_but_never_announced_is_announced_next_run(
    sitting_env: dict[str, Any], db: Any, sent: list[str]
) -> None:
    _suggest(db, "T9", status="PENDING")
    sitting.mark(db, sitting.READY_KEY)  # the run died before it could tell anyone
    assert _sit(sitting_env) == "done"
    assert len(sent) == 1 and "Weekly report ready" in sent[0]
    assert _sit(sitting_env) == "done"
    assert len(sent) == 1


def test_last_weeks_report_does_not_count_as_this_weeks(
    sitting_env: dict[str, Any], db: Any, sent: list[str]
) -> None:
    from moi.db import set_control

    set_control(db, sitting.READY_KEY, (SITTING_DAY - timedelta(days=8)).isoformat())
    sitting_env["reachable"] = True
    assert _sit(sitting_env) == "ready"


def test_a_report_with_no_actions_is_announced_as_such(db: Any, sent: list[str]) -> None:
    sitting.announce(db)
    assert sent == ["moi weekly report:\n• Ready. The rules ask for no changes this week."]


# --------------------------------------------------------------------------- #
# launchd
# --------------------------------------------------------------------------- #
def test_job_plists_cover_the_routine() -> None:
    jobs = launchd.job_plists(Path("/opt/bin/moi"), weekly_day="sunday")
    assert set(jobs) == {"com.moi.collect", "com.moi.weekly", "com.moi.trade", "com.moi.dashboard"}

    command = jobs["com.moi.trade"]["ProgramArguments"][-1]
    assert "/opt/bin/moi execute --armed" in command and "data/trade.log" in command
    assert jobs["com.moi.trade"]["StartCalendarInterval"] == {"Minute": 40}  # every hour

    weekly = jobs["com.moi.weekly"]["StartCalendarInterval"]
    assert {slot["Weekday"] for slot in weekly} == {0, 1}  # launchd: Sunday = 0, Monday = 1
    assert "weekly --auto" in jobs["com.moi.weekly"]["ProgramArguments"][-1]

    assert jobs["com.moi.dashboard"]["KeepAlive"] is True
    assert jobs["com.moi.dashboard"]["ThrottleInterval"] == 60  # no tight crash loop
    assert "dashboard --headless" in jobs["com.moi.dashboard"]["ProgramArguments"][-1]


def test_job_plists_follow_the_configured_day_and_are_valid_plists() -> None:
    import plistlib

    jobs = launchd.job_plists(Path("/opt/bin/moi"), weekly_day="saturday", dashboard=False)
    assert "com.moi.dashboard" not in jobs
    slots = jobs["com.moi.weekly"]["StartCalendarInterval"]
    assert {slot["Weekday"] for slot in slots} == {6, 0}  # Saturday, then Sunday
    for body in jobs.values():
        assert plistlib.loads(plistlib.dumps(body)) == body


def test_reload_waits_for_the_old_job_to_go_and_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reinstalling while the dashboard is still stopping must not fail."""
    calls: list[str] = []
    state = {"still_loaded": 2, "bootstrap_failures": 1}

    def launchctl(*args: str) -> Any:
        calls.append(args[0])
        code = 0
        if args[0] == "print":
            code = 0 if state["still_loaded"] > 0 else 113
            state["still_loaded"] -= 1
        elif args[0] == "bootstrap" and state["bootstrap_failures"] > 0:
            state["bootstrap_failures"] -= 1
            code = 5
        return SimpleNamespace(returncode=code, stderr="Bootstrap failed: 5", stdout="")

    monkeypatch.setattr(launchd, "_launchctl", launchctl)
    launchd._reload("com.moi.dashboard", Path("/tmp/x.plist"), pause=0)
    assert calls == ["bootout", "print", "print", "print", "bootstrap", "bootstrap"]

    state["bootstrap_failures"] = 99
    with pytest.raises(RuntimeError, match="could not load"):
        launchd._reload("com.moi.dashboard", Path("/tmp/x.plist"), attempts=3, pause=0)


def test_job_logs_are_rotated_when_they_grow(tmp_path: Path) -> None:
    big = tmp_path / "trade.log"
    big.write_bytes(b"x" * (launchd.LOG_MAX_BYTES + 1))
    small = tmp_path / "collect.log"
    small.write_text("ok\n")
    launchd.rotate_logs(tmp_path)
    assert not big.exists() and (tmp_path / "trade.log.1").exists()
    assert small.read_text() == "ok\n"
