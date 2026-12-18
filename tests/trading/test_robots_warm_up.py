"""S141g: what the warm-up (``gold.warm``) leaves behind for a robot's first order after a restart,
and what it does when a part of it fails. Robot B's first order is held by its own speed gate
(``test_robot_b_speed.py``); Robot A's is here, on production's own path for it: its Exness demo,
its step as the worker runs it (``gold_jobs.test_now``)."""

from __future__ import annotations

import asyncio
import time
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
import structlog
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import DBAPIError

from cosmic.core.config import Settings
from cosmic.db.engine import LANE_CONNECTIONS, Database
from cosmic.db.schema_execution import approval_packets, trade_intents
from cosmic.gold import hfm_demo, robot_setup, warm
from cosmic.gold import jobs as gold_jobs
from cosmic.gold.home import of as home_of
from tests.trading.conftest import LaneWatch
from tests.trading.test_hfm import paxg
from tests.trading.test_robots_on_exness import (
    BRIDGE_EXNESS_1,
    BRIDGE_EXNESS_2,
    RISING_HOURS,
    TURN_UP,
    _exness_world,
    _later,
    _start,
    _terminals,
)

# as production ships: Binance paused, Exness's market, HFM's code dormant
pytestmark = [
    pytest.mark.keeps_binance_paused,
    pytest.mark.exness_market,
    pytest.mark.hfm_dormant,
]

# Of Robot A's statements up to its hand-off, the ones their connection has not prepared yet, at
# most, in its first order after a restart and the warm-up, whether it has had orders or none yet
# (24 as shipped in both, its writes first of all; 79 without the warm-up, and 45 for its first
# order ever with the warm-up of cfed93e, which asked nothing about an order before there was one).
UNPREPARED = 28
QUARTER = timedelta(minutes=15)


@dataclass
class Step:
    statements: int = 0
    unprepared: int = 0
    off_lane: int = 0
    handed: bool = False


async def test_robot_a_s_first_order_after_a_restart_finds_its_reads_prepared(
    settings: Settings, worker_db: Database, tmp_path: Path
) -> None:
    db, lane = worker_db, LaneWatch(worker_db)
    h, emus, adapters, w = await _exness_world(settings, db)
    t2 = emus[BRIDGE_EXNESS_2]
    mine: ContextVar[Step | None] = ContextVar("robot_a", default=None)

    def statement(conn: Any, _cursor: Any, sql: str, *_: Any) -> None:
        step = mine.get()
        if step is None or step.handed:
            return
        step.statements += 1
        step.off_lane += lane.off_lane(conn)
        step.unprepared += lane.unprepared(conn, sql)
        step.handed = sql.lstrip().upper().startswith("INSERT INTO BRIDGE_COMMANDS")

    def exness_moves(bid: D, ask: D) -> None:
        t2.move("XAUUSD", str(bid), str(ask))
        t2.now_ms -= 1000  # its clock stays with the server's (``move`` adds a second)

    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_A, adapters[BRIDGE_EXNESS_2], settings)

        async def a_signal(outcome: str) -> Step:
            """A BUY signal on a new 15-minute candle: Robot A's own step in the worker."""
            await w.candles("1h", RISING_HOURS, 3.0)
            await w.candles("15m", TURN_UP, 3.0)
            await _later(h, emus, 1)
            for _ in range(50):
                step = Step()
                token = mine.set(step)
                try:
                    decided = await gold_jobs.test_now(h.ctx, h.env.clock.now())
                finally:
                    mine.reset(token)
                if decided:
                    break
                await asyncio.sleep(0.05)
            assert decided == [f"{m.id}:{outcome}"]
            return step

        async def the_worker_kept_up() -> None:
            """What the worker's jobs do meanwhile: the reference price, the reconciliation."""
            await paxg(db, h.env.clock, "4100.10", "4100.40")
            assert (await h.env.svc.reconciler.reconcile(m.account_id, trigger="test")).passed

        for engine in (db.engine, lane.lane):
            event.listen(engine.sync_engine, "before_cursor_execute", statement)
        try:
            # No order yet, as on a new robot's account: the worker restarts and warms up, and the
            # robot's first order ever finds its reads prepared too (Qodo's review of cfed93e).
            await the_worker_kept_up()
            await lane.restarted()
            written = await lane.written()
            none_yet = await warm.warm_up(h.ctx)
            assert none_yet.ended is None and not none_yet.failed, none_yet
            assert none_yet.absent and none_yet.refused, none_yet
            assert await lane.written() == written, "the warm-up wrote something"
            assert (lane.opened, lane.closed) == (LANE_CONNECTIONS, 0)
            ever = await a_signal("PROPOSED")
            # That first trade, closed by Exness at its target.
            for _ in range(4):
                await h.env.svc.execution.run_cycle()
            (pos,) = t2.positions.values()
            assert pos.tp is not None
            exness_moves(D(pos.tp) + 1, D(pos.tp) + 2)
            await _later(h, emus, 2)
            for _ in range(4):
                await h.env.svc.execution.run_cycle()
            assert not t2.positions
            exness_moves(D("4100.10"), D("4100.40"))
            # Its newest proposal is one the risk checks refused: no packet, no order (Qodo's
            # review of PR #14: the warm-up stopped there and left the rest cold).
            await _later(h, emus, int(QUARTER.total_seconds()))
            await a_signal("REFUSED")
            async with db.connect() as conn:
                newest = await conn.scalar(
                    select(trade_intents.c.id).order_by(trade_intents.c.created_at.desc()).limit(1)
                )
                assert not await conn.scalar(
                    select(func.count())
                    .select_from(approval_packets)
                    .where(approval_packets.c.intent_id == newest)
                )
            # The worker restarts, and warms up before its first job.
            await _later(h, emus, int(QUARTER.total_seconds()))
            await the_worker_kept_up()
            await lane.restarted()
            written = await lane.written()
            warmed = await warm.warm_up(h.ctx)
            assert warmed.ended is None and not warmed.failed, warmed
            # the same reads as with no order, about its last one now
            assert (warmed.asked, warmed.refused, warmed.absent) == (
                none_yet.asked,
                none_yet.refused,
                0,
            ), (warmed, none_yet)
            assert await lane.written() == written, "the warm-up wrote something"
            assert (lane.opened, lane.closed) == (LANE_CONNECTIONS, 0)
            ready = await lane.prepared()
            assert min(ready) >= 100, ready
            first = await a_signal("PROPOSED")
        finally:
            for engine in (db.engine, lane.lane):
                event.remove(engine.sync_engine, "before_cursor_execute", statement)
    print(f"Robot A's first order ever, after a restart: {ever}")
    print(f"Robot A's first order after a restart: {first}; prepared before it: {ready}")
    for step in (ever, first):
        assert step.handed and step.statements > 100, step
        assert not step.off_lane, "a part of Robot A's step was not on its own connections"
        assert step.unprepared <= UNPREPARED, step


async def test_what_fails_in_the_warm_up_is_named_and_stops_nothing_else(
    settings: Settings, worker_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, lane = worker_db, LaneWatch(worker_db)
    h, emus, adapters, _ = await _exness_world(settings, db)
    async with _terminals(h, emus, tmp_path):
        for spec, bridge in (
            (robot_setup.ROBOT_A, BRIDGE_EXNESS_2),
            (robot_setup.ROBOT_B, BRIDGE_EXNESS_1),
        ):
            await _start(h, spec, adapters[bridge], settings)
        await lane.restarted()
        with structlog.testing.capture_logs() as logs:
            whole = await warm.warm_up(h.ctx)
        assert whole.ended is None and not whole.failed, whole
        assert [x["event"] for x in logs] == ["robots_warmed_up"]

        async def renamed(*_: Any, **__: Any) -> None:
            raise TypeError("in_flight() takes other arguments now")

        # One read of both robots raises: named, and every other one is asked.
        with monkeypatch.context() as patch, structlog.testing.capture_logs() as logs:
            patch.setattr(hfm_demo, "_in_flight", renamed)
            part = await warm.warm_up(h.ctx)
        why = "TypeError: in_flight() takes other arguments now"
        assert part.failed == {"gold_trend_buy: in flight": why, "gold_m1: in flight": why}
        assert (part.asked, part.refused, part.ended) == (whole.asked, whole.refused, None)
        (said,) = logs
        assert (said["event"], said["log_level"]) == ("robots_warm_up_incomplete", "warning")
        assert said["failed"] == part.failed

        async def writes(conn: Any, *_: Any) -> None:
            await conn.execute(text("UPDATE trading_mandates SET status = status"))

        # A read that has come to write: PostgreSQL refuses it, and it is named, not counted as
        # an expected refusal, which only a row lock is (Qodo's review of cfed93e).
        with monkeypatch.context() as patch, structlog.testing.capture_logs() as logs:
            patch.setattr(hfm_demo, "_in_flight", writes)
            wrote = await warm.warm_up(h.ctx)
        assert set(wrote.failed) == {"gold_trend_buy: in flight", "gold_m1: in flight"}
        assert all("read-only transaction" in why for why in wrote.failed.values()), wrote
        assert (wrote.asked, wrote.refused, wrote.ended) == (whole.asked, whole.refused, None)
        assert [x["event"] for x in logs] == ["robots_warm_up_incomplete"]

        def no_home(account: Any) -> Any:
            if account.alias == robot_setup.ROBOT_A.alias:
                raise LookupError("no terminal of its own")
            return home_of(account)

        # Robot A cannot be asked at all: Robot B still is.
        with monkeypatch.context() as patch:
            patch.setattr(warm, "home_of", no_home)
            b_alone = await warm.warm_up(h.ctx)
        assert b_alone.failed == {"gold_trend_buy": "LookupError: no terminal of its own"}
        assert b_alone.ended is None and 0 < b_alone.asked < whole.asked

        async def hangs(*_: Any, **__: Any) -> None:
            await asyncio.sleep(60)

        # A read that hangs: the robots start after ``AT_MOST``.
        with monkeypatch.context() as patch, structlog.testing.capture_logs() as logs:
            patch.setattr(hfm_demo, "_in_flight", hangs)
            patch.setattr(warm, "AT_MOST", timedelta(seconds=0.5))
            started = time.monotonic()
            late = await warm.warm_up(h.ctx)
        assert time.monotonic() - started < 10
        assert late.ended is not None and late.ended.startswith("TimeoutError")
        assert [x["event"] for x in logs] == ["robots_warm_up_incomplete"]

        async def away(*_: Any, **__: Any) -> None:
            raise ConnectionRefusedError("the database is away")

        with monkeypatch.context() as patch:
            patch.setattr(warm.mandates, "active_mandates", away)
            nothing = await warm.warm_up(h.ctx)
        assert nothing.ended == "ConnectionRefusedError: the database is away"
        assert (nothing.asked, nothing.rounds_ms) == (0, [])

        # After any of them the robots' connections are free, and write again.
        assert lane.lane.sync_engine.pool.checkedout() == 0  # type: ignore[attr-defined]
        with db.own_lane():
            async with db.transaction() as conn:
                assert await conn.scalar(text("SHOW transaction_read_only")) == "off"
                await conn.execute(text("UPDATE trading_mandates SET status = status"))


async def test_a_lost_connection_ends_the_warm_up(worker_db: Database) -> None:
    """Every read left would fail on it: the warm-up ends, says so, and the pool gets a new one."""
    w = warm.Warmed()
    with worker_db.own_lane():
        with pytest.raises(DBAPIError) as lost:
            async with worker_db.connect() as conn:
                pid = await conn.scalar(text("SELECT pg_backend_pid()"))
                async with worker_db.connect() as other:
                    await other.execute(text("SELECT pg_terminate_backend(:p)"), {"p": pid})
                await w.ask("one", lambda: conn.execute(text("SELECT 1")), conn)
        assert lost.value.connection_invalidated and w.asked == 1 and not w.failed
        async with worker_db.connect() as conn:
            assert await conn.scalar(text("SELECT 1")) == 1
