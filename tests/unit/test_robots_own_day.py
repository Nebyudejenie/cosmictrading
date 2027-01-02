"""The two robots' own day (the owner's decisions of 2026-12-14, final), on demo and real alike,
as settings of each robot's rule (``mandates.ROBOT_RULES``), never of an account kind:

1. no daily trade cap: every valid setup, all day;
2. the only daily stop is money lost in the day: Robot A 100 USD, Robot B 30 USD; after it no
   new trade until 00:00 UTC, a trade already open keeping its stop and target at Exness;
3. losses in a row never stop them (no stop after 3 or 5 in a row); the account's lock after 10
   in a row (the risk policy) stays, the last safety lock.

Every other limit stays: the loss at the stop, the open trades, the stop for good, and every
other rule keeps its cap, its loss stop and its pause after losses."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from cosmic.gold import controls, hfm_demo
from cosmic.trading import mandates, policy
from cosmic.trading.mandates import Mandate, Usage, entry_refusal

NOW = datetime(2026, 12, 14, 12, tzinfo=UTC)
A, B, OTHER = mandates.GOLD_TREND_BUY, mandates.GOLD_M1, mandates.GOLD_READING
LIMIT = {A: D(100), B: D(30)}


def _mandate(rule: str, per_trade: str = "9.81", day: str = "29.43") -> Mandate:
    return Mandate(
        uuid.uuid4(),
        uuid.uuid4(),
        rule,
        "1h",
        ("CFD:XAU/USD@EXNESS",),
        D(per_trade),
        5,  # the cap term as granted: kept, read only by rules that have a cap
        2,
        D(day),  # the daily term as granted: kept; a robot's own day is its rule's
        "ACTIVE",
        uuid.uuid4(),
        NOW,
        NOW + timedelta(days=365),
        None,
        None,
        total_loss_limit=D(3000),
    )


def _day(net: str, in_a_row: int = 0) -> controls.Results:
    return controls.Results(D(net), D(net), D(net), D(0), in_a_row, in_a_row)


CTL = controls.Controls(uuid.uuid4(), pause_after_losses=3)


def test_the_settings_are_the_owners() -> None:
    # S151c: Robots C and D have the same own day, their daily stop a share of their balance at
    # 00:00 UTC (6 % and 30 %), never a fixed amount; Robot A 100 and Robot B 30 unchanged.
    # GC-1: Robot B's Gold's Clock too (1 %), but its rule is one trade a day.
    c, d, clock = mandates.GOLD_TREND_C, mandates.GOLD_TREND_D, mandates.GOLD_CLOCK
    assert {A, B, c, d, clock} == mandates.ROBOT_RULES == mandates.NO_LOSS_STREAK_STOP
    assert {A, B, c, d} == mandates.NO_DAILY_TRADE_CAP
    assert {A: D(100), B: D(30)} == mandates.RULE_DAILY_LOSS_LIMIT
    assert {c: D(6), d: D(30), clock: D(1)} == mandates.RULE_DAILY_LOSS_PCT


@pytest.mark.parametrize("rule", [A, B])
def test_no_daily_trade_cap(rule: str) -> None:
    m = _mandate(rule)
    assert m.daily_cap is None
    for trades in (5, 6, 50):
        assert entry_refusal(m, Usage(trades, 0, D(0)), D(2)) is None


@pytest.mark.parametrize("rule", [A, B])
def test_the_only_daily_stop_is_the_money_lost_in_the_day(rule: str) -> None:
    m, limit = _mandate(rule), LIMIT[rule]
    assert m.day_limit == limit
    just_under = -(limit - D("0.01"))
    assert entry_refusal(m, Usage(50, 0, just_under), D(2)) is None
    assert f"reached the {limit:.2f} limit" in str(entry_refusal(m, Usage(50, 0, -limit), D(2)))
    stop = controls.day_stop(m, CTL, _day(str(-limit)))
    assert stop is not None and f"daily loss limit of {limit:.2f}" in stop
    assert stop.endswith("it starts again by itself at 00:00 UTC")
    assert controls.day_stop(m, CTL, _day(str(just_under))) is None
    # never one more full loss past it: lost (limit - 5), a trade risking 9.81 waits
    room = controls.day_room(m, _day(str(-(limit - 5))), D("9.81"))
    assert room is not None and f"daily limit of {limit:.2f}" in room


@pytest.mark.parametrize("rule", [A, B])
@pytest.mark.parametrize("in_a_row", [3, 5, 9])
@pytest.mark.parametrize("demo", [True, False])
def test_losses_in_a_row_never_stop_them(rule: str, in_a_row: int, demo: bool) -> None:
    m = _mandate(rule)
    day = _day("-12", in_a_row)  # well under either daily limit
    assert controls.day_stop(m, CTL, day) is None
    assert controls.judge(m, CTL, day, learning=demo) is None  # never paused
    assert not controls.losses_stop(m, CTL, day)


@pytest.mark.parametrize("rule", [A, B])
def test_on_a_real_account_the_daily_loss_stops_the_day_not_the_robot(rule: str) -> None:
    """Demo and real alike: the day stops (until 00:00 UTC), the robot is never shut for it."""
    m, limit = _mandate(rule), LIMIT[rule]
    lost = _day(str(-limit))
    assert controls.judge(m, CTL, lost, learning=False) is None
    assert controls.robots_day(m) and controls.day_stop(m, CTL, lost) is not None


def test_every_other_rule_keeps_its_cap_its_loss_stop_and_its_pause() -> None:
    m = _mandate(OTHER, day="6")
    assert m.daily_cap == 5 and m.day_limit == D(6)
    assert "today's 5 auto trades are used" in str(entry_refusal(m, Usage(5, 0, D(0)), D(2)))
    paused = controls.judge(m, CTL, _day("-3", 3), learning=False)
    assert paused is not None and paused[0] == controls.PAUSED
    assert controls.day_stop(m, CTL, _day("-3", 3)) is not None  # learning: the day's stop
    shut = controls.judge(m, CTL, _day("-6"), learning=False)
    assert shut is not None and shut[0] == controls.LOSS_LIMIT


def test_the_account_s_lock_after_10_losses_in_a_row_stays() -> None:
    """R08 (the account's loss limits, unchanged here; its refusal is tested in
    test_risk_engine) holds new trades at the account's streak: 10, the owner's choice."""
    assert policy.HUNDRED_LOSS_STREAK == 10


def test_robot_b_is_granted_its_30_usd_day_on_any_account() -> None:
    for alias in ("exness-demo-1", "any-real-account"):
        assert hfm_demo.robot_b_terms(alias).daily_loss_limit == D(30)
