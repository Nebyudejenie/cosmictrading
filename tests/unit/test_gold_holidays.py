"""SH-1: gold's holidays against what really happened: every closing in Exness's own 15-minute candles
of 18 July 2021 to 10 December 2026 that is not a weekend or a daily break, and Christmas 2026 from
the server's own candles. And what the pages and the bot say on such a day."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from itertools import pairwise
from types import SimpleNamespace
from typing import Any

import pytest

from cosmic.gold import sim
from cosmic.market import gold_holidays as holidays
from cosmic.market.gold_holidays import NEW_YORK
from cosmic.notify.telegram.screens import words
from cosmic.reporting import ready, system_health
from cosmic.reporting.autopsy_facts import open_minutes, reopens

# The holiday | when gold's last candle ended | when its next one began (New York time)
CLOSINGS = """
Labor Day | 2021-09-06 13:15 | 2021-09-06 18:00
Thanksgiving | 2021-11-25 12:45 | 2021-11-25 18:00
the day after Thanksgiving | 2021-11-26 13:30 | 2021-11-28 18:00
Christmas | 2021-12-23 17:00 | 2021-12-26 18:00
New Year's Eve | 2021-12-31 15:00 | 2022-01-02 18:00
Martin Luther King Day | 2022-01-17 14:15 | 2022-01-17 18:00
Presidents' Day | 2022-02-21 14:15 | 2022-02-21 18:00
Good Friday | 2022-04-14 17:00 | 2022-04-17 18:00
Memorial Day | 2022-05-30 13:30 | 2022-05-30 18:00
Juneteenth | 2022-06-20 13:15 | 2022-06-20 18:00
Independence Day | 2022-07-04 13:30 | 2022-07-04 18:00
Labor Day | 2022-09-05 13:30 | 2022-09-05 18:00
Thanksgiving | 2022-11-24 14:45 | 2022-11-24 18:00
the day after Thanksgiving | 2022-11-25 13:30 | 2022-11-27 18:00
Christmas | 2022-12-23 17:00 | 2022-12-26 18:00
New Year's Day | 2022-12-30 17:00 | 2023-01-02 18:00
Martin Luther King Day | 2023-01-16 14:30 | 2023-01-16 18:00
Presidents' Day | 2023-02-20 14:15 | 2023-02-20 18:00
Good Friday | 2023-04-06 17:00 | 2023-04-09 18:00
Memorial Day | 2023-05-29 13:15 | 2023-05-29 18:00
Juneteenth | 2023-06-19 13:15 | 2023-06-19 18:00
Independence Day | 2023-07-04 14:15 | 2023-07-04 18:00
Labor Day | 2023-09-04 13:15 | 2023-09-04 18:00
Thanksgiving | 2023-11-23 13:15 | 2023-11-23 18:00
the day after Thanksgiving | 2023-11-24 13:30 | 2023-11-26 18:00
Christmas | 2023-12-22 17:00 | 2023-12-25 18:00
New Year's Day | 2023-12-29 17:00 | 2024-01-01 18:00
Martin Luther King Day | 2024-01-15 14:15 | 2024-01-15 18:00
Presidents' Day | 2024-02-19 14:15 | 2024-02-19 18:00
Good Friday | 2024-03-28 17:00 | 2024-03-31 18:00
Memorial Day | 2024-05-27 13:15 | 2024-05-27 18:00
Juneteenth | 2024-06-19 13:15 | 2024-06-19 18:00
Independence Day | 2024-07-04 13:15 | 2024-07-04 18:00
Labor Day | 2024-09-02 13:30 | 2024-09-02 18:00
Thanksgiving | 2024-11-28 13:15 | 2024-11-28 18:00
the day after Thanksgiving | 2024-11-29 13:30 | 2024-12-01 18:00
Christmas | 2024-12-24 13:30 | 2024-12-25 18:00
New Year's Day | 2024-12-31 17:00 | 2025-01-01 18:00
Martin Luther King Day | 2025-01-20 14:15 | 2025-01-20 18:00
Presidents' Day | 2025-02-17 14:15 | 2025-02-17 18:00
Good Friday | 2025-04-17 17:00 | 2025-04-20 18:00
Memorial Day | 2025-05-26 14:15 | 2025-05-26 18:00
Juneteenth | 2025-06-19 13:15 | 2025-06-19 18:00
Independence Day | 2025-07-04 12:45 | 2025-07-06 18:00
Labor Day | 2025-09-01 14:15 | 2025-09-01 18:00
Thanksgiving | 2025-11-27 14:30 | 2025-11-27 18:00
the day after Thanksgiving | 2025-11-28 14:45 | 2025-11-30 18:00
Christmas | 2025-12-24 13:30 | 2025-12-25 18:00
New Year's Day | 2025-12-31 17:00 | 2026-01-01 18:00
Martin Luther King Day | 2026-01-19 14:30 | 2026-01-19 18:00
Presidents' Day | 2026-02-16 14:30 | 2026-02-16 18:00
Good Friday | 2026-04-02 17:00 | 2026-04-05 18:00
Memorial Day | 2026-05-25 14:30 | 2026-05-25 18:00
Juneteenth | 2026-06-19 13:00 | 2026-06-21 18:00
Independence Day | 2026-07-03 13:00 | 2026-07-05 18:00
Labor Day | 2026-09-07 14:30 | 2026-09-07 18:00
Thanksgiving | 2026-11-26 14:30 | 2026-11-26 18:00
the day after Thanksgiving | 2026-11-27 14:45 | 2026-11-29 18:00
Christmas | 2026-12-24 13:45 | 2026-12-27 18:00
"""
MINUTE = timedelta(minutes=1)


def ny(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=NEW_YORK).astimezone(UTC)


def _closings() -> list[tuple[str, datetime, datetime]]:
    rows = [line.split(" | ") for line in CLOSINGS.strip().splitlines()]
    return [(name, ny(stopped), ny(opened)) for name, stopped, opened in rows]


@pytest.mark.parametrize(("name", "stopped", "opened"), _closings())
def test_gold_was_closed_for_this_holiday(name: str, stopped: datetime, opened: datetime) -> None:
    for t in (stopped, stopped + (opened - stopped) / 2, opened - MINUTE):
        found = holidays.at(t)
        assert found is not None and (found.name, found.end) == (name, opened), t
    found = holidays.at(stopped)
    # never said to be closed more than two hours before it really was
    assert found is not None and stopped - found.start <= timedelta(hours=2)
    assert holidays.at(opened) is None and reopens(stopped) == opened


def test_the_years_the_candles_cover_have_no_other_holiday() -> None:
    first, last = ny("2021-07-18 18:00"), ny("2026-12-28 00:00")
    known = {opened for _, _, opened in _closings()}
    said = {h.end for year in range(2021, 2028) for h in holidays.of(year)}
    assert {end for end in said if first < end < last} == known


def test_each_year_has_its_holidays_in_order() -> None:
    easter = {2024: (3, 31), 2025: (4, 20), 2027: (3, 28), 2030: (4, 21), 2035: (3, 25)}
    for year, (month, day) in easter.items():
        assert holidays._easter(year) == date(year, month, day)
    for year in range(2021, 2041):
        found = holidays.of(year)
        # a Saturday's New Year's Day closes nothing; the Friday before it stops early instead
        lost = date(year, 1, 1).weekday() == holidays.SAT
        more = date(year + 1, 1, 1).weekday() == holidays.SAT
        assert len(found) == 11 - lost + more
        for h in found:
            assert h.start < h.end and h.end.astimezone(NEW_YORK).hour == 18
            assert h.end - h.start <= timedelta(days=3, hours=6)
            assert h.end.astimezone(NEW_YORK).weekday() not in (holidays.FRI, holidays.SAT)
        for a, b in pairwise(found):
            assert a.end <= b.start


def test_the_days_gold_does_not_trade_at_all() -> None:
    """GC-1, for Robot B's clock: of every day of these years, only the weekends and the days a
    closing covered from the evening before to 17:00 have no trading; a day it stopped early has."""
    day, last = date(2021, 9, 1), date(2026, 12, 28)
    closed = 0
    while day <= last:
        evening, end = ny(f"{day - timedelta(days=1)} 18:00"), ny(f"{day} 17:00")
        covered = any(stopped <= evening and end <= opened for _, stopped, opened in _closings())
        assert holidays.trades_on(day) == (day.weekday() < 5 and not covered), day
        closed += day.weekday() < 5 and covered
        day += timedelta(days=1)
    assert closed == 15  # Christmas 6, New Year's Day 4, Good Friday 5
    assert not holidays.trades_on(date(2027, 1, 1)) and holidays.trades_on(date(2027, 1, 4))


def test_the_next_ones() -> None:
    """New Year 2027: from Thursday 22:00 UTC to Sunday 23:00 UTC."""
    found = holidays.at(datetime(2027, 1, 1, 12, 0, tzinfo=UTC))
    assert found == holidays.Holiday(
        "New Year's Day",
        datetime(2026, 12, 31, 22, 0, tzinfo=UTC),
        datetime(2027, 1, 3, 23, 0, tzinfo=UTC),
    )
    assert holidays.at(found.start - MINUTE) is None and holidays.at(found.end) is None
    # an ordinary weekend is not a holiday, and still a closing
    saturday = datetime(2027, 1, 9, 12, 0, tzinfo=UTC)
    assert holidays.at(saturday) is None
    assert reopens(saturday) == datetime(2027, 1, 10, 23, 0, tzinfo=UTC)
    assert reopens(datetime(2027, 1, 12, 15, 0, tzinfo=UTC)) is None


NEW_YEAR = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)  # a Friday: no weekend, no daily break
TUESDAY = datetime(2027, 1, 12, 15, 0, tzinfo=UTC)


def test_system_health_is_green_on_a_holiday_and_red_for_a_stalled_feed() -> None:
    part, closed = system_health.prices_part(None, sim.MARKET_CLOSED, NEW_YEAR)
    assert part.ok and closed
    assert part.detail == "gold is closed for New Year's Day until 03 Jan 23:00 UTC"
    # a silent bridge is a fault, holiday or not, and a price that arrives is a price
    silent, closed = system_health.prices_part(None, sim.BRIDGE_SILENT, NEW_YEAR)
    assert not silent.ok and not closed
    price = SimpleNamespace(at=NEW_YEAR)
    fresh, closed = system_health.prices_part(price, sim.FEED_OK, NEW_YEAR)
    assert fresh.ok and not closed and fresh.detail == "fresh"
    stalled, closed = system_health.prices_part(None, sim.MARKET_CLOSED, TUESDAY)
    assert not stalled.ok and not closed and "the feed has stalled" in stalled.detail


@pytest.mark.parametrize(
    ("at", "said"),
    [
        (NEW_YEAR, "gold is closed for New Year's Day until Mon 04 Jan 02:00"),
        (datetime(2027, 1, 9, 12, 0, tzinfo=UTC), "gold is closed now, or about to open"),
        (datetime(2027, 1, 12, 22, 30, tzinfo=UTC), "gold is closed now, or about to open"),
        (TUESDAY, "gold should be open now, but no new price arrives"),
    ],
)
def test_the_bot_says_why_there_is_no_price(at: datetime, said: str) -> None:
    assert words.no_price(at) == said


def test_the_home_pages_checklist_knows_the_holiday() -> None:
    late = NEW_YEAR - timedelta(hours=14)
    quote: Any = SimpleNamespace(label="STALE", source_ts=late, problem=None)
    bridge: Any = SimpleNamespace(reporting=True, connected=True, tick_at=late)
    found = ready._hfm("Gold", quote, bridge, NEW_YEAR)
    assert found.ok and found.text.endswith("gold is closed for New Year's Day")
    bridge = SimpleNamespace(reporting=False, connected=False, tick_at=late)
    found = ready._hfm("Gold", quote, bridge, NEW_YEAR)
    assert found.ok is False and "(gold is closed for New Year's Day, but the bridge" in found.text


def test_no_prices_are_missing_while_gold_is_closed_for_a_holiday() -> None:
    """Of a trade held over Christmas 2026: the hour gold stopped in, and Sunday's first one."""
    thursday = datetime(2026, 12, 24, 18, 0, tzinfo=UTC)
    monday = datetime(2026, 12, 28, 0, 0, tzinfo=UTC)
    assert open_minutes(thursday, monday) == 60 + 60
