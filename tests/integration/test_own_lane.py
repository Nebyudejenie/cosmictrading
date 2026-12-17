"""S141g: the robots' step has its own small set of database connections (``Database.own_lane``), which
keep its statements prepared while the other jobs use theirs; and the warm-up's transactions are READ
ONLY by PostgreSQL's own word (``Database.read_only``)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from cosmic.core.config import Settings
from cosmic.db.engine import LANE_CONNECTIONS, LANE_STATEMENTS, Database

PID = text("SELECT pg_backend_pid()")
PREPARED = text("SELECT count(*) FROM pg_prepared_statements")


@pytest.fixture
async def two(settings: Settings, db: Database) -> AsyncIterator[Database]:
    """The worker's database object: the shared connections, and the robots' own."""
    made = Database.from_settings(settings, lane=True)
    try:
        yield made
    finally:
        await made.dispose()


async def _pid(db: Database) -> int:
    async with db.connect() as conn:
        return int(await conn.scalar(PID) or 0)


async def test_the_step_and_what_it_starts_use_the_lane_and_nothing_else_does(
    two: Database,
) -> None:
    shared = await _pid(two)
    with two.own_lane():
        own = await _pid(two)
        inside = await asyncio.create_task(_pid(two))  # a task the step starts goes with it
        async with two.transaction() as conn:
            written = int(await conn.scalar(PID) or 0)
    assert own != shared and {inside, written} == {own}  # the one used last, again
    assert await _pid(two) == shared  # outside, the shared ones again

    async def another_job() -> int:
        await asyncio.sleep(0)
        return await _pid(two)

    job = asyncio.create_task(another_job())  # started before the step, running beside it
    with two.own_lane():
        assert await _pid(two) == own
        assert await job != own


async def test_without_a_lane_everything_uses_the_shared_connections(db: Database) -> None:
    assert db.lane is None
    with db.own_lane():
        for opened in (db.transaction, db.connect):
            async with opened() as conn:
                assert conn.sync_connection is not None
                assert conn.sync_connection.engine is db.engine.sync_engine
                assert await conn.scalar(PID)


async def test_the_lane_keeps_more_statements_prepared_than_a_step_has(two: Database) -> None:
    """A connection keeps its last 100 statements prepared by default; the order's step has about
    as many of its own, so on a shared connection every other job's pushed them out."""
    assert LANE_STATEMENTS >= 400 and LANE_CONNECTIONS == 2

    async def kept(n: int) -> int:
        async with two.connect() as conn:
            for i in range(n):
                await conn.exec_driver_sql(f"SELECT {i} AS s141g_{i}")
            return int(await conn.scalar(PREPARED) or 0)

    assert await kept(150) <= 110  # the last 100, and a few of the driver's own
    with two.own_lane():
        assert await kept(150) >= 150


async def test_read_only_refuses_every_write_and_lock_then_leaves_nothing_behind(
    two: Database,
) -> None:
    with two.own_lane():
        own = await _pid(two)
        with two.read_only():
            for opened in (two.transaction, two.connect):
                for refused in (
                    "INSERT INTO notifications (id) VALUES (gen_random_uuid())",
                    "UPDATE trade_intents SET status = 'APPROVED'",
                    "SELECT id FROM orders FOR UPDATE",
                ):
                    with pytest.raises(DBAPIError, match="read-only transaction"):
                        async with opened() as conn:
                            await conn.execute(text(refused))
            assert await _pid(two) == own
        # the same connection, outside: it writes again (in a transaction rolled back here)
        async with two.connect() as conn:
            assert int(await conn.scalar(PID) or 0) == own
            assert await conn.scalar(text("SHOW transaction_read_only")) == "off"
            await conn.execute(text("UPDATE trade_intents SET status = status"))
            await conn.rollback()
