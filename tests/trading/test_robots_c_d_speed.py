"""S151e: Robots C and D beside the owner's one-second rule (S87, S141g). What the warm-up leaves
prepared for each robot's first order after a restart with all four running, that a slow read of C's
costs Robots A and B nothing, and that Robot B's step finds its own prepared beside them. Counted in
statements, never in time: this machine's load swings."""

from __future__ import annotations

import time
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import event, text

from cosmic.db.engine import LANE_CONNECTIONS
from cosmic.gold import edge, trend_cd, warm
from cosmic.gold import jobs as gold_jobs
from tests.trading.conftest import LaneWatch
from tests.trading.test_gold_m1 import _setup
from tests.trading.test_robot_b_speed import UNPREPARED as B_UNPREPARED
from tests.trading.test_robots_c_d_step import four  # noqa: F401  (the fixture)
from tests.trading.test_robots_warm_up import UNPREPARED as A_UNPREPARED

pytestmark = [
    pytest.mark.keeps_binance_paused,
    pytest.mark.exness_market,
    pytest.mark.hfm_dormant,
]
# Of C's statements up to its hand-off, those its connection has not prepared yet, at most, in its
# first order after a restart: its writes, as Robot A's.
CD_UNPREPARED = 32


@dataclass
class Step:
    statements: int = 0
    unprepared: int = 0
    off_lane: int = 0
    handed: bool = False


class Steps:
    """Each robot's own step, counted up to its hand-off."""

    def __init__(self, lane: LaneWatch, patch: pytest.MonkeyPatch) -> None:
        self.lane, self.of = lane, dict[str, Step]()
        self.mine: ContextVar[Step | None] = ContextVar("mine", default=None)
        patch.setattr(gold_jobs, "hfm_now", self._watched(gold_jobs.hfm_now, lambda *_: "B"))
        patch.setattr(gold_jobs, "test_now", self._watched(gold_jobs.test_now, lambda *_: "A"))
        patch.setattr(
            gold_jobs, "_cd_step", self._watched(gold_jobs._cd_step, lambda _c, d: d.p.label[-1])
        )
        for engine in (lane.db.engine, lane.lane):  # made for this test, and gone with it
            event.listen(engine.sync_engine, "before_cursor_execute", self._statement)

    def _statement(self, conn: Any, _cursor: Any, sql: str, *_: Any) -> None:
        step = self.mine.get()
        if step is None or step.handed:
            return
        step.statements += 1
        step.off_lane += self.lane.off_lane(conn)
        step.unprepared += self.lane.unprepared(conn, sql)
        step.handed = sql.lstrip().upper().startswith("INSERT INTO BRIDGE_COMMANDS")

    def _watched(self, real: Any, name: Any) -> Any:
        async def one(*args: Any, **kwargs: Any) -> Any:
            step = Step()
            token = self.mine.set(step)
            try:
                return await real(*args, **kwargs)
            finally:
                self.mine.reset(token)
                if step.handed:
                    self.of[name(*args)] = step

        return one


async def test_each_robot_s_first_order_after_a_restart_finds_its_reads_prepared(
    four: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = await four("ABCD")
    lane = LaneWatch(f.db)
    monkeypatch.setattr(warm, "AT_MOST", timedelta(seconds=120))  # what it asks, not how fast
    monkeypatch.setattr(warm, "CD_READ_MS", 20_000)
    await f.quarter()
    await lane.restarted()
    written = await lane.written()
    warmed = await warm.warm_up(f.h.ctx)
    assert warmed.ended is None and not warmed.failed and not warmed.skipped, warmed
    assert await lane.written() == written, "the warm-up wrote something"
    assert (lane.opened, lane.closed) == (LANE_CONNECTIONS, 0)
    edge.robot_b_due(f.h.env.clock.now())
    steps = Steps(lane, monkeypatch)
    await f.tick("A", "C", "D")
    print({k: (s.statements, s.unprepared) for k, s in steps.of.items()})
    assert set(steps.of) == {"A", "C", "D"}
    for key, most in (("A", A_UNPREPARED), ("C", CD_UNPREPARED), ("D", CD_UNPREPARED)):
        assert steps.of[key].off_lane == 0 and steps.of[key].unprepared <= most, steps.of
    # and Robot B's, beside them: what it asks alone (S141f)
    now = f.h.env.clock.now()
    f.h.env.clock.advance(seconds=60 - now.second + 1)
    for e in f.emus.values():
        e.now_ms += (60 - now.second + 1) * 1000
    await _setup(f.w)
    await f.booked()
    for m in f.runs.values():
        await f.h.env.svc.reconciler.reconcile(m.account_id, trigger="test")
    for _ in range(20):
        await f.handler(f.h.ctx, {})
        if "B" in steps.of:
            break
    b = steps.of["B"]
    print("B", b)
    # how many it asks is held by the story of Robots A and B, the same beside C and D
    assert b.handed and b.off_lane == 0 and b.unprepared <= B_UNPREPARED


async def test_a_slow_read_of_robot_c_s_never_costs_robots_a_and_b_their_warm_connections(
    four: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = await four("ABC")
    lane = LaneWatch(f.db)
    monkeypatch.setattr(warm, "AT_MOST", timedelta(seconds=120))
    await lane.restarted()
    with monkeypatch.context() as patch:
        patch.setattr(warm, "WARMED_CD", ())
        alone = await warm.warm_up(f.h.ctx)  # Robots A and B, as before S151e
    ready = await lane.prepared()
    await lane.restarted()

    async def slow(conn: Any, *_: Any, **__: Any) -> None:
        await conn.execute(text("SELECT pg_sleep(30)"))

    monkeypatch.setattr(trend_cd, "standing", slow)
    warmed = await warm.warm_up(f.h.ctx)
    assert warmed.ended is None and "gold_trend_c: standing" in warmed.failed, warmed
    assert "statement timeout" in warmed.failed["gold_trend_c: standing"]
    assert not any(k.startswith(("gold_m1", "gold_trend_buy")) for k in warmed.failed)
    assert (lane.opened, lane.closed) == (LANE_CONNECTIONS, 0)
    assert all(x >= y for x, y in zip(sorted(await lane.prepared()), sorted(ready), strict=True))

    # many slow statements, none long enough for PostgreSQL to end: they run past ``AT_MOST`` and
    # are still not cut off (the review of S151e1)
    limit = 3 * sum(alone.rounds_ms) / 1000 + 3
    past: list[float] = []

    async def many(conn: Any, *_: Any, **__: Any) -> None:
        while time.monotonic() - started < limit + 0.5:
            await conn.execute(text("SELECT pg_sleep(0.3)"))
        past.append(time.monotonic() - started)

    with monkeypatch.context() as patch:
        patch.setattr(trend_cd, "standing", many)
        patch.setattr(warm, "AT_MOST", timedelta(seconds=limit))
        patch.setattr(warm, "CD_READ_MS", 20_000)  # far above one of them, on a busy machine too
        patch.setattr(warm, "CD_LEFT", 0.2)
        patch.setattr(warm, "CD_HANGS", 60.0)
        started = time.monotonic()
        late = await warm.warm_up(f.h.ctx)
    assert past and past[0] > limit, (late, limit)
    assert late.ended is None and not late.failed, late
    assert (lane.opened, lane.closed) == (LANE_CONNECTIONS, 0)
    # with no time left for them, C's and D's reads are left out, and nothing is cut off
    monkeypatch.setattr(warm, "CD_LEFT", 121.0)
    none_left = await warm.warm_up(f.h.ctx)
    assert none_left.ended is None and not none_left.failed and none_left.skipped > 0
    assert none_left.asked == alone.asked
    assert (lane.opened, lane.closed) == (LANE_CONNECTIONS, 0)
