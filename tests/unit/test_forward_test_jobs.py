"""S140a, Qodo's fourth review of PR #6: the forward test's outcomes are scored by a job of their
own, off the candle closes, so a long pass never delays a robot's step; and the broker's history
is never stored from a terminal that has lost its broker (its missing minutes would read as a
closed market)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest

from cosmic.core.clock import FrozenClock
from cosmic.gold import daily, predictions, sim, trend_sim
from cosmic.gold import jobs as gold_jobs
from cosmic.market import hfm_candles
from cosmic.worker.context import WorkerContext
from cosmic.worker.main import OFF_THE_CLOSE_S, bucket_of
from cosmic.worker.queue import PRIORITY_BACKGROUND
from cosmic.worker.registry import Registry

DAY = int(datetime(2026, 12, 4, tzinfo=UTC).timestamp())


def _ctx(db: Any = None) -> WorkerContext:
    clock = FrozenClock(datetime(2026, 12, 9, 14, 0, 1, tzinfo=UTC))
    return WorkerContext(settings=None, db=db, clock=clock, worker_id="t")  # type: ignore[arg-type]


async def test_the_outcomes_are_scored_apart_from_the_robots_and_off_the_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _ctx()
    registry = Registry()
    gold_jobs.register(registry, ctx)
    (job,) = [p for p in registry.periodic if p.kind == "gold.predictions_score"]
    assert job.priority == PRIORITY_BACKGROUND and job.enabled(ctx)
    starts = [
        t - DAY for t in range(DAY, DAY + 86_400) if bucket_of(job, t) != bucket_of(job, t - 1)
    ]
    assert starts == [k * 300 + OFF_THE_CLOSE_S for k in range(288)]  # never on a close
    # its handler scores (``score_now``)
    asked: list[datetime] = []

    async def score_now(_db: Any, now: datetime) -> int:
        asked.append(now)
        return 3

    monkeypatch.setattr(predictions, "score_now", score_now)
    await registry.handlers["gold.predictions_score"](ctx, {})
    assert asked == [ctx.clock.now()]
    # the robots' loop never waits for a pass: one that never ends leaves Robot A's check on time
    stuck = asyncio.Event()

    async def never_ends(*_: Any, **__: Any) -> int:
        await stuck.wait()
        return 0

    async def nothing(*_: Any, **__: Any) -> list[str]:
        return []

    async def no_candle(_ctx: Any) -> None:
        return None

    async def no_watch(_ctx: Any, seen_: Any, _until: float, done: Any = None) -> Any:
        return seen_

    decided: list[datetime] = []

    async def robot_a(_db: Any, now: datetime) -> list[str]:
        decided.append(now)
        return []

    monkeypatch.setattr(predictions, "score", never_ends)
    monkeypatch.setattr(predictions, "score_now", never_ends)
    monkeypatch.setattr(predictions, "tick", nothing)  # its own test: it never scores (DB)
    monkeypatch.setattr(gold_jobs, "CHECKS", 1)
    monkeypatch.setattr(gold_jobs, "_newest", no_candle)
    monkeypatch.setattr(gold_jobs, "watch_candles", no_watch)
    monkeypatch.setattr(gold_jobs, "hfm_now", nothing)
    monkeypatch.setattr(gold_jobs, "test_now", nothing)
    monkeypatch.setattr(sim, "watch", nothing)
    monkeypatch.setattr(sim, "decide", nothing)
    monkeypatch.setattr(daily, "decide", nothing)
    monkeypatch.setattr(trend_sim, "decide", robot_a)
    await asyncio.wait_for(registry.handlers["gold.sim_tick"](ctx, {}), timeout=5)
    assert decided == [ctx.clock.now()]


class _Db:
    """A database the history job may read from, and write to only when ``writable``."""

    def __init__(self, writable: bool) -> None:
        self.writable = writable

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[object]:
        yield object()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[object]:
        assert self.writable, "the history was stored"
        yield object()


class _Terminal:
    def __init__(self, connected: bool) -> None:
        self.connected = connected
        self.asked: list[str] = []

    async def report(self) -> dict[str, Any]:
        # the broker's own clock, as the job expects it (HFM's or Exness's)
        offset = hfm_candles.server_offset_ms(datetime(2026, 12, 9, 14, 0, 1, tzinfo=UTC))
        return {"terminal": {"connected": self.connected}, "server_utc_offset_ms": offset}

    async def rates(self, symbol: str, timeframe: str, count: int) -> list[list[Any]]:
        self.asked.append(timeframe)
        return []


async def test_the_brokers_history_is_never_stored_from_a_terminal_off_its_broker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def none(*_: Any, **__: Any) -> None:
        return None

    async def stored(*_: Any, **__: Any) -> int:
        return 0

    monkeypatch.setattr(hfm_candles, "newest_complete", none)  # behind: the job reads now
    monkeypatch.setattr(hfm_candles, "store_rates", stored)
    off = _Terminal(connected=False)

    async def adapter_off(_ctx: Any) -> _Terminal:
        return off

    ctx = _ctx(_Db(writable=False))
    registry = Registry()
    gold_jobs.register(registry, ctx)
    monkeypatch.setattr(gold_jobs, "market_adapter", adapter_off)
    await registry.handlers["gold.candle_history"](ctx, {})
    assert off.asked == []  # nothing asked, nothing stored
    assert ctx.services.get(gold_jobs.HISTORY_AT) is None  # asked again at its next run
    # linked again: read and stored
    on = _Terminal(connected=True)

    async def adapter_on(_ctx: Any) -> _Terminal:
        return on

    monkeypatch.setattr(gold_jobs, "market_adapter", adapter_on)
    await registry.handlers["gold.candle_history"](_ctx(_Db(writable=True)), {})
    assert len(on.asked) == len(gold_jobs.HISTORY)
