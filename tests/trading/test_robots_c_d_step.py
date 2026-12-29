"""S151e (ADR-061): Robots C and D take Robot A's signals on their own demos, after it, each sized by
its own share, each with its order within its own second. Through the real ``gold.sim_tick`` handler,
the real bridge program and emulated MT5 terminals 1, 2, 4 and 5."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, event, select, text, update

from cosmic.core.config import Settings
from cosmic.core.ids import uuid7
from cosmic.db.engine import Database
from cosmic.db.schema import notifications
from cosmic.db.schema_execution import trade_intents
from cosmic.db.schema_gold import gold_hfm_decisions
from cosmic.db.schema_trading import bridge_commands, bridge_fast, equity_snapshots
from cosmic.gold import controls, robot_setup, trend_cd, trend_cd_step, trend_test
from cosmic.gold import jobs as gold_jobs
from cosmic.trading import context_builder, mandates, news
from cosmic.trading.accounts import get_account
from cosmic.trading.brokers.mt5_bridge import (
    BRIDGE_EXNESS_1,
    BRIDGE_EXNESS_2,
    BRIDGE_EXNESS_4,
    BRIDGE_EXNESS_5,
)
from cosmic.worker.registry import Registry
from tests.helpers import principal_for
from tests.mt5_emulator import MT5Emulator
from tests.telegram_screens import said
from tests.trading.robots_a_b_story import learning_run
from tests.trading.test_gold_m1 import _setup
from tests.trading.test_gold_trend_test import FALLING_HOURS, RISING_HOURS, TURN_DOWN, TURN_UP
from tests.trading.test_hfm import Hfm, paxg
from tests.trading.test_robots_on_exness import (
    _exness,
    _exness_world,
    _later,
    _reported,
    _start,
    _terminals,
)

pytestmark = [
    pytest.mark.keeps_binance_paused,
    pytest.mark.exness_market,
    pytest.mark.hfm_dormant,
]
TERMINAL = {"A": BRIDGE_EXNESS_2, "C": BRIDGE_EXNESS_4, "D": BRIDGE_EXNESS_5}
PROFILE = {"C": trend_cd.ROBOT_C, "D": trend_cd.ROBOT_D}
SPEC = {"C": robot_setup.ROBOT_C, "D": robot_setup.ROBOT_D}


async def start_cd(
    h: Hfm, settings: Settings, adapters: dict[str, Any], key: str
) -> mandates.Mandate:
    """Its demo opens by itself, then its START, as its page will do it."""
    spec, p = SPEC[key], PROFILE[key]
    opened = await robot_setup.tick(h.env.db, h.env.clock, settings, adapters[spec.bridge], spec)
    assert opened == "account opened"
    now, owner = h.env.clock.now(), principal_for(h.env.owner, h.env.clock)
    async with h.env.db.transaction() as conn:
        account_id = await robot_setup.own_account(conn, spec)
        assert account_id is not None
        account = await get_account(conn, account_id=account_id)
        state = await context_builder.account_state(conn, account, now)
        assert state.equity is not None
        granted = await trend_cd.start(
            conn,
            p=p,
            account=account,
            principal=owner,
            money=state.equity,
            now=now,
            settings=settings,
        )
    await h.env.svc.reconciler.reconcile(account_id, trigger="opened")
    async with h.env.db.connect() as conn:
        return await mandates.get_mandate(conn, granted)


@dataclass
class Four:
    h: Hfm
    db: Database
    w: Any
    emus: dict[str, MT5Emulator]
    silent: set[str]
    adapters: dict[str, Any]
    runs: dict[str, mandates.Mandate] = field(default_factory=dict)
    handler: Any = None
    opened: set[Any] = field(default_factory=set)  # the safety checks' own orders

    async def quarter(self, hours: Any = RISING_HOURS, turn: Any = TURN_UP) -> datetime:
        """The next 15-minute candle, with this signal; the accounts checked."""
        clock = self.h.env.clock
        now = clock.now()
        to = now.replace(minute=now.minute // 15 * 15, second=1) + timedelta(minutes=15)
        up = {k: e for k, e in self.emus.items() if k not in self.silent}
        clock.advance(seconds=int((to - now).total_seconds()))
        for e in self.emus.values():
            e.now_ms += int((to - now).total_seconds()) * 1000
        for e in up.values():
            await _reported(e)
        await self.w.candles("1h", hours, 3.0)
        await self.w.candles("15m", turn, 3.0)
        await paxg(self.db, clock, "4100.10", "4100.40")
        for m in self.runs.values():
            with contextlib.suppress(Exception):  # a silent terminal's account cannot be checked
                await self.h.env.svc.reconciler.reconcile(m.account_id, trigger="test")
        return clock.now()

    async def tick(self, *keys: str) -> None:
        """The robots' loop until each of these has decided on the newest candle."""
        for _ in range(60):
            await self.handler(self.h.ctx, {})
            if all([await self.decided(k) is not None for k in keys]):
                return
        raise AssertionError(f"{keys}: {[await self.decided(k) for k in keys]}")

    async def decided(self, key: str) -> Any:
        """Its decision on the newest candle, or None."""
        d = gold_hfm_decisions.c
        async with self.db.connect() as conn:
            bar = await conn.scalar(
                text("SELECT max(open_time) FROM bars WHERE timeframe='15m' AND is_complete")
            )
            return (
                await conn.execute(
                    select(gold_hfm_decisions).where(
                        d.mandate_id == self.runs[key].id, d.bar == bar
                    )
                )
            ).first()

    async def intents(self, key: str) -> list[Any]:
        i = trade_intents.c
        async with self.db.connect() as conn:
            return list(
                await conn.execute(
                    select(trade_intents)
                    .where(i.account_id == self.runs[key].account_id)
                    .order_by(i.created_at, i.id)
                )
            )

    async def orders(self) -> list[Any]:
        """Every order a robot handed to a bridge, in the order they were."""
        b = bridge_commands.c
        async with self.db.connect() as conn:
            rows = await conn.execute(
                select(bridge_commands).where(b.kind == "SUBMIT").order_by(b.id)
            )
            return [r for r in rows if r.id not in self.opened]

    async def booked(self) -> None:
        for _ in range(4):
            await self.h.env.svc.execution.run_cycle()

    async def said(self) -> list[str]:
        async with self.db.connect() as conn:
            rows = await conn.execute(
                select(notifications.c.payload).where(notifications.c.channel == "PORTAL")
            )
        return [str(r.payload.get("text", "")) for r in rows]

    async def set(self, key: str, status: str, why: str) -> None:
        async with self.db.transaction() as conn:
            await controls.set_status(
                conn,
                self.runs[key].id,
                status,
                why,
                now=self.h.env.clock.now(),
                actor=controls.ACTOR,
            )

    async def end(self, key: str) -> None:
        async with self.db.transaction() as conn:
            await mandates.end(
                conn,
                mandate_id=self.runs[key].id,
                status="REVOKED",
                by=controls.ACTOR,
                reason="switched off",
                now=self.h.env.clock.now(),
            )


@pytest.fixture
async def four(
    settings: Settings, worker_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Any]:
    """The world made by a test: which robots run, and C's and D's money."""
    async with contextlib.AsyncExitStack() as stack:

        async def make(robots: str = "ACD", c: str = "10000", d: str = "10000") -> Four:
            more = {
                BRIDGE_EXNESS_4: _exness(44_440_004, D(c)),
                BRIDGE_EXNESS_5: _exness(55_550_005, D(d)),
            }
            h, emus, adapters, w = await _exness_world(settings, worker_db, more=more)
            two = _exness(22_220_002, D(10_000))
            two.now_ms = emus[BRIDGE_EXNESS_1].now_ms
            emus[BRIDGE_EXNESS_2] = two
            monkeypatch.setattr(gold_jobs, "CHECKS", 1)
            monkeypatch.setattr(gold_jobs, "HAND_OVER", 0.0)
            monkeypatch.setattr(gold_jobs, "A_FIRST", 0.4)
            registry = Registry()
            gold_jobs.register(registry, h.ctx)
            _, silent = await stack.enter_async_context(_terminals(h, emus, tmp_path))
            f = Four(
                h, worker_db, w, emus, silent, adapters, handler=registry.handlers["gold.sim_tick"]
            )
            if "A" in robots:
                a = await _start(h, robot_setup.ROBOT_A, adapters[BRIDGE_EXNESS_2], settings)
                f.runs["A"] = await learning_run(h, settings, a)
            for key in robots.replace("A", "").replace("B", ""):
                f.runs[key] = await start_cd(h, settings, adapters, key)
            if "B" in robots:
                f.runs["B"] = await _start(
                    h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings
                )
            f.opened = {o.id for o in await f.orders()}
            return f

        yield make


@pytest.mark.parametrize(
    ("hours", "turn", "side"),
    [(RISING_HOURS, TURN_UP, "BUY"), (FALLING_HOURS, TURN_DOWN, "SELL")],
    ids=["BUY", "SELL"],
)
async def test_a_then_c_then_d_take_the_same_signal_each_at_its_own_size(
    four: Any, hours: Any, turn: Any, side: str
) -> None:
    f = await four()
    await f.quarter(hours, turn)
    await f.tick("A", "C", "D")
    rows = {k: await f.decided(k) for k in "ACD"}
    assert {k: (r.decision, r.action) for k, r in rows.items()} == dict.fromkeys(
        "ACD", (side, "PROPOSED")
    ), [r.reasons[-1] for r in rows.values()]
    # the same price, stop distance and candle
    assert len({(r.bar, r.bid, r.ask, r.stop_distance) for r in rows.values()}) == 1
    # A's order leaves before C decides, C's before D does: by the order they were written in
    sent = await f.orders()
    assert [o.bridge for o in sent] == [TERMINAL[k] for k in "ACD"]
    assert sent[0].id < rows["C"].id < sent[1].id < rows["D"].id < sent[2].id
    share = {"C": (D("0.02"), D(200)), "D": (D("0.10"), D(1000))}
    for key, order in zip("ACD", sent, strict=True):
        (i,) = await f.intents(key)
        assert (order.payload["side"], i.side) == (side, side)
        assert order.payload["attached_sl"] == sent[0].payload["attached_sl"]
        assert order.payload["attached_tp"] == sent[0].payload["attached_tp"]
        # handed over inside the second its decision gave it
        assert order.expires_at <= datetime.fromisoformat(i.details["decided_at"]) + timedelta(
            seconds=1
        )
        (pos,) = f.emus[TERMINAL[key]].positions.values()
        assert pos.volume * 100 == i.quantity and pos.sl is not None and pos.tp is not None
        if key in share:
            pct, cap = share[key]
            sized = i.details["share_size"]
            assert D(sized["budget"]) == min(D(10_000) * pct, cap)
            per_unit = D(sized["risk"]) / i.quantity
            assert D(sized["risk"]) <= D(sized["budget"]) < (i.quantity + 1) * per_unit + 1
            assert i.details["rule"] == PROFILE[key].key and i.details["learning"] is True
            assert PROFILE[key].label in i.plain_summary and "Robot A" not in i.plain_summary
    assert not f.emus[BRIDGE_EXNESS_1].positions
    # the same candle is never decided, or traded, twice
    for _ in range(3):
        await f.handler(f.h.ctx, {})
    assert len(await f.orders()) == 3


async def test_c_and_d_hold_one_trade_and_close_it_after_24_hours(
    four: Any, settings: Settings
) -> None:
    f = await four("CD")
    await f.quarter()
    await f.tick("C", "D")
    await f.booked()
    await f.quarter()
    await f.tick("C", "D")
    for key in "CD":
        row = await f.decided(key)
        assert row.action == "WAIT"
        assert f"{PROFILE[key].label} holds one trade at a time" in row.reasons[-1]
    await f.set("C", controls.PAUSED, "paused by the owner")  # its exit still runs
    await _later(f.h, f.emus, 24 * 3600)
    await f.quarter()
    await f.tick("C", "D")
    await f.booked()
    for key in "CD":
        assert (await f.decided(key)).action == "EXIT"
        assert not f.emus[TERMINAL[key]].positions
        # and the bot says that it was its rule that closed it
        told = await said(f.db, f.h.env.clock, settings, "lasttrade", key)
        assert "Why it ended: it was still open after 24 hours, so the robot closed it" in told


async def test_a_paused_stopped_off_or_failing_leaves_c_and_d_trading(
    four: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = await four()

    async def cd_trade(name: str) -> None:
        before = len(await f.orders())
        await f.tick("C", "D")
        for key in "CD":
            row = await f.decided(key)
            assert row.action == "PROPOSED", (name, key, row.reasons[-1])
        mine = [o.bridge for o in (await f.orders())[before:]]
        assert mine == [BRIDGE_EXNESS_4, BRIDGE_EXNESS_5], name
        await f.booked()
        for e in f.emus.values():
            e.move("XAUUSD", "4160.00", "4160.30")  # their targets
            e.now_ms -= 1000
        await _later(f.h, f.emus, 2)
        await f.booked()
        for e in f.emus.values():
            assert not e.positions
            e.move("XAUUSD", "4100.10", "4100.40")
            e.now_ms -= 1000

    await f.set("A", controls.PAUSED, "paused by the owner")
    await f.quarter()
    await cd_trade("A paused")
    await f.set("A", controls.LOSS_LIMIT, "its own stop for good")
    await f.quarter()
    await cd_trade("A stopped for good")
    with monkeypatch.context() as patch:
        await f.set("A", controls.RUNNING, "resumed")

        async def broken(*_: Any) -> list[str]:
            raise RuntimeError("Robot A's step raised")

        patch.setattr(gold_jobs.trend_test, "decide", broken)
        await f.quarter()
        await cd_trade("A failing")  # after A_FIRST: it cannot decide, and holds nothing back
        assert await f.decided("A") is None
    await f.end("A")
    await f.quarter()
    await cd_trade("A off")


async def test_c_paused_or_failing_leaves_a_and_d_trading(
    four: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = await four()
    await f.set("C", controls.PAUSED, "paused by the owner")
    real = trend_cd_step.decide

    async def broken(db: Any, d: Any, now: Any) -> Any:
        if d.p is trend_cd.ROBOT_C:
            raise RuntimeError("Robot C's step raised")
        return await real(db, d, now)

    await f.quarter()
    await f.tick("A", "C", "D")
    assert [o.bridge for o in await f.orders()] == [BRIDGE_EXNESS_2, BRIDGE_EXNESS_5]
    assert "paused" in (await f.decided("C")).reasons[-1]
    await f.end("A")
    await f.end("D")
    monkeypatch.setattr(trend_cd_step, "decide", broken)
    await f.quarter()
    for _ in range(3):  # C raises each time: the loop goes on
        await f.handler(f.h.ctx, {})
    assert await f.decided("C") is None and len(await f.orders()) == 2


async def test_a_candle_seen_after_robot_a_s_check_waits_for_robot_a(four: Any) -> None:
    f = await four()
    await f.quarter()
    await gold_jobs.cd_now(f.h.ctx, 1.0, None)  # the candle came between A's check and C's
    assert await f.decided("C") is None and await f.decided("D") is None
    await f.tick("A", "C", "D")
    assert [o.bridge for o in await f.orders()] == [TERMINAL[k] for k in "ACD"]


async def test_c_and_d_wait_while_another_run_s_step_is_under_way(four: Any) -> None:
    f = await four("CD")
    await f.quarter()
    f.h.ctx.services[gold_jobs.ROBOT_STEPS] = {99.0: gold_jobs.time.monotonic() + 60}
    await gold_jobs.cd_now(f.h.ctx, 1.0, None)
    assert await f.decided("C") is None
    f.h.ctx.services[gold_jobs.ROBOT_STEPS] = {99.0: gold_jobs.time.monotonic() - 60}  # stuck
    await f.tick("C", "D")


async def test_robot_b_decides_a_new_candle_before_c_does(four: Any) -> None:
    """The 1-minute candle completes after Robot B's check of this round: B still goes first."""
    f = await four("BCD")
    await f.quarter()
    await _setup(f.w)  # Robot B's own candles; the 15-minute ones carry no signal for C and D
    b = f.runs["B"]
    await gold_jobs.cd_now(f.h.ctx, 1.0, None)
    async with f.db.connect() as conn:
        rows = list(
            await conn.execute(select(gold_hfm_decisions).order_by(gold_hfm_decisions.c.id))
        )
    assert [r.mandate_id for r in rows] == [b.id, f.runs["C"].id, f.runs["D"].id]
    assert rows[0].action == "PROPOSED"


async def test_c_sends_only_its_own_order(four: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    f = await four("AC")

    async def not_sent(*_: Any, **__: Any) -> list[Any]:
        return []

    monkeypatch.setattr(f.h.env.svc.execution, "execute_approved", not_sent)
    await f.quarter()
    await f.tick("A", "C")
    (a,), (c,) = await f.intents("A"), await f.intents("C")
    assert a.status == "APPROVED" and c.status != "APPROVED"
    assert [o.bridge for o in await f.orders()] == [BRIDGE_EXNESS_4]


async def test_an_order_past_its_second_is_never_handed_out(
    four: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = await four("CD")
    real = f.h.env.svc.execution.execute_intent

    async def late(intent_id: Any) -> Any:
        f.h.env.clock.advance(seconds=1.2)
        return await real(intent_id)

    monkeypatch.setattr(f.h.env.svc.execution, "execute_intent", late)
    await f.quarter()
    await f.tick("C", "D")
    await f.booked()
    for key in "CD":
        assert (await f.decided(key)).action == "PROPOSED"
        assert not f.emus[TERMINAL[key]].positions
    assert await f.orders() == []


async def test_an_order_left_by_a_restart_is_not_sent_late(
    four: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker dies between C's decision and its sending; the trading cycle finds the entry."""
    f = await four("C")

    async def dies(_intent: Any) -> None:
        raise RuntimeError("the worker stopped here")

    with monkeypatch.context() as patch:
        patch.setattr(f.h.env.svc.execution, "execute_intent", dies)
        await f.quarter()
        await f.tick("C")
    await _later(f.h, f.emus, 3)
    await f.booked()
    await f.handler(f.h.ctx, {})
    assert await f.orders() == [] and not f.emus[BRIDGE_EXNESS_4].positions
    assert len(await f.intents("C")) == 1


async def test_its_own_terminals_price_is_kept_beside_and_never_shared(four: Any) -> None:
    f = await four("AC")
    f.emus[BRIDGE_EXNESS_4].move("XAUUSD", "4100.05", "4100.35")
    f.emus[BRIDGE_EXNESS_4].now_ms -= 1000
    await f.quarter()
    await f.tick("A", "C")
    (i,) = await f.intents("C")
    assert i.details["own_price"] == {
        "bridge": BRIDGE_EXNESS_4,
        "bid": "4100.05",
        "ask": "4100.35",
    }
    async with f.db.connect() as conn:
        bids = set((await conn.execute(text("SELECT bid FROM quotes"))).scalars())
    assert D("4100.05") not in bids


async def test_a_silent_terminal_of_its_own_or_of_robot_a(four: Any) -> None:
    f = await four()
    f.silent.add(BRIDGE_EXNESS_4)
    await f.quarter()
    await f.tick("A", "C", "D")
    row = await f.decided("C")
    assert row.action == "WAIT" and "terminal 4" in row.reasons[-1]
    assert [o.bridge for o in await f.orders()] == [BRIDGE_EXNESS_2, BRIDGE_EXNESS_5]
    await f.end("D")
    f.silent.clear()
    f.silent.add(BRIDGE_EXNESS_2)  # Robot A's: C goes on at the market's own price
    await f.quarter()
    await f.tick("C")
    assert (await f.decided("C")).action == "PROPOSED", (await f.decided("C")).reasons[-1]


async def test_a_candle_that_closed_before_its_start_is_not_traded(four: Any) -> None:
    f = await four("A")
    await f.quarter()
    f.runs["C"] = await start_cd(f.h, f.h.ctx.settings, f.adapters, "C")
    await f.tick("C")
    row = await f.decided("C")
    assert (row.decision, row.action, row.bid, row.ounces) == ("WAIT", "WAIT", None, None)
    assert "closed before its START" in row.reasons[-1]
    await f.quarter()
    await f.tick("C")
    assert (await f.decided("C")).action == "PROPOSED"


@pytest.mark.parametrize(("key", "best"), [("C", "20000.02"), ("D", "50000.05")])
async def test_each_stops_for_good_at_its_own_share_below_its_best(
    four: Any, key: str, best: str
) -> None:
    f = await four(key)
    m = f.runs[key]

    async def at_best(equity: D) -> None:
        async with f.db.transaction() as conn:
            await conn.execute(
                equity_snapshots.insert().values(
                    id=uuid7(),
                    account_id=m.account_id,
                    taken_at=f.h.env.clock.now(),
                    equity=equity,
                    cash=equity,
                    positions_value=D(0),
                    price_label="DELAYED",
                    is_simulated=False,
                )
            )

    await _later(f.h, f.emus, 60)
    line = D(100) - PROFILE[key].stop_pct
    await at_best(D(10_000) * 100 / line - D("0.10"))  # a hair above its line, far below A's 30 %
    async with f.db.connect() as conn:
        account = await get_account(conn, account_id=m.account_id)
        st = await trend_cd.standing(conn, PROFILE[key], account, m, f.h.env.clock.now())
    assert st.breach is None and st.stop_line is not None and st.stop_line <= D(10_000)
    await at_best(D(best))
    await f.quarter()
    await f.tick(key)
    row = await f.decided(key)
    assert row.action == "WAIT" and row.reasons[-1].startswith("WAIT — stopped for good")
    assert f"stops for good {PROFILE[key].stop_pct} % below its best" in row.reasons[-1]
    async with f.db.connect() as conn:
        ctl = await controls.get(conn, m.id)
    assert ctl is not None and ctl.status == controls.LOSS_LIMIT
    await f.quarter()
    await f.tick(key)
    assert await f.orders() == []


async def test_its_day_ends_at_its_share_and_starts_again_at_midnight(four: Any) -> None:
    """C: a full loss on three trades of 2 % would pass 6 %: its day ends before."""
    f = await four("C")
    took = 0
    for _ in range(4):
        await f.quarter()
        await f.tick("C")
        row = await f.decided("C")
        if row.action != "PROPOSED":
            break
        took += 1
        await f.booked()
        for e in f.emus.values():
            e.move("XAUUSD", "4080.00", "4080.30")  # through its stop
            e.now_ms -= 1000
        await _later(f.h, f.emus, 2)
        await f.booked()
        for e in f.emus.values():
            e.move("XAUUSD", "4100.10", "4100.40")
            e.now_ms -= 1000
    assert row.action == "WAIT" and "daily limit" in row.reasons[-1], row.reasons
    assert 1 <= took <= 3
    lost = D(10_000) - f.emus[BRIDGE_EXNESS_4].balance
    assert D(0) < lost
    clock = f.h.env.clock
    now = clock.now()
    tomorrow = now.replace(hour=14, minute=0, second=0) + timedelta(days=1)
    await _later(f.h, f.emus, int((tomorrow - now).total_seconds()))
    await f.quarter()
    await f.tick("C")
    assert (await f.decided("C")).action == "PROPOSED", (await f.decided("C")).reasons[-1]


async def test_ten_losses_in_a_row_lock_it_in_words_told_once(
    four: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = await four("C")
    real = context_builder.loss_history

    async def ten(*args: Any, **kwargs: Any) -> Any:
        hwm, _ = await real(*args, **kwargs)
        return hwm, 10

    monkeypatch.setattr(context_builder, "loss_history", ten)
    for _ in range(2):
        await f.quarter()
        await f.tick("C")
        row = await f.decided("C")
        assert row.action == "WAIT"
        assert "the account is locked: 10 losing trades in a row" in row.reasons[-1]
    assert sum("the account is locked" in s for s in await f.said()) == 1
    assert await f.intents("C") == []


async def test_a_news_window_holds_all_three_and_one_that_opens_later_stops_the_order(
    four: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = await four()
    with monkeypatch.context() as patch:
        patch.setattr(news, "window_at", lambda _now: news.RELEASES[0])
        await f.quarter()
        await f.tick("A", "C", "D")
        for key in "ACD":
            row = await f.decided(key)
            assert (row.decision, row.action) == ("BUY", "WAIT")
            assert row.reasons[-1].startswith("WAIT — news window")
    await f.end("A")
    await f.end("D")
    real = f.h.env.svc.execution.execute_intent
    with monkeypatch.context() as patch:

        async def then_news(intent_id: Any) -> Any:
            patch.setattr(news, "window_at", lambda _now: news.RELEASES[0])
            return await real(intent_id)

        patch.setattr(f.h.env.svc.execution, "execute_intent", then_news)
        await f.quarter()
        await f.tick("C")
        assert (await f.decided("C")).action == "PROPOSED"
    assert await f.orders() == []


async def test_a_run_on_any_account_but_its_own_demo_trades_nothing(four: Any) -> None:
    """The last guard: the grant never makes such a run, and if one stood there it only waits."""
    f = await four("C")
    now = await f.quarter()
    (item,) = await trend_cd_step.due(f.db, now)
    wrong = trend_cd_step.Due(trend_cd.ROBOT_D, item.mandate, item.bar, False)
    decided = await trend_cd_step.decide(f.db, wrong, now)
    assert decided is not None and (decided.action, decided.intent_id) == ("WAIT", None)
    row = await f.decided("C")
    assert "this is not Robot D's own demo" in row.reasons[-1] and row.bid is None
    assert await f.intents("C") == []


async def test_too_little_money_for_one_step_is_a_wait_never_rounded_up(four: Any) -> None:
    f = await four("C", c="200")  # 2 % of 200 is 4 USD: less than one ounce loses at its stop
    await f.quarter()
    await f.tick("C")
    row = await f.decided("C")
    assert row.action == "WAIT" and "Robot C's smallest trade" in row.reasons[-1]
    assert await f.intents("C") == []


async def test_with_nothing_due_it_reads_no_candles(four: Any) -> None:
    f = await four("A")
    seen: list[str] = []
    lane = f.db.lane
    assert lane is not None

    def statement(_c: Any, _k: Any, sql: str, *_: Any) -> None:
        seen.append(sql)

    event.listen(lane.sync_engine, "before_cursor_execute", statement)
    try:
        with f.db.own_lane():
            assert await trend_cd_step.due(f.db, f.h.env.clock.now()) == []
    finally:
        event.remove(lane.sync_engine, "before_cursor_execute", statement)
    assert len(seen) == 1 and "trading_mandates" in seen[0]


async def test_robot_d_s_second_starts_at_its_own_decision(
    four: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C's step takes 1.5 s, as on production: D's decision is timed after it, and still leaves."""
    f = await four("CD")
    real = f.h.env.svc.execution.execute_intent

    async def slow(intent_id: Any) -> Any:
        done = await real(intent_id)
        f.h.env.clock.advance(seconds=1.5)
        return done

    monkeypatch.setattr(f.h.env.svc.execution, "execute_intent", slow)
    await f.quarter()
    await f.tick("C", "D")
    (c,), (d,) = await f.intents("C"), await f.intents("D")
    at = [datetime.fromisoformat(i.details["decided_at"]) for i in (c, d)]
    assert at[1] - at[0] >= timedelta(seconds=1.5)
    assert [o.bridge for o in await f.orders()] == [BRIDGE_EXNESS_4, BRIDGE_EXNESS_5]


async def test_robot_b_decides_a_candle_that_completes_during_c_s_step_before_d(
    four: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = await four("BCD")
    await f.quarter()
    real = gold_jobs._cd_step

    async def then_a_candle(ctx: Any, d: Any) -> None:
        await real(ctx, d)
        if d.p is trend_cd.ROBOT_C:
            await f.w.candles("1m", [4100.0] * 240, 0.3)

    monkeypatch.setattr(gold_jobs, "_cd_step", then_a_candle)
    seen = await gold_jobs._newest(f.h.ctx)
    await gold_jobs.cd_now(f.h.ctx, 1.0, seen)
    async with f.db.connect() as conn:
        rows = await conn.execute(
            select(gold_hfm_decisions.c.mandate_id).order_by(gold_hfm_decisions.c.id)
        )
    assert [r.mandate_id for r in rows] == [f.runs[k].id for k in "CBD"]


async def test_its_stop_for_good_is_latched_even_without_a_price(
    four: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = await four("C")
    await _later(f.h, f.emus, 60)
    async with f.db.transaction() as conn:
        await conn.execute(
            equity_snapshots.insert().values(
                id=uuid7(),
                account_id=f.runs["C"].account_id,
                taken_at=f.h.env.clock.now(),
                equity=D(21_000),
                cash=D(21_000),
                positions_value=D(0),
                price_label="DELAYED",
                is_simulated=False,
            )
        )

    async def none(*_: Any) -> None:
        return None

    monkeypatch.setattr(trend_cd_step, "price_of", none)
    await f.quarter()
    await f.handler(f.h.ctx, {})
    async with f.db.connect() as conn:
        ctl = await controls.get(conn, f.runs["C"].id)
    assert ctl is not None and ctl.status == controls.LOSS_LIMIT
    assert await f.decided("C") is None


async def test_the_fast_path_s_words_for_robot_a_are_as_before_and_c_s_name_its_terminal(
    four: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``trend_test.lane_problem`` was given a terminal's name (S151e): Robot A's words stay."""
    f = await four("AC")
    async with f.db.connect() as conn:
        a = await get_account(conn, account_id=f.runs["A"].account_id)
        c = await get_account(conn, account_id=f.runs["C"].account_id)
    f.silent.update(f.emus)  # their loops write nothing from here on
    await asyncio.sleep(0.3)
    now = f.h.env.clock.now()

    async def words(version: int | None = None) -> tuple[Any, Any]:
        with monkeypatch.context() as patch:
            if version is not None:
                patch.setattr(trend_test, "bridge_version", lambda _r: version)
            async with f.db.connect() as conn:
                return (
                    await trend_test.lane_problem(conn, a, now),
                    await trend_test.lane_problem(conn, c, now, terminal="terminal 4"),
                )

    async def lanes(**values: Any) -> None:
        async with f.db.transaction() as conn:
            await conn.execute(update(bridge_fast).values(**values))

    await lanes(received_at=now, info={"rtt_ms": 20})
    assert await words() == (None, None)
    assert await words(7) == tuple(
        f"the bridge of terminal {n} is version 7; the fast path needs 8" for n in (2, 4)
    )
    await lanes(info={"rtt_ms": 900})
    assert await words() == tuple(
        f"the way to terminal {n} is slow (a round trip of 900 ms)" for n in (2, 4)
    )
    await lanes(received_at=now - timedelta(seconds=4), info={"rtt_ms": 20})
    assert await words() == tuple(
        f"the fast path of terminal {n} was last heard 4.0 s ago" for n in (2, 4)
    )
    async with f.db.transaction() as conn:
        await conn.execute(delete(bridge_fast))
    assert await words() == tuple(
        f"the fast path of terminal {n} has not connected yet" for n in (2, 4)
    )
