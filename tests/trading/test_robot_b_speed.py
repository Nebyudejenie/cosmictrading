"""S141f (the owner's decision of 2026-12-15): Robot B's order step stays fast however many
trades it has made.

The step runs from the moment of Robot B's decision to the moment its order is handed to its
bridge (the ``bridge_commands`` row, written only while the order's second has not passed). The
owner's 1-second rule judges exactly this part: an order whose second has passed is never sent.
On production the step's median went from 654 ms (2026-12-07) to 900 ms (2026-12-15), and on
2026-12-15 fifteen of Robot B's 41 entries were refused too late. Its largest cause grew with
every trade: each candle read every entry the robot had ever filled, one by one (about 10 ms more
per trade on production). The next one was the measuring of its edge, inside the order's second
whenever ten minutes had passed (ADR-058).

The gate runs production's own path (its Exness demo, learning mode, its own sizing, the risk
policy production had on 2026-11-28 with Robot B's own limits): ``TRADES`` trades in a row, each
closed by Exness at its target, the books flat and reconciled before the next; a quiet quarter of
an hour, with production's own jobs between; then up to 400 more past trades (``HISTORY``), copies
of the last one, about two weeks of Robot B's trading; then one more trade. It holds:
- the step's database statements, counted up to the hand-off: at most ``STATEMENTS`` for every
  trade, and no more with the long history than without it;
- how much each of those statements reads, from PostgreSQL's own account of it (``EXPLAIN
  ANALYZE``), at every size of the history, both as planned for its own values and as planned for
  any values (the plan PostgreSQL may settle on after five runs): no part of it may go through
  more than ``READS`` times the rows of the tables it reads. One read a past trade passes the
  count and fails here. Two did:
  S141f's own first version scanned the orders table for every past trade, and the robot's own
  results (``controls.results``) were summed again for every trade between 20 and 300 of them
  (163 ms at 250), so the sizes matter: PostgreSQL's plan changes with them;
- no measuring of the edge inside any step: the forward test's job, run here as it is registered,
  keeps it fresh, as on production (``gold.predictions_score``, every 5 minutes).
Neither depends on how busy the machine is. The step's time, wall clock and its own CPU, is
printed, not asserted: on the shared development machine the same statements took 0.5 to 3.7 s as
other programs' load swung, so a time limit would fail at random. The two emulated bridges run in
this same process, each posting its report and its fast lane every 20 ms (on production they run
on their own computer and post to the web server, not to the worker): they are held still from
the decision to the hand-off, so the printed time is the step's own.
"""

from __future__ import annotations

import json
import math
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from sqlalchemy import event, func, select
from sqlalchemy.engine.interfaces import CacheStats

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema import audit_events
from cosmic.db.schema_execution import (
    approvals,
    order_events,
    orders,
    trade_intents,
)
from cosmic.db.schema_trading import positions, risk_check_runs
from cosmic.gold import edge, robot_setup, warm
from cosmic.gold import jobs as gold_jobs
from cosmic.worker.registry import Registry
from tests.trading.test_gold_m1 import _setup
from tests.trading.test_hfm import paxg
from tests.trading.test_robots_on_exness import (
    BRIDGE_EXNESS_1,
    _exness_world,
    _later,
    _start,
    _terminals,
)

# as production ships: Binance paused, Exness's market, HFM's code dormant
pytestmark = [
    pytest.mark.keeps_binance_paused,
    pytest.mark.exness_market,
    pytest.mark.hfm_dormant,
]

STATEMENTS = 160  # its statements up to its hand-off, at most (S141f: 157 as production ships)
FIRST_MET = 38  # S141g: of those, the ones a restarted worker meets for the first time in its
# first order, at most, after its warm-up (34 as shipped, its writes first of all; 76 without it)
TRADES = 4
HISTORY = (50, 100, 200, 400)  # how many past trades are added before the last one, in stages
# The most rows any part of a statement may go through, in times the rows of the tables it reads.
# A statement that reads its tables a fixed number of times stays near 1; one that reads a table
# again for every past trade goes through it that many times.
READS = 5


@dataclass
class Step:
    """What Robot B's own task did, from its decision to the hand-off."""

    statements: list[tuple[str, Any]] = field(default_factory=list)
    first_met: int = 0  # statements compiled inside the step (SQLAlchemy had not seen them)
    off_lane: int = 0  # statements not on the robots' own connections
    started: float = 0.0
    cpu_started: float = 0.0
    handed: float = 0.0
    cpu_handed: float = 0.0
    at_mt5: float = 0.0

    @property
    def ms(self) -> float:
        return (self.handed - self.started) * 1000

    @property
    def cpu_ms(self) -> float:
        return (self.cpu_handed - self.cpu_started) * 1000


async def _next_minute(h: Any, emus: dict[str, Any]) -> None:
    """To one second after the next minute starts: a new 1-minute candle has just closed."""
    now = h.env.clock.now()
    target = now.replace(second=0, microsecond=0) + timedelta(minutes=1, seconds=1)
    await _later(h, emus, math.ceil((target - now).total_seconds()))


async def _filled(db: Database) -> int:
    async with db.connect() as conn:
        rows = await conn.execute(
            select(orders.c.id).where(orders.c.purpose == "ENTRY", orders.c.status == "FILLED")
        )
        return len(list(rows))


async def _held(db: Database, account_id: Any) -> list[Decimal]:
    async with db.connect() as conn:
        rows = await conn.execute(
            select(positions.c.quantity).where(
                positions.c.account_id == account_id, positions.c.quantity != 0
            )
        )
        return [r.quantity for r in rows]


async def _add_past_trades(
    su: asyncpg.Connection, intent_id: uuid.UUID, first: int, last: int
) -> None:
    """Past trades number ``first`` to ``last``: this closed one copied, a day earlier each time,
    with the rows the robots read by trade. Its money (the ledger), audit events and messages are
    not copied, so the account's balance stays its own. The copies are of valid rows, so triggers
    and foreign keys are not run for them."""
    its_orders = "SELECT id FROM orders WHERE intent_id = $1"
    found = {
        "trade_intents": await su.fetch("SELECT * FROM trade_intents WHERE id = $1", intent_id),
        **{
            t: await su.fetch(f"SELECT * FROM {t} WHERE intent_id = $1", intent_id)  # noqa: S608
            for t in ("risk_check_runs", "approval_packets", "approvals", "orders")
        },
        **{
            t: await su.fetch(f"SELECT * FROM {t} WHERE order_id IN ({its_orders})", intent_id)  # noqa: S608
            for t in ("order_events", "fills")
        },
        "post_trade_reviews": await su.fetch(
            "SELECT * FROM post_trade_reviews WHERE intent_id = $1", intent_id
        ),
    }
    assert all(found.values()), {t: len(rows) for t, rows in found.items()}
    own = {r["id"] for rows in found.values() for r in rows}
    unique = {
        t: {
            r["attname"]
            for r in await su.fetch(
                """SELECT a.attname FROM pg_index i
                   JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
                   WHERE i.indrelid = $1::text::regclass AND i.indisunique
                     AND a.atttypid IN ('text'::regtype, 'varchar'::regtype)""",
                t,
            )
        }
        for t in found
    }

    def moved(table: str, column: str, value: Any, k: int) -> Any:
        if isinstance(value, uuid.UUID) and value in own:
            return uuid.uuid5(value, str(k))
        if isinstance(value, datetime):
            return value - timedelta(days=k)
        if column in unique[table] and value is not None:
            return f"{value}-{k}"
        return value

    async with su.transaction():
        await su.execute("SET LOCAL session_replication_role = 'replica'")
        for t, rows in found.items():
            await su.copy_records_to_table(
                t,
                columns=list(rows[0].keys()),
                records=[
                    tuple(moved(t, c, v, k) for c, v in r.items())
                    for k in range(first, last + 1)
                    for r in rows
                ],
            )
    for t in found:  # as production's own housekeeping does after many new rows
        await su.execute(f"ANALYZE {t}")


def _parts(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield plan
    for part in plan.get("Plans", ()):
        yield from _parts(part)


def _rows(part: dict[str, Any]) -> float:
    """The rows this part of a plan went through, every time it ran: those it gave and those it
    read and dropped."""
    dropped = sum(
        part.get(f"Rows Removed by {why}", 0) for why in ("Filter", "Join Filter", "Index Recheck")
    )
    return float((part["Actual Rows"] + dropped) * part["Actual Loops"])


def _literal(value: Any) -> str:
    """A value as ``EXECUTE`` takes it: text, which its parameter's own type reads."""
    if value is None:
        return "NULL"
    if isinstance(value, list | tuple):
        value = "{" + ",".join(json.dumps(str(v)) for v in value) + "}"
    return "'" + str(value).replace("'", "''") + "'"


async def _plans(conn: Any, sql: str, values: Any) -> list[dict[str, Any]]:
    """The statement run and explained in both ways the robot can meet it, then rolled back: as
    planned for these very values, and as planned for any values. The driver keeps each statement
    prepared on its connection, and after five runs PostgreSQL may settle on the second one."""
    explain = "EXPLAIN (ANALYZE, FORMAT JSON) "
    given = f"({', '.join(_literal(v) for v in values)})" if values else ""
    found = [(await conn.exec_driver_sql(explain + sql, values)).scalar_one()]
    await conn.exec_driver_sql("SET LOCAL plan_cache_mode = force_generic_plan")
    await conn.exec_driver_sql(f"PREPARE gate_read AS {sql}")
    found.append((await conn.exec_driver_sql(f"{explain} EXECUTE gate_read{given}")).scalar_one())
    await conn.exec_driver_sql("DEALLOCATE gate_read")
    await conn.rollback()
    return [(json.loads(x) if isinstance(x, str) else x)[0]["Plan"] for x in found]


async def _over_read(
    db: Database, su: asyncpg.Connection, statements: list[tuple[str, Any]]
) -> tuple[list[str], float, str]:
    """The step's reads that go through more than ``READS`` times the rows of their tables, in
    either of their two plans (``_plans``); and the rows the largest goes through, with a line
    on it."""
    over: list[str] = []
    largest = (0.0, "")
    size: dict[str, int] = {}
    async with db.engine.connect() as conn:
        for sql, values in statements:
            if not sql.lstrip().upper().startswith(("SELECT", "WITH")) or "pg_advisory" in sql:
                continue
            parts = [part for plan in await _plans(conn, sql, values) for part in _parts(plan)]
            tables = {p["Relation Name"] for p in parts if "Relation Name" in p}
            for t in tables - size.keys():
                size[t] = await su.fetchval(f'SELECT count(*) FROM "{t}"')  # noqa: S608
            most = max(_rows(p) for p in parts)
            all_rows = sum(size[t] for t in tables)
            line = f"{most:.0f} rows gone through of {all_rows} in {sorted(tables)}: {sql[:160]}"
            largest = max(largest, (most, line))
            if most > READS * max(all_rows, 100):
                over.append(line)
    return over, *largest


@pytest.fixture
async def worker_db(settings: Settings, db: Database) -> AsyncIterator[Database]:
    """The database as the worker opens it: the robots' step on its own connections (S141g)."""
    made = Database.from_settings(settings, lane=True)
    yield made
    await made.dispose()


async def _written(db: Database) -> list[int]:
    """How many rows an order writes there are: none may come of the warm-up."""
    async with db.connect() as conn:
        return [
            int(await conn.scalar(select(func.count()).select_from(t)) or 0)
            for t in (trade_intents, approvals, orders, order_events, risk_check_runs, audit_events)
        ]


async def test_robot_b_s_order_step_stays_within_its_budget_as_its_trades_add_up(
    settings: Settings,
    worker_db: Database,
    superuser_conn: asyncpg.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, lane = worker_db, worker_db.lane
    assert lane is not None
    h, emus, adapters, w = await _exness_world(settings, db)
    t1 = emus[BRIDGE_EXNESS_1]
    edge.forget()
    mine: ContextVar[Step | None] = ContextVar("mine", default=None)  # only the step's own work
    steps: list[Step] = []
    measured_in_step: list[int] = []
    measure = edge._measure_robot_b

    async def counted_measure(*args: Any, **kwargs: Any) -> Any:
        if mine.get() is not None:
            measured_in_step.append(len(steps))
        return await measure(*args, **kwargs)

    monkeypatch.setattr(edge, "_measure_robot_b", counted_measure)
    real_send = t1.order_send

    def order_send(request: dict[str, Any]) -> Any:
        if steps and not steps[-1].at_mt5:  # the robot's own safety check trades before any step
            steps[-1].at_mt5 = time.monotonic()
        return real_send(request)

    t1.order_send = order_send  # type: ignore[method-assign]

    def exness_moves(bid: str, ask: str) -> None:
        t1.move("XAUUSD", bid, ask)
        t1.now_ms -= 1000  # its clock stays with the server's (``move`` adds a second)

    async with _terminals(h, emus, tmp_path) as (_, silent):

        def statement(
            conn: Any, _cursor: Any, sql: str, values: Any, context: Any, *_: Any
        ) -> None:
            step = mine.get()
            if step is None or step.handed:
                return
            step.off_lane += conn.engine is not lane.sync_engine
            step.first_met += context is not None and context.cache_hit is CacheStats.CACHE_MISS
            if sql.lstrip().upper().startswith("INSERT INTO BRIDGE_COMMANDS"):
                step.handed, step.cpu_handed = time.monotonic(), time.process_time()
                silent.clear()  # the bridges again: the order's own bridge takes it from here
            else:
                step.statements.append((sql, values))

        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        registry = Registry()
        gold_jobs.register(registry, h.ctx)

        async def jobs_between_trades() -> None:
            """What production's own jobs do between trades, outside any step: the account
            reconciled, and the forward test's job."""
            assert (await h.env.svc.reconciler.reconcile(m.account_id, trigger="test")).passed
            await registry.handlers["gold.predictions_score"](h.ctx, {})

        async def a_trade_s_step() -> Step:
            """A new candle with a BUY setup: Robot B decides, and its order reaches MT5."""
            await _next_minute(h, emus)
            await _setup(w)
            # the cross-venue reference stays fresh, as production's (R10 refuses a stale one)
            await paxg(db, h.env.clock, "4100.10", "4100.40")
            step = Step(started=time.monotonic(), cpu_started=time.process_time())
            steps.append(step)
            silent.update(emus)  # held still from the decision to the hand-off
            token = mine.set(step)
            try:
                decided = await gold_jobs.hfm_now(h.ctx, h.env.clock.now(), selftest=False)
            finally:
                mine.reset(token)
                silent.clear()
            assert decided == [f"{m.id}:PROPOSED"], (len(steps), decided)
            assert step.handed, f"trade {len(steps)} was never handed to its bridge"
            assert step.at_mt5, f"trade {len(steps)} never reached MT5"
            return step

        # A quiet minute first, then the forward test's job: the first trade finds the robot's
        # edge measured, as every trade does on production.
        await _next_minute(h, emus)
        await _setup(w)
        await w.candles("1m", [4100.0] * 240, 0.3)
        await paxg(db, h.env.clock, "4100.10", "4100.40")
        assert await gold_jobs.hfm_now(h.ctx, h.env.clock.now(), selftest=False) == [f"{m.id}:WAIT"]
        await jobs_between_trades()
        assert not edge.robot_b_due(h.env.clock.now()), "the job did not measure the edge"

        async def closed_at_its_target(n: int) -> None:
            for _ in range(4):  # filled and protected, booked
                await h.env.svc.execution.run_cycle()
            assert await _filled(db) == n, f"trade {n} was not filled"
            exness_moves("4110.00", "4110.30")  # its take-profit: closed by Exness
            await _later(h, emus, 2)
            for _ in range(4):
                await h.env.svc.execution.run_cycle()
            assert not t1.positions, f"trade {n} is still open at Exness"
            assert await _held(db, m.account_id) == [], f"trade {n} is still in the books"
            exness_moves("4100.10", "4100.40")
            await jobs_between_trades()

        for engine in (db.engine, lane):
            event.listen(engine.sync_engine, "before_cursor_execute", statement)
        try:
            for i in range(TRADES):
                await a_trade_s_step()
                await closed_at_its_target(i + 1)
            for _ in range(3):  # longer than a kept edge lasts (``edge.FRESH``, 10 minutes)
                await _later(h, emus, 300)
                await jobs_between_trades()
            # The worker restarts (S141g): its connections and everything it had compiled or kept
            # are gone; it warms up, as it does before its first job; then the first order.
            await db.dispose()
            for engine in (db.engine, lane):
                engine.clear_compiled_cache()
            edge.forget()
            written = await _written(db)
            await warm.warm_up(h.ctx)
            assert await _written(db) == written, "the warm-up wrote something"
            restarted = await a_trade_s_step()
            await closed_at_its_target(TRADES + 1)
            async with db.connect() as conn:
                last = await conn.scalar(
                    select(trade_intents.c.id)
                    .where(trade_intents.c.account_id == m.account_id)
                    .order_by(trade_intents.c.created_at.desc())
                    .limit(1)
                )
            assert last is not None
            over: dict[int, list[str]] = {}
            first = 1
            for size in HISTORY:  # the last trade's own statements again, with a longer history
                await _add_past_trades(superuser_conn, last, first, size)
                over[size], *_ = await _over_read(db, superuser_conn, steps[-1].statements)
                first = size + 1
            after = await a_trade_s_step()
            over[HISTORY[-1] + 1], rows, largest = await _over_read(
                db, superuser_conn, after.statements
            )
        finally:
            for engine in (db.engine, lane):
                event.remove(engine.sync_engine, "before_cursor_execute", statement)
    counts = [len(s.statements) for s in steps]
    report = (
        f"Robot B's step, decision to hand-off: statements {counts} (the last with {HISTORY[-1]} "
        f"more past trades); ms {[round(s.ms) for s in steps]}, of them its own CPU "
        f"{[round(s.cpu_ms) for s in steps]}; the largest read: {largest}"
    )
    print(report)
    print(f"first met inside each step: {[s.first_met for s in steps]}")
    assert not any(s.off_lane for s in steps), "a part of the step was not on its own connections"
    assert restarted.first_met <= FIRST_MET, (
        f"the first order after a restart met {restarted.first_met} statements for the first time"
    )
    assert not measured_in_step, f"the edge was measured inside step(s) {measured_in_step}"
    assert max(counts) <= STATEMENTS, report
    # however many trades it has made: the last trade's step does no more than the second's
    assert counts[-1] <= counts[1], report
    assert rows >= HISTORY[-1], f"the step never read its past trades: {report}"
    assert not any(over.values()), "\n".join(
        f"with {size} past trades, a read that grows with them: {line}"
        for size, lines in over.items()
        for line in lines
    )
