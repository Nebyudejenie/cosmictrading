"""GC-2 (Gold's Clock, ADR-065): what each second of the robots' loop is for, asked without the
database; and the names two modules must share."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, date, datetime, timedelta

from cosmic.gold import golds_clock as rule
from cosmic.gold import golds_clock_step as step
from cosmic.trading.execution import protection
from cosmic.trading.mandates import GOLD_CLOCK

SECOND = timedelta(seconds=1)


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def _asked(start: datetime, hours: int) -> list[step.Moment]:
    """The different moments of these hours, in order: the database is asked at each of them."""
    out: list[step.Moment] = []
    for s in range(hours * 3600):
        at = step.moment(start + s * SECOND)
        if at is not None and (not out or out[-1] != at):
            out.append(at)
    return out


def test_its_buy_has_four_moments_a_day_and_each_is_one_look() -> None:
    day = date(2027, 1, 4)
    eleven = rule.buy_time(day)
    found = [m for m in _asked(eleven - timedelta(hours=1), 2) if m.buy is not None]
    assert [m.buy for m in found] == [eleven + timedelta(seconds=s) for s in rule.LOOKS]
    # a trade still open is closed in the same minute as on any other, and no day is settled yet
    assert [m.close for m in found] == [None, *[eleven + timedelta(seconds=20)] * 3]
    assert all(m.settle is None for m in found)


def test_every_minute_may_close_and_only_the_afternoon_settles() -> None:
    """One whole trading day, Tuesday 18:00 to Wednesday 17:00 New York."""
    start = _utc("2027-01-05 23:00")
    found = _asked(start, 23)
    closes = Counter(m.close.replace(second=0) for m in found if m.close is not None)
    assert len(closes) == 23 * 60  # every minute, whatever the hour: an outage is made good
    two = _utc("2027-01-06 07:00")
    eleven = _utc("2027-01-06 16:00")
    # one moment a minute, but for the two minutes of its rule
    assert {k: n for k, n in closes.items() if n > 1} == {two: 4, eleven: 3}
    settles = [m for m in found if m.settle is not None]
    assert {m.settle for m in settles} == {date(2027, 1, 6)}
    first = settles[0].close
    assert first == eleven + timedelta(minutes=1, seconds=20)
    assert len(settles) == (17 - 11) * 60 - 1


def test_nothing_is_bought_or_settled_on_a_weekend() -> None:
    found = _asked(_utc("2027-01-02 15:59"), 1) + _asked(_utc("2027-01-03 15:59"), 1)
    assert all(m.buy is None and m.settle is None for m in found)


def test_only_an_order_it_made_is_sent() -> None:
    intent = step.uuid7()
    assert step.Stepped(True, "PROPOSED", intent).sends
    assert step.Stepped(True, "EXIT", intent).sends
    assert not step.Stepped(True, "REFUSED", intent).sends
    assert not step.Stepped(True, "WAIT").sends
    assert not step.OVER.sends and not step.AGAIN.sends
    assert step.OVER.over and not step.AGAIN.over


def test_its_late_alarm_ends_with_its_trade() -> None:
    """The trading side may not import the robot's module: the name is pinned here."""
    assert step.LATE_ALARM == protection.CLOSE_LATE
    assert protection.CLOSE_LATE not in protection.STOP_ALARMS


def test_the_owner_reads_their_own_time() -> None:
    assert step.your_time(_utc("2027-01-04 16:00")) == "Mon 04 Jan 19:00 your time (16:00 UTC)"
    assert step.your_time(_utc("2027-03-15 21:30")) == "Tue 16 Mar 00:30 your time (21:30 UTC)"


def test_it_is_robot_bs_own_rule() -> None:
    assert step.P.key == GOLD_CLOCK and step.P.clock
