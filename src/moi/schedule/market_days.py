"""The New York Stock Exchange's holidays and early closes, by its published rules.

An order sent on a day the exchange is shut waits at the broker for the next session
and fills at that session's open, at a price set from the last one: the same fault as
a limit priced from an old close. So the trading run needs to know these days.

The rules (NYSE Rule 7.2) are fixed by the calendar; no list has to be kept up to date.
Not known here: a closure the exchange announces on its own (a day of mourning, a
storm). On such a day an order still waits for the next session.
"""

from __future__ import annotations

from datetime import date, time, timedelta

EARLY_CLOSE = time(13, 0)  # New York time, on the days below
REGULAR_CLOSE = time(16, 0)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """The n-th given weekday of a month (weekday 0 = Monday; n counts from 1)."""
    first = date(year, month, 1)
    return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    last = date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def easter(year: int) -> date:
    """Easter Sunday in the Gregorian calendar (the anonymous algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    g = (8 * b + 13) // 25
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month, day = divmod(h + m - 7 * n + 114, 31)
    return date(year, month, day + 1)


def _observed(day: date, *, friday_before: bool = True) -> date | None:
    """Where a fixed-date holiday is kept: Sunday moves to Monday, Saturday to Friday.

    New Year's Day on a Saturday is not kept at all: the Friday is the year's last
    trading day (``friday_before=False``).
    """
    if day.weekday() == 6:
        return day + timedelta(days=1)
    if day.weekday() == 5:
        return day - timedelta(days=1) if friday_before else None
    return day


def holidays(year: int) -> dict[date, str]:
    """Every day in ``year`` the exchange is shut besides weekends, with its name."""
    fixed = [
        (_observed(date(year, 1, 1), friday_before=False), "New Year's Day"),
        (_observed(date(year, 6, 19)), "Juneteenth"),
        (_observed(date(year, 7, 4)), "Independence Day"),
        (_observed(date(year, 12, 25)), "Christmas Day"),
    ]
    days = {day: name for day, name in fixed if day is not None}
    days[_nth_weekday(year, 1, 0, 3)] = "Martin Luther King Jr. Day"
    days[_nth_weekday(year, 2, 0, 3)] = "Washington's Birthday"
    days[easter(year) - timedelta(days=2)] = "Good Friday"
    days[_last_weekday(year, 5, 0)] = "Memorial Day"
    days[_nth_weekday(year, 9, 0, 1)] = "Labor Day"
    days[_nth_weekday(year, 11, 3, 4)] = "Thanksgiving Day"
    return days


def holiday(day: date) -> str | None:
    """The holiday's name when the exchange is shut on this weekday, else None."""
    return holidays(day.year).get(day)


def is_session(day: date) -> bool:
    """Does the exchange trade on this day?"""
    return day.weekday() < 5 and holiday(day) is None


def closes_at(day: date) -> time:
    """The regular close on a trading day: 13:00 on the three short days, else 16:00.

    Short days: the day after Thanksgiving, Christmas Eve, and 3 July, each only when it
    is itself a trading day and the holiday it adjoins is kept on its own date.
    """
    short = (
        day == _nth_weekday(day.year, 11, 3, 4) + timedelta(days=1)
        or ((day.month, day.day) == (12, 24) and day.weekday() < 4)
        or ((day.month, day.day) == (7, 3) and day.weekday() < 4)
    )
    return EARLY_CLOSE if short and is_session(day) else REGULAR_CLOSE


def previous_session(day: date) -> date:
    """The latest trading day on or before ``day``."""
    while not is_session(day):
        day -= timedelta(days=1)
    return day
