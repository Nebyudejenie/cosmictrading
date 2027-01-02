"""The robots' step warmed up before they decide (S141g, the owner's decision of 2026-12-16).

The first order after a restart was too late: 18 s after the worker started, every part of the step
took longer, because each of its statements was compiled and prepared for the first time inside the
order's one second (production, 2026-12-16 14:36 UTC: 1,259 ms against 590 to 980). So, once, before
the worker starts its jobs, this asks the database what each robot's order asks, on each of the
robots' own connections (``Database.own_lane``), where the statements then stay prepared. It uses
one connection at a time, as a step does, so the ones it prepares are the ones the robots get.

It only reads. Every transaction opened here is READ ONLY (``Database.read_only``), so PostgreSQL
refuses any write and any row lock: no proposal, approval or order can come of it. It decides
nothing and keeps only the robots' measured edges, as a decision does. What fails costs nothing but
speed: a read that raises is named in the log's warning and the next one is asked, one robot's
trouble never leaves the other cold, and after ``AT_MOST`` the robots start as before.

A robot whose account has no order yet (a new one) is warmed up all the same: what its order
would read about itself is asked about an id that is no row's (Qodo's review of cfed93e)."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.errors import ConflictError, NotFoundError
from cosmic.core.logs import get_logger
from cosmic.core.money import ZERO
from cosmic.db.engine import LANE_CONNECTIONS
from cosmic.db.schema_execution import approvals, orders, trade_intents
from cosmic.gold import (
    controls,
    daily,
    edge,
    golds_clock,
    golds_clock_step,
    hfm_demo,
    hfm_selftest,
    predictions,
    second_opinion,
    sim,
    trend_cd,
    trend_cd_step,
    trend_test,
)
from cosmic.gold.home import of as home_of
from cosmic.market import data as md
from cosmic.market import hfm_candles
from cosmic.trading import connections, mandates
from cosmic.trading import orders as orders_
from cosmic.trading.accounts import Account, get_account
from cosmic.trading.authority import get_state
from cosmic.trading.brokers.mt5_bridge import FAST_VERSION, HfmBridgeAdapter, purpose_of
from cosmic.trading.context_builder import build_context
from cosmic.trading.policy import active_policy
from cosmic.trading.proposals import get_intent, latest_packet
from cosmic.trading.risk.context import Effect, OrderRequest, Stage
from cosmic.worker.context import WorkerContext

log = get_logger(__name__)

AT_MOST = timedelta(seconds=10)
# The rules whose reads the warm-up knows; an unknown one is never warmed with another's reads.
# Robots A and B first, both rounds on both connections, exactly as without the others. Only then
# Robots C and D (S151e): the first of them that runs, once, as both ask the same statements. No
# read of theirs starts later than ``CD_LEFT`` before ``AT_MOST``; PostgreSQL ends any statement of
# theirs after ``CD_READ_MS``, and ``AT_MOST`` does not cut them off, as a cut-off closes the
# connection it falls on, one Robots A and B were just warmed on. Only a database that hangs is left
# after ``CD_HANGS``, so the worker always starts. Robot B's Gold's Clock comes last, by the same
# rules (GC-2): it trades once a day, and its one slow read is done before its order's second.
WARMED = frozenset({mandates.GOLD_TREND_BUY, mandates.GOLD_M1})
WARMED_CD = (mandates.GOLD_TREND_C, mandates.GOLD_TREND_D)
WARMED_CLOCK = (mandates.GOLD_CLOCK,)
CD_LEFT = 2.0  # seconds
CD_READ_MS = 400
CD_HANGS = 10.0  # seconds after the last moment a read of theirs may start
ROUNDS = 2  # the second finds every statement prepared, and its time shows it (the log)
REFUSED = "25006"  # PostgreSQL's code for a write or a row lock in a READ ONLY transaction
NO_ORDER = "ct-NO-ORDER-YET-E"  # a client order ID no order has: before a robot's first order


@dataclass
class Warmed:
    """What a warm-up did, for the log."""

    rounds_ms: list[int] = field(default_factory=list)
    asked: int = 0
    refused: int = 0  # the row locks: PostgreSQL refuses them here, once they are prepared
    absent: int = 0  # no row, asked about an id that is no row's: no order yet
    failed: dict[str, str] = field(default_factory=dict)  # a read that raised, and what it raised
    ended: str | None = None  # why it ended early, or None
    until: float | None = None  # ``time.monotonic()``: no read starts after it (C, D, the clock)
    skipped: int = 0  # reads not started for it: slower, never wrong

    def raised(
        self, what: str, exc: Exception, *, lock: bool = False, absent: bool = False
    ) -> None:
        """A read that raised: a lost connection ends the warm-up; a refusal is expected only of
        a row lock (``lock``), and no row only where none can be (``absent``); anything else,
        a write refused too, is kept by name, and the next read goes on."""
        if isinstance(exc, DBAPIError):
            if exc.connection_invalidated:
                raise exc
            if lock and getattr(exc.orig, "sqlstate", None) == REFUSED:
                self.refused += 1
                return
        if absent and isinstance(exc, NotFoundError | ConflictError):
            self.absent += 1
            return
        self.failed.setdefault(what, f"{type(exc).__name__}: {exc}"[:200])

    def late(self) -> bool:
        return self.until is not None and time.monotonic() > self.until

    async def ask(
        self,
        what: str,
        read: Callable[[], Awaitable[object]],
        conn: AsyncConnection | None = None,
        *,
        lock: bool = False,
        absent: bool = False,
    ) -> None:
        """One read: on ``conn`` in its own savepoint, so the next goes on after one that raised;
        without it, the read opens its own transaction."""
        if self.late():
            self.skipped += 1
            return
        self.asked += 1
        try:
            if conn is None:
                await read()
            else:
                async with conn.begin_nested():
                    await read()
        except Exception as exc:
            self.raised(what, exc, lock=lock, absent=absent)


async def warm_up(ctx: WorkerContext) -> Warmed:
    """Every robot's reads, on each of the lane's connections; never raises."""
    started = time.monotonic()
    w = Warmed()
    try:
        async with asyncio.timeout(AT_MOST.total_seconds()):
            with ctx.db.own_lane(), ctx.db.read_only():
                for _ in range(ROUNDS):
                    at = time.monotonic()
                    await _each_connection(ctx, w, LANE_CONNECTIONS)
                    w.rounds_ms.append(round((time.monotonic() - at) * 1000))
        w.until = started + AT_MOST.total_seconds() - CD_LEFT
        hangs = max(w.until - time.monotonic(), 0) + CD_HANGS
        async with asyncio.timeout(hangs):
            with ctx.db.own_lane(), ctx.db.read_only(at_most_ms=CD_READ_MS):
                await _each_connection(ctx, w, LANE_CONNECTIONS, WARMED_CD)
                await _each_connection(ctx, w, LANE_CONNECTIONS, WARMED_CLOCK)
    except Exception as exc:  # a database outage, a slow start: the robots start all the same
        w.ended = f"{type(exc).__name__}: {exc}"[:200]
    said: dict[str, Any] = {
        "rounds_ms": w.rounds_ms,
        "total_ms": round((time.monotonic() - started) * 1000),
        "asked": w.asked,
        "refused": w.refused,
        "absent": w.absent,
        "skipped": w.skipped,
    }
    if w.ended is None and not w.failed:
        log.info("robots_warmed_up", **said)
    else:  # an order may meet some of its statements for the first time: slower, never wrong
        log.warning("robots_warm_up_incomplete", ended=w.ended, failed=w.failed, **said)
    return w


async def _each_connection(
    ctx: WorkerContext, w: Warmed, left: int, rules: Collection[str] = WARMED
) -> None:
    """The reads on the connection the lane gives now, the same one for each transaction because
    it gives the one used last; then, while that one is held, on the next."""
    if w.late():
        w.skipped += 1
        return
    await _robots(ctx, w, rules)
    if left > 1:
        async with ctx.db.connect():
            await _each_connection(ctx, w, left - 1, rules)


async def _robots(ctx: WorkerContext, w: Warmed, rules: Collection[str] = WARMED) -> None:
    async with ctx.db.connect() as conn:
        running = await mandates.active_mandates(conn, ctx.clock.now())
    asked = [m for m in running if m.strategy_key in rules]
    if rules is WARMED_CD:  # the first of them: the other asks the same statements
        asked = sorted(asked, key=lambda m: WARMED_CD.index(m.strategy_key))[:1]
    for m in asked:
        sent: tuple[Account, uuid.UUID, str] | None = None
        async with ctx.db.connect() as conn:
            try:
                sent = await _order_reads(ctx, w, conn, m)
            except Exception as exc:  # its account, its gold or the policy could not be read
                w.raised(m.strategy_key, exc)
        if sent is not None:
            await _sending_reads(ctx, w, m, *sent)


async def _order_reads(
    ctx: WorkerContext, w: Warmed, conn: AsyncConnection, m: mandates.Mandate
) -> tuple[Account, uuid.UUID, str] | None:
    """What the decision, the risk checks, the approval and the order's own checks of this robot
    read, asked about its account's last entry that became an order. Not its last proposal: one
    that was refused has no approval packet and no order (Qodo's review of PR #14). With no order
    yet, about an id that is no row's: the same statements (Qodo's review of cfed93e). Gives back
    what the reads before the hand-off need: the account, its gold and the order's client ID."""
    now = ctx.clock.now()
    account = await get_account(conn, account_id=m.account_id)
    cd = trend_cd.PROFILES.get(m.strategy_key)
    # Robots C and D decide at Robot A's price; every other robot at its own terminal's
    home = trend_cd_step.home_of(account) if cd is not None and not cd.clock else home_of(account)
    inst = await md.instrument_by_key(conn, home.gold)
    version, policy = await active_policy(conn)
    authority = await get_state(conn)

    async def ask(
        what: str,
        read: Callable[[], Awaitable[object]],
        *,
        lock: bool = False,
        absent: bool = False,
    ) -> None:
        await w.ask(f"{m.strategy_key}: {what}", read, conn, lock=lock, absent=absent)

    await ask("run", lambda: mandates.get_mandate(conn, m.id))
    await ask("account", lambda: get_account(conn, alias=account.alias))
    await ask("price", lambda: sim.price_now(conn, now, bridge=home.prices, symbol=home.symbol))
    await ask("held", lambda: hfm_demo._held_entries(conn, account, inst.id, {str(m.id)}, "BUY"))
    await ask("in flight", lambda: hfm_demo._in_flight(conn, account, inst.id))
    ctl = await controls.get(conn, m.id)
    if ctl is not None:
        rules = ctl
        await ask("results", lambda: controls.results(conn, m, rules, now, [], ZERO, ZERO))
    await ask("balance", lambda: hfm_demo.balance_base(conn, account, now))
    if m.strategy_key == mandates.GOLD_TREND_BUY:  # Robot A
        await ask("candles", lambda: trend_test.reading_now(conn, now, sell=True))
        await ask("best", lambda: trend_test.below_best(conn, account, m, now))
        await ask("fast path", lambda: trend_test.lane_problem(conn, account, now))
        await ask("edge", lambda: edge.robot_a(conn, now))
    elif cd is not None and cd.clock:  # Robot B's Gold's Clock (GC-2)
        clock = cd
        await ask("hours", lambda: hfm_candles.candles(conn, "1h", golds_clock.HOURS))
        await ask("decisions", lambda: golds_clock_step.rows_since(conn, m, now))
        await ask("on its way", lambda: golds_clock_step._on_its_way(conn, m))
        await ask(
            "standing", lambda: trend_cd.standing(conn, clock, account, m, now, policy=policy)
        )
        await ask("stored price", lambda: daily._checks_can_see(conn, inst.id, inst.venue_key, now))
        await ask("report", lambda: hfm_selftest._report(conn, account.id))
        await ask(
            "fast path",
            lambda: trend_test.lane_problem(conn, account, now, terminal=clock.terminal),
        )
    elif cd is not None:  # Robot C or D (S151e)
        its = cd
        await ask("candle", lambda: hfm_candles.newest_complete(conn, "15m"))
        await ask("candles", lambda: trend_test.reading_now(conn, now, sell=True))
        await ask("standing", lambda: trend_cd.standing(conn, its, account, m, now, policy=policy))
        await ask("market price", lambda: sim.price_now(conn, now))
        await ask(
            "fast path", lambda: trend_test.lane_problem(conn, account, now, terminal=its.terminal)
        )
    else:  # Robot B (``WARMED`` lets no other rule here)
        ones = predictions.CANDLES["1m"]
        await ask("runs", lambda: hfm_demo.gold_mandates(conn, now))
        await ask("candle", lambda: hfm_candles.newest_complete(conn, "1m"))
        await ask("candles", lambda: hfm_candles.candles(conn, "1m", ones))
        await ask("bridge", lambda: hfm_demo._bridge_version(conn, home.own))
        await ask(
            "fast path", lambda: hfm_demo.fast_path_problem(conn, now, FAST_VERSION, home.own)
        )
        await ask("opinion", lambda: second_opinion.fresh(conn, now))
        await ask("edge", lambda: edge.remeasure_robot_b(conn, now))
    # as at an approval, which leaves its own trade out (here an id that is no trade's)
    await ask("usage", lambda: mandates.usage(conn, m, now, exclude=m.id))
    await ask("swap", lambda: mandates.swap_reserve(conn, m, now))
    await ask("connection", lambda: connections.entry_problem(conn, home.own, now))
    last = (
        await conn.execute(
            select(
                trade_intents,
                orders.c.id.label("order_id"),
                orders.c.client_order_id.label("entry_client_id"),
            )
            .join(
                orders, and_(orders.c.intent_id == trade_intents.c.id, orders.c.purpose == "ENTRY")
            )
            .where(trade_intents.c.account_id == account.id)
            .order_by(orders.c.created_at.desc())
            .limit(1)
        )
    ).first()
    if last is None:  # a robot's first order: the risk checks read by account, gold and side only
        request = OrderRequest(
            account_alias=account.alias,
            instrument_key=inst.canonical_key,
            side="BUY",
            effect=Effect.OPEN,
            quantity=ZERO,
            order_type="LIMIT",
            limit_price=ZERO,
            time_in_force="IOC",
            price_band_low=ZERO,
            price_band_high=ZERO,
            max_slippage_bps=ZERO,
        )
        intent_id, order_id, client_order_id = m.id, m.id, NO_ORDER  # no trade's, no order's
    else:
        request = OrderRequest(
            account_alias=account.alias,
            instrument_key=inst.canonical_key,
            side=last.side,
            effect=Effect(last.effect),
            quantity=last.quantity,
            order_type=last.order_type,
            limit_price=last.limit_price,
            time_in_force=last.time_in_force,
            price_band_low=last.price_band_low,
            price_band_high=last.price_band_high,
            max_slippage_bps=last.max_slippage_bps,
        )
        intent_id, order_id, client_order_id = last.id, last.order_id, last.entry_client_id
    no_order = last is None
    await ask(
        "risk checks",
        lambda: build_context(
            conn,
            account=account,
            inst=inst,
            request=request,
            stage=Stage.PRE_APPROVAL,
            mode=authority.mode,
            policy_version=version,
            policy=policy,
            now=now,
        ),
    )
    await ask("packet", lambda: latest_packet(conn, intent_id), absent=no_order)
    await ask("intent", lambda: get_intent(conn, intent_id), absent=no_order)
    await ask("order", lambda: orders_.get_order(conn, order_id), absent=no_order)
    # the row locks: prepared, then refused by the READ ONLY transaction, as expected of them only
    await ask("intent, locked", lambda: get_intent(conn, intent_id, lock=True), lock=True)
    await ask("authority, locked", lambda: get_state(conn, lock="share"), lock=True)
    await ask(
        "approval, locked",
        lambda: conn.execute(
            select(approvals)
            .where(approvals.c.intent_id == intent_id, approvals.c.decision == "APPROVED")
            .order_by(approvals.c.decided_at.desc())
            .limit(1)
            .with_for_update()
        ),
        lock=True,
    )
    await ask("order, locked", lambda: orders_.get_order(conn, order_id, lock=True), lock=True)
    trading = ctx.services.get("trading")
    if trading is None:
        return None
    await ask("approver", lambda: trading.execution._operator_can_approve(conn, m.granted_by))
    return account, inst.id, client_order_id


async def _sending_reads(
    ctx: WorkerContext,
    w: Warmed,
    m: mandates.Mandate,
    account: Account,
    instrument_id: uuid.UUID,
    client_order_id: str,
) -> None:
    """What is read just before an order is handed over, after its transaction: each in a
    transaction of its own, as there, so with no other connection held."""
    trading = ctx.services["trading"]
    adapter = trading.brokers.for_account(account)

    async def ask(what: str, read: Callable[[], Awaitable[object]]) -> None:
        await w.ask(f"{m.strategy_key}: {what}", read)

    async def gold() -> object:  # the order's own instrument, as ``execution._key`` reads it
        async with ctx.db.connect() as conn:
            return await md.instrument_by_id(conn, instrument_id)

    await ask("instrument", gold)
    if isinstance(adapter, HfmBridgeAdapter):
        entry = purpose_of(client_order_id)[1]
        await ask("entry", lambda: adapter._entry_of(client_order_id, entry))
        await ask("report", adapter._row)
        await ask("MT5 account", adapter._expected_account)
