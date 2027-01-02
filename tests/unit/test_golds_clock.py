"""GC-1 (Gold's Clock, ADR-065): Robot B's rule as code, against the lab's own engine.

- On the same hours it makes the lab's trades, one by one: bought, closed, why, and the stop.
- Its times are New York's, through both changes of the clock, weekends and holidays.
- A wrong calendar or an outage never leaves a trade open at a price it could close at.
- Its stop is one average day below the bid, its target two above; without the past days it needs,
  it says so and has none."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest

from cosmic.gold import golds_clock as clock
from cosmic.market import gold_holidays
from cosmic.market.hfm_candles import Candle
from tests.unit.golds_clock_hours import made_up_hours

SPREAD, TICK, SLIP = D("0.14"), D("0.001"), D("0.30")
HOUR = timedelta(hours=1)
HOURS = [Candle(t, o, h, low, c, D(0), True) for t, o, h, low, c in made_up_hours()]


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def _before(at: datetime) -> list[Candle]:
    """The complete hours at ``at``, as its step reads them."""
    return [c for c in HOURS if c.open_time + HOUR <= at][-clock.HOURS :]


# --- the lab's trades -----------------------------------------------------------------------


def test_on_the_same_hours_it_makes_the_labs_trades() -> None:
    """212 trades: 185 closed by the clock, 23 at the stop, 4 at the target; through both changes
    of New York's clock, Thanksgiving, Christmas, New Year and Good Friday."""
    found = json.loads((Path(__file__).parent / "golden_gc1_golds_clock.json").read_text())
    lab = [
        (datetime.fromisoformat(b), out, datetime.fromisoformat(e), d)
        for b, out, e, d in found["trades"]
    ]
    days = clock.days_of(HOURS)
    mine: list[tuple[datetime, str, datetime]] = []
    stops: list[float] = []
    free = datetime(2025, 9, 15, tzinfo=UTC)  # from when the lab's record starts
    for j, c in enumerate(HOURS):
        if c.open_time < free or clock.buy_look(c.open_time + timedelta(seconds=5)) is None:
            continue
        today = clock.trading_date(c.open_time)
        atr = clock.average_range([d for d in days if d.date < today])
        assert atr is not None
        at = clock.levels(D(str(atr)), c.open, c.open + SPREAD, TICK, SLIP)
        assert isinstance(at, clock.Levels)
        for k in HOURS[j:]:
            if clock.must_close(c.open_time, k.open_time):
                out = "CLOCK"
            elif k.low <= at.stop:
                out = "SL"
            elif k.high >= at.take_profit:
                out = "TP"
            else:
                continue
            mine.append((c.open_time, out, k.open_time))
            stops.append(atr)
            break
    assert mine == [(b, out, e) for b, out, e, _ in lab]
    assert stops == [d for *_, d in lab]  # the same float, to the last bit


def test_the_hours_its_step_reads_give_the_same_stop() -> None:
    """Its step reads the last 6,000 hours and measures on 250 days, not on every one: the stop is
    the lab's to a part in 10,000 even so, and the same at any hour of the day."""
    now = clock.buy_time(date(2026, 6, 30)) + timedelta(seconds=5)
    read = clock.average_day(_before(now), now)
    assert isinstance(read, clock.AverageDay)
    whole = clock.average_range([d for d in clock.days_of(HOURS) if d.date < date(2026, 6, 30)])
    assert whole is not None
    assert (read.date, read.days) == (date(2026, 6, 29), clock.DAYS)
    assert abs(float(read.distance) / whole - 1) < 0.0001
    for hours in (-16, -9, 5):  # 19:00 the evening before, 02:00 and 16:00 New York
        then = clock.buy_time(date(2026, 6, 30)) + timedelta(hours=hours)
        assert clock.average_day(_before(then), then) == read


# --- its times ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("day", "buys", "closes"),
    [
        (date(2027, 1, 4), "2027-01-04 16:00", "2027-01-05 07:00"),  # a Monday in winter
        (date(2027, 1, 8), "2027-01-08 16:00", "2027-01-11 07:00"),  # Friday's closes on Monday
        (date(2027, 3, 12), "2027-03-12 16:00", "2027-03-15 06:00"),  # over the change to summer
        (date(2027, 3, 15), "2027-03-15 15:00", "2027-03-16 06:00"),  # New York's summer time
        (date(2027, 3, 25), "2027-03-25 15:00", "2027-03-29 06:00"),  # over Good Friday
        (date(2027, 11, 5), "2027-11-05 15:00", "2027-11-08 07:00"),  # over the change to winter
        (date(2027, 11, 24), "2027-11-24 16:00", "2027-11-25 07:00"),  # into Thanksgiving
        (date(2027, 11, 25), "2027-11-25 16:00", "2027-11-26 07:00"),  # which trades at 11:00
        (date(2027, 12, 23), "2027-12-23 16:00", "2027-12-27 07:00"),  # over Christmas (a Friday)
        (date(2026, 12, 31), "2026-12-31 16:00", "2027-01-04 07:00"),  # over New Year's Day
    ],
)
def test_it_buys_at_11_and_is_out_at_02_new_york(day: date, buys: str, closes: str) -> None:
    bought = clock.buy_time(day)
    assert bought == _utc(buys)
    assert clock.trading_date(bought) == day
    due = clock.close_time(bought)
    assert due == _utc(closes)
    assert not clock.must_close(bought, due - timedelta(seconds=1))
    assert clock.must_close(bought, due)
    assert clock.late_since(bought, due + timedelta(minutes=10)) == due


def test_golds_day_starts_at_17_new_york() -> None:
    for before, after in (
        ("2027-01-05 21:59", "2027-01-05 22:00"),
        ("2027-07-06 20:59", "2027-07-06 21:00"),
    ):
        day = _utc(before).date()
        assert clock.trading_date(_utc(before)) == day
        assert clock.trading_date(_utc(after)) == day + timedelta(days=1)


def test_the_next_time_it_buys() -> None:
    assert clock.next_buy(_utc("2027-01-02 05:00")) == _utc("2027-01-04 16:00")  # a Saturday
    assert clock.next_buy(_utc("2027-01-04 16:00")) == _utc("2027-01-04 16:00")
    assert clock.next_buy(_utc("2027-01-04 16:00:01")) == _utc("2027-01-05 16:00")
    assert clock.next_buy(_utc("2027-01-08 23:30")) == _utc("2027-01-11 16:00")  # after Friday's
    assert clock.next_buy(_utc("2027-03-25 16:00")) == _utc("2027-03-29 15:00")  # Good Friday


def test_a_trade_over_a_holiday_waits_for_the_rules_own_time() -> None:
    """Gold opens again on Sunday evening after Good Friday: the lab's trade is out on Monday at
    02:00 New York, not at that first price."""
    bought = clock.buy_time(date(2027, 3, 25))
    for at in ("2027-03-25 23:00", "2027-03-28 22:05", "2027-03-29 05:59:59"):
        assert not clock.must_close(bought, _utc(at))
    assert clock.must_close(bought, _utc("2027-03-29 06:00"))


def test_a_price_in_the_day_closes_it_whatever_the_calendar_says(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gold trades on a day the calendar has as closed: the trade is not kept a day longer."""
    bought = clock.buy_time(date(2027, 1, 5))
    open_day = _utc("2027-01-06 07:00")
    real = gold_holidays.trades_on
    monkeypatch.setattr(
        gold_holidays, "trades_on", lambda d: False if d == date(2027, 1, 6) else real(d)
    )
    assert clock.close_time(bought) == _utc("2027-01-07 07:00")
    assert not clock.must_close(bought, _utc("2027-01-06 06:59:59"))
    assert clock.must_close(bought, open_day)
    assert clock.late_since(bought, open_day + timedelta(minutes=10)) == open_day


def test_after_an_outage_it_closes_at_the_first_price() -> None:
    """It could not close from 02:00 to 17:00 New York: it does not wait for the next 02:00."""
    bought = clock.buy_time(date(2027, 1, 5))
    for at in ("2027-01-06 21:59", "2027-01-06 23:00", "2027-01-07 03:00", "2027-01-08 12:00"):
        assert clock.must_close(bought, _utc(at))


def test_its_looks_are_in_the_first_minute_after_11_only() -> None:
    eleven = _utc("2027-01-04 16:00")
    looks = {s: clock.buy_look(eleven + timedelta(seconds=s)) for s in range(-5, 75)}
    assert all(looks[s] is None for s in range(-5, 5))
    assert {looks[s] for s in range(5, 20)} == {eleven + timedelta(seconds=5)}
    assert {looks[s] for s in range(20, 35)} == {eleven + timedelta(seconds=20)}
    assert {looks[s] for s in range(35, 50)} == {eleven + timedelta(seconds=35)}
    assert {looks[s] for s in range(50, 60)} == {eleven + timedelta(seconds=50)}
    assert all(looks[s] is None for s in range(60, 75))
    found = sorted({x for x in looks.values() if x is not None})
    assert found == [eleven + timedelta(seconds=s) for s in clock.LOOKS] and len(found) == 4
    assert clock.buy_look(_utc("2027-01-02 16:00:05")) is None  # a Saturday
    assert clock.buy_look(_utc("2027-01-03 16:00:05")) is None  # a Sunday
    assert clock.buy_look(_utc("2027-07-05 15:00:05")) is not None  # a holiday: its price tells
    assert clock.buy_look(_utc("2027-07-06 16:00:05")) is None  # noon in summer


def test_it_closes_at_each_look_of_02_00_then_once_a_minute() -> None:
    for two in (_utc("2027-01-05 07:00"), _utc("2027-07-06 06:00")):  # winter and summer
        its = {s: clock.close_look(two + timedelta(seconds=s)) for s in range(60)}
        assert all(its[s] is None for s in range(5))
        assert {s: x for s, x in its.items() if s >= 5} == {
            s: two + timedelta(seconds=max(x for x in clock.LOOKS if x <= s)) for s in range(5, 60)
        }
        for minutes in (-1, 1, 9, 539, 540, 541, 600):  # 11:00 New York is one of them
            at = two + timedelta(minutes=minutes)
            once = {s: clock.close_look(at + timedelta(seconds=s)) for s in range(60)}
            assert all(once[s] is None for s in range(20)), minutes
            assert {once[s] for s in range(20, 60)} == {at + timedelta(seconds=20)}


def test_a_day_is_settled_from_11_01_until_it_ends() -> None:
    for day, eleven, ends in (
        (date(2027, 1, 4), _utc("2027-01-04 16:00"), _utc("2027-01-04 22:00")),
        (date(2027, 7, 6), _utc("2027-07-06 15:00"), _utc("2027-07-06 21:00")),
        (date(2027, 1, 8), _utc("2027-01-08 16:00"), _utc("2027-01-08 22:00")),  # a Friday
    ):
        assert clock.day_to_settle(eleven + timedelta(seconds=59)) is None
        assert clock.day_to_settle(eleven + clock.TRY_FOR) == day
        assert clock.day_to_settle(ends - timedelta(seconds=1)) == day
        assert clock.day_to_settle(ends) is None  # the next day's, or the weekend's
    for weekend in ("2027-01-02 18:00", "2027-01-03 18:00"):
        assert clock.day_to_settle(_utc(weekend)) is None


# --- its stop -------------------------------------------------------------------------------


NOW = clock.buy_time(date(2026, 6, 30)) + timedelta(seconds=5)


def test_without_the_days_it_needs_it_has_no_stop() -> None:
    hours = _before(NOW)
    days = [d for d in clock.days_of(hours) if d.date < date(2026, 6, 30)]
    first = clock.trading_date(hours[0].open_time)
    assert len(days) > clock.MIN_DAYS and first < date(2026, 3, 1)

    def of(keep: list[Candle]) -> str:
        found = clock.average_day(keep, NOW)
        assert isinstance(found, str), found
        return found

    enough = {d.date for d in days[-clock.MIN_DAYS :]}
    exactly = [c for c in hours if clock.trading_date(c.open_time) in enough]
    assert isinstance(clock.average_day(exactly, NOW), clock.AverageDay)
    fewer = [c for c in exactly if clock.trading_date(c.open_time) != min(enough)]
    assert of(fewer).startswith("only 59 of gold's past days are stored")
    yesterday = date(2026, 6, 29)
    without = [c for c in hours if clock.trading_date(c.open_time) != yesterday]
    assert of(without).startswith("gold's prices of Mon 29 Jun are missing")
    short = [c for c in hours if clock.trading_date(c.open_time) != yesterday]
    short += [c for c in hours if clock.trading_date(c.open_time) == yesterday][:17]
    assert of(short).startswith("only 17 hours of gold's prices of Mon 29 Jun are stored")
    assert of([]).startswith("only 0 of gold's past days")


def test_a_day_closed_all_day_is_not_missed() -> None:
    """The Monday after Good Friday: the day before is Thursday, and its stop is measured on it."""
    monday = clock.buy_time(date(2026, 4, 6)) + timedelta(seconds=5)
    found = clock.average_day(_before(monday), monday)
    assert isinstance(found, clock.AverageDay)
    assert found.date == date(2026, 4, 2)


def test_a_stray_weekend_price_makes_no_day() -> None:
    hours = _before(NOW)
    sunday = Candle(_utc("2026-06-28 20:00"), D(1), D(9999), D(1), D(1), D(0), True)
    with_it = sorted([*hours, sunday], key=lambda c: c.open_time)
    assert clock.trading_date(sunday.open_time).weekday() == 6
    assert clock.average_day(with_it, NOW) == clock.average_day(hours, NOW)


def test_the_stop_and_the_target_are_measured_from_the_bid() -> None:
    """The plan's example of 1 January 2027: a stop of 89.63 below the bid, the target 179.26
    above it; at the limit an ounce loses 90.07 there."""
    found = clock.levels(D("89.63"), D("3576.990"), D("3577.130"), TICK, SLIP)
    assert found == clock.Levels(D("3577.430"), D("3487.360"), D("3756.250"), D("89.63"))
    assert isinstance(found, clock.Levels)
    assert found.per_ounce == D("90.070")
    # never nearer than it was worked out, never past the tick
    odd = clock.levels(D("89.6337"), D("3576.990"), D("3577.130"), D("0.01"), SLIP)
    assert odd == clock.Levels(D("3577.43"), D("3487.35"), D("3756.25"), D("89.6337"))


@pytest.mark.parametrize(
    ("distance", "bid", "ask", "tick", "why"),
    [
        (D(0), D(3577), D("3577.14"), TICK, "no price or no range"),
        (D("89.63"), D(0), D("0.14"), TICK, "no price or no range"),
        (D("89.63"), D(3577), D(3576), TICK, "no price or no range"),
        (D("89.63"), D(3577), D("3577.14"), D(0), "no price or no range"),
        (D("NaN"), D(3577), D("3577.14"), TICK, "is not a number"),
        (D("Infinity"), D(3577), D("3577.14"), TICK, "is not a number"),
        (D(3600), D(3577), D("3577.14"), TICK, "is more than gold's price"),
    ],
)
def test_no_levels_from_odd_figures(distance: D, bid: D, ask: D, tick: D, why: str) -> None:
    found = clock.levels(distance, bid, ask, tick, SLIP)
    assert isinstance(found, str) and why in found


def test_it_is_called_an_experiment() -> None:
    assert clock.NO_EVIDENCE == "EXPERIMENT: no evidence in the lab"
