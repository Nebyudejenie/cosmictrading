"""S141: Directive v3 §4's governor in SHADOW on the robots' demos (the owner's decision of
2026-12-06: on the demos its size ladder replaces "stop for the day after 3 losses in a row").
What it would do is worked out from each robot's own closed trades and recorded beside each entry
and each 3-loss stop; nothing it says changes a trade."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from typing import Any

import pytest

from cosmic.gold import controls, trend_test
from cosmic.trading import flags, governor

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
OUNCE = (D(1), D(1))  # gold at Exness: steps of 1 oz (0.01 lot), and nothing smaller


def _m(capital: str | None = "100", rule: str = "gold_m1", limit: str = "6") -> Any:
    return SimpleNamespace(
        capital=None if capital is None else D(capital),
        strategy_key=rule,
        daily_loss_limit=D(limit),
        day_limit=D(limit),  # the day's limit as the controls read it (``Mandate.day_limit``)
    )


def _closed(*nets: str, days: bool = True) -> list[tuple[datetime, D]]:
    """Closed trades (when each closed, its own net), oldest first: a day apart (or all today)."""
    first = NOW - timedelta(days=len(nets) if days else 0)
    return [(first + timedelta(days=k if days else 0), D(n)) for k, n in enumerate(nets)]


def test_both_robots_are_in_shadow_and_nothing_else_is_governed() -> None:
    assert flags.governor("gold_m1") is flags.Mode.SHADOW  # Robot B
    assert flags.governor("gold_trend_buy") is flags.Mode.SHADOW  # Robot A
    assert flags.governor("gold_reading") is flags.Mode.OFF


def test_the_governor_is_rebuilt_from_the_robots_own_closed_trades() -> None:
    assert controls.governor_now(_m(None), _closed("-2"), NOW) is None  # no amount at START
    assert controls.governor_now(_m(), [], NOW) == governor.Verdict(D(1), None, "full size")
    # three losses in a row, a day apart: x0.75, held until two wins or a new best
    three = controls.governor_now(_m(), _closed("-1.5", "-1.5", "-1.5"), NOW)
    assert three is not None and three.halted is None
    assert (three.multiplier, three.why) == (D("0.75"), "after 3 losses in a row x0.75")
    won_once = controls.governor_now(_m(), _closed("-1.5", "-1.5", "-1.5", "1"), NOW)
    assert won_once is not None and won_once.multiplier == D("0.75")
    rearmed = controls.governor_now(_m(), _closed("-1.5", "-1.5", "-1.5", "1", "1"), NOW)
    assert rearmed is not None and rearmed.multiplier == D(1)
    # down 12 % from its best: x0.5, the smaller of the two rules decides
    fallen = controls.governor_now(_m(), _closed("-4", "-4", "-4"), NOW)
    assert fallen is not None and fallen.multiplier == D("0.5")
    assert fallen.why == "after 3 losses in a row x0.75; down 12 % from its best x0.5"
    # 6 % lost in one day: nothing more that day, and the next day it trades again
    day = controls.governor_now(_m(), _closed("-3", "-3.5", days=False), NOW)
    assert day is not None and day.multiplier == 0 and day.halted is not None
    assert day.halted.endswith("no new entry until the next server day")
    after = controls.governor_now(_m(), _closed("-3", "-3.5", days=False), NOW + timedelta(days=1))
    assert after is not None and after.halted is None
    # 30 % from its best on a demo: suspended until the owner restarts it, which is a new START
    # (its own trades and amount); a PAUSE and a RESUME change none of what it is rebuilt from
    down = controls.governor_now(_m(), _closed("-5", "-5", "-5", "-5", "-5", "-5"), NOW)
    assert down is not None and down.halted is not None and down.halted.startswith("SUSPENDED")
    assert controls.governor_now(_m("70"), [], NOW) == governor.Verdict(D(1), None, "full size")


def test_a_loss_belongs_to_the_utc_day_its_trade_closed_on() -> None:
    """Qodo's review of PR #8: 6 % lost at 23:59 stopped the day that began a minute later."""
    midnight = NOW.replace(hour=0)
    before = [(midnight - timedelta(minutes=1), D("-6"))]
    v = controls.governor_now(_m(), before, midnight + timedelta(minutes=1))
    assert v is not None and v.halted is None  # the new day opened with that loss behind it
    assert (v.multiplier, v.why) == (D("0.75"), "down 6 % from its best x0.75")
    v = controls.governor_now(_m(), before, midnight - timedelta(seconds=30))
    assert v is not None and v.halted is not None and "today's loss is 6 %" in v.halted


def test_the_governor_only_ever_shrinks_a_trade_down_to_its_volume_step() -> None:
    three = governor.Verdict(D("0.75"), None, "after 3 losses in a row x0.75")
    # an ounce in steps of 0.01 (a Cent-like contract): 0.75 oz
    assert controls.governed(D(1), three, D("0.01"), D("0.01")) == (
        D("0.75"),
        "x0.75 (after 3 losses in a row x0.75): 0.75 oz instead of 1",
    )
    # Exness's smallest gold trade is 1 oz (0.01 lot): under it, no trade
    assert controls.governed(D(1), three, D(1), D(1)) == (
        D(0),
        "x0.75 (after 3 losses in a row x0.75): 0.75 oz is under the smallest trade (1 oz): it "
        "would not trade",
    )
    assert controls.governed(D(4), three, D(1), D(1))[0] == D(3)  # never rounded up
    full = governor.Verdict(D(1), None, "full size")
    assert controls.governed(D(2), full, D(1), D(1)) == (D(2), "full size: 2 oz, as now")
    # a broker whose smallest trade is over its step (Qodo's review of PR #8): 2 oz in steps of 1
    assert controls.governed(D(2), three, D(1), D(2)) == (
        D(0),
        "x0.75 (after 3 losses in a row x0.75): 1.5 oz is under the smallest trade (2 oz): it "
        "would not trade",
    )
    assert controls.governed(D(1), full, D(1), D(2)) == (
        D(0),
        "full size: 1 oz is under the smallest trade (2 oz): it would not trade",
    )
    halted = governor.Verdict(D(0), "the breaker", "day breaker")
    assert controls.governed(D(2), halted, D(1), D(1)) == (
        D(0),
        "it would open nothing: the breaker",
    )


def test_the_shadow_is_recorded_beside_a_3_loss_stop_never_beside_the_daily_loss_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S141. Since the owner's decisions of 2026-12-14 losses in a row never stop either robot,
    so nothing is recorded beside such a stop for them. A governed rule that still stops after
    losses in a row keeps it (here one set to SHADOW for this test only)."""
    c = controls.Controls(mandate_id=uuid.uuid4(), pause_after_losses=3)
    three = governor.Verdict(D("0.75"), None, "after 3 losses in a row x0.75")
    stopped = controls.Results(D("-4.5"), D("-4.5"), D("-4.5"), D(0), 3, 3, three, D(4))
    for robot in ("gold_m1", "gold_trend_buy"):  # no stop after losses in a row: nothing beside
        assert controls.governor_beside_stop(_m(rule=robot), c, stopped, *OUNCE) is None
    monkeypatch.setitem(flags.GOVERNOR, "gold_reading", flags.Mode.SHADOW)
    streak = _m(rule="gold_reading")
    assert controls.governor_beside_stop(streak, c, stopped, *OUNCE) == (
        "SHADOW — governor v3, not acting: instead of stopping for the day, its next trade, at "
        "its last closed trade's size (4 oz): x0.75 (after 3 losses in a row x0.75): 3 oz "
        "instead of 4"
    )
    # Robot B's 1 oz is the smallest trade: a smaller one is never promised (Qodo, PR #8)
    ounce = controls.Results(D("-4.5"), D("-4.5"), D("-4.5"), D(0), 3, 3, three, D(1))
    assert controls.governor_beside_stop(streak, c, ounce, *OUNCE) == (
        "SHADOW — governor v3, not acting: instead of stopping for the day, its next trade, at "
        "its last closed trade's size (1 oz): x0.75 (after 3 losses in a row x0.75): 0.75 oz is "
        "under the smallest trade (1 oz): it would not trade"
    )
    one = governor.Verdict(D(1), None, "full size")  # its 3 losses in a row reached no step
    won = controls.Results(D("-4.5"), D("-4.5"), D("-4.5"), D(0), 3, 3, one, D(1))
    assert controls.governor_beside_stop(streak, c, won, *OUNCE) == (
        "SHADOW — governor v3, not acting: instead of stopping for the day it would trade on at "
        "full size"
    )
    # the daily loss limit stays on the demos: no shadow beside its stop
    lost = controls.Results(D("-6"), D("-6"), D("-6"), D(0), 3, 3, three)
    assert controls.governor_beside_stop(streak, c, lost, *OUNCE) is None
    # a rule not governed, or one whose governor is not known: nothing recorded
    assert controls.governor_beside_stop(_m(rule="gold_daily"), c, stopped, *OUNCE) is None
    unknown = controls.Results(D("-4.5"), D("-4.5"), D("-4.5"), D(0), 3, 3)
    assert controls.governor_beside_stop(streak, c, unknown, *OUNCE) is None
    halted = governor.Verdict(D(0), "the breaker", "day breaker")
    assert controls.governor_beside_stop(
        streak, c, controls.Results(D("-4.5"), D("-4.5"), D("-4.5"), D(0), 3, 3, halted), *OUNCE
    ) == ("SHADOW — governor v3, not acting: it would open nothing either: the breaker")


def test_the_shadow_beside_an_entry_is_its_line_and_its_record() -> None:
    three = governor.Verdict(D("0.75"), None, "after 3 losses in a row x0.75")
    r = controls.Results(D(0), D(0), D("-4.5"), D(0), 3, 0, three)
    line, record = controls.governor_beside_entry(_m(), r, D(2), D(1), D(1))
    assert line == (
        "SHADOW — governor v3, not acting: x0.75 (after 3 losses in a row x0.75): 1 oz instead of 2"
    )
    assert record == {
        "mode": "SHADOW",
        "multiplier": "0.75",
        "halted": None,
        "why": "after 3 losses in a row x0.75",
        "quantity": "1",
    }
    assert controls.governor_beside_entry(_m(rule="gold_reading"), r, D(2), D(1), D(1)) == (
        None,
        None,
    )
    assert controls.governor_beside_entry(_m(), None, D(2), D(1), D(1)) == (None, None)


def test_the_morning_line_never_promises_a_trade_under_the_smallest_one() -> None:
    """Qodo's review of PR #8: it said "its next trade x0.75" of a robot trading the smallest
    size there is, which would not trade at all."""
    three = governor.Verdict(D("0.75"), None, "after 3 losses in a row x0.75")
    assert controls.governor_next(three, D(1), *OUNCE) == (
        "its next trade, at its last closed trade's size (1 oz): x0.75 (after 3 losses in a row "
        "x0.75): 0.75 oz is under the smallest trade (1 oz): it would not trade"
    )
    assert controls.governor_next(three, D(8), *OUNCE) == (
        "its next trade, at its last closed trade's size (8 oz): x0.75 (after 3 losses in a row "
        "x0.75): 6 oz instead of 8"
    )
    assert controls.governor_next(three, None, *OUNCE) == (  # no closed trade known
        "its next trade x0.75 (after 3 losses in a row x0.75), none under the smallest trade (1 oz)"
    )
    full = governor.Verdict(D(1), None, "full size")
    assert controls.governor_next(full, D(1), *OUNCE) == "its next trade at full size"
    halted = governor.Verdict(D(0), "the breaker", "day breaker")
    assert controls.governor_next(halted, D(1), *OUNCE) == "it would open nothing: the breaker"


def test_robot_a_s_smallest_trade_is_its_own_terminal_s() -> None:
    """Not its volume step (Qodo's review of PR #8): the two differ at some brokers."""
    report = {
        "symbols": {"XAUUSD": {"volume_step": "0.01", "volume_min": "0.02", "contract_size": "100"}}
    }
    assert trend_test.ounce_step(report) == D(1)
    assert trend_test.ounce_step(report, term="volume_min") == D(2)
    assert trend_test.ounce_step({"symbols": {"XAUUSD": {}}}, term="volume_min") is None
    gold = SimpleNamespace(lot_size=D(1), min_qty=D(2))
    assert controls.limits_of(gold) == (D(1), D(2))
    assert controls.limits_of(SimpleNamespace(lot_size=None, min_qty=None)) == (D(1), D(1))
