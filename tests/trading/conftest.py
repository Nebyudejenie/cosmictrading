from __future__ import annotations

from collections.abc import AsyncIterator
from decimal import Decimal
from typing import Any

import asyncpg
import pytest
from sqlalchemy import event, func, select, text

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema import audit_events, notifications
from cosmic.db.schema_execution import (
    approval_packets,
    approvals,
    order_events,
    orders,
    trade_intents,
)
from cosmic.db.schema_trading import bridge_commands, risk_check_runs
from cosmic.gold import edge
from cosmic.trading.proposals import available_by_intent, entry_available
from tests.conftest import truncate_all


@pytest.fixture(autouse=True)
async def _clean_database(superuser_conn: asyncpg.Connection) -> AsyncIterator[None]:
    await truncate_all(superuser_conn)
    yield


@pytest.fixture(autouse=True)
async def _available_in_one_statement(_clean_database: None, db: Database) -> AsyncIterator[None]:
    """S141f: what each entry can still give an exit, read for all of them in one statement
    (``available_by_intent``, Robot B's every candle), is at the end of every trading test value
    for value what ``entry_available`` gives one entry at a time: over every flow these tests
    drive (fees paid in the asset bought, shorts, partial and working exits, stops, hand closes).
    Both are read in one REPEATABLE READ snapshot, so nothing a test left running can come
    between. An entry the one statement leaves out holds nothing."""
    yield
    async with db.engine.connect() as plain:
        conn = await plain.execution_options(isolation_level="REPEATABLE READ")
        async with conn.begin():
            in_one = available_by_intent()
            available = {
                r.intent_id: Decimal(r.available)
                for r in await conn.execute(select(in_one.c.intent_id, in_one.c.available))
            }
            holding = available_by_intent(holding=True)
            still = set((await conn.execute(select(holding.c.intent_id))).scalars())
            rows = list(
                await conn.execute(
                    select(
                        trade_intents.c.id,
                        trade_intents.c.side,
                        trade_intents.c.effect,
                        trade_intents.c.status,
                    )
                )
            )
            for r in rows:
                one_by_one = await entry_available(conn, r.id)
                assert available.get(r.id, Decimal(0)) == one_by_one, (
                    f"entry {r.id} ({r.side} {r.effect}, {r.status}): one statement gives "
                    f"{available.get(r.id)}, entry_available gives {one_by_one}"
                )
                assert (r.id in still) == (one_by_one > 0), (r.id, one_by_one)


@pytest.fixture
async def worker_db(settings: Settings, db: Database) -> AsyncIterator[Database]:
    """The database as the worker opens it: the robots' steps on their own connections (S141g)."""
    made = Database.from_settings(settings, lane=True)
    yield made
    await made.dispose()


class LaneWatch:
    """What the robots' own connections do (S141g): how many were opened and closed, and, of the
    statements a step runs, those not on them and those its connection had not prepared yet."""

    def __init__(self, db: Database) -> None:
        assert db.lane is not None
        self.db, self.lane = db, db.lane
        self.opened = self.closed = 0
        event.listen(self.lane.sync_engine, "connect", self._open)
        event.listen(self.lane.sync_engine, "close", self._close)

    def _open(self, *_: Any) -> None:
        self.opened += 1

    def _close(self, *_: Any) -> None:
        self.closed += 1

    def off_lane(self, conn: Any) -> bool:
        return conn.engine is not self.lane.sync_engine

    @staticmethod
    def unprepared(conn: Any, sql: str) -> bool:
        """Whether this statement's connection must still prepare it (SQLAlchemy's own record of
        what asyncpg prepared there)."""
        return sql not in conn.connection.dbapi_connection._prepared_statement_cache

    async def restarted(self) -> None:
        """As after a restart of the worker: no connection, and nothing compiled or kept."""
        await self.db.dispose()
        for engine in (self.db.engine, self.lane):
            engine.clear_compiled_cache()
        edge.forget()
        self.opened = self.closed = 0

    async def prepared(self) -> list[int]:
        """How many statements each of the two connections keeps prepared, by PostgreSQL's word."""
        count = text("SELECT count(*) FROM pg_prepared_statements")
        with self.db.own_lane():
            async with self.db.connect() as one, self.db.connect() as two:
                return [int(await c.scalar(count) or 0) for c in (one, two)]

    async def written(self) -> list[int]:
        """How many rows there are of what an order writes: none may come of a warm-up."""
        async with self.db.connect() as conn:
            return [
                int(await conn.scalar(select(func.count()).select_from(t)) or 0)
                for t in (
                    trade_intents,
                    approval_packets,
                    approvals,
                    orders,
                    order_events,
                    risk_check_runs,
                    bridge_commands,
                    notifications,
                    audit_events,
                )
            ]
