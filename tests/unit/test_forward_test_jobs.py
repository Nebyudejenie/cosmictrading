"""S140a, Qodo's fourth review of PR #6: the forward test's outcomes are scored by a job of their
own, off the candle closes, so a long pass never delays a robot's step; and the broker's history
is never stored from a terminal that has lost its broker (its missing minutes would read as a
closed market), and is read from the first terminal linked to its broker."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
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
NOW = datetime(2026, 12, 9, 14, 0, 1, tzinfo=UTC)


def _ctx(db: Any = None) -> WorkerContext:
    return WorkerContext(settings=None, db=db, clock=FrozenClock(NOW), worker_id="t")  # type: ignore[arg-type]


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

    kept_fresh: list[int] = []

    async def keep_edge_fresh(_ctx: Any, written: int) -> None:
        kept_fresh.append(written)

    monkeypatch.setattr(predictions, "score_now", score_now)
    monkeypatch.setattr(gold_jobs, "keep_edge_fresh", keep_edge_fresh)  # S141f: its own test below
    await registry.handlers["gold.predictions_score"](ctx, {})
    assert asked == [ctx.clock.now()] and kept_fresh == [3]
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


def _candle(opened: datetime) -> list[Any]:
    """A candle as MT5 sends it: its opening on the broker's own clock."""
    return [int(opened.timestamp()) + hfm_candles.server_offset_ms(opened) // 1000, 1, 1, 1, 1, 1]


class _Terminal:
    """A market data bridge's terminal, as the history job sees it: it answers every timeframe
    with a closed candle, but those in ``fails`` (it does not answer in time), ``empty`` (none)
    and ``forming`` (only the candle still forming)."""

    def __init__(
        self,
        connected: bool,
        reports: bool = True,
        *,
        fails: tuple[str, ...] = (),
        empty: tuple[str, ...] = (),
        forming: tuple[str, ...] = (),
        version: int = 17,
    ) -> None:
        self.connected, self.reports, self.version = connected, reports, version
        self.fails, self.empty, self.forming = fails, empty, forming
        self.bridge = ""
        self.clock: FrozenClock | None = None
        self.asked: list[str] = []

    async def report(self) -> dict[str, Any]:
        if not self.reports:
            raise BrokerUnavailableError("the bridge has not reported for 2 minutes")
        # the broker's own clock, as the job expects it (HFM's or Exness's)
        offset = hfm_candles.server_offset_ms(NOW)
        return {
            "terminal": {"connected": self.connected},
            "server_utc_offset_ms": offset,
            "version": self.version,
        }

    async def rates(self, symbol: str, timeframe: str, count: int) -> list[list[Any]]:
        self.asked.append(timeframe)
        if timeframe in self.fails:
            raise BrokerUnavailableError("venue unavailable: the bridge did not answer in time")
        if timeframe in self.empty:
            return []
        assert self.clock is not None
        now = self.clock.now()
        return [_candle(now if timeframe in self.forming else now - timedelta(days=3))]


ALL = [hfm_candles.MT5_TIMEFRAMES[tf] for tf, _ in gold_jobs.HISTORY]
M1, M5, M15, D1 = (hfm_candles.MT5_TIMEFRAMES[tf] for tf in ("1m", "5m", "15m", "1d"))


class _Market:
    """The two Exness demo terminals the history job may read from (put in by each case), how
    long ago the newest stored 15-minute candle opened (None: none stored, so the history is
    behind) and what the job stored, counted as ``hfm_candles.store_rates`` counts it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, age: timedelta | None = None) -> None:
        self.age = age
        self.ctx = _ctx(_Db(writable=True))
        clock = self.ctx.clock
        assert isinstance(clock, FrozenClock)
        self.clock = clock
        self.terminals: dict[str, _Terminal] = {}
        self.stored: list[str] = []
        self.breaks: str | None = None  # the database fails on this timeframe, once

        async def newest_complete(*_: Any, **__: Any) -> datetime | None:
            return None if self.age is None else clock.now() - self.age

        async def store_rates(_conn: Any, tf: str, rows: Any, now: datetime) -> int:
            if tf == self.breaks:
                self.breaks = None
                raise RuntimeError("the database is away")
            opened = [hfm_candles.server_to_utc(int(r[0])) for r in rows]
            closed = sum(
                hfm_candles.ends(hfm_candles.open_of(at, tf) if tf == "1d" else at, tf) <= now
                for at in opened
            )
            self.stored += [tf] * closed
            return closed

        def adapter(_db: Any, _clock: Any, _symbols: Any, *, bridge: str) -> _Terminal:
            terminal = self.terminals[bridge]
            terminal.bridge, terminal.clock = bridge, clock
            return terminal

        monkeypatch.setattr(hfm_candles, "newest_complete", newest_complete)
        monkeypatch.setattr(hfm_candles, "store_rates", store_rates)
        monkeypatch.setattr(gold_jobs, "market_bridges", lambda: (BRIDGE_EXNESS_1, BRIDGE_EXNESS_2))
        monkeypatch.setattr(gold_jobs, "HfmBridgeAdapter", adapter)
        registry = Registry()
        gold_jobs.register(registry, _ctx())
        self.job = registry.handlers["gold.candle_history"]

    async def run(self, first: _Terminal, second: _Terminal) -> tuple[list[str], list[str]]:
        """One run of the job with these terminals: the timeframes each was asked for."""
        self.terminals = {BRIDGE_EXNESS_1: first, BRIDGE_EXNESS_2: second}
        self.stored = []
        await self.job(self.ctx, {})
        return first.asked, second.asked

    @property
    def left(self) -> list[str]:
        """The timeframes still to read, in the order the next run asks for them."""
        return list(self.ctx.services.get(gold_jobs.HISTORY_LEFT) or ())


async def test_the_brokers_history_is_read_from_a_terminal_linked_to_its_broker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Never from a terminal off its broker (Qodo's fourth review of PR #6), and one such
    terminal never holds back the history both robots read while the other is linked (Qodo's
    review of PR #7)."""
    m = _Market(monkeypatch)
    # both off their broker: nothing asked, nothing stored, everything asked at the next run
    m.ctx.db = _Db(writable=False)  # type: ignore[assignment]
    assert await m.run(_Terminal(False), _Terminal(False)) == ([], [])
    assert m.ctx.services.get(gold_jobs.HISTORY_AT) is None and len(m.left) == len(ALL)
    m.ctx.db = _Db(writable=True)  # type: ignore[assignment]
    # the first off its broker: the second's is read
    assert await m.run(_Terminal(False), _Terminal(True)) == ([], ALL)
    assert m.left == [] and m.stored == [tf for tf, _ in gold_jobs.HISTORY]
    # the first silent: the same
    assert await m.run(_Terminal(True, False), _Terminal(True)) == ([], ALL)
    # the first sends no candles (an old bridge program): the same
    assert await m.run(_Terminal(True, version=3), _Terminal(True)) == ([], ALL)
    # the first linked: read from it, the second never asked
    assert await m.run(_Terminal(True), _Terminal(True)) == (ALL, [])


async def test_a_timeframe_the_first_terminal_cannot_answer_comes_from_the_second(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Qodo's review of 8c721ae: both terminals report well and the stored 15-minute candles are
    fresh (an hourly read). The first does not answer the 1-minute candles in time: they come
    from the second. An hour later it sends no 15-minute candles, and an hour after that only
    the one still forming (Qodo's review of 99a15e4): those come from the second too. Every
    timeframe stored: the next read is in an hour."""
    m = _Market(monkeypatch, age=timedelta(minutes=15))
    everything = [tf for tf, _ in gold_jobs.HISTORY]
    # 1 minute last: it failed there
    assert await m.run(_Terminal(True, fails=(M1,)), _Terminal(True)) == (ALL, [M1])
    assert m.stored == everything and m.left == []
    for first in (_Terminal(True, empty=(M15,)), _Terminal(True, forming=(M15,))):
        m.clock.advance(seconds=gold_jobs.HISTORY_EVERY.total_seconds())
        assert await m.run(first, _Terminal(True)) == (ALL, [M15])  # it is asked on
        assert m.stored == everything and m.left == []
        assert m.ctx.services[gold_jobs.HISTORY_AT] == m.clock.now()
    m.clock.advance(minutes=10)
    # 10 minutes later, the history fresh: not read again before the hour
    assert await m.run(_Terminal(True), _Terminal(True)) == ([], [])


async def test_a_timeframe_no_terminal_answers_is_asked_again_by_itself_at_the_next_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Qodo's reviews of 8c721ae and 99a15e4: neither terminal answers the 1-minute candles.
    What was read is kept, and the next runs (10 minutes) ask for those alone, though the
    15-minute candles are fresh: a failed read never counts as the hour's, and never reads the
    others again on the terminals that carry the robots' orders. The hour's read asks for
    everything again."""
    m = _Market(monkeypatch, age=timedelta(minutes=15))
    asked = await m.run(_Terminal(True, fails=(M1,)), _Terminal(True, empty=(M1,)))
    assert asked == (ALL, [M1]) and m.left == ["1m"]
    read = m.clock.now()
    m.clock.advance(minutes=10)
    asked = await m.run(_Terminal(True, forming=(M1,)), _Terminal(True, fails=(M1,)))
    assert asked == ([M1], [M1]) and m.stored == [] and m.left == ["1m"]
    m.clock.advance(minutes=10)
    assert await m.run(_Terminal(True), _Terminal(True)) == ([M1], [])
    assert m.stored == ["1m"] and m.left == []
    m.clock.advance(minutes=10)
    assert await m.run(_Terminal(True), _Terminal(True)) == ([], [])
    assert m.ctx.services[gold_jobs.HISTORY_AT] == read  # the whole history's hour goes on
    m.clock.advance(minutes=25)
    assert await m.run(_Terminal(True), _Terminal(True)) == (ALL, [])


async def test_a_repaired_history_never_hides_the_timeframe_still_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Qodo's review of 99a15e4: 20 minutes after a whole read, the 15-minute candles are old
    and the history is read early. It repairs them but not the 1-minute ones: 10 minutes later
    those are asked for, though the last whole read is recent and the 15-minute candles are
    fresh again."""
    m = _Market(monkeypatch, age=timedelta(minutes=15))
    assert await m.run(_Terminal(True), _Terminal(True)) == (ALL, [])
    m.clock.advance(minutes=20)
    m.age = timedelta(minutes=40)
    asked = await m.run(_Terminal(True, fails=(M1,)), _Terminal(True, fails=(M1,)))
    assert asked == (ALL, [M1]) and m.left == ["1m"]
    m.clock.advance(minutes=10)
    m.age = timedelta(minutes=15)
    assert await m.run(_Terminal(True), _Terminal(True)) == ([M1], [])
    assert m.left == []


async def test_old_15_minute_candles_still_to_read_do_not_read_the_others_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While the 15-minute candles are themselves still to read, their age is no news: only they
    are asked for. Once read, old candles ask for everything (a terminal whose own history is
    behind after a reconnect)."""
    m = _Market(monkeypatch)  # none stored: the history is behind
    asked = await m.run(_Terminal(True, fails=(M15,)), _Terminal(True, empty=(M15,)))
    assert m.left == ["15m"] and asked[0] == ALL[: ALL.index(M15) + 1]
    m.clock.advance(minutes=10)
    assert await m.run(_Terminal(True), _Terminal(True)) == ([M15], [])
    m.clock.advance(minutes=10)
    assert await m.run(_Terminal(True), _Terminal(True)) == (ALL, [])


async def test_a_run_the_database_stops_leaves_the_rest_to_the_next_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each timeframe is taken out once stored: an error while storing the 5-minute candles ends
    the run, and the next one asks for the 1-minute ones and, last, for those only."""
    m = _Market(monkeypatch, age=timedelta(minutes=15))
    m.breaks = "5m"
    with pytest.raises(RuntimeError, match="the database is away"):
        await m.run(_Terminal(True), _Terminal(True))
    assert m.left == ["1m", "5m"]
    m.clock.advance(minutes=10)
    assert await m.run(_Terminal(True), _Terminal(True)) == ([M1, M5], [])
    assert m.left == []


async def test_a_timeframe_that_hangs_never_keeps_the_others_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A terminal that does not answer in time is not asked again that run. The daily candles
    hang, the first asked: the next run asks for them last, so the others are read, and by the
    hour too; with both terminals fit and hanging on them, the same."""
    others = [tf for tf in ALL if tf != D1]
    for second in (False, True):  # its link to the broker
        m = _Market(monkeypatch, age=timedelta(minutes=15))

        async def run(m: _Market = m, second: bool = second) -> tuple[list[str], list[str]]:
            return await m.run(_Terminal(True, fails=(D1,)), _Terminal(second, fails=(D1,)))

        hung = [D1] if second else []
        assert await run() == ([D1], hung) and m.stored == []
        m.clock.advance(minutes=10)
        assert await run() == ([*others, D1], hung) and m.left == ["1d"]
        assert len(m.stored) == len(others)
        m.clock.advance(minutes=10)
        assert await run() == ([D1], hung)  # by itself
        m.clock.advance(minutes=45)
        assert await run() == ([*others, D1], hung) and len(m.stored) == len(others)


async def test_the_hour_runs_from_the_last_time_everything_was_asked_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """20 minutes after a whole read the candles are old and no terminal can be read: everything
    is left unread. The next run reads it all, and the hour runs from there: not read again half
    an hour later, on the terminals that carry the robots' orders."""
    m = _Market(monkeypatch, age=timedelta(minutes=15))
    assert await m.run(_Terminal(True), _Terminal(True)) == (ALL, [])
    m.clock.advance(minutes=20)
    m.age = timedelta(minutes=40)
    assert await m.run(_Terminal(False), _Terminal(False)) == ([], [])
    m.clock.advance(minutes=10)
    assert await m.run(_Terminal(True), _Terminal(True)) == (ALL, [])
    m.age = timedelta(minutes=15)
    for minutes, asked in ((30, []), (25, ALL)):
        m.clock.advance(minutes=minutes)
        assert await m.run(_Terminal(True), _Terminal(True)) == (asked, [])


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


class _Conn:
    pass


class _EdgeDb:
    """Only a connection is asked for: the edge's own statement is stood in for."""

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[_Conn]:
        yield _Conn()


async def test_robot_b_s_edge_is_kept_fresh_by_the_forward_test_s_job_not_inside_a_trade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S141f: the forward test's job measures Robot B's edge again after a pass that wrote
    outcomes, or once the kept one is ``REMEASURE`` old, so no decision finds it ``FRESH`` old and
    measures it inside its order's second. A failed measure keeps the kept one."""
    from decimal import Decimal

    from cosmic.gold import edge, probability

    record: dict[str, Any] = {"happened": Decimal("0.4000"), "fail": False, "written": 0}
    measured: list[datetime] = []

    async def setups_record(_conn: Any, _model: Any = None) -> tuple[int, Decimal | None]:
        measured.append(ctx.clock.now())
        if record["fail"]:
            raise ConnectionError("the database, for a moment")
        return 100, record["happened"]

    async def score_now(_db: Any, _now: datetime) -> int:
        return int(record["written"])

    monkeypatch.setattr(predictions, "setups_record", setups_record)
    monkeypatch.setattr(predictions, "score_now", score_now)
    ctx = _ctx(_EdgeDb())
    registry = Registry()
    gold_jobs.register(registry, ctx)

    async def the_job(written: int) -> None:
        """The job as it is registered, its pass writing this many outcomes."""
        record["written"] = written
        await registry.handlers["gold.predictions_score"](ctx, {})

    clock = ctx.clock
    assert isinstance(clock, FrozenClock)
    edge.forget()
    model = probability.MODEL
    expected = edge.of_rate(100, Decimal("0.4000"), model.target / model.risk)

    await the_job(0)  # none kept: measured
    assert measured == [NOW] and not edge.robot_b_due(NOW)

    async def kept_now(at: datetime) -> Any:
        return await edge.robot_b(_Conn(), at)  # type: ignore[arg-type]

    assert await kept_now(NOW) == expected
    clock.advance(seconds=3 * 60 + 59)  # fresh, nothing written: not measured again
    await the_job(0)
    assert len(measured) == 1
    await the_job(2)  # outcomes written: measured again at once
    assert len(measured) == 2
    clock.advance(seconds=4 * 60)  # REMEASURE old: measured again
    assert edge.robot_b_due(clock.now())
    await the_job(0)
    assert len(measured) == 3

    # a failed measure leaves the kept one in place, with its own time, and raises nothing
    kept_at = clock.now()
    record["fail"] = True
    clock.advance(seconds=5 * 60)
    await the_job(7)
    assert len(measured) == 4
    assert await kept_now(kept_at + edge.FRESH - timedelta(seconds=1)) == expected
    # the decision's own rule is unchanged: kept FRESH old, the step measures it itself
    record["fail"] = False
    record["happened"] = Decimal("0.5000")
    assert await kept_now(kept_at + edge.FRESH) == edge.of_rate(
        100, Decimal("0.5000"), model.target / model.risk
    )
    assert len(measured) == 5
    # a clock set back: the kept one is from "the future", so it is due again
    assert edge.robot_b_due(kept_at)
    edge.forget()
