"""S140a, Qodo's fourth review of PR #6: the forward test's outcomes are scored by a job of their
own, off the candle closes, so a long pass never delays a robot's step; and the broker's history
is never stored from a terminal that has lost its broker (its missing minutes would read as a
closed market), and is read from the first terminal linked to its broker."""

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
from cosmic.trading.brokers.base import BrokerUnavailableError
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_1, BRIDGE_EXNESS_2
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
    """A market data bridge's terminal, as the history job sees it: it answers every timeframe
    with a candle, but those in ``fails`` (it does not answer in time) and ``empty`` (none)."""

    def __init__(
        self,
        connected: bool,
        reports: bool = True,
        *,
        fails: tuple[str, ...] = (),
        empty: tuple[str, ...] = (),
        version: int = 17,
    ) -> None:
        self.connected, self.reports, self.version = connected, reports, version
        self.fails, self.empty = fails, empty
        self.bridge = ""
        self.asked: list[str] = []

    async def report(self) -> dict[str, Any]:
        if not self.reports:
            raise BrokerUnavailableError("the bridge has not reported for 2 minutes")
        # the broker's own clock, as the job expects it (HFM's or Exness's)
        offset = hfm_candles.server_offset_ms(datetime(2026, 12, 9, 14, 0, 1, tzinfo=UTC))
        return {
            "terminal": {"connected": self.connected},
            "server_utc_offset_ms": offset,
            "version": self.version,
        }

    async def rates(self, symbol: str, timeframe: str, count: int) -> list[list[Any]]:
        self.asked.append(timeframe)
        if timeframe in self.fails:
            raise BrokerUnavailableError("venue unavailable: the bridge did not answer in time")
        return [] if timeframe in self.empty else [[1765288800, 1, 1, 1, 1, 1]]


ALL = [hfm_candles.MT5_TIMEFRAMES[tf] for tf, _ in gold_jobs.HISTORY]
M1, M15 = hfm_candles.MT5_TIMEFRAMES["1m"], hfm_candles.MT5_TIMEFRAMES["15m"]


def _terminals(
    monkeypatch: pytest.MonkeyPatch, fresh: FrozenClock | None = None
) -> dict[str, _Terminal]:
    """The two Exness demo terminals the history job may read from (filled in by each case),
    the newest stored 15-minute candle (``fresh``: one closing now; None: the history is
    behind) and storing faked."""

    async def newest_complete(*_: Any, **__: Any) -> Any:
        return fresh.now() if fresh is not None else None

    async def stored(*_: Any, **__: Any) -> int:
        return 1

    terminals: dict[str, _Terminal] = {}

    def adapter(_db: Any, _clock: Any, _symbols: Any, *, bridge: str) -> _Terminal:
        terminals[bridge].bridge = bridge
        return terminals[bridge]

    monkeypatch.setattr(hfm_candles, "newest_complete", newest_complete)
    monkeypatch.setattr(hfm_candles, "store_rates", stored)
    monkeypatch.setattr(gold_jobs, "market_bridges", lambda: (BRIDGE_EXNESS_1, BRIDGE_EXNESS_2))
    monkeypatch.setattr(gold_jobs, "HfmBridgeAdapter", adapter)
    return terminals


def _history_job() -> Any:
    registry = Registry()
    gold_jobs.register(registry, _ctx())
    return registry.handlers["gold.candle_history"]


async def test_the_brokers_history_is_read_from_a_terminal_linked_to_its_broker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Never from a terminal off its broker (Qodo's fourth review of PR #6), and one such
    terminal never holds back the history both robots read while the other is linked (Qodo's
    review of PR #7)."""
    terminals = _terminals(monkeypatch)
    run = _history_job()
    # both off their broker: nothing asked, nothing stored, asked again at the next run
    terminals.update({BRIDGE_EXNESS_1: _Terminal(False), BRIDGE_EXNESS_2: _Terminal(False)})
    ctx = _ctx(_Db(writable=False))
    await run(ctx, {})
    assert [t.asked for t in terminals.values()] == [[], []]
    assert ctx.services.get(gold_jobs.HISTORY_AT) is None
    # the first off its broker, the second linked: read from the second only
    terminals.update({BRIDGE_EXNESS_1: _Terminal(False), BRIDGE_EXNESS_2: _Terminal(True)})
    await run(_ctx(_Db(writable=True)), {})
    assert terminals[BRIDGE_EXNESS_1].asked == []
    assert terminals[BRIDGE_EXNESS_2].asked == ALL
    # the first silent: the same
    terminals.update({BRIDGE_EXNESS_1: _Terminal(True, False), BRIDGE_EXNESS_2: _Terminal(True)})
    await run(_ctx(_Db(writable=True)), {})
    assert terminals[BRIDGE_EXNESS_2].asked == ALL
    # the first sends no candles (an old bridge program): the same
    terminals.update(
        {BRIDGE_EXNESS_1: _Terminal(True, version=3), BRIDGE_EXNESS_2: _Terminal(True)}
    )
    await run(_ctx(_Db(writable=True)), {})
    assert (terminals[BRIDGE_EXNESS_1].asked, terminals[BRIDGE_EXNESS_2].asked) == ([], ALL)
    # the first linked: read from it, the second never asked
    terminals.update({BRIDGE_EXNESS_1: _Terminal(True), BRIDGE_EXNESS_2: _Terminal(True)})
    await run(_ctx(_Db(writable=True)), {})
    assert terminals[BRIDGE_EXNESS_1].asked == ALL
    assert terminals[BRIDGE_EXNESS_2].asked == []


async def test_a_timeframe_the_first_terminal_cannot_answer_comes_from_the_second(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Qodo's review of 8c721ae: both terminals report well and the stored 15-minute candles are
    fresh (an hourly read). The first does not answer the 1-minute candles in time: they come
    from the second, and the first is not asked again that run; it sends no 15-minute candles
    the next hour: those come from the second. Every timeframe stored: the next read is in an
    hour."""
    ctx = _ctx(_Db(writable=True))
    clock = ctx.clock
    assert isinstance(clock, FrozenClock)
    terminals = _terminals(monkeypatch, fresh=clock)
    run = _history_job()
    terminals.update(
        {BRIDGE_EXNESS_1: _Terminal(True, fails=(M1,)), BRIDGE_EXNESS_2: _Terminal(True)}
    )
    await run(ctx, {})
    assert terminals[BRIDGE_EXNESS_1].asked == ALL  # 1 minute last: it failed there
    assert terminals[BRIDGE_EXNESS_2].asked == [M1]
    assert ctx.services[gold_jobs.HISTORY_AT] == ctx.clock.now()
    clock.advance(seconds=gold_jobs.HISTORY_EVERY.total_seconds())
    terminals.update(
        {BRIDGE_EXNESS_1: _Terminal(True, empty=(M15,)), BRIDGE_EXNESS_2: _Terminal(True)}
    )
    await run(ctx, {})
    assert terminals[BRIDGE_EXNESS_1].asked == ALL  # no 15-minute candles: asked on
    assert terminals[BRIDGE_EXNESS_2].asked == [M15]
    assert ctx.services[gold_jobs.HISTORY_AT] == ctx.clock.now()
    clock.advance(minutes=10)
    terminals.update({BRIDGE_EXNESS_1: _Terminal(True), BRIDGE_EXNESS_2: _Terminal(True)})
    await run(ctx, {})  # 10 minutes later, the history fresh: not read again before the hour
    assert [t.asked for t in terminals.values()] == [[], []]


async def test_a_timeframe_no_terminal_answers_is_asked_again_at_the_next_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Qodo's review of 8c721ae: neither terminal answers the 1-minute candles. What was read is
    kept, and the next run (10 minutes) asks again, though the 15-minute candles are fresh: a
    failed read never counts as the hour's."""
    ctx = _ctx(_Db(writable=True))
    clock = ctx.clock
    assert isinstance(clock, FrozenClock)
    terminals = _terminals(monkeypatch, fresh=clock)
    run = _history_job()
    terminals.update(
        {
            BRIDGE_EXNESS_1: _Terminal(True, fails=(M1,)),
            BRIDGE_EXNESS_2: _Terminal(True, empty=(M1,)),
        }
    )
    await run(ctx, {})
    assert terminals[BRIDGE_EXNESS_1].asked == ALL
    assert terminals[BRIDGE_EXNESS_2].asked == [M1]
    assert ctx.services.get(gold_jobs.HISTORY_AT) is None  # not the hour's read
    clock.advance(minutes=10)
    terminals.update({BRIDGE_EXNESS_1: _Terminal(True), BRIDGE_EXNESS_2: _Terminal(True)})
    await run(ctx, {})
    assert terminals[BRIDGE_EXNESS_1].asked == ALL
    assert ctx.services[gold_jobs.HISTORY_AT] == ctx.clock.now()


@pytest.mark.exness_market  # gold's market data as the product ships
def test_gold_hours_are_each_brokers_own_in_new_york_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Qodo's review of 8c721ae: the minutes without a candle are those the broker does not
    trade. Exness's candles (2026-11-26 to 12-10) end each day with the one opening at 16:57 New
    York and start again at 18:00, on Sundays at 18:01; New York's summer time moves them in
    UTC (its hourly history: the daily break at 21:00 UTC in summer, 22:00 in winter). HFM's
    ran to 16:59."""

    def utc(*a: int) -> datetime:
        return datetime(*a, tzinfo=UTC)

    open_ = predictions.gold_open
    assert hfm_candles.FEED is hfm_candles.EXNESS
    # winter (New York = UTC - 5): Thursday 10 Dec, Friday 11, Sunday 13
    assert open_(utc(2026, 12, 10, 21, 57)) and not open_(utc(2026, 12, 10, 21, 58))
    assert not open_(utc(2026, 12, 10, 22, 59)) and open_(utc(2026, 12, 10, 23, 0))
    assert open_(utc(2026, 12, 11, 21, 57)) and not open_(utc(2026, 12, 11, 21, 58))
    assert not open_(utc(2026, 12, 11, 23, 0)) and not open_(utc(2026, 12, 12, 12, 0))
    assert not open_(utc(2026, 12, 13, 23, 0)) and open_(utc(2026, 12, 13, 23, 1))
    # summer (New York = UTC - 4): Wednesday 8 July, Friday 10
    assert open_(utc(2026, 7, 8, 20, 57)) and not open_(utc(2026, 7, 8, 20, 58))
    assert open_(utc(2026, 7, 8, 22, 0)) and not open_(utc(2026, 7, 10, 20, 58))
    # HFM's hours (dormant): a minute longer each day
    monkeypatch.setattr(hfm_candles, "FEED", hfm_candles.HFM)
    assert open_(utc(2026, 12, 10, 21, 59)) and not open_(utc(2026, 12, 10, 22, 0))
    assert not open_(utc(2026, 12, 13, 22, 59)) and open_(utc(2026, 12, 13, 23, 0))
