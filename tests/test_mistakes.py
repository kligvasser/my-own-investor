"""Mistakes and lessons: what the trades did, what the checks find, what a lesson watches."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

import pytest

from moi.learn.mistakes import (
    Lesson,
    came_back,
    find_mistakes,
    lessons_due,
    load_lessons,
    parse_lessons,
    render_mistakes,
    store_lessons,
    trade_groups,
)

START = date(2026, 12, 4)  # the day the rules started (the policy's default)
TODAY = date(2026, 12, 19)


def _price(db: Any, ticker: str, day: date, close: float) -> None:
    db.execute(
        "INSERT INTO prices_daily (ticker, date, close, source) VALUES (?, ?, ?, 'test')",
        [ticker, day, close],
    )


def _trade(
    db: Any,
    sid: str,
    ticker: str,
    side: str,
    qty: float,
    fill: float | None,
    *,
    approved: datetime,
    sent: datetime | None = None,
    status: str = "EXECUTED",
    part: bool = False,
) -> None:
    """A suggestion approved at ``approved`` and, with a fill, the order that carried it."""
    action = "SELL" if side == "SELL" else "BUY"
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action, status, decided_at)
           VALUES (?, ?, '2026-12-04', ?, ?, ?, ?)""",
        [sid, approved - timedelta(hours=1), ticker, action, status, approved],
    )
    if fill is None:
        return
    when = sent or approved
    db.execute(
        """INSERT INTO orders (order_id, suggestion_id, created_at, ticker, side, quantity,
                               est_value, status, filled_at, fill_price, filled_qty, part)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'filled', ?, ?, ?, ?)""",
        [f"o-{sid}", sid, when, ticker, side, qty, qty * fill, when, fill, qty, part],
    )


def _run(db: Any, job: str, day: date, status: str, detail: str = "") -> None:
    db.execute(
        "INSERT INTO run_log (run_id, job, started_at, status, detail) VALUES (?, ?, ?, ?, ?)",
        [f"{job}-{day}-{status}", job, datetime.combine(day, datetime.min.time()), status, detail],
    )


def _lesson(**changes: Any) -> Lesson:
    base: dict[str, Any] = {
        "id": "stale-limits",
        "opened_on": date(2026, 12, 8),
        "kind": "execution",
        "title": "Limits priced from an old close",
        "what": "Sales filled 5% under the approved closes.",
        "cost_usd": 500.0,
        "cause": "The limit came from the last stored close.",
        "change": "Orders are priced at the moment they are sent.",
        "watch": "shortfall",
        "status": "fixed",
        "fixed_on": date(2026, 12, 10),
    }
    return Lesson(**{**base, **changes})


def test_a_sale_is_judged_by_what_the_shares_sold_are_worth_now(db: Any) -> None:
    db.execute("INSERT INTO universe (ticker, tradable_etf, etf_role) VALUES ('XLV', TRUE, 'core')")
    _price(db, "AAA", date(2026, 12, 18), 120.0)
    _price(db, "XLV", date(2026, 12, 18), 95.0)
    when = datetime(2026, 12, 8, 17)
    _trade(db, "s1", "AAA", "SELL", 10, 100.0, approved=when)  # sold at 100, worth 120 now
    _trade(db, "s2", "XLV", "BUY", 20, 100.0, approved=when)  # bought at 100, worth 95 now

    groups = {g.label: g for g in trade_groups(db, START)}
    assert groups["Stocks sold (stops and sleeve cuts)"].result == pytest.approx(-200.0)
    assert groups["Core ETFs bought"].result == pytest.approx(-100.0)
    assert groups["Core ETFs bought"].traded == pytest.approx(2000.0)


def test_fills_far_from_the_approved_closes_are_found_and_priced(db: Any) -> None:
    _price(db, "AAA", date(2026, 12, 4), 100.0)  # the close the plan was approved on
    _price(db, "AAA", date(2026, 12, 7), 96.0)
    _trade(
        db,
        "s1",
        "AAA",
        "SELL",
        10,
        94.0,
        approved=datetime(2026, 12, 7, 17),
        sent=datetime(2026, 12, 8, 19),
    )
    [found] = find_mistakes(db, START, TODAY)
    assert found.check == "shortfall" and found.day == date(2026, 12, 8)
    assert found.cost_usd == pytest.approx(60.0)  # ten shares, six dollars under the close
    assert "1 day(s) after the approval" in found.detail


def test_a_fill_near_the_approved_close_is_not_a_finding(db: Any) -> None:
    _price(db, "AAA", date(2026, 12, 9), 100.0)
    _trade(db, "s1", "AAA", "SELL", 10, 99.8, approved=datetime(2026, 12, 10, 9))
    assert find_mistakes(db, START, TODAY) == []


def test_an_approval_never_carried_out_is_found_once_per_ticker(db: Any) -> None:
    # Approved twice (the plan was rebuilt), sent in part the second time, then left.
    _trade(db, "s1", "BIL", "BUY", 0, None, approved=datetime(2026, 12, 7, 17), status="APPROVED")
    _trade(
        db,
        "s2",
        "BIL",
        "BUY",
        87,
        91.5,
        approved=datetime(2026, 12, 10, 9),
        status="APPROVED",
        part=True,
    )
    # Replaced by a later plan that did trade: not a lapse.
    _trade(db, "s3", "XLE", "BUY", 0, None, approved=datetime(2026, 12, 7, 17), status="APPROVED")
    _trade(db, "s4", "XLE", "BUY", 39, 62.6, approved=datetime(2026, 12, 10, 9))
    _price(db, "XLE", date(2026, 12, 9), 62.6)

    lapsed = [f for f in find_mistakes(db, START, TODAY) if f.check == "lapsed"]
    assert [(f.day, f.detail) for f in lapsed] == [
        (date(2026, 12, 10), "BUY BIL was approved and sent only in part (1 fill(s))")
    ]


def test_an_approval_still_inside_its_week_is_not_a_lapse_yet(db: Any) -> None:
    _trade(db, "s1", "BIL", "BUY", 0, None, approved=datetime(2026, 12, 16, 9), status="APPROVED")
    assert find_mistakes(db, START, TODAY) == []


def test_a_job_failing_for_days_is_an_outage_and_a_blip_is_not(db: Any) -> None:
    for offset in range(4):
        _run(db, "collect.broker", date(2026, 12, 12) + timedelta(days=offset), "error", "TWS down")
    _run(db, "collect.broker", date(2026, 12, 16), "ok")
    _run(db, "collect.news", date(2026, 12, 12), "error")  # one bad day
    _run(db, "collect.news", date(2026, 12, 13), "ok")
    _run(db, "collect.macro", date(2026, 12, 12), "error")  # failed, then worked the same day
    _run(db, "collect.macro", date(2026, 12, 12), "ok")

    [found] = find_mistakes(db, START, TODAY)
    assert found.check == "outage" and found.day == date(2026, 12, 12)
    assert "collect.broker failed 4 days running (12 Dec to 15 Dec): TWS down" in found.detail


def test_a_fixed_lesson_whose_check_fires_again_has_come_back(db: Any) -> None:
    _price(db, "AAA", date(2026, 12, 4), 100.0)
    _price(db, "AAA", date(2026, 12, 14), 100.0)
    _trade(db, "s1", "AAA", "SELL", 10, 94.0, approved=datetime(2026, 12, 7, 17))
    store_lessons(db, [_lesson()])
    findings = find_mistakes(db, START, TODAY)
    assert came_back(load_lessons(db)[0], findings) is None  # the one finding predates the fix
    assert lessons_due(db, TODAY) == []  # and the lesson speaks for it

    _trade(db, "s2", "AAA", "SELL", 10, 93.0, approved=datetime(2026, 12, 15, 17))
    findings = find_mistakes(db, START, TODAY)
    again = came_back(load_lessons(db)[0], findings)
    assert again is not None and again.day == date(2026, 12, 15)
    [owed] = lessons_due(db, TODAY)
    assert "stale-limits" in owed and "the fix did not hold" in owed
    assert "came back 15 Dec" in render_mistakes(db, TODAY)


def test_a_lesson_can_watch_one_job_only(db: Any) -> None:
    for offset in range(3):
        day = date(2026, 12, 12) + timedelta(days=offset)
        _run(db, "collect.broker", day, "error")
        _run(db, "collect.polymarket", day, "error")
    store_lessons(
        db,
        [
            _lesson(
                id="tws-down",
                kind="operations",
                watch="outage:collect.broker",
                status="open",
                fixed_on=None,
            )
        ],
    )
    owed = lessons_due(db, TODAY)
    assert len(owed) == 1 and "collect.polymarket" in owed[0]  # the other outage has no lesson
    text = render_mistakes(db, TODAY)
    assert "lesson `tws-down`" in text and "**no lesson yet**" in text


def test_storing_a_lesson_again_replaces_it(db: Any) -> None:
    store_lessons(db, [_lesson(status="open", fixed_on=None)])
    store_lessons(db, [_lesson()])
    [kept] = load_lessons(db)
    assert kept.status == "fixed" and kept.fixed_on == date(2026, 12, 10)
    text = render_mistakes(db, TODAY)
    assert "fixed 10 Dec; not seen since" in text and "measured cost $500" in text


def test_the_plan_files_lessons_are_checked() -> None:
    good = {
        "id": "stale-limits",
        "opened_on": "2026-12-08",
        "kind": "execution",
        "title": "t",
        "what": "w",
        "cost_usd": 12.5,
        "cause": "c",
        "change": "ch",
        "watch": "outage:collect.broker",
        "status": "fixed",
        "fixed_on": "2026-12-10",
    }
    errors: list[str] = []
    [parsed] = parse_lessons([good], errors)
    assert errors == [] and parsed.fixed_on == date(2026, 12, 10) and parsed.cost_usd == 12.5
    assert parse_lessons(None, errors) == [] and errors == []

    bad = {**good, "id": "Not A Slug!", "kind": "luck", "watch": "vibes", "cost_usd": "a lot"}
    del bad["fixed_on"]
    parse_lessons([bad, good, good], errors)
    text = "\n".join(errors)
    for needle in ("id: a short slug", "kind: one of", "watch: one of", "cost_usd", "fixed_on"):
        assert needle in text
    assert "listed twice" in text


def _queued(
    db: Any,
    sid: str,
    ticker: str,
    made: datetime,
    step: float,
    *,
    status: str = "PENDING",
    decided: datetime | None = None,
) -> None:
    db.execute(
        """INSERT INTO suggestions (id, created_at, week_end, ticker, action, current_weight,
                                    target_weight, status, decided_at)
           VALUES (?, ?, '2026-12-18', ?, 'ADD', 0.05, ?, ?, ?)""",
        [sid, made, ticker, 0.05 + step, status, decided],
    )


def test_a_plan_left_with_no_decision_is_found_and_priced(db: Any) -> None:
    made = datetime(2026, 12, 13, 7, 7)
    db.execute(
        "INSERT INTO portfolio_snapshots (taken_at, account, ticker, quantity, avg_cost, "
        "market_value, net_liquidation) VALUES (?, 'DU1', 'XLV', 10, 100, 1000, 50000)",
        [made - timedelta(minutes=1)],
    )
    for ticker, then, now in (("XLV", 100.0, 104.0), ("XLP", 50.0, 49.0)):
        _price(db, ticker, date(2026, 12, 11), then)
        _price(db, ticker, date(2026, 12, 18), now)
    _queued(db, "p1", "XLV", made, 0.05)  # +5% of $50,000 in a fund up 4%: $100 missed
    _queued(db, "p2", "XLP", made, 0.05)  # the same in a fund down 2%: $50 saved

    [found] = find_mistakes(db, START, TODAY)
    assert found.check == "unanswered" and found.day == date(2026, 12, 13)
    assert "2 suggestion(s) queued on 13 Dec waited 6 day(s) with no decision" in found.detail
    assert "still waiting (XLP, XLV)" in found.detail
    assert found.cost_usd == pytest.approx(50.0)  # the two together


def test_a_plan_answered_or_replaced_at_once_is_not_unanswered(db: Any) -> None:
    first = datetime(2026, 12, 12, 16, 35)
    second = datetime(2026, 12, 13, 7, 7)
    # Rebuilt the next morning: it waited less than a day.
    _queued(db, "a1", "XLV", first, 0.05, status="SUPERSEDED", decided=second)
    # Answered in part: one approved, one left. The owner looked at it.
    _queued(db, "b1", "XLV", second, 0.05, status="APPROVED", decided=datetime(2026, 12, 19, 9))
    _queued(db, "b2", "XLP", second, 0.05)
    assert [f.check for f in find_mistakes(db, START, TODAY)] == []


def test_a_plan_that_would_have_lost_says_what_waiting_saved(db: Any) -> None:
    made = datetime(2026, 12, 13, 7, 7)
    db.execute(
        "INSERT INTO portfolio_snapshots (taken_at, account, ticker, quantity, avg_cost, "
        "market_value, net_liquidation) VALUES (?, 'DU1', 'XLP', 10, 100, 1000, 50000)",
        [made - timedelta(minutes=1)],
    )
    _price(db, "XLP", date(2026, 12, 11), 50.0)
    _price(db, "XLP", date(2026, 12, 18), 49.0)
    _queued(db, "p1", "XLP", made, 0.05, status="SUPERSEDED", decided=datetime(2026, 12, 20, 7))
    [found] = find_mistakes(db, START, TODAY)
    assert "waited 7 day(s) with no decision, then replaced" in found.detail
    assert "Leaving it saved $50 so far" in found.detail and found.cost_usd is None


def test_the_trade_table_counts_what_a_fund_has_paid_since_the_fill(db: Any) -> None:
    db.execute("INSERT INTO universe (ticker, tradable_etf, etf_role) VALUES ('XLE', TRUE, 'core')")
    # Bought at 100. The fund then paid 1 a share and closes at 99: nothing lost.
    db.execute(
        "INSERT INTO prices_daily (ticker, date, close, adj_close, source) VALUES "
        "('XLE', '2026-12-08', 100, 99, 't'), ('XLE', '2026-12-18', 99, 99, 't')"
    )
    _trade(db, "s1", "XLE", "BUY", 10, 100.0, approved=datetime(2026, 12, 8, 17))
    [group] = trade_groups(db, START)
    assert group.result == pytest.approx(0.0, abs=0.01)
