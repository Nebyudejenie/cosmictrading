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
trouble never leaves the other cold, and after ``AT_MOST`` the robots start as before."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.logs import get_logger
from cosmic.core.money import ZERO
from cosmic.db.engine import LANE_CONNECTIONS
from cosmic.db.schema_execution import approvals, orders, trade_intents
from cosmic.gold import controls, edge, hfm_demo, predictions, second_opinion, sim, trend_test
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
ROUNDS = 2  # the second finds every statement prepared, and its time shows it (the log)
REFUSED = "25006"  # PostgreSQL's code for a write or a row lock in a READ ONLY transaction


@dataclass
class Warmed:
    """What a warm-up did, for the log."""

    rounds_ms: list[int] = field(default_factory=list)
    asked: int = 0
    refused: int = 0  # the row locks: PostgreSQL refuses them here, once they are prepared
    failed: dict[str, str] = field(default_factory=dict)  # a read that raised, and what it raised
    ended: str | None = None  # why it ended early, or None

    def raised(self, what: str, exc: Exception) -> None:
        """A read that raised: a row lock refused is expected; a lost connection ends the
        warm-up; anything else is kept by name, and the next read goes on."""
        if isinstance(exc, DBAPIError):
            if exc.connection_invalidated:
                raise exc
            if getattr(exc.orig, "sqlstate", None) == REFUSED:
                self.refused += 1
                return
        self.failed.setdefault(what, f"{type(exc).__name__}: {exc}"[:200])

    async def ask(
        self,
        what: str,
        read: Callable[[], Awaitable[object]],
        conn: AsyncConnection | None = None,
    ) -> None:
        """One read: on ``conn`` in its own savepoint, so the next goes on after one that raised;
        without it, the read opens its own transaction."""
        self.asked += 1
        try:
            if conn is None:
                await read()
            else:
                async with conn.begin_nested():
                    await read()
        except Exception as exc:
            self.raised(what, exc)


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
    except Exception as exc:  # a database outage, a slow start: the robots start all the same
        w.ended = f"{type(exc).__name__}: {exc}"[:200]
    said: dict[str, Any] = {
        "rounds_ms": w.rounds_ms,
        "total_ms": round((time.monotonic() - started) * 1000),
        "asked": w.asked,
        "refused": w.refused,
    }
    if w.ended is None and not w.failed:
        log.info("robots_warmed_up", **said)
    else:  # an order may meet some of its statements for the first time: slower, never wrong
        log.warning("robots_warm_up_incomplete", ended=w.ended, failed=w.failed, **said)
    return w


async def _each_connection(ctx: WorkerContext, w: Warmed, left: int) -> None:
    """The reads on the connection the lane gives now, the same one for each transaction because
    it gives the one used last; then, while that one is held, on the next."""
    await _robots(ctx, w)
    if left > 1:
        async with ctx.db.connect():
            await _each_connection(ctx, w, left - 1)


async def _robots(ctx: WorkerContext, w: Warmed) -> None:
    async with ctx.db.connect() as conn:
        running = await mandates.active_mandates(conn, ctx.clock.now())
    for m in running:
        if m.strategy_key not in mandates.ROBOT_RULES:
            continue
        sent: tuple[Account, orders_.OrderRow] | None = None
        async with ctx.db.connect() as conn:
            try:
                sent = await _order_reads(ctx, w, conn, m)
            except Exception as exc:  # its account, its gold or the policy could not be read
                w.raised(m.strategy_key, exc)
        if sent is not None:
            await _sending_reads(ctx, w, m, *sent)


async def _order_reads(
    ctx: WorkerContext, w: Warmed, conn: AsyncConnection, m: mandates.Mandate
) -> tuple[Account, orders_.OrderRow] | None:
    """What the decision, the risk checks, the approval and the order's own checks of this robot
    read, asked about its account's last entry that became an order, which is given back (None:
    none yet, so only what needs no trade was asked). Not its last proposal: one that was refused
    has no approval packet and no order (Qodo's review of PR #14)."""
    now = ctx.clock.now()
    account = await get_account(conn, account_id=m.account_id)
    home = home_of(account)
    inst = await md.instrument_by_key(conn, home.gold)
    version, policy = await active_policy(conn)
    authority = await get_state(conn)

    async def ask(what: str, read: Callable[[], Awaitable[object]]) -> None:
        await w.ask(f"{m.strategy_key}: {what}", read, conn)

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
    else:  # Robot B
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
            select(trade_intents, orders.c.id.label("order_id"))
            .join(
                orders, and_(orders.c.intent_id == trade_intents.c.id, orders.c.purpose == "ENTRY")
            )
            .where(trade_intents.c.account_id == account.id)
            .order_by(orders.c.created_at.desc())
            .limit(1)
        )
    ).first()
    if last is None:
        return None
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
    await ask("packet", lambda: latest_packet(conn, last.id))
    await ask("intent", lambda: get_intent(conn, last.id))
    await ask("intent, locked", lambda: get_intent(conn, last.id, lock=True))
    await ask("authority, locked", lambda: get_state(conn, lock="share"))
    await ask(
        "approval, locked",
        lambda: conn.execute(
            select(approvals)
            .where(approvals.c.intent_id == last.id, approvals.c.decision == "APPROVED")
            .order_by(approvals.c.decided_at.desc())
            .limit(1)
            .with_for_update()
        ),
    )
    await ask("order, locked", lambda: orders_.get_order(conn, last.order_id, lock=True))
    trading = ctx.services.get("trading")
    if trading is None:
        return None
    await ask("approver", lambda: trading.execution._operator_can_approve(conn, m.granted_by))
    return account, await orders_.get_order(conn, last.order_id)


async def _sending_reads(
    ctx: WorkerContext, w: Warmed, m: mandates.Mandate, account: Account, o: orders_.OrderRow
) -> None:
    """What is read just before an order is handed over, after its transaction: each in a
    transaction of its own, as there, so with no other connection held."""
    trading = ctx.services["trading"]
    adapter = trading.brokers.for_account(account)

    async def ask(what: str, read: Callable[[], Awaitable[object]]) -> None:
        await w.ask(f"{m.strategy_key}: {what}", read)

    await ask("instrument", lambda: trading.execution._key(o))
    if isinstance(adapter, HfmBridgeAdapter):
        entry = purpose_of(o.client_order_id)[1]
        await ask("entry", lambda: adapter._entry_of(o.client_order_id, entry))
        await ask("report", adapter._row)
        await ask("MT5 account", adapter._expected_account)
