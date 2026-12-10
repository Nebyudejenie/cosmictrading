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

from cosmic.gold import controls
from cosmic.trading import flags, governor

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def _m(capital: str | None = "100", rule: str = "gold_m1", limit: str = "6") -> Any:
    return SimpleNamespace(
        capital=None if capital is None else D(capital),
        strategy_key=rule,
        daily_loss_limit=D(limit),
    )


def _rows(*nets: str, days: bool = True) -> list[Any]:
    """Closed trades' nets, oldest first: a day apart (or all today)."""
    first = NOW - timedelta(days=len(nets) if days else 0)
    return [
        SimpleNamespace(realized_pnl=D(n), created_at=first + timedelta(days=k if days else 0))
        for k, n in enumerate(nets)
    ]


def test_both_robots_are_in_shadow_and_nothing_else_is_governed() -> None:
    assert flags.governor("gold_m1") is flags.Mode.SHADOW  # Robot B
    assert flags.governor("gold_trend_buy") is flags.Mode.SHADOW  # Robot A
    assert flags.governor("gold_reading") is flags.Mode.OFF


def test_the_governor_is_rebuilt_from_the_robots_own_closed_trades() -> None:
    assert controls.governor_now(_m(None), _rows("-2"), NOW) is None  # no amount at START
    assert controls.governor_now(_m(), [], NOW) == governor.Verdict(D(1), None, "full size")
    # three losses in a row, a day apart: x0.75, held until two wins or a new best
    three = controls.governor_now(_m(), _rows("-1.5", "-1.5", "-1.5"), NOW)
    assert three is not None and three.halted is None
    assert (three.multiplier, three.why) == (D("0.75"), "after 3 losses in a row x0.75")
    won_once = controls.governor_now(_m(), _rows("-1.5", "-1.5", "-1.5", "1"), NOW)
    assert won_once is not None and won_once.multiplier == D("0.75")
    rearmed = controls.governor_now(_m(), _rows("-1.5", "-1.5", "-1.5", "1", "1"), NOW)
    assert rearmed is not None and rearmed.multiplier == D(1)
    # down 12 % from its best: x0.5, the smaller of the two rules decides
    fallen = controls.governor_now(_m(), _rows("-4", "-4", "-4"), NOW)
    assert fallen is not None and fallen.multiplier == D("0.5")
    assert fallen.why == "after 3 losses in a row x0.75; down 12 % from its best x0.5"
    # 6 % lost in one day: nothing more that day, and the next day it trades again
    day = controls.governor_now(_m(), _rows("-3", "-3.5", days=False), NOW)
    assert day is not None and day.multiplier == 0 and day.halted is not None
    assert day.halted.endswith("no new entry until the next server day")
    after = controls.governor_now(_m(), _rows("-3", "-3.5", days=False), NOW + timedelta(days=1))
    assert after is not None and after.halted is None
    # 30 % from its best on a demo: suspended until the owner restarts it
    down = controls.governor_now(_m(), _rows("-5", "-5", "-5", "-5", "-5", "-5"), NOW)
    assert down is not None and down.halted is not None and down.halted.startswith("SUSPENDED")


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
    halted = governor.Verdict(D(0), "the breaker", "day breaker")
    assert controls.governed(D(2), halted, D(1), D(1)) == (
        D(0),
        "it would open nothing: the breaker",
    )


def test_the_shadow_is_recorded_beside_a_3_loss_stop_never_beside_the_daily_loss_limit() -> None:
    c = controls.Controls(mandate_id=uuid.uuid4(), pause_after_losses=3)
    three = governor.Verdict(D("0.75"), None, "after 3 losses in a row x0.75")
    stopped = controls.Results(D("-4.5"), D("-4.5"), D("-4.5"), D(0), 3, 3, three)
    assert controls.governor_beside_stop(_m(), c, stopped) == (
        "SHADOW — governor v3, not acting: instead of stopping for the day it would trade on at "
        "x0.75 (after 3 losses in a row x0.75)"
    )
    # the daily loss limit stays on the demos: no shadow beside its stop
    lost = controls.Results(D("-6"), D("-6"), D("-6"), D(0), 3, 3, three)
    assert controls.governor_beside_stop(_m(), c, lost) is None
    # a robot not governed, or one whose governor is not known: nothing recorded
    assert controls.governor_beside_stop(_m(rule="gold_reading"), c, stopped) is None
    unknown = controls.Results(D("-4.5"), D("-4.5"), D("-4.5"), D(0), 3, 3)
    assert controls.governor_beside_stop(_m(), c, unknown) is None
    halted = governor.Verdict(D(0), "the breaker", "day breaker")
    assert controls.governor_beside_stop(
        _m(), c, controls.Results(D("-4.5"), D("-4.5"), D("-4.5"), D(0), 3, 3, halted)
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
    assert controls.governor_next(three) == "its next trade x0.75 (after 3 losses in a row x0.75)"
    assert controls.governor_next(governor.Verdict(D(1), None, "full size")) == (
        "its next trade at full size"
    )
