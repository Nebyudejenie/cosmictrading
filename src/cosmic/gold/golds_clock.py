"""Gold's Clock (GC-1, ADR-065): Robot B's rule from January 2027, the owner's choice of
2027-01-01, a demo EXPERIMENT. It is NOT an edge: the lab's Run 14 (trial 40, its BUY side) made
+0.0106 R a trade on 5,767 trades of 2004 to August 2026 and failed 3 of its 8 tests, among them
beating random timing. ``NO_EVIDENCE`` says so wherever the robot is shown.

The rule, exactly as the lab tested it:
- BUY at 11:00 New York, on every day gold trades then;
- the stop-loss one average day below the bid, the target two above it. An average day is
  Wilder's average true range of 20 of gold's own trading days (each ends at 17:00 New York),
  measured at the end of the last one completed;
- out at 02:00 New York of the next trading day when neither was reached: Friday's trade on
  Monday, Thursday's before Good Friday on Monday too.

Exness's stored daily candles are UTC days, so the days here are built from its hours.

What a wrong calendar can do is small, by design: ``must_close`` closes at the first price from
02:00 New York of any later day, whatever the calendar says; a day before today that should have
traded and has no candles is a WAIT, never a stop measured without it.

Pure: no database, and no clock but the one passed in. The range is a float (a statistic, not
money), as the lab's; every price is a Decimal."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal
from zoneinfo import ZoneInfo

from cosmic.market import gold_holidays
from cosmic.market.hfm_candles import Candle

VERSION = "golds-clock-1"
NAME = "Gold's Clock"
NO_EVIDENCE = "EXPERIMENT: no evidence in the lab"
NEW_YORK = ZoneInfo("America/New_York")
BUY_AT, CLOSE_AT, DAY_ENDS = time(11), time(2), time(17)  # New York
ATR_DAYS = 20
REWARD = Decimal(2)  # the target, in stops
DAY = timedelta(days=1)
# Wilder's range remembers every day before it, each 5 % less than the next: what came before the
# last 60 days weighs under 5 % in it, before the last 250 nothing. So it is measured on the last
# 250 stored, the same ones at any hour of a day, and never on fewer than 60.
MIN_DAYS, DAYS = 60, 250
HOURS = 6_000  # the hours read for it: about 260 trading days
MIN_HOURS = 18  # every one of Exness's trading days since July 2021 had 19 to 23 hours
# The seconds of a minute at which it looks: after the other robots' decisions, which come in the
# first seconds after a candle's close, and never in the last seconds before the next one's.
LOOKS = (5, 20, 35, 50)
TRY_FOR = timedelta(minutes=1)  # a BUY that did not work by then is not made that day
LATE = timedelta(minutes=10)  # a trade still open this long after its time out: an alarm


def trading_date(at: datetime) -> date:
    """Gold's trading day at ``at``: each starts at 17:00 New York the evening before."""
    return (at.astimezone(NEW_YORK) + timedelta(hours=7)).date()


def _at(day: date, clock: time) -> datetime:
    return datetime.combine(day, clock, NEW_YORK).astimezone(UTC)


def buy_time(day: date) -> datetime:
    """When it buys on that trading day."""
    return _at(day, BUY_AT)


def next_trading_date(day: date) -> date:
    """The next day gold trades, by its calendar."""
    day += DAY
    while not gold_holidays.trades_on(day):
        day += DAY
    return day


def previous_trading_date(day: date) -> date:
    """The last day before ``day`` that gold traded, by its calendar."""
    day -= DAY
    while not gold_holidays.trades_on(day):
        day -= DAY
    return day


def next_buy(now: datetime) -> datetime:
    """The next time it buys, from ``now`` on."""
    day = trading_date(now)
    while not gold_holidays.trades_on(day) or buy_time(day) < now:
        day += DAY
    return buy_time(day)


def close_time(bought: datetime) -> datetime:
    """When a trade bought then is due out: 02:00 New York of the next trading day."""
    return _at(next_trading_date(trading_date(bought)), CLOSE_AT)


def must_close(bought: datetime, now: datetime) -> bool:
    """Whether a trade bought then closes at a fresh price now.

    - From 02:00 to 17:00 New York of any later trading day: a fresh price there is a day gold
      trades, whatever the calendar says.
    - At any hour once the calendar's own time out has passed: the robot could not close it then
      (an outage), so it closes at the first price there is, as the lab's rule does.
    The evening before that time (18:00 to 02:00) it stays: after a holiday the trading day starts
    there, and the rule's time is still 02:00."""
    if trading_date(now) <= trading_date(bought):
        return False
    return CLOSE_AT <= now.astimezone(NEW_YORK).time() < DAY_ENDS or now >= close_time(bought)


def late_since(bought: datetime, now: datetime) -> datetime:
    """From when a trade that must close now is late: its own time out, or, when the calendar had
    that wrong, this day's 02:00 New York."""
    return min(close_time(bought), _at(trading_date(now), CLOSE_AT))


def look_of(now: datetime) -> datetime | None:
    """The look this moment belongs to: the last of its minute's that has come; None before the
    first."""
    come = [s for s in LOOKS if s <= now.second]
    return None if not come else now.replace(second=come[-1], microsecond=0)


def buy_look(now: datetime) -> datetime | None:
    """The look at which it may buy now, or None: only in the first minute after 11:00 New York,
    on a day that is no weekend (a fresh price tells a holiday)."""
    day = trading_date(now)
    if day.weekday() > 4 or not buy_time(day) <= now < buy_time(day) + TRY_FOR:
        return None
    return look_of(now)


def close_look(now: datetime) -> datetime | None:
    """The look at which it may close a trade now: each of them in the minute of 02:00 New York,
    its time out; then once a minute, until nothing is open. None between them."""
    look = look_of(now)
    if look is None:
        return None
    there = now.astimezone(NEW_YORK).time()
    if (there.hour, there.minute) == (CLOSE_AT.hour, CLOSE_AT.minute):
        return look
    once = now.replace(second=LOOKS[1], microsecond=0)
    return once if now >= once else None


def day_to_settle(now: datetime) -> date | None:
    """The day whose one BUY can no longer be made now, until that day ends: from a minute after
    11:00 New York. What became of it is written down then. None otherwise, and on a weekend."""
    day = trading_date(now)
    return day if day.weekday() <= 4 and now >= buy_time(day) + TRY_FOR else None


@dataclass(frozen=True)
class Day:
    """One of gold's own trading days, from its hours."""

    date: date
    high: Decimal
    low: Decimal
    close: Decimal
    hours: int


def days_of(hours: Sequence[Candle]) -> list[Day]:
    """Gold's trading days from complete hourly candles, oldest first. A stray price of a weekend
    (Exness's history has four, in 2021) makes no day."""
    out: list[Day] = []
    for c in hours:
        d = trading_date(c.open_time)
        if d.weekday() > 4:
            continue
        if out and out[-1].date == d:
            last = out[-1]
            out[-1] = Day(d, max(last.high, c.high), min(last.low, c.low), c.close, last.hours + 1)
        else:
            out.append(Day(d, c.high, c.low, c.close, 1))
    return out


def average_range(days: Sequence[Day], n: int = ATR_DAYS) -> float | None:
    """Wilder's average true range at the end of the last of these days, as the lab has it: the
    first day's own range starts it, each later day weighs 1/20; None before the twentieth."""
    atr: float | None = None
    before: float | None = None
    for d in days:
        high, low = float(d.high), float(d.low)
        true = (
            high - low if before is None else max(high - low, abs(high - before), abs(low - before))
        )
        atr = true if atr is None else (atr * (n - 1) + true) / n
        before = float(d.close)
    return atr if len(days) >= n else None


@dataclass(frozen=True)
class AverageDay:
    """One average day's range, the distance of the stop."""

    distance: Decimal  # USD an ounce
    date: date  # the last completed trading day in it
    days: int  # how many days it was measured on


def average_day(hours: Sequence[Candle], now: datetime) -> AverageDay | str:
    """The average day at the end of the last trading day before today's, or why it is not
    known. ``hours``: gold's complete hourly candles, oldest first."""
    today = trading_date(now)
    days = [d for d in days_of(hours) if d.date < today][-DAYS:]
    if len(days) < MIN_DAYS:
        return f"only {len(days)} of gold's past days are stored, and its stop needs {MIN_DAYS}"
    last, due = days[-1], previous_trading_date(today)
    if last.date < due:
        return (
            f"gold's prices of {due:%a %d %b} are missing, so its stop cannot be measured "
            f"(the last day stored is {last.date:%a %d %b})"
        )
    if last.hours < MIN_HOURS:
        return (
            f"only {last.hours} hours of gold's prices of {last.date:%a %d %b} are stored, so its "
            "stop cannot be measured"
        )
    atr = average_range(days)
    if atr is None or atr <= 0:
        return "gold's past days have no range to measure its stop by"
    return AverageDay(Decimal(str(atr)), last.date, len(days))


@dataclass(frozen=True)
class Levels:
    """One trade's prices at its broker, from the price now."""

    limit: Decimal  # the entry: at the ask or better, at most this
    stop: Decimal
    take_profit: Decimal
    distance: Decimal  # one average day: from the bid to the stop

    @property
    def per_ounce(self) -> Decimal:
        """What an ounce loses at the stop, bought at the worst price it may be."""
        return self.limit - self.stop


def _tick(value: Decimal, tick: Decimal, rounding: str) -> Decimal:
    return (value / tick).to_integral_value(rounding) * tick


def levels(
    distance: Decimal, bid: Decimal, ask: Decimal, tick: Decimal, slippage: Decimal
) -> Levels | str:
    """The entry, stop-loss and target of a BUY now, both measured from the bid, as the lab has
    them; or why there is none."""
    if not all(x.is_finite() for x in (distance, bid, ask, tick, slippage)):
        return "a figure to set its stop by is not a number"
    if distance <= 0 or tick <= 0 or bid <= 0 or ask < bid:
        return "no price or no range to set its stop by"
    tick = tick.normalize()
    stop = _tick(bid - distance, tick, ROUND_DOWN)
    if stop <= 0:
        return f"one average day ({distance:,.2f}) is more than gold's price"
    return Levels(
        _tick(ask + slippage, tick, ROUND_CEILING),
        stop,
        _tick(bid + REWARD * distance, tick, ROUND_DOWN),
        distance,
    )
