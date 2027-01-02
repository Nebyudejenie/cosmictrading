"""S151e: Robots C's and D's money against their own limits, in one reading (``trend_cd.standing``)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal as D
from types import SimpleNamespace
from typing import Any

import pytest

from cosmic.gold import board, robot_setup, trend_cd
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

    async def loss_history(*_: Any, since: datetime, fresh: bool) -> tuple[D | None, int]:
        assert since == NOW  # its best counts from its START
        assert fresh is False  # only Robot B's own demo begins its losses in a row again (GC-1)
        return num(best), streak

    monkeypatch.setattr(context_builder, "account_state", account_state)
    monkeypatch.setattr(context_builder, "loss_history", loss_history)
    m: Any = SimpleNamespace(granted_at=NOW, capital=D(capital))
    account: Any = SimpleNamespace(id="x", kind="SANDBOX", broker_adapter=p.adapter)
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


async def test_a_day_with_no_room_for_another_full_loss_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three full losses end a day before its limit is reached: ``day_full`` says it exactly when
    ``day_room`` would refuse a trade of its full size."""
    d = await _standing(monkeypatch, ROBOT_D, equity="7290", today="-2710")
    assert (d.room_today, d.risk_now, d.stopped_today) == (290, 729, None)
    assert d.day_full == (
        "290.00 of today's limit is left, less than one more full loss (up to 729.00): a "
        "full-size trade waits until 00:00 UTC"
    )
    for p in (C, ROBOT_D):
        for lost in range(0, 3100, 10):
            s = await _standing(monkeypatch, p, equity=str(10_000 - lost), today=str(-lost))
            assert s.risk_now is not None
            refused = trend_cd.day_room(p, s.day_start, s.equity, s.risk_now)
            said = s.stopped_today or s.day_full
            assert (refused is None) == (said is None), (p.label, lost, refused, said)
            assert s.stopped_today is None or s.day_full is None
    unknown = await _standing(monkeypatch, today=None)
    assert unknown.day_full is None


async def test_its_card_says_first_what_stops_it_for_longest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec, setup = robot_setup.ROBOT_D, robot_setup.Setup("RUNNING", "")
    run: Any = SimpleNamespace(id="x")

    def ctl(status: str) -> Any:
        return SimpleNamespace(status=status, status_reason="paused by the owner", status_at=None)

    def shown(st: trend_cd.Standing, status: str = "RUNNING", held: int = 0) -> board.ShareTrader:
        said = board._share_status(spec, setup, run, run, ctl(status), st, held, False, None, NOW)
        return board.ShareTrader(spec, said, run, run, standing=st, rules=ctl(status), held=held)

    full = await _standing(monkeypatch, ROBOT_D, equity="7290", today="-2710")
    x = shown(full)
    assert x.status[0] == board.WAITING and "a full-size trade waits until 00:00 UTC" in x.status[1]
    assert shown(full, held=1).status[0] == board.RUNNING  # its open trade decides the day still
    fine = await _standing(monkeypatch, ROBOT_D)
    assert "waiting for the 15-minute momentum" in shown(fine).status[1]
    over = await _standing(monkeypatch, ROBOT_D, equity="7000", today="-3000")
    assert shown(over).status[0] == board.WAITING
    assert "it starts again by itself at 00:00 UTC" in shown(over).status[1]
    # paused, and its account locked meanwhile: RESUME would open nothing, so it is not offered
    x = shown(fine, "PAUSED")
    assert x.status[0] == board.PAUSED and x.can_resume
    x = shown(await _standing(monkeypatch, ROBOT_D, streak=10), "PAUSED", held=1)
    assert x.status[0] == board.STOPPED and "the account is locked" in x.status[1]
    assert "1 trade open at Exness" in x.status[1] and not x.can_resume and x.can_stop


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
