"""S141e: the server's alarms that had no test (the reliability report of 2026-12-13): a broken
audit chain, the disk, the memory. Each is raised by its own job, reaches the portal and Telegram
once and again only when it gets worse, and ends by itself."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import asyncpg
import pytest

from cosmic.audit.service import Actor, record
from cosmic.core.clock import FrozenClock
from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.ops import resources
from cosmic.trading.context_builder import critical_categories
from cosmic.trading.risk.checks import Status, incidents_check
from cosmic.worker import jobs
from cosmic.worker.context import WorkerContext
from tests.alarms import Alarm, alarm, on_telegram, told
from tests.helpers import make_user

CHAIN, DISK, MEMORY = "audit.chain_broken", "ops.disk_pressure", "ops.memory_pressure"
MIB = 1_048_576


@pytest.fixture
async def ctx(settings: Settings, db: Database, clock: FrozenClock) -> WorkerContext:
    await make_user(db, clock)
    await on_telegram(db)
    return WorkerContext(settings=settings, db=db, clock=clock, worker_id="t")


async def _run(ctx: WorkerContext, kind: str, key: str) -> Alarm | None:
    """The worker's job, as it is scheduled; then the alarm it keeps."""
    await jobs.build_registry(ctx).handlers[kind](ctx, {})
    return await alarm(ctx.db, key)


async def test_a_broken_audit_chain_is_said_and_stops_new_trades_until_it_verifies(
    ctx: WorkerContext, superuser_conn: asyncpg.Connection
) -> None:
    """One stored event altered behind the application's back: the hourly check names it, the
    owner is told once, and R15 refuses new trades on every account while the alarm is open.
    Put back exactly as it was, the chain verifies and the alarm ends."""
    db, clock = ctx.db, ctx.clock
    async with db.transaction() as conn:
        seqs = [
            await record(conn, action=f"test.{i}", actor=Actor.system("t"), occurred_at=clock.now())
            for i in range(3)
        ]

    async def write(payload: str) -> None:
        async with superuser_conn.transaction():  # around the append-only triggers
            await superuser_conn.execute("SET LOCAL session_replication_role = replica")
            await superuser_conn.execute(
                "UPDATE audit_events SET payload = $1::text::jsonb WHERE seq = $2",
                payload,
                seqs[1],
            )

    assert await _run(ctx, "ops.audit_verify", CHAIN) is None
    real = await superuser_conn.fetchval(
        "SELECT payload::text FROM audit_events WHERE seq = $1", seqs[1]
    )
    await write('{"forged": true}')
    for _ in range(2):  # the next hour finds it again: not said twice
        said = await _run(ctx, "ops.audit_verify", CHAIN)
        assert said is not None
        assert (said.severity, said.category, said.status) == ("CRITICAL", "SECURITY", "OPEN")
        assert said.title == "Audit hash chain verification failed"
        assert said.sent == told("CRITICAL")
        assert f"at event {seqs[1]}: content hash mismatch" in said.says["what_happened"]
    async with db.connect() as conn:
        r15 = incidents_check(await critical_categories(conn))
    assert r15.status is Status.FAIL
    assert "New trades are refused on every account" in said.says["risk_now"]
    await write(real)
    ended = await _run(ctx, "ops.audit_verify", CHAIN)
    assert ended is not None and ended.status == "RESOLVED"
    assert (ended.resolution or "").startswith("chain verified (")


async def test_a_filling_disk_is_said_at_15_percent_and_again_at_10(
    ctx: WorkerContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    free = [0]
    monkeypatch.setattr(
        resources,
        "shutil",
        SimpleNamespace(disk_usage=lambda _p: SimpleNamespace(total=100, free=free[0])),
    )

    async def at(pct: int) -> Alarm | None:
        free[0] = pct
        return await _run(ctx, "ops.disk_check", DISK)

    assert await at(15) is None
    for pct in (14, 12):  # low, and lower: one message
        low = await at(pct)
        assert low is not None
        assert (low.severity, low.category, low.status) == ("WARNING", "OPS", "OPEN")
        assert low.sent == told("WARNING")
        assert low.says["title"] == "Disk space low (14.0% free)"
    worst = await at(9)
    assert worst is not None and worst.severity == "CRITICAL"
    assert worst.sent == told("WARNING", "CRITICAL")
    assert worst.says["title"] == "Disk space low (9.0% free)"
    ended = await at(15)
    assert ended is not None and (ended.status, ended.resolution) == ("RESOLVED", "free 15.0%")
    again = await at(14)  # a new fall is a new alarm
    assert again is not None and again.status == "OPEN" and again.sent == told("WARNING")


async def test_memory_running_short_is_said_before_the_container_is_killed(
    ctx: WorkerContext, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """At 85 % of the worker's own limit, and again at 95 %. A reading that cannot be had changes
    nothing: an open alarm is never ended on a guess."""
    monkeypatch.setattr(
        jobs,
        "memory_status",
        lambda: resources.memory_status(cgroup=tmp_path, meminfo=tmp_path / "none"),
    )

    async def at(pct: int | None) -> Alarm | None:
        if pct is None:
            (tmp_path / "memory.current").unlink()
        else:
            (tmp_path / "memory.max").write_text(f"{1000 * MIB}\n")
            (tmp_path / "memory.current").write_text(f"{pct * 10 * MIB}\n")
            (tmp_path / "memory.stat").write_text("anon 1\ninactive_file 0\n")
        return await _run(ctx, "ops.memory_check", MEMORY)

    assert await at(84) is None
    low = await at(85)
    assert low is not None
    assert (low.severity, low.category, low.status) == ("WARNING", "OPS", "OPEN")
    assert low.title == "Memory short (85.0% of the container's limit in use)"
    assert "(850 of 1000 MiB)" in low.says["what_happened"]
    worst = await at(95)
    assert worst is not None and worst.severity == "CRITICAL"
    assert worst.sent == told("WARNING", "CRITICAL")
    unread = await at(None)
    assert unread is not None and unread.status == "OPEN"
    ended = await at(50)
    assert ended is not None and (ended.status, ended.resolution) == ("RESOLVED", "50.0% in use")
