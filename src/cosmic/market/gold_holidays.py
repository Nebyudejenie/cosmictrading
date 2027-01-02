"""When Exness's gold is closed for a US holiday (SH-1). The weekend and the daily break have their
own calendar (``hfm_trade_check.session_closed``); this is what that one does not know.

Read from Exness's own 15-minute candles of 18 July 2021 to 10 December 2026, and right for
Christmas 2026 too. For each of these days, every year, gold stopped, and it opened again at 18:00
New York, like after any daily break (on Sunday when the weekend followed):
- all day, from the end of the trading day before it: New Year's Day, Good Friday and Christmas
  (from the early afternoon of the 24th, when that is a trading day);
- from the early afternoon: the other days below. It stopped at another minute each year, up to two
  hours apart, so here from the earliest one seen.

A holiday that falls on a Saturday is kept on the Friday before it, one on a Sunday on the Monday
after. New Year's Day on a Saturday is not kept on the Friday: gold only stops earlier that day.

For words and lights, and since GC-1 for one robot: Robot B's clock asks which days gold trades
(``trades_on``), to know when its trade is due out and which day its stop was measured on; a fresh
price always outweighs this calendar there (``golds_clock.must_close``). No check and no order asks
it: they need a fresh price, and there is none while gold is closed. Pure."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

NEW_YORK = ZoneInfo("America/New_York")
DAY = timedelta(days=1)
MON, THU, FRI, SAT, SUN = 0, 3, 4, 5, 6
STOPS, OPENS = time(17), time(18)  # New York: a trading day's end, and the next one's start


@dataclass(frozen=True)
class Holiday:
    name: str
    start: datetime  # UTC; on a day gold stops early, the earliest it has stopped
    end: datetime  # UTC: it opens again


def _nth(year: int, month: int, weekday: int, n: int) -> date:
    """The month's ``n``th such weekday."""
    first = date(year, month, 1)
    return first + DAY * ((weekday - first.weekday()) % 7 + 7 * (n - 1))


def _easter(year: int) -> date:
    """Easter Sunday (the anonymous Gregorian rule)."""
    a, b, c = year % 19, year // 100, year % 100
    h = (19 * a + b - b // 4 - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    k = (32 + 2 * (b % 4) + 2 * (c // 4) - h - c % 4) % 7
    m = (a + 11 * h + 22 * k) // 451
    month, day = divmod(h + k - 7 * m + 114, 31)
    return date(year, month, day + 1)


def _kept(day: date) -> date:
    """The weekday it is kept on."""
    return day - DAY if day.weekday() == SAT else day + DAY if day.weekday() == SUN else day


def _at(day: date, clock: time) -> datetime:
    return datetime.combine(day, clock, NEW_YORK).astimezone(UTC)


def _early(name: str, day: date, hour: int, minute: int = 0) -> Holiday:
    """Gold stops early that day, and opens again at 18:00, or on Sunday."""
    opens = _at(day + DAY * (2 if day.weekday() == FRI else 0), OPENS)
    return Holiday(name, _at(day, time(hour, minute)), opens)


def _all_day(name: str, day: date) -> Holiday:
    """Closed all that day, from the end of the trading day before it: Friday's, for a Monday."""
    before = day - DAY * (3 if day.weekday() == MON else 1)
    return replace(_early(name, day, 0), start=_at(before, STOPS))


@lru_cache(maxsize=8)
def of(year: int) -> tuple[Holiday, ...]:
    """The year's holidays, in order."""
    thanksgiving = _nth(year, 11, THU, 4)
    day = _kept(date(year, 12, 25))
    christmas = _all_day("Christmas", day)
    if day.day == 25 and day.weekday() != MON:  # the day before it is a trading day
        christmas = replace(christmas, start=_at(day - DAY, time(13, 30)))
    found = [
        _early("Martin Luther King Day", _nth(year, 1, MON, 3), 14, 15),
        _early("Presidents' Day", _nth(year, 2, MON, 3), 14, 15),
        _all_day("Good Friday", _easter(year) - 2 * DAY),
        _early("Memorial Day", _nth(year, 6, MON, 1) - 7 * DAY, 13, 15),  # the last Monday of May
        _early("Juneteenth", _kept(date(year, 6, 19)), 13),
        _early("Independence Day", _kept(date(year, 7, 4)), 12, 45),
        _early("Labor Day", _nth(year, 9, MON, 1), 13, 15),
        _early("Thanksgiving", thanksgiving, 12, 45),
        _early("the day after Thanksgiving", thanksgiving + DAY, 13, 30),
        christmas,
    ]
    if date(year, 1, 1).weekday() != SAT:
        found.insert(0, _all_day("New Year's Day", _kept(date(year, 1, 1))))
    if date(year + 1, 1, 1).weekday() == SAT:
        found.append(_early("New Year's Eve", date(year, 12, 31), 15))
    return tuple(found)


def at(now: datetime) -> Holiday | None:
    """The holiday gold is closed for now, or None. One at the turn of the year may belong to the
    year before or after."""
    year = now.astimezone(NEW_YORK).year
    near = (h for y in (year - 1, year, year + 1) for h in of(y))
    return next((h for h in near if h.start <= now < h.end), None)


def trades_on(day: date) -> bool:
    """Whether gold trades on that trading day (from 18:00 New York the evening before to 17:00):
    a weekday that no holiday closes all of. On a day it stops early, it does."""
    if day.weekday() > FRI:
        return False
    opens, ends = _at(day - DAY, OPENS), _at(day, STOPS)
    near = (h for y in (day.year - 1, day.year, day.year + 1) for h in of(y))
    return not any(h.start <= opens and ends <= h.end for h in near)
