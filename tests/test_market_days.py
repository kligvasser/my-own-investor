"""The exchange's calendar, and what the trading run and the daily collection do with it."""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Any

import duckdb
import pytest

from moi.ingest import runner
from moi.schedule.market_days import closes_at, easter, holiday, holidays, is_session
from moi.schedule.trade import NEW_YORK, closed_because, last_close, market_phase


def test_the_holidays_of_two_known_years() -> None:
    # The exchange's published lists for 2026 and 2027.
    assert sorted(holidays(2026)) == [
        date(2026, 1, 1),
        date(2026, 1, 19),
        date(2026, 2, 16),
        date(2026, 4, 3),
        date(2026, 5, 25),
        date(2026, 6, 19),
        date(2026, 7, 3),  # the Fourth falls on a Saturday
        date(2026, 9, 7),
        date(2026, 11, 26),
        date(2026, 12, 25),
    ]
    assert sorted(holidays(2027)) == [
        date(2027, 1, 1),
        date(2027, 1, 18),
        date(2027, 2, 15),
        date(2027, 3, 26),
        date(2027, 5, 31),
        date(2027, 6, 18),  # Juneteenth falls on a Saturday
        date(2027, 7, 5),  # the Fourth falls on a Sunday
        date(2027, 9, 6),
        date(2027, 11, 25),
        date(2027, 12, 24),  # Christmas falls on a Saturday
    ]


def test_new_years_day_on_a_saturday_is_not_kept() -> None:
    assert date(2027, 12, 31) not in holidays(2027)  # the year's last trading day
    assert date(2028, 1, 1) not in holidays(2028) and is_session(date(2027, 12, 31))
    assert date(2023, 1, 2) in holidays(2023)  # on a Sunday it moves to the Monday


@pytest.mark.parametrize(
    ("year", "month", "day"), [(2024, 3, 31), (2025, 4, 20), (2026, 4, 5), (2027, 3, 28)]
)
def test_easter(year: int, month: int, day: int) -> None:
    assert easter(year) == date(year, month, day)


def test_the_short_days() -> None:
    assert closes_at(date(2026, 12, 24)) == time(13, 0)  # Christmas Eve, a Thursday
    assert closes_at(date(2026, 11, 27)) == time(13, 0)  # the day after Thanksgiving
    assert closes_at(date(2025, 7, 3)) == time(13, 0)
    assert closes_at(date(2026, 7, 2)) == time(16, 0)  # the 3rd is the holiday itself
    assert closes_at(date(2026, 12, 23)) == time(16, 0)
    assert holiday(date(2027, 12, 24)) == "Christmas Day"  # shut, so not a short day


def test_nothing_is_sent_on_a_holiday_or_after_an_early_close() -> None:
    christmas = datetime(2026, 12, 25, 10, 0, tzinfo=NEW_YORK)  # a Friday
    assert market_phase(christmas) == "closed"
    assert closed_because(christmas) == "the US market is closed for Christmas Day"
    assert market_phase(christmas.replace(hour=17)) == "closed"  # no day to wrap up either

    eve = datetime(2026, 12, 24, 12, 40, tzinfo=NEW_YORK)
    assert market_phase(eve) == "open"
    assert market_phase(eve.replace(hour=12, minute=55)) == "closed"  # the closing minutes
    assert market_phase(eve.replace(hour=13, minute=40)) == "after"
    assert "closes early today (13:00" in closed_because(eve.replace(hour=14))
    assert closed_because(datetime(2026, 12, 26, 10, 0, tzinfo=NEW_YORK)) == (
        "the US market is closed"
    )


def test_the_last_close_knows_holidays_and_short_days() -> None:
    def new_york(moment: datetime) -> str:
        return last_close(moment).astimezone(NEW_YORK).strftime("%a %d %H:%M")

    assert new_york(datetime(2026, 12, 25, 10, 0, tzinfo=NEW_YORK)) == "Thu 24 13:00"
    assert new_york(datetime(2026, 12, 28, 9, 40, tzinfo=NEW_YORK)) == "Thu 24 13:00"
    assert new_york(datetime(2026, 12, 24, 12, 0, tzinfo=NEW_YORK)) == "Wed 23 16:00"
    assert new_york(datetime(2026, 12, 28, 16, 30, tzinfo=NEW_YORK)) == "Mon 28 16:00"


def test_the_daily_collection_lets_go_of_the_database_between_steps(
    db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another job gets its turn between two steps, and one busy step does not end the run."""
    opened: list[str] = []
    state = {"open": False, "others_got_in": 0}

    class Turn:
        def __getattr__(self, name: str) -> Any:
            return getattr(db, name)

        def close(self) -> None:
            state["open"] = False

    def connect() -> Any:
        assert not state["open"], "the previous step still holds the database"
        state["others_got_in"] += 1  # it was free for a moment before this step
        if len(opened) == 1:
            opened.append("busy")
            raise duckdb.IOException("held by another job")
        opened.append("ok")
        state["open"] = True
        return Turn()

    def boom(con: Any) -> int:
        raise RuntimeError("feed down")

    steps = [("a", lambda con: 1), ("b", lambda con: 2), ("c", boom), ("d", lambda con: 4)]
    monkeypatch.setattr(runner, "_steps", lambda: steps)
    results = runner.collect_in_turns(connect, pause=0)

    assert results == [
        ("a", "ok (1 rows)"),
        ("b", "ERROR: the database was busy"),
        ("c", "ERROR: feed down"),
        ("d", "ok (4 rows)"),
    ]
    assert state["others_got_in"] == 4 and not state["open"]
    (marked,) = db.execute(
        "SELECT count(*) FROM controls WHERE key = 'collect_finished_at'"
    ).fetchone()
    assert marked == 1


def test_a_database_held_before_the_collection_starts_is_the_callers_to_report() -> None:
    def connect() -> Any:
        raise duckdb.IOException("held by another job")

    with pytest.raises(duckdb.IOException):
        runner.collect_in_turns(connect, pause=0)
