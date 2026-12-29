"""S151e: Robots C's and D's money against their own limits, in one reading (``trend_cd.standing``)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal as D
from types import SimpleNamespace
from typing import Any

import pytest

from cosmic.gold import trend_cd
from cosmic.trading import context_builder

NOW = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
C, ROBOT_D = trend_cd.ROBOT_C, trend_cd.ROBOT_D


async def _standing(
    monkeypatch: pytest.MonkeyPatch,
    p: trend_cd.RobotProfile = C,
    *,
    equity: str | None = "10000",
    floating: str | None = "0",
    today: str | None = "0",
    best: str | None = None,
    streak: int = 0,
    capital: str = "10000",
) -> trend_cd.Standing:
    """The books as R08 reads them: its equity, its open result, what closed today."""

    def num(x: str | None) -> D | None:
        return None if x is None else D(x)

    from cosmic.trading.risk.context import AccountState

    fields = dict.fromkeys(AccountState.__dataclass_fields__)
    state = AccountState(
        **{  # type: ignore[arg-type]
            **fields,
            "equity": num(equity),
            "unrealized_pnl": num(floating),
            "realized_pnl_today": num(today),
        }
    )

    async def account_state(*_: Any, **__: Any) -> AccountState:
        return state

    async def loss_history(*_: Any, since: datetime, **__: Any) -> tuple[D | None, int]:
        assert since == NOW  # its best counts from its START
        return num(best), streak

    monkeypatch.setattr(context_builder, "account_state", account_state)
    monkeypatch.setattr(context_builder, "loss_history", loss_history)
    m: Any = SimpleNamespace(granted_at=NOW, capital=D(capital))
    account: Any = SimpleNamespace(id="x")
    policy: Any = SimpleNamespace(max_loss_streak=10)
    return await trend_cd.standing(None, p, account, m, NOW, policy=policy)  # type: ignore[arg-type]


async def test_the_day_the_share_and_the_stop_of_each(monkeypatch: pytest.MonkeyPatch) -> None:
    c, d = await _standing(monkeypatch), await _standing(monkeypatch, ROBOT_D)
    assert (c.risk_now, c.day_limit, c.room_today, c.stop_line) == (200, 600, 600, 5000)
    assert (d.risk_now, d.day_limit, d.room_today, d.stop_line) == (1000, 3000, 3000, 2000)
    assert (c.stopped_today, c.breach, c.locked) == (None, None, None)


async def test_an_open_loss_shrinks_its_share_and_an_open_gain_does_not_grow_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loss = await _standing(monkeypatch, equity="8000", floating="-1000", today="-1000")
    assert (loss.balance, loss.risk_now, loss.day_start) == (8000, 160, 10_000)
    assert (loss.lost_today, loss.room_today) == (2000, 0)
    gain = await _standing(monkeypatch, equity="9500", floating="500")
    assert (gain.balance, gain.risk_now) == (9000, 180)
    rich = await _standing(monkeypatch, equity="30000")
    assert rich.risk_now == 200  # its cap


async def test_its_day_ends_at_its_limit_to_the_cent(monkeypatch: pytest.MonkeyPatch) -> None:
    near = await _standing(monkeypatch, equity="9400.01", today="-599.99")
    assert near.stopped_today is None and near.room_today == D("0.01")
    at = await _standing(monkeypatch, equity="9400", today="-600")
    assert at.stopped_today is not None and at.stopped_today.startswith("WAIT — stopped for today")


async def test_its_best_is_never_below_the_money_it_started_with(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for best, line in ((None, 5000), ("9000", 5000), ("10000.01", D("5000.01"))):
        s = await _standing(monkeypatch, equity="9000", best=best)
        assert s.stop_line == line and s.breach is None  # in cents, rounded up
    assert (await _standing(monkeypatch, equity="5000.01")).breach is None
    assert (await _standing(monkeypatch, equity="5000")).breach is not None
    assert (await _standing(monkeypatch, ROBOT_D, equity="2000.01")).breach is None
    assert (await _standing(monkeypatch, ROBOT_D, equity="2000")).breach is not None


async def test_the_lock_is_at_ten_losses_in_a_row(monkeypatch: pytest.MonkeyPatch) -> None:
    assert (await _standing(monkeypatch, streak=9)).locked is None
    locked = (await _standing(monkeypatch, streak=10)).locked
    assert locked is not None and "10 losing trades in a row (your limit is 10)" in locked


async def test_what_is_unknown_stays_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    s = await _standing(monkeypatch, equity=None, floating=None)
    assert (s.balance, s.risk_now, s.day_limit, s.room_today, s.stop_line, s.breach) == (None,) * 6
    assert s.stopped_today is None
    s = await _standing(monkeypatch, today=None)
    assert s.balance == 10_000 and s.day_limit is None and s.room_today is None
