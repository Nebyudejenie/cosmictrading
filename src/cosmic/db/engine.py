"""Async engine and transaction helpers (SQLAlchemy Core over asyncpg)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from cosmic.core.config import Settings

# The robots' own lane (S141g): statements a connection of it keeps prepared. The order's step has
# about 100 different ones; a shared connection keeps the last 100 of every job's.
LANE_STATEMENTS = 500
LANE_CONNECTIONS = 2  # a step uses one at a time; two, as a run of the robots' loop may hand over
# to the next one in the middle of a step
_IN_LANE: ContextVar[bool] = ContextVar("cosmic_db_own_lane", default=False)
_READ_ONLY: ContextVar[bool] = ContextVar("cosmic_db_read_only", default=False)
_AT_MOST_MS: ContextVar[int | None] = ContextVar("cosmic_db_at_most_ms", default=None)
READ_ONLY = text("SET TRANSACTION READ ONLY")
AT_MOST = text("SELECT set_config('statement_timeout', :ms, true)")  # for its transaction only


class Database:
    """Owns the application engine. All business writes go through ``transaction()``.

    ``lane``: a second, small set of connections to the same database, for the work that must be
    done within a second (S141g). What runs inside ``own_lane()`` uses it, and nothing else does,
    so its statements stay prepared on its connections. On the shared ones the other jobs push
    them out (each connection keeps its last 100) and every connection is renewed after 30
    minutes: on production the order's reads took 350 ms on a connection that knew them, 460 ms
    once other jobs had used it, and 600 to 690 ms on a new one (2026-12-17). The same
    transactions, locks and checks either way."""

    def __init__(self, engine: AsyncEngine, lane: AsyncEngine | None = None) -> None:
        self.engine = engine
        self.lane = lane

    @classmethod
    def from_settings(
        cls, settings: Settings, *, database: str | None = None, lane: bool = False
    ) -> Database:
        server = {"application_name": f"cosmic-{settings.env.value}"}
        engine = create_async_engine(
            settings.app_dsn(database),
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_pool_size,
            pool_pre_ping=True,
            pool_recycle=1800,
            connect_args={"server_settings": server},
        )
        if not lane:
            return cls(engine)
        own = create_async_engine(
            settings.app_dsn(database),
            pool_size=LANE_CONNECTIONS,
            max_overflow=LANE_CONNECTIONS,  # never waits for a connection behind itself
            pool_use_lifo=True,  # the connection used last, the one that knows its statements
            pool_pre_ping=True,  # a broken one is replaced; a good one is never renewed
            connect_args={
                "server_settings": server,
                "prepared_statement_cache_size": LANE_STATEMENTS,
            },
        )
        return cls(engine, own)

    @contextmanager
    def own_lane(self) -> Iterator[None]:
        """What runs inside, in this task and in those it starts, uses the robots' own lane; on
        a ``Database`` made without one it changes nothing."""
        token = _IN_LANE.set(True)
        try:
            yield
        finally:
            _IN_LANE.reset(token)

    @contextmanager
    def read_only(self, *, at_most_ms: int | None = None) -> Iterator[None]:
        """Every transaction opened inside, whatever opens it, is READ ONLY: PostgreSQL itself
        refuses any write in it, and any row lock. Each ends with its transaction: nothing is
        left on the connection. ``at_most_ms``: PostgreSQL also ends any statement in it that runs
        longer (an error, which leaves the connection open; a cancellation here would close it)."""
        token, limit = _READ_ONLY.set(True), _AT_MOST_MS.set(at_most_ms)
        try:
            yield
        finally:
            _AT_MOST_MS.reset(limit)
            _READ_ONLY.reset(token)

    @staticmethod
    async def _as_asked(conn: AsyncConnection) -> None:
        """What ``read_only`` asks of a transaction, at its start."""
        if not _READ_ONLY.get():
            return
        await conn.execute(READ_ONLY)
        if (limit := _AT_MOST_MS.get()) is not None:
            await conn.execute(AT_MOST, {"ms": str(int(limit))})

    @property
    def _engine(self) -> AsyncEngine:
        return self.lane if self.lane is not None and _IN_LANE.get() else self.engine

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncConnection]:
        """READ COMMITTED transaction; commits on success, rolls back on error."""
        async with self._engine.begin() as conn:
            await self._as_asked(conn)
            yield conn

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[AsyncConnection]:
        async with self._engine.connect() as conn:
            await self._as_asked(conn)
            yield conn

    async def ping(self) -> bool:
        try:
            async with self.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    async def dispose(self) -> None:
        await self.engine.dispose()
        if self.lane is not None:
            await self.lane.dispose()
