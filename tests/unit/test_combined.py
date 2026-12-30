"""CE-1: Robots A, C and D together, worked out by hand. What it reads from the database is in
``tests/trading/test_combined.py``."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest

from cosmic.gold import robot_setup
from cosmic.notify.telegram.screens import status
from cosmic.notify.telegram.screens.common import clock
from cosmic.reporting import combined
from cosmic.reporting.combined import Holder, Part, Together, told
from cosmic.reporting.robot_panel import OpenTrade

pytestmark = pytest.mark.exness_market  # the robots on their own Exness demos, as shipped
NOW = datetime(2026, 12, 28, 14, 30, tzinfo=UTC)
AT = datetime(2026, 12, 28, 10, 30, tzinfo=UTC)  # 13:30 of the owner's time


def _trade(ounces: str, side: str = "BUY", **kw: Any) -> OpenTrade:
    """Bought at 4,100, its stop 10 USD away and its target 20; gold is at 4,104 now."""
    sign = 1 if side == "BUY" else -1
    base = OpenTrade(
        side=side,
        ounces=D(ounces),
        entry=D(4100),
        stop=D(4100 - 10 * sign),
        take_profit=D(4100 + 20 * sign),
        floating=D(4 * sign) * D(ounces),
        at_risk=D(10) * D(ounces),
    )
    return replace(base, **kw)


def _part(letter: str, ounces: str, side: str = "BUY", **kw: Any) -> Part:
    fields: dict[str, Any] = {"signal": AT, "price": D(4104), "balance": D(10_000)}
    trade = {k: kw.pop(k) for k in ("stop", "take_profit", "floating", "entry") if k in kw}
    return Part(f"Robot {letter}", _trade(ounces, side, **trade), **{**fields, **kw})


THREE = Together((_part("A", "5"), _part("C", "20"), _part("D", "100")))


def _utc(at: datetime) -> str:
    return f"{at:%H:%M}"


def test_three_trades_on_one_signal_add_up() -> None:
    assert THREE.names == "Robots A, C and D" and THREE.same
    assert THREE.sides == {"BUY": D(125)}
    assert THREE.worth == D(513_000)  # 125 oz at 4,104
    assert [p.at_stop for p in THREE.parts] == [D(-50), D(-200), D(-1000)]
    assert [p.share for p in THREE.parts] == [D("-0.5"), D(-2), D(-10)]  # as their rules have it
    assert (THREE.at_stop, THREE.at_target, THREE.now) == (D(-1250), D(2500), D(500))
    assert told(THREE, _utc) == "Robots A, C and D hold the same signal, the BUY of 10:30"
    assert status.together(THREE, NOW) == [
        "⚖️ Robots A, C and D hold the same signal, the BUY of 13:30: 125 oz BUY together",
        "   If every stop is hit: -1,250.00 USD (A -50.00, C -200.00, D -1,000.00)",
        "   Together now: +500.00 USD",
    ]


def test_a_sells_result_is_its_mirror() -> None:
    sell = _part("C", "20", "SELL")
    assert (sell.at_stop, sell.at_target, sell.trade.floating) == (D(-200), D(400), D(-80))
    moved = _part("C", "20", "SELL", stop=D(4095))  # its stop past its entry: it wins there
    assert moved.at_stop == D(100) and moved.share == D(1)


def test_trades_of_different_signals_and_sides_are_said_so() -> None:
    later = _part("D", "100", signal=AT + timedelta(hours=2))
    two = Together((_part("A", "5"), later))
    assert not two.same and two.at_stop == D(-1050)
    assert told(two, lambda at: clock(at, NOW)) == (
        "Robots A and D hold gold at once, from different signals (A the BUY of 13:30, D the BUY "
        "of 15:30)"
    )
    against = Together((_part("A", "5"), _part("C", "20", "SELL")))
    assert not against.same and against.sides == {"BUY": D(5), "SELL": D(20)}
    assert against.at_stop == D(-250)  # the most both can lose: one stop after the other
    first = status.together(against, NOW)[0]
    assert first.endswith(
        "(A the BUY of 13:30, C the SELL of 13:30): 5 oz BUY and 20 oz SELL together"
    )
    lost = Together((_part("A", "5"), _part("D", "100", signal=None)))
    assert not lost.same and "D the BUY of a time not on record" in told(lost, _utc)


def test_a_total_with_an_unknown_part_is_unknown_never_smaller() -> None:
    bare = Together((_part("A", "5"), _part("D", "100", stop=None)))
    assert (bare.at_stop, bare.at_target) == (None, D(2100))
    assert status.together(bare, NOW)[1] == (
        "   If every stop is hit: not known now (A -50.00, D not known)"
    )
    dark = Together((_part("A", "5"), _part("D", "100", floating=None, price=None)))
    assert (dark.now, dark.worth, dark.at_stop) == (None, None, D(-1050))
    assert status.together(dark, NOW)[2] == "   Together now: not known now"
    assert _part("D", "100", balance=None).share is None
    half = replace(THREE, unread=("Robot B",))
    assert status.together(half, NOW)[-1] == (
        "   Not counted, as it could not be read now: Robot B"
    )


async def test_nothing_is_added_up_while_fewer_than_two_hold_gold() -> None:
    named = [s.name for s in robot_setup.robots() if s.rule in combined.RULES]
    assert named == ["Robot A", "Robot C", "Robot D"]  # Robot B's rule is its own
    conn: Any = None  # it asks nothing
    alone = Holder("Robot A", [(uuid.uuid4(), _trade("5"))], None, None)
    idle = Holder("Robot C", [], None, None)
    assert await combined.of(conn, []) is None
    assert await combined.of(conn, [alone, idle]) is None


@pytest.mark.parametrize("signal", [None, AT])
def test_two_trades_without_a_signal_on_record_are_never_called_the_same(signal: Any) -> None:
    two = Together((_part("A", "5", signal=signal), _part("C", "20", signal=signal)))
    assert two.same is (signal is not None)
