"""The robots' step warmed up before they decide (S141g, the owner's decision of 2026-12-16).

The first order after a restart was too late: 18 s after the worker started, every part of the step
took longer, because each of its statements was compiled and prepared for the first time inside the
order's one second (production, 2026-12-16 14:36 UTC: 1,259 ms against 590 to 980). So, once, before
the worker starts its jobs, this asks the database what an order asks, on the robots' own
connections (``Database.own_lane``), where the statements then stay prepared.

It only reads. Every transaction opened here is READ ONLY (``Database.read_only``), so PostgreSQL
refuses any write and any lock: no proposal, approval or order can come of it. It decides nothing
and keeps only Robot B's measured edge, as the forward test's job does. A read that fails, or the
whole of it taking longer than ``AT_MOST``, costs nothing but speed: the robots start as before."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.logs import get_logger
from cosmic.core.money import ZERO
from cosmic.db.engine import LANE_CONNECTIONS
from cosmic.db.schema_execution import approvals, orders, trade_intents
from cosmic.gold import controls, edge, hfm_demo, probability, second_opinion, sim
from cosmic.gold.home import of as home_of
from cosmic.market import data as md
from cosmic.trading import connections, mandates
from cosmic.trading import orders as orders_
from cosmic.trading.accounts import get_account
from cosmic.trading.authority import get_state
from cosmic.trading.brokers.mt5_bridge import (
    ATTACHED_TP_VERSION,
    HfmBridgeAdapter,
    purpose_of,
)
from cosmic.trading.context_builder import build_context
from cosmic.trading.policy import active_policy
from cosmic.trading.proposals import get_intent, latest_packet
from cosmic.trading.risk.context import Effect, OrderRequest, Stage
from cosmic.worker.context import WorkerContext

log = get_logger(__name__)

AT_MOST = timedelta(seconds=10)
ROUNDS = 2  # the second finds every statement prepared, and shows it (the log's own proof)


async def warm_up(ctx: WorkerContext) -> None:
    """Every robot's reads, on each of the lane's connections; never raises."""
    started = time.monotonic()
    rounds: list[int] = []
    try:
        async with asyncio.timeout(AT_MOST.total_seconds()):
            with ctx.db.own_lane(), ctx.db.read_only():
                for _ in range(ROUNDS):
                    at = time.monotonic()
                    await _each_connection(ctx, LANE_CONNECTIONS)
                    rounds.append(round((time.monotonic() - at) * 1000))
    except Exception as exc:  # a database outage, a slow start: the robots start all the same
        log.warning("robots_warm_up_failed", error=type(exc).__name__, detail=str(exc)[:200])
    log.info(
        "robots_warmed_up", rounds_ms=rounds, total_ms=round((time.monotonic() - started) * 1000)
    )


async def _each_connection(ctx: WorkerContext, more: int) -> None:
    """The reads on this connection, with the ones before it held, so each is another one."""
    if more == 0:
        return
    async with ctx.db.connect() as conn:
        await _robots(ctx, conn)
        await _each_connection(ctx, more - 1)


async def _robots(ctx: WorkerContext, conn: AsyncConnection) -> None:
    now = ctx.clock.now()
    for m in await mandates.active_mandates(conn, now):
        if m.strategy_key in mandates.ROBOT_RULES:
            await _order_reads(ctx, conn, m)


async def _order_reads(ctx: WorkerContext, conn: AsyncConnection, m: mandates.Mandate) -> None:
    """What the decision, the risk checks, the approval and the sending of this robot's order
    read, asked about its last trade (with none yet, only what needs no trade)."""
    now = ctx.clock.now()
    account = await get_account(conn, account_id=m.account_id)
    home = home_of(account)
    inst = await md.instrument_by_key(conn, m.instruments[0])
    version, policy = await active_policy(conn)
    authority = await get_state(conn)

    async def ask(read: Callable[[], Awaitable[Any]]) -> None:
        """One read in its own savepoint: one that PostgreSQL refuses (a row lock) is prepared by
        then, and the next goes on."""
        try:
            async with conn.begin_nested():
                await read()
        except Exception as exc:
            log.debug("robots_warm_up_read", error=type(exc).__name__)

    await ask(lambda: sim.price_now(conn, now, bridge=home.prices, symbol=home.symbol))
    await ask(lambda: hfm_demo._held_entries(conn, account, inst.id, {str(m.id)}, "BUY"))
    await ask(lambda: hfm_demo._held_entries(conn, account, inst.id, {str(m.id)}, "SELL"))
    await ask(lambda: hfm_demo._in_flight(conn, account, inst.id))
    ctl = await controls.get(conn, m.id)
    if ctl is not None:
        rules = ctl
        await ask(lambda: controls.results(conn, m, rules, now, [], ZERO, ZERO))
    await ask(lambda: hfm_demo._bridge_version(conn, home.own))
    await ask(lambda: hfm_demo.fast_path_problem(conn, now, ATTACHED_TP_VERSION, home.own))
    await ask(lambda: hfm_demo.balance_base(conn, account, now))
    await ask(lambda: second_opinion.fresh(conn, now))
    await ask(lambda: edge.robot_b(conn, now, probability.MODEL))
    last = (
        await conn.execute(
            select(trade_intents)
            .where(
                trade_intents.c.account_id == account.id,
                trade_intents.c.effect.in_(("OPEN", "INCREASE")),
            )
            .order_by(trade_intents.c.created_at.desc())
            .limit(1)
        )
    ).first()
    if last is None:
        return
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
    await ask(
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
        )
    )
    packet = await latest_packet(conn, last.id)
    await ask(lambda: get_intent(conn, last.id, lock=True))
    await ask(lambda: mandates._refusal(conn, last, m, packet, now))
    await ask(lambda: get_state(conn, lock="share"))
    await ask(
        lambda: conn.execute(
            select(approvals)
            .where(approvals.c.intent_id == last.id, approvals.c.decision == "APPROVED")
            .order_by(approvals.c.decided_at.desc())
            .limit(1)
            .with_for_update()
        )
    )
    trading = ctx.services.get("trading")
    order_id = await conn.scalar(
        select(orders.c.id).where(orders.c.intent_id == last.id, orders.c.purpose == "ENTRY")
    )
    if trading is None or order_id is None:
        return
    execution = trading.execution
    o = await orders_.get_order(conn, order_id)
    await ask(lambda: orders_.get_order(conn, order_id, lock=True))
    await ask(lambda: execution._operator_can_approve(conn, m.granted_by))
    await ask(lambda: execution._attached_stop(conn, o))
    await ask(lambda: execution._key(o))
    adapter = trading.brokers.for_account(account)
    if isinstance(adapter, HfmBridgeAdapter):  # what it reads just before it hands an order over
        guess = purpose_of(o.client_order_id)[1]
        await ask(lambda: adapter._entry_of(o.client_order_id, guess))
        await ask(adapter._state)
        await ask(adapter._expected_account)
        await ask(lambda: connections.entry_problem(conn, adapter.bridge, now))
