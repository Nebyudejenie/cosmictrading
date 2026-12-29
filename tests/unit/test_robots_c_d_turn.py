"""S151e: whose turn it is in the robots' loop. Through the registered ``gold.sim_tick`` handler:
Robot B, then Robot A, then Robots C and D, and nothing one of them raises stops the others."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from cosmic.core.clock import FrozenClock
from cosmic.gold import daily, predictions, sim, trend_sim
from cosmic.gold import jobs as gold_jobs
from cosmic.worker.context import WorkerContext
from cosmic.worker.registry import Registry


@pytest.fixture
def loop(monkeypatch: pytest.MonkeyPatch) -> tuple[WorkerContext, list[str], Any]:
    clock = FrozenClock(datetime(2026, 12, 4, 1, 0, 1, tzinfo=UTC))
    ctx = WorkerContext(settings=None, db=None, clock=clock, worker_id="t")  # type: ignore[arg-type]
    turns: list[str] = []

    def turn(name: str) -> Any:
        async def one(*_: Any, **__: Any) -> list[str]:
            turns.append(name)
            return []

        return one

    async def no_candle(_ctx: Any) -> None:
        return None

    async def watch(_ctx: Any, seen: Any, _until: float, done: Any = None) -> Any:
        turns.append("watch")
        return seen

    async def nothing(*_: Any, **__: Any) -> list[str]:
        return []

    monkeypatch.setattr(gold_jobs, "CHECKS", 2)
    monkeypatch.setattr(gold_jobs, "_newest", no_candle)
    monkeypatch.setattr(gold_jobs, "watch_candles", watch)
    monkeypatch.setattr(gold_jobs, "hfm_now", turn("B"))
    monkeypatch.setattr(gold_jobs, "test_now", turn("A"))
    monkeypatch.setattr(trend_sim, "decide", turn("simulation"))
    for module, name in ((sim, "watch"), (sim, "decide"), (predictions, "tick"), (daily, "decide")):
        monkeypatch.setattr(module, name, nothing)
    registry = Registry()
    gold_jobs.register(registry, ctx)
    return ctx, turns, registry.handlers["gold.sim_tick"]


async def test_robot_b_then_a_then_c_and_d_every_round(
    loop: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, turns, handler = loop

    async def robot_a(_ctx: Any, _now: Any) -> list[str]:
        assert len(ctx.services[gold_jobs.ROBOT_STEPS]) == 1  # another run's C and D wait for it
        turns.append("A")
        return []

    async def cd(_ctx: Any, _run: float, seen: Any) -> Any:
        assert ctx.services[gold_jobs.ROBOT_STEPS] == {}  # its step is over
        turns.append("C and D")
        return seen

    monkeypatch.setattr(gold_jobs, "test_now", robot_a)
    monkeypatch.setattr(gold_jobs, "cd_now", cd)
    await handler(ctx, {})
    assert turns == ["B", "A", "C and D", "simulation", "watch"] * 2


async def test_a_fault_of_c_and_d_never_stops_the_loop(loop: Any) -> None:
    ctx, turns, handler = loop  # with no database, their look raises
    await handler(ctx, {})
    assert turns == ["B", "A", "simulation", "watch"] * 2
    assert ctx.services[gold_jobs.ROBOT_STEPS] == {}


async def test_robot_a_s_step_is_over_also_when_it_raises(
    loop: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx, _, handler = loop

    async def raises(*_: Any) -> list[str]:
        raise RuntimeError("Robot A's step")

    monkeypatch.setattr(gold_jobs, "test_now", raises)
    with pytest.raises(RuntimeError, match="Robot A's step"):
        await handler(ctx, {})
    assert ctx.services[gold_jobs.ROBOT_STEPS] == {}
