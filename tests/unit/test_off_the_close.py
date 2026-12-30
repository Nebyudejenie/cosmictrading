"""S132: the robots decide at the candle closes (each minute, each 15 minutes) and must send
within a second of the decision (S87). Maintenance every 5 minutes or longer starts 30 s past its
boundary, never on a close; faster schedules stay as they were; and Robot A's second starts when
Robot A starts deciding, not when the round of steps before it began."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from cosmic.core.clock import FrozenClock
from cosmic.gold import daily, predictions, sim, trend_sim
from cosmic.gold import jobs as gold_jobs
from cosmic.worker import jobs as worker_jobs
from cosmic.worker.context import WorkerContext
from cosmic.worker.main import OFF_THE_CLOSE_S, bucket_of
from cosmic.worker.queue import (
    PRIORITY_BACKGROUND,
    PRIORITY_DATA,
    PRIORITY_SAFETY,
    PRIORITY_TRADING,
)
from cosmic.worker.registry import Periodic, Registry

DAY = int(datetime(2026, 12, 4, tzinfo=UTC).timestamp())


def _starts(p: Periodic) -> list[int]:
    """The seconds of 2026-12-04 at which a new period of ``p`` begins (its job is enqueued)."""
    return [t - DAY for t in range(DAY, DAY + 86_400) if bucket_of(p, t) != bucket_of(p, t - 1)]


def test_maintenance_starts_30_seconds_past_its_boundary_never_on_a_close() -> None:
    audit = Periodic("ops.audit_verify", 3600, PRIORITY_SAFETY)  # 1.8 s at 01:00 on 2026-12-04
    reconcile = Periodic("trading.reconcile", 300, PRIORITY_SAFETY)
    assert OFF_THE_CLOSE_S == 30
    assert _starts(audit) == [h * 3600 + 30 for h in range(24)]
    assert _starts(reconcile) == [k * 300 + 30 for k in range(288)]
    closes = range(0, 86_400, 60)  # every minute's close, the 15-minute ones among them
    for p in (audit, reconcile):
        assert not [s for s in _starts(p) if any(c <= s < c + OFF_THE_CLOSE_S for c in closes)]


def test_faster_schedules_stay_on_their_boundaries() -> None:
    for p in (
        Periodic("market.ingest_quotes", 60, PRIORITY_DATA),
        Periodic("broker.health", 30, PRIORITY_SAFETY),
        Periodic("gold.sim_tick", 5, PRIORITY_TRADING),
    ):
        assert _starts(p) == list(range(0, 86_400, p.interval_seconds))


def test_a_minute_job_with_its_own_second_never_starts_on_a_close() -> None:
    """TM-1: the robots' open trades are read once a minute, half-way between two closes."""
    registry = Registry()
    worker_jobs._register_reports(registry)
    (watch,) = [p for p in registry.periodic if p.kind == "notify.trade_watch"]
    assert (watch.interval_seconds, watch.priority) == (60, PRIORITY_BACKGROUND)
    assert _starts(watch) == [m * 60 + 30 for m in range(24 * 60)]
    assert _starts(Periodic("x", 300, 10, offset_seconds=0)) == [k * 300 for k in range(288)]


def test_the_switch_runs_no_period_twice() -> None:
    """At the release, the first key under the new rule is the old rule's current one (already
    run: its idempotency key skips it) or the next: never an older one, never a gap."""
    for p in (Periodic("ops.audit_verify", 3600, 10), Periodic("trading.reconcile", 300, 10)):
        for t in range(DAY, DAY + 7200):
            old = t // p.interval_seconds
            assert old - 1 <= bucket_of(p, t) <= old


async def test_robot_as_second_starts_when_it_starts_deciding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """2026-12-04 01:00: the round began at 01:00:01.513, the steps before Robot A (Robot B's
    decision among them) took their share, and its order left 1,056 ms after that time."""
    clock = FrozenClock(datetime(2026, 12, 4, 1, 0, 1, 513000, tzinfo=UTC))
    ctx = WorkerContext(settings=None, db=None, clock=clock, worker_id="t")  # type: ignore[arg-type]
    seen: list[datetime] = []

    async def before_robot_a(*_: Any, **__: Any) -> list[str]:
        clock.advance(seconds=0.4)  # the steps before Robot A, at a busy close
        return []

    async def nothing(*_: Any, **__: Any) -> list[str]:
        return []

    async def no_candle(_ctx: Any) -> None:
        return None

    async def no_watch(_ctx: Any, seen_: Any, _until: float, done: Any = None) -> Any:
        return seen_

    async def robot_a(_ctx: Any, now: datetime) -> list[str]:
        seen.append(now)
        return []

    monkeypatch.setattr(gold_jobs, "CHECKS", 1)
    monkeypatch.setattr(gold_jobs, "_newest", no_candle)
    monkeypatch.setattr(gold_jobs, "watch_candles", no_watch)
    monkeypatch.setattr(gold_jobs, "hfm_now", before_robot_a)
    monkeypatch.setattr(gold_jobs, "test_now", robot_a)
    monkeypatch.setattr(sim, "watch", nothing)
    monkeypatch.setattr(sim, "decide", nothing)
    monkeypatch.setattr(predictions, "tick", nothing)
    monkeypatch.setattr(daily, "decide", nothing)
    monkeypatch.setattr(trend_sim, "decide", nothing)
    registry = Registry()
    gold_jobs.register(registry, ctx)
    await registry.handlers["gold.sim_tick"](ctx, {})
    assert seen == [datetime(2026, 12, 4, 1, 0, 1, 913000, tzinfo=UTC)]
