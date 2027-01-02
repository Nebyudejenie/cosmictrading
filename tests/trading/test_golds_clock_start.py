"""GC-2 (Gold's Clock, ADR-065): Robot B's old 1-minute rule is closed and its new one starts, as on
the day of the release: the old run ends by itself once nothing of it is open, its record kept; the
owner sets the demo's balance; their START takes it whole and begins the count of losses again. Then
PAUSE, RESUME and OFF. Through the real bridge program and emulated MT5 terminals."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy import func, select

from cosmic.core.errors import ConflictError
from cosmic.db.schema_execution import trading_mandates
from cosmic.db.schema_gold import gold_hfm_decisions
from cosmic.gold import controls, golds_clock_step, loss_lock, robot_setup, trend_cd_start
from cosmic.trading import context_builder, mandates
from cosmic.trading.accounts import get_account
from cosmic.trading.policy import active_policy
from tests.helpers import principal_for
from tests.trading.golds_clock_world import (
    SPEC,
    ClockWorld,
    clock_world,  # noqa: F401  (the fixture)
    utc,
)
from tests.trading.test_gold_m1 import _setup
from tests.trading.test_gold_sim import World
from tests.trading.test_golds_clock_grant import _closed
from tests.trading.test_robots_on_exness import _start as start_m1

pytestmark = [
    pytest.mark.keeps_binance_paused,
    pytest.mark.exness_market,
    pytest.mark.hfm_dormant,
]
M1 = mandates.GOLD_M1


async def _press(f: ClockWorld, what: Any) -> None:
    async with f.db.transaction() as conn:
        await what(
            conn, spec=SPEC, principal=principal_for(f.h.env.owner, f.h.env.clock), now=f.now
        )


async def _status(f: ClockWorld) -> tuple[str, str | None]:
    """Its run's own status, and its rules'."""
    assert f.run is not None
    async with f.db.connect() as conn:
        m = await mandates.get_mandate(conn, f.run.id)
        ctl = await controls.get(conn, m.id)
    return m.status, None if ctl is None else ctl.status


async def test_the_day_of_the_release(
    clock_world: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Production on 4 January 2027: Robot B's 1-minute run is on its demo of 64.03 USD, locked by
    ten losses in a row, one trade still open here."""
    f: ClockWorld = await clock_world(money=D(100), start=False, old=True)
    with monkeypatch.context() as patch:  # before the release
        patch.setattr(mandates, "ENDED_RULES", frozenset())
        old = await start_m1(f.h, robot_setup.ROBOT_B, f.adapters[SPEC.bridge], f.settings)
        for e in f.emus.values():  # a candle with its setup: one trade of its own
            e.now_ms += 60_000
        f.h.env.clock.advance(seconds=60)
        await _setup(World(f.db, f.h.env.clock, f.h.env.owner.user_id))
        await f.reported()
        await f.h.env.svc.reconciler.reconcile(old.account_id, trigger="test")
        for _ in range(30):
            await f.tick()
            if f.emu.positions:
                break
        await f.booked()
    (pos,) = f.emu.positions.values()
    stop = pos.sl

    # the release: its rule is closed. The open trade keeps its stop, and nothing new is opened
    assert await f.setup() is None
    async with f.db.connect() as conn:
        ctl = await controls.get(conn, old.id)
        assert (await mandates.get_mandate(conn, old.id)).status == "ACTIVE"
    assert ctl is not None and ctl.status == controls.PAUSED
    assert "the owner closed this rule" in str(ctl.status_reason)
    assert await f.setup() is None and f.emu.positions
    for name, press in (("pause", trend_cd_start.pause), ("resume", trend_cd_start.resume)):
        with pytest.raises(ConflictError, match="Robot B is not running"):
            await _press(f, press)  # the new rule's card never touches the old run
        assert name
    why = await f.refusal()
    assert why is not None and "a trade of Robot B is still open" in why

    f.price(str(stop - 1), str(stop - D("0.70")))  # its stop, at the broker
    await f.go(f.now + timedelta(seconds=5))
    assert not f.emu.positions
    await f.booked()
    await f.h.env.svc.reconciler.reconcile(old.account_id, trigger="test")
    f.price("4100.00", "4100.30")
    await f.setup()
    async with f.db.connect() as conn:
        ended = await mandates.get_mandate(conn, old.id)
    assert ended.status == "REVOKED" and "its record is kept" in str(ended.end_reason)
    (told,) = await f.said("its old rule is closed")
    assert told.startswith("ROBOT B — its old rule is closed, as you decided: ")
    assert await f.said("Auto-trader OFF") == []
    await f.setup()
    assert len(await f.said("its old rule is closed")) == 1

    # ten losses in a row locked that demo: they stay in the record, and the new run counts afresh
    await _closed(f.db, old.account_id, ["-4"] * 10, f.now - timedelta(minutes=30), rule=M1)
    async with f.db.connect() as conn:
        _, streak = await context_builder.loss_history(conn, old.account_id)
        assert streak >= 10 and await loss_lock.of(conn, old.account_id) is not None
    assert f.emu.balance < 100
    why = await f.refusal()
    assert why is not None and "set Robot B's demo balance to 50,000 USD first" in why, why
    with pytest.raises(ConflictError, match="50,000 USD first"):
        await f.start()

    f.emu.balance = D(50_000)  # the owner, in their Exness Personal Area
    await f.go(f.now + timedelta(seconds=40))
    if trend_cd_start.near_a_close(f.now):
        await f.go(f.now + timedelta(seconds=10))
    why = await f.refusal()  # on its card, before a code is typed
    assert why is not None and "50,000.00 USD at Exness and " in why, why
    assert why.endswith("START works after the next comparison")
    with pytest.raises(ConflictError, match="compared every 5 minutes"):
        await f.start()
    await f.checked()
    assert await f.refusal() is None
    run = await f.start()
    assert (run.strategy_key, run.capital) == (mandates.GOLD_CLOCK, D(50_000))
    assert await _status(f) == ("ACTIVE", controls.RUNNING)
    async with f.db.connect() as conn:
        demo = await get_account(conn, account_id=run.account_id)
        assert context_builder.fresh_count(demo)
        _, streak = await context_builder.loss_history(conn, demo.id, fresh=True)
        assert streak == 0 and await loss_lock.of(conn, demo.id) is None
        kept = await conn.scalar(
            select(func.count()).where(gold_hfm_decisions.c.mandate_id == old.id)
        )
    assert kept and run.account_id == old.account_id
    assert await f.refusal() == "Robot B is running already"
    await _press(f, trend_cd_start.off)  # and a second START: the old losses are still not its own
    assert await f.refusal() is None
    assert (await f.start()).id != run.id

    await f.look("2026-10-14 15:00:05")
    (row,) = await f.rows()
    assert row.action == "PROPOSED", row.reasons
    (pos,) = f.emu.positions.values()
    assert pos.volume * 100 == 2


async def test_a_start_after_11_waits_for_the_next_day(clock_world: Any) -> None:  # noqa: F811
    f = await clock_world(start=False)
    await f.go("2026-10-14 15:00:10")
    await f.start()
    for at in ("15:00:20", "15:00:50", "15:01:20", "18:00:20"):
        await f.look(f"2026-10-14 {at}")
    assert await f.rows() == [] and await f.orders() == []
    await f.look("2026-10-15 15:00:05")
    assert [a for *_, a in await f.acts()] == ["PROPOSED"]


async def test_start_says_why_it_is_refused(clock_world: Any) -> None:  # noqa: F811
    """Its smallest trade must fit 0.5 % of its demo's balance at today's stop. Nothing is written
    by a START that is refused."""
    f = await clock_world(money=D(15_000), start=False)

    async def refused(words: str) -> None:
        async with f.db.connect() as conn:
            before = await conn.scalar(select(func.count()).select_from(trading_mandates))
            policy = (await active_policy(conn))[0]
        why = await f.refusal()
        assert why is not None and words in why, why
        with pytest.raises(ConflictError, match=re.escape(words)):
            await f.start()
        async with f.db.connect() as conn:
            assert before == await conn.scalar(select(func.count()).select_from(trading_mandates))
            assert policy == (await active_policy(conn))[0]

    await refused(
        "set Robot B's demo balance to 50,000 USD first: its smallest trade (1 ounce) loses 90.30 "
        "USD at its stop now, more than 0.5 % of its demo's 15,000.00 (75.00)"
    )
    f.emu.balance = D(18_100)  # 90.50 a trade: one ounce fits
    await f.go(f.now + timedelta(seconds=5))
    await f.checked()
    assert await f.refusal() is None
    # while its stop is not known (no hours yet) its START is not held back by it
    f.missing = {date(2026, 10, 14)}  # only the hours before its START are stored of it
    f.emu.balance = D(15_000)
    await f.go("2026-10-14 22:30:10")
    async with f.db.connect() as conn:
        inst = await golds_clock_step.md.instrument_by_key(conn, SPEC.gold)
        assert await golds_clock_step.too_small(conn, inst, D(100), f.now) is None
    async with f.db.transaction() as conn:
        with pytest.raises(ConflictError, match="press START again in about ten seconds"):
            await trend_cd_start.start(
                conn,
                spec=SPEC,
                principal=principal_for(f.h.env.owner, f.h.env.clock),
                now=datetime(2026, 10, 14, 22, 30, 58, tzinfo=UTC),
                settings=f.settings,
                clock=f.h.env.clock,
            )


async def test_pause_resume_and_off(
    clock_world: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = await clock_world()
    trading = f.h.env.svc.execution
    real = trading.execute_intent

    async def not_yet(_intent: Any) -> None:
        raise RuntimeError("not handed over")

    monkeypatch.setattr(trading, "execute_intent", not_yet)
    await f.look("2026-10-14 15:00:05")
    monkeypatch.setattr(trading, "execute_intent", real)
    (entry,) = await f.intents()
    assert entry.status == "APPROVED"
    await _press(f, trend_cd_start.pause)
    assert await _status(f) == ("ACTIVE", controls.PAUSED)
    assert (await f.intents())[0].status == "BLOCKED"  # the BUY not sent yet is withdrawn
    await f.look("2026-10-14 15:00:20")
    assert await f.orders() == [] and (await f.rows())[-1].reasons[0].startswith("WAIT — paused")

    await _press(f, trend_cd_start.resume)
    assert await _status(f) == ("ACTIVE", controls.RUNNING)
    await f.look("2026-10-15 15:00:05")
    await f.booked()
    (pos,) = f.emu.positions.values()
    # OFF: the trade stays with its stop and target at Exness; its close at 02:00 no longer runs
    await _press(f, trend_cd_start.off)
    assert (await _status(f))[0] == "REVOKED"
    rows = len(await f.rows())
    await f.minute("2026-10-16 06:00:00")
    assert f.emu.positions == {pos.ticket: pos} and pos.sl and pos.tp
    assert len(await f.rows()) == rows
    why = await f.refusal()
    assert why == (
        "a trade of Robot B is still open: it keeps the stop-loss and target Exness holds, and "
        "START works once it is closed (after OFF its close at 02:00 New York no longer runs)"
    )
    f.price("4280.00", "4280.30")  # its target
    await f.go("2026-10-16 06:10:10")
    assert not f.emu.positions
    await f.booked()
    await f.checked()
    first = f.run
    assert first is not None
    second = await f.start()
    assert second.id != first.id and second.capital is not None and second.capital > D(50_000)
    assert utc("2026-10-16 06:10:10") == second.granted_at
