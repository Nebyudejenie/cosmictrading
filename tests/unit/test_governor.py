"""The governor of Directive v3 §4: shrink after losses, two hard breakers, never above 1."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from hypothesis import given, settings
from hypothesis import strategies as st

from cosmic.trading import governor
from cosmic.trading.adaptive_risk import Kind

D = Decimal
DAY = date(2026, 12, 7)


def _after(kind: Kind, start: str, nets: list[str], day: date = DAY) -> governor.State:
    s = governor.on_day(governor.start(kind, D(start)), day)
    for n in nets:
        s = governor.closed(s, D(n))
    return s


def test_the_streak_ladder_shrinks_at_3_5_and_7_losses_and_never_stops() -> None:
    # tiny losses: the drawdown ladder stays at 1, so the streak alone decides
    seen = []
    for k in range(1, 9):
        v = governor.verdict(_after(Kind.DEMO, "1000", ["-0.01"] * k))
        seen.append(v.multiplier)
        assert v.halted is None
    assert seen == [D(1), D(1), D("0.75"), D("0.75"), D("0.5"), D("0.5"), D("0.25"), D("0.25")]


def test_a_streak_step_is_held_until_two_wins_or_a_new_best() -> None:
    s = _after(Kind.DEMO, "1000", ["-0.01"] * 3)
    assert governor.verdict(s).multiplier == D("0.75")
    s = governor.closed(s, D("0.01"))  # one win: still held
    assert s.losses == 0 and governor.verdict(s).multiplier == D("0.75")
    assert "after a losing streak x0.75" in governor.verdict(s).why
    s = governor.closed(s, D("0.005"))  # the second win: re-armed
    assert governor.verdict(s).multiplier == 1
    s = _after(Kind.DEMO, "1000", ["-0.01"] * 3 + ["0.05"])  # one win to a new best
    assert governor.verdict(s).multiplier == 1


def test_the_drawdown_ladder_and_the_smaller_rule_decides() -> None:
    assert governor.of_drawdown(D("0.049")) == 1
    assert governor.of_drawdown(D("0.05")) == D("0.75")
    assert governor.of_drawdown(D("0.10")) == D("0.5")
    assert governor.of_drawdown(D("0.20")) == D("0.25")
    s = _after(Kind.DEMO, "100", ["-4", "-4", "-4"])  # 12 % down and 3 losses in a row
    v = governor.verdict(governor.on_day(s, date(2026, 12, 8)))  # past the day breaker
    assert v.multiplier == D("0.5")  # min(0.75, 0.5): they do not compound
    assert "3 losses in a row x0.75" in v.why and "down 12 % from its best x0.5" in v.why


def test_a_day_loss_of_6_percent_stops_new_entries_until_the_next_server_day() -> None:
    s = _after(Kind.REAL, "100", ["-3", "-2.99"])
    assert governor.verdict(s).halted is None  # 5.99 %
    s = governor.closed(s, D("-0.01"))
    v = governor.verdict(s)
    assert v.multiplier == 0 and v.halted is not None
    assert "until the next server day" in v.halted
    v = governor.verdict(governor.on_day(s, date(2026, 12, 8)))
    assert v.halted is None and v.multiplier == D("0.75")  # 6 % down x0.75, 3 losses x0.75


def test_a_drawdown_of_15_percent_suspends_a_real_account_and_30_a_demo() -> None:
    real = _after(Kind.REAL, "100", ["-5", "-5", "-5"])
    assert real.suspended
    v = governor.verdict(governor.on_day(real, date(2026, 12, 9)))
    assert v.multiplier == 0 and v.halted is not None and "SUSPENDED" in v.halted
    demo = _after(Kind.DEMO, "100", ["-5", "-5", "-5"])
    assert not demo.suspended
    assert _after(Kind.DEMO, "100", ["-10", "-10", "-10"]).suspended
    # a win never lifts a suspension: the owner restarts it
    assert governor.closed(real, D("50")).suspended


@settings(max_examples=300, deadline=None)
@given(st.lists(st.integers(min_value=-500, max_value=500), max_size=40))
def test_never_above_1_and_a_loss_never_raises_it(cents: list[int]) -> None:
    s = governor.on_day(governor.start(Kind.REAL, D(1000)), DAY)
    for c in cents:
        before = governor.verdict(s).multiplier
        s = governor.closed(s, D(c) / 100)
        after = governor.verdict(s).multiplier
        assert D(0) <= after <= 1
        if c < 0:
            assert after <= before


def test_the_day_breaker_holds_for_the_day_once_tripped() -> None:
    """Qodo's review of PR #4: a winning exit of a trade already open never lifts it."""
    s = governor.on_day(governor.start(Kind.REAL, Decimal(100)), date(2026, 12, 8))
    s = governor.closed(s, Decimal(-7))  # 7 % of the day's start
    assert governor.verdict(s).halted is not None
    s = governor.closed(s, Decimal(3))  # back to 4 %
    v = governor.verdict(s)
    assert v.multiplier == 0 and v.halted is not None
    assert "reached the breaker (now 4 % of the day's start)" in v.halted
    assert governor.verdict(governor.on_day(s, date(2026, 12, 9))).halted is None


def test_a_step_held_from_a_longer_streak_is_not_said_as_the_present_one() -> None:
    """Robot B's demo, 2026-12-05 to 12-09: six losses (x0.5 from the fifth), one win, three
    losses. The step is still held, for two wins or a new best; three losses alone are x0.75."""
    s = governor.start(Kind.DEMO, D(1000))
    for k, net in enumerate([-1, -1, -1, -1, -1, -1, 4, -1, -1, -1]):
        s = governor.closed(s, D(net))
        if k == 5:
            assert governor.verdict(s).why == "after 6 losses in a row x0.5"
    v = governor.verdict(s)
    assert (s.losses, v.multiplier) == (3, D("0.5"))
    assert v.why == "after a losing streak x0.5 (until 2 wins or a new best)"
