from __future__ import annotations

from collections.abc import AsyncIterator
from decimal import Decimal

import asyncpg
import pytest
from sqlalchemy import select

from cosmic.db.engine import Database
from cosmic.db.schema_execution import trade_intents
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
