"""GC-2: Gold's Clock and the owner's one-second rule (S87, S141g). It buys once a day, so its first
order after a restart is one in every few: what the warm-up leaves prepared for it, and that its one
slow read (the hours its stop is measured on) is behind it before its second starts. Counted in
statements, never in time: this machine's load swings."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from cosmic.db.engine import LANE_CONNECTIONS
from cosmic.gold import golds_clock_step, warm
from cosmic.gold import jobs as gold_jobs
from cosmic.market import hfm_candles
from tests.trading.conftest import LaneWatch
from tests.trading.golds_clock_world import clock_world  # noqa: F401  (the fixture)
from tests.trading.test_robots_c_d_speed import CD_UNPREPARED, Steps

pytestmark = [
    pytest.mark.keeps_binance_paused,
    pytest.mark.exness_market,
    pytest.mark.hfm_dormant,
]


async def test_its_first_buy_after_a_restart_finds_its_reads_prepared(
    clock_world: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = await clock_world()
    lane = LaneWatch(f.db)
    monkeypatch.setattr(warm, "AT_MOST", timedelta(seconds=120))  # what it asks, not how fast
    monkeypatch.setattr(warm, "CD_READ_MS", 20_000)
    await f.go("2026-10-14 15:00:05")
    await lane.restarted()
    written = await lane.written()
    warmed = await warm.warm_up(f.h.ctx)
    assert warmed.ended is None and not warmed.failed and not warmed.skipped, warmed
    assert warmed.asked > 0 and await lane.written() == written, "the warm-up wrote something"
    assert (lane.opened, lane.closed) == (LANE_CONNECTIONS, 0)

    steps = Steps(lane, monkeypatch)
    monkeypatch.setattr(
        gold_jobs, "_clock_step", steps._watched(gold_jobs._clock_step, lambda *_: "CLOCK")
    )
    await f.tick()
    found = steps.of["CLOCK"]
    print("CLOCK", found)
    assert found.handed and found.off_lane == 0 and found.unprepared <= CD_UNPREPARED, found


async def test_its_second_starts_after_the_slow_read(
    clock_world: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three seconds spent on the hours cost the order nothing of its own second."""
    f = await clock_world()
    real = hfm_candles.candles

    async def slow(conn: Any, tf: str, limit: int, **kw: Any) -> Any:
        found = await real(conn, tf, limit, **kw)
        if limit == golds_clock_step.rule.HOURS:
            f.h.env.clock.advance(seconds=3)
        return found

    await f.go("2026-10-14 15:00:05")
    monkeypatch.setattr(hfm_candles, "candles", slow)
    await f.tick()
    (i,) = await f.intents()
    assert datetime.fromisoformat(i.details["decided_at"]) == f.now
    assert len(f.emu.positions) == 1
