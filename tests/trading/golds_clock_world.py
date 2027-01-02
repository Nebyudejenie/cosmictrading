"""GC-2: Robot B's own Exness demo on terminal 1 with Gold's Clock running there, for its tests: the
robots' real loop, the real bridge program, emulated MT5 terminals, and made-up hours of gold for the
70 trading days before (no market data: each day's range is ``AVERAGE``, so its stop is too)."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from cosmic.core.config import Settings
from cosmic.core.ids import uuid7
from cosmic.db.engine import Database
from cosmic.db.schema import notifications
from cosmic.db.schema_execution import trade_intents
from cosmic.db.schema_gold import gold_hfm_decisions
from cosmic.db.schema_market import bars, fetch_runs, instruments, sources
from cosmic.db.schema_trading import bridge_commands
from cosmic.gold import controls, robot_setup, trend_cd_start
from cosmic.gold import jobs as gold_jobs
from cosmic.market import gold_holidays, hfm_candles
from cosmic.trading import mandates
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_1, BRIDGE_EXNESS_2
from cosmic.worker.registry import Registry
from tests.helpers import principal_for
from tests.mt5_emulator import MT5Emulator
from tests.trading.test_hfm import Hfm, paxg
from tests.trading.test_robots_on_exness import _exness, _exness_world, _reported, _terminals

SPEC = robot_setup.ROBOT_B_CLOCK
NEW_YORK = gold_holidays.NEW_YORK
FIRST_DAY = date(2026, 7, 6)  # of the made-up hours; the world begins on 14 October, 10:00 there
MONEY = D(50_000)
AVERAGE = D(90)
BID, ASK = D("4100.00"), D("4100.30")
STOP, TARGET = D("4010.00"), D("4280.00")  # one average day below the bid, two above it
OUNCES = D(2)  # 250 USD of 50,000 is 2.76 ounces at 90.60 each
HOUR = timedelta(hours=1)


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def _hours(first: date, to: datetime, ranges: dict[date, D]) -> list[tuple[date, datetime, D, D]]:
    """[trading day, start, high, low] of each of gold's whole hours up to ``to``, by its
    calendar."""
    out = []
    day = first
    while True:
        start = datetime.combine(day - timedelta(days=1), time(18), NEW_YORK).astimezone(UTC)
        if start + HOUR > to:
            return out
        if gold_holidays.trades_on(day):
            end = datetime.combine(day, time(17), NEW_YORK).astimezone(UTC)
            half = ranges.get(day, AVERAGE) / 2  # the day's range is its first hour's
            while start < end and start + HOUR <= to:
                out.append((day, start, BID + half, BID - half))
                half = D(0)
                start += HOUR
        day += timedelta(days=1)


@dataclass
class ClockWorld:
    h: Hfm
    db: Database
    settings: Settings
    emus: dict[str, MT5Emulator]
    silent: set[str]
    adapters: dict[str, Any]
    handler: Any
    run: mandates.Mandate | None = None
    before: set[Any] = field(default_factory=set)  # the safety check's own orders
    shut: bool = False  # gold is closed: the terminals show their last price
    missing: set[date] = field(default_factory=set)  # trading days whose hours are not stored
    ranges: dict[date, D] = field(default_factory=dict)  # of a trading day, when not ``AVERAGE``
    stored_to: date = FIRST_DAY

    @property
    def emu(self) -> MT5Emulator:
        return self.emus[BRIDGE_EXNESS_1]

    @property
    def now(self) -> datetime:
        return self.h.env.clock.now()

    async def store(self) -> None:
        """Gold's hours up to now, as the market data's job stores them."""
        now = self.now
        new = [x for x in _hours(self.stored_to, now, self.ranges) if x[0] not in self.missing]
        self.stored_to = now.date() - timedelta(days=4)
        if not new:
            return
        async with self.db.transaction() as conn:
            gold = await conn.scalar(
                select(instruments.c.id).where(
                    instruments.c.canonical_key == hfm_candles.FEED.instrument
                )
            )
            source = await conn.scalar(
                select(sources.c.id).where(sources.c.key == hfm_candles.FEED.source)
            )
            run = uuid7()
            await conn.execute(
                fetch_runs.insert().values(
                    id=run,
                    source_id=source,
                    kind="t",
                    started_at=now,
                    finished_at=now,
                    status="SUCCESS",
                )
            )
            q = pg_insert(bars)
            q = q.on_conflict_do_update(
                index_elements=["instrument_id", "source_id", "timeframe", "open_time"],
                set_={  # the robots' own candle job may have stored the hour from the terminal
                    "open": q.excluded.open,
                    "high": q.excluded.high,
                    "low": q.excluded.low,
                    "close": q.excluded.close,
                    "is_complete": True,
                },
            )
            await conn.execute(
                q,
                [
                    {
                        "instrument_id": gold,
                        "source_id": source,
                        "timeframe": "1h",
                        "open_time": start,
                        "open": BID,
                        "high": high,
                        "low": low,
                        "close": BID,
                        "volume": D(1),
                        "is_complete": True,
                        "fetch_run_id": run,
                        "ingested_at": now,
                        "updated_at": now,
                    }
                    for _, start, high, low in new
                ],
            )

    async def reported(self) -> None:
        for name, e in self.emus.items():
            if name not in self.silent:
                await _reported(e)

    async def go(self, to: str | datetime) -> None:
        """To that moment (UTC): the terminals' clocks with it, gold's hours stored, the reference
        price fresh, the accounts checked against their broker."""
        at = utc(to) if isinstance(to, str) else to
        seconds = (at - self.now).total_seconds()
        assert seconds >= 0, (at, self.now)
        self.h.env.clock.advance(seconds=seconds)
        for e in self.emus.values():
            if not self.shut:
                e.now_ms = int(at.timestamp() * 1000)
        if seconds >= 3600 or self.stored_to == FIRST_DAY:
            await self.store()
        await self.reported()
        if not self.shut:
            await paxg(self.db, self.h.env.clock, "4100.10", "4100.40")
        if self.run is not None and BRIDGE_EXNESS_1 not in self.silent and seconds > 1:
            await self.checked()

    async def checked(self) -> None:
        """Its demo's books compared with its broker's, as every 5 minutes."""
        async with self.db.connect() as conn:
            own = await robot_setup.own_account(conn, SPEC)
        assert own is not None
        await self.h.env.svc.reconciler.reconcile(own, trigger="test")

    async def tick(self, times: int = 1) -> None:
        """The robots' loop, one second's pass each."""
        for _ in range(times):
            await self.handler(self.h.ctx, {})

    async def look(self, to: str | datetime) -> None:
        await self.go(to)
        await self.tick()

    async def minute(self, start: str | datetime) -> None:
        """Every look of this minute, and what each did booked."""
        at = utc(start) if isinstance(start, str) else start
        for second in (5, 20, 35, 50):
            await self.look(at + timedelta(seconds=second))
            await self.booked()

    async def booked(self) -> None:
        for _ in range(4):
            await self.h.env.svc.execution.run_cycle()

    def price(self, bid: str, ask: str) -> None:
        """The market moves, without time: stops and targets it reaches are the broker's work."""
        for e in self.emus.values():
            e.move("XAUUSD", bid, ask)
            e.now_ms -= 1000

    async def rows(self, run: mandates.Mandate | None = None) -> list[Any]:
        of = run or self.run
        assert of is not None
        d = gold_hfm_decisions.c
        async with self.db.connect() as conn:
            q = select(gold_hfm_decisions).where(d.mandate_id == of.id).order_by(d.bar)
            return list(await conn.execute(q))

    async def acts(self) -> list[tuple[str, str, str]]:
        """[look, decision, action] of each row."""
        return [(f"{r.bar:%d %H:%M:%S}", r.decision, r.action) for r in await self.rows()]

    async def intents(self) -> list[Any]:
        assert self.run is not None
        i = trade_intents.c
        async with self.db.connect() as conn:
            return list(
                await conn.execute(
                    select(trade_intents)
                    .where(i.account_id == self.run.account_id)
                    .order_by(i.created_at, i.id)
                )
            )

    async def orders(self) -> list[Any]:
        """Every buy and every close handed to a bridge, in the order they were; not the stop, which
        goes with its entry and is confirmed by a command of its own once that has filled."""
        b = bridge_commands.c
        async with self.db.connect() as conn:
            rows = await conn.execute(
                select(bridge_commands)
                .where(b.kind == "SUBMIT", b.payload["purpose"].astext != "STOP_LOSS")
                .order_by(b.id)
            )
            return [r for r in rows if r.id not in self.before]

    async def said(self, words: str = "") -> list[str]:
        async with self.db.connect() as conn:
            rows = await conn.execute(
                select(notifications.c.payload)
                .where(notifications.c.channel == "PORTAL")
                .order_by(notifications.c.created_at, notifications.c.id)
            )
        return [t for r in rows if words in (t := str(r.payload.get("text", "")))]

    async def set(self, status: str, why: str) -> None:
        assert self.run is not None
        async with self.db.transaction() as conn:
            await controls.set_status(
                conn, self.run.id, status, why, now=self.now, actor=controls.ACTOR
            )

    async def setup(self, spec: robot_setup.Spec = SPEC) -> str | None:
        """One minute's setup step of Robot B's own demo."""
        return await robot_setup.tick(
            self.db, self.h.env.clock, self.settings, self.adapters[SPEC.bridge], spec
        )

    async def refusal(self) -> str | None:
        async with self.db.connect() as conn:
            return await trend_cd_start.refusal(conn, self.now, SPEC)

    async def start(self) -> mandates.Mandate:
        """The owner's START, its code checked by the page."""
        async with self.db.transaction() as conn:
            granted = await trend_cd_start.start(
                conn,
                spec=SPEC,
                principal=principal_for(self.h.env.owner, self.h.env.clock),
                now=self.now,
                settings=self.settings,
                clock=self.h.env.clock,
            )
        async with self.db.connect() as conn:
            self.run = await mandates.get_mandate(conn, granted)
        await self.checked()
        return self.run


@pytest.fixture
async def clock_world(
    settings: Settings,
    worker_db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    golds_clock: None,
) -> AsyncIterator[Any]:
    """Wednesday 14 October 2026, 10:00:10 New York: its demo is open. ``start`` False: its START
    is the test's. ``old``: before the release, its demo opened by its 1-minute rule (100 USD)."""
    async with contextlib.AsyncExitStack() as stack:

        async def make(*, money: D = MONEY, start: bool = True, old: bool = False) -> ClockWorld:
            more = {BRIDGE_EXNESS_1: _exness(11_110_001, money)}
            h, emus, adapters, _ = await _exness_world(settings, worker_db, more=more)
            monkeypatch.setattr(gold_jobs, "CHECKS", 1)
            monkeypatch.setattr(gold_jobs, "HAND_OVER", 0.0)
            registry = Registry()
            gold_jobs.register(registry, h.ctx)
            _, silent = await stack.enter_async_context(_terminals(h, emus, tmp_path))
            handler = registry.handlers["gold.sim_tick"]
            f = ClockWorld(h, worker_db, settings, emus, silent, adapters, handler)
            await f.go(f.now + timedelta(seconds=10))
            if old:
                with monkeypatch.context() as patch:
                    patch.setattr(mandates, "ENDED_RULES", frozenset())
                    opened = await f.setup(robot_setup.ROBOT_B)
            else:
                opened = await f.setup()
            assert opened == "account opened", opened
            f.before = {o.id for o in await f.orders()}
            if start:
                await f.start()
            return f

        yield make


__all__ = ["BRIDGE_EXNESS_1", "BRIDGE_EXNESS_2", "ClockWorld", "clock_world", "utc"]
