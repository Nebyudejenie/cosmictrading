"""Trading jobs: execution cycle, paper venue matching, expiry, reconciliation, equity,
and opening test-network accounts (the worker is the only process holding testnet keys)."""

from __future__ import annotations

import uuid
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select

from cosmic.audit.service import Actor
from cosmic.core.clock import Clock
from cosmic.core.config import Settings
from cosmic.core.errors import ConflictError, NotFoundError, ValidationFailedError
from cosmic.core.ids import uuid7
from cosmic.core.logs import get_logger
from cosmic.db.engine import Database
from cosmic.db.schema_execution import orders as orders_t
from cosmic.db.schema_market import instruments, venues
from cosmic.db.schema_trading import accounts, equity_snapshots, positions
from cosmic.notify.alerts import Alert
from cosmic.ops.incidents import Category, raise_incident, resolve_by_key
from cosmic.sources.connectors.binance import BinanceConnector
from cosmic.trading import authority, live, real_book
from cosmic.trading.accounts import get_account
from cosmic.trading.approvals import expire_sweep
from cosmic.trading.brokers import binance_live, binance_testnet, mt5_bridge
from cosmic.trading.brokers.base import BrokerAmbiguousError, BrokerUnavailableError
from cosmic.trading.brokers.mt5_bridge import HfmBridgeAdapter, hfm_symbols
from cosmic.trading.context_builder import account_state
from cosmic.trading.modes import SIMULATED_ACCOUNT_KINDS, account_ref, environment_of
from cosmic.trading.policy import ROBOT_DEMOS, ensure_default_policy
from cosmic.trading.sandbox import open_sandbox_account
from cosmic.trading.services import TradingServices
from cosmic.worker.context import WorkerContext
from cosmic.worker.queue import PRIORITY_BACKGROUND, PRIORITY_SAFETY, PRIORITY_TRADING
from cosmic.worker.registry import Periodic, Registry

log = get_logger(__name__)


def services(ctx: WorkerContext) -> TradingServices:
    svc: TradingServices = ctx.services["trading"]
    return svc


async def startup(ctx: WorkerContext) -> None:
    now = ctx.clock.now()
    async with ctx.db.transaction() as conn:
        await ensure_default_policy(conn, now)
        await authority.enforce_cap(conn, settings=ctx.settings, now=now)
    if "trading" not in ctx.services:
        ctx.services["trading"] = build_services(ctx.db, ctx.clock, ctx.settings)
    await services(ctx).execution.startup_recovery()


def build_services(
    db: Database, clock: Clock, settings: Settings, **timing: Any
) -> TradingServices:
    """The trading services as the worker builds them. S139 (Exness only): HFM's bridges are
    served only while its dormant code is on (``mt5_bridge.served``). ``timing``: the bridge
    adapters' waits, for tests only."""
    return TradingServices.build(
        db,
        clock,
        settings,
        sandbox=binance_testnet.build(settings, clock),
        hfm=HfmBridgeAdapter(db, clock, hfm_symbols(), **timing)
        if mt5_bridge.shown(mt5_bridge.BRIDGE)
        else None,
        live=binance_live.build(settings, clock),  # None in this build
        hfm_more={  # the other demo bridges: HFM's second (S74), Exness's (S119)
            b.adapter: HfmBridgeAdapter(
                db, clock, mt5_bridge.symbols_of(b), bridge=b.name, **timing
            )
            for b in mt5_bridge.served()
            if not b.primary
        },
    )


async def record_equity(ctx: WorkerContext) -> int:
    now = ctx.clock.now()
    written = 0
    async with ctx.db.transaction() as conn:
        ids = [
            r.id
            for r in await conn.execute(select(accounts.c.id).where(accounts.c.status == "ACTIVE"))
        ]
        for account_id in ids:
            acct = await get_account(conn, account_id=account_id)
            state = await account_state(conn, acct, now)
            if state.equity is None or state.cash_available is None:
                continue  # unknown valuation is not recorded as a number
            await conn.execute(
                equity_snapshots.insert().values(
                    id=uuid7(),
                    account_id=account_id,
                    taken_at=now,
                    equity=state.equity,
                    cash=state.cash_available,
                    positions_value=state.equity - state.cash_available,
                    price_label="DELAYED",
                    is_simulated=acct.kind in SIMULATED_ACCOUNT_KINDS,
                )
            )
            written += 1
    return written


async def open_sandbox(ctx: WorkerContext, p: dict[str, Any]) -> uuid.UUID | None:
    """Open the test-network account from the venue's balances; a refusal becomes an incident
    (nothing is created), so the owner sees why on the Operations page."""
    svc = services(ctx)
    alias = str(p.get("alias", ""))[:41]
    actor = Actor.user(p["user_id"]) if p.get("user_id") else Actor.system("sandbox")
    now = ctx.clock.now()
    adapter = str(p.get("adapter") or binance_testnet.ADAPTER)
    try:
        try:
            capital = Decimal(str(p.get("managed_capital", "")))
        except InvalidOperation:
            raise ValidationFailedError("the capital to manage is not a number") from None
        if adapter in mt5_bridge.ROBOT_OPENED:  # S151a: Robot C's and Robot D's own setups only
            raise ConflictError(
                f"{adapter}: this demo is opened only by its robot's own setup, never by hand"
            )
        if alias in ROBOT_DEMOS:  # S151c: their names too, so no other account takes their limits
            raise ConflictError(f"{alias}: this name is kept for a robot's own demo account")
        if adapter in mt5_bridge.ADAPTERS:
            hfm = svc.brokers.hfms.get(adapter)
            if not isinstance(hfm, HfmBridgeAdapter):
                raise ConflictError("the bridge adapter is not available on the worker")
            balances = await hfm.get_balances(uuid.UUID(int=0))
            fingerprint = await hfm.account_fingerprint()
        else:
            sandbox = svc.brokers.sandbox
            if sandbox is None:
                raise ConflictError(
                    "the Binance test-network keys are not configured on the worker"
                )
            balances = await sandbox.adapter.get_balances(uuid.UUID(int=0))
            fingerprint = sandbox.key_fingerprint
        async with ctx.db.transaction() as conn:
            account_id = await open_sandbox_account(
                conn,
                alias=alias,
                managed_capital=capital,
                balances=balances,
                key_fingerprint=fingerprint,
                now=now,
                actor=actor,
                adapter=adapter,
            )
    except (
        ConflictError,
        NotFoundError,
        ValidationFailedError,
        BrokerUnavailableError,
        BrokerAmbiguousError,
    ) as exc:
        # Named by its own venue: an HFM demo account is not the Binance test network.
        venue = environment_of("SANDBOX", adapter).label
        async with ctx.db.transaction() as conn:
            await raise_incident(
                conn,
                dedup_key=f"trading.sandbox_not_opened:{alias}",
                category=Category.TRADING,
                alert=Alert(
                    title="account was not opened",
                    severity="WARNING",
                    what_happened=f"Opening the account ({venue}) failed: {exc}",
                    verified="No account was created and no order was placed.",
                    uncertain="Nothing beyond the reason shown.",
                    risk_now="None: its funds are virtual and nothing was created.",
                    action_taken="The request was refused.",
                    owner_action="Fix the cause shown, then open the account again from "
                    "Operations.",
                    account=account_ref(alias or "(no alias)", "SANDBOX", adapter),
                ),
                now=now,
                detail={"alias": alias},
            )
        return None
    await svc.reconciler.reconcile(account_id, trigger="account_opened")
    return account_id


async def open_live(ctx: WorkerContext, p: dict[str, Any]) -> uuid.UUID | None:
    """Open the real-money account from Binance's balances (ADR-034): only the worker holds
    the live link. A refusal becomes an incident (nothing is created), so the owner sees why on
    the go-live page. Opening is not activating: no order is possible until the owner does."""
    svc = services(ctx)
    alias = str(p.get("alias", ""))[:41]
    actor = Actor.user(p["user_id"]) if p.get("user_id") else Actor.system("live")
    now = ctx.clock.now()
    try:
        try:
            capital = Decimal(str(p.get("managed_capital", "")))
        except InvalidOperation:
            raise ValidationFailedError("the money to manage is not a number") from None
        broker = svc.brokers.live
        if broker is None:
            raise ConflictError(
                "the live link is off on the worker: locks 1 and 3 and the live key files are "
                "needed first (ADR-034)"
            )
        balances = await broker.adapter.get_balances(uuid.UUID(int=0))
        async with ctx.db.transaction() as conn:
            account_id = await live.open_live_account(
                conn,
                alias=alias,
                managed_capital=capital,
                balances=balances,
                key_fingerprint=broker.key_fingerprint,
                now=now,
                actor=actor,
            )
    except (
        ConflictError,
        NotFoundError,
        ValidationFailedError,
        BrokerUnavailableError,
        BrokerAmbiguousError,
    ) as exc:
        async with ctx.db.transaction() as conn:
            await raise_incident(
                conn,
                dedup_key=f"trading.live_not_opened:{alias}",
                category=Category.TRADING,
                alert=Alert(
                    title="real-money account was not opened",
                    severity="WARNING",
                    what_happened=f"Opening the real-money account failed: {exc}",
                    verified="No account was created and no order was placed.",
                    uncertain="Nothing beyond the reason shown.",
                    risk_now="None: nothing was created.",
                    action_taken="The request was refused.",
                    owner_action="Fix the cause shown, then open it again from Go-live.",
                    account=account_ref(alias or "(no alias)", "LIVE", binance_live.ADAPTER),
                ),
                now=now,
                detail={"alias": alias},
            )
        return None
    await svc.reconciler.reconcile(account_id, trigger="account_opened")
    return account_id


BOOK_UNREADABLE_RUNS = 3  # in a row, with fills waiting: then the owner is told


async def check_real_book(ctx: WorkerContext) -> real_book.BookRun | None:
    """Compare new paper fills on Binance prices with Binance's real order book (S41), through
    the market-data connector (its client and rate limit). Three runs in a row that could not
    read the book while fills waited raise a warning; the next good read resolves it."""
    ingest = ctx.services.get("ingest")
    reader = None if ingest is None else ingest.market.get(real_book.BOOK_SOURCES["BINANCE"])
    if not isinstance(reader, BinanceConnector):
        return None
    run = await real_book.check_new_fills(ctx.db, ctx.clock, reader)
    failures = ctx.services.get("real_book_failures", 0)
    if run.unreadable and not run.compared:
        failures += 1
    elif run.compared:
        failures = 0
    ctx.services["real_book_failures"] = failures
    now = ctx.clock.now()
    async with ctx.db.transaction() as conn:
        if failures >= BOOK_UNREADABLE_RUNS:
            await raise_incident(
                conn,
                dedup_key="real_book.unreadable",
                category=Category.DATA,
                alert=Alert(
                    title="Binance's order book cannot be read",
                    severity="WARNING",
                    what_happened=f"{failures} reads in a row of Binance's public order book "
                    "failed while paper fills waited to be compared with it.",
                    verified="The paper venue keeps filling; only the comparison is missing.",
                    uncertain="Whether Binance or the network is at fault.",
                    risk_now="Low: fills not compared within a minute count as missed, which "
                    "holds gate G back.",
                    action_taken="It is tried again every 10 s.",
                    owner_action="If it lasts, check the server's connection to Binance.",
                ),
                now=now,
                detail={"symbols": list(run.unreadable)},
            )
        elif run.compared:
            await resolve_by_key(
                conn,
                dedup_key="real_book.unreadable",
                now=now,
                resolution="Binance's order book was read again",
            )
    return run


async def check_live_key(ctx: WorkerContext) -> live.KeyCheck | None:
    """The daily check of the real-money key (ADR-034 lock 5), run every 6 hours so a passing
    check is never more than a day old. Without the live link (this build) nothing happens."""
    broker = services(ctx).brokers.live
    if broker is None:
        return None
    now = ctx.clock.now()
    try:
        restrictions = await broker.adapter.key_restrictions()
    except (BrokerUnavailableError, BrokerAmbiguousError) as exc:
        async with ctx.db.transaction() as conn:
            await raise_incident(
                conn,
                dedup_key="live.key_unreadable",
                category=Category.SECURITY,
                alert=Alert(
                    title="The real-money key's permissions could not be read",
                    severity="WARNING",
                    what_happened=f"Reading the key's permissions from Binance failed: {exc}",
                    verified="Nothing was changed.",
                    uncertain="Whether the venue or the network is at fault.",
                    risk_now="Low: without a passing check for 26 hours, real money ends by "
                    "itself.",
                    action_taken="It is tried again in 6 hours.",
                    owner_action="If it keeps failing, check the server's connection to Binance.",
                ),
                now=now,
                detail={"adapter": binance_live.ADAPTER},
            )
        return None
    async with ctx.db.transaction() as conn:
        await resolve_by_key(
            conn,
            dedup_key="live.key_unreadable",
            now=now,
            resolution="the key's permissions were read again",
        )
        check = await live.record_key_check(
            conn,
            adapter=binance_live.ADAPTER,
            fingerprint=broker.key_fingerprint,
            restrictions=restrictions,
            actor=Actor.system("live-key-check"),
            now=now,
        )
        await live.end_other_keys(
            conn, adapter=binance_live.ADAPTER, fingerprint=broker.key_fingerprint, now=now
        )
        return check


FINAL = ("FILLED", "CANCELLED", "REJECTED", "EXPIRED")


async def retired_venue_exposure(ctx: WorkerContext) -> dict[str, list[str]]:
    """Positions or unfinished orders left on a retired venue (ADR-027): its prices are no
    longer fetched, so they can be neither valued nor protected. One incident per venue."""
    retired = sorted(set(ctx.settings.retired_venues))
    now = ctx.clock.now()
    found: dict[str, list[str]] = {}
    if not retired:
        return found
    async with ctx.db.connect() as conn:
        held = await conn.execute(
            select(
                venues.c.key,
                accounts.c.alias,
                accounts.c.kind,
                accounts.c.broker_adapter,
                instruments.c.canonical_key,
                positions.c.quantity,
            )
            .select_from(positions)
            .join(accounts, accounts.c.id == positions.c.account_id)
            .join(instruments, instruments.c.id == positions.c.instrument_id)
            .join(venues, venues.c.id == instruments.c.venue_id)
            .where(venues.c.key.in_(retired), positions.c.quantity != 0)
        )
        for r in held:
            ref = account_ref(r.alias, r.kind, r.broker_adapter)
            found.setdefault(r.key, []).append(f"{ref} holds {r.quantity} {r.canonical_key}")
        working = await conn.execute(
            select(
                venues.c.key,
                accounts.c.alias,
                accounts.c.kind,
                accounts.c.broker_adapter,
                orders_t.c.client_order_id,
                orders_t.c.status,
            )
            .select_from(orders_t)
            .join(accounts, accounts.c.id == orders_t.c.account_id)
            .join(instruments, instruments.c.id == orders_t.c.instrument_id)
            .join(venues, venues.c.id == instruments.c.venue_id)
            .where(venues.c.key.in_(retired), orders_t.c.status.notin_(FINAL))
        )
        for r in working:
            ref = account_ref(r.alias, r.kind, r.broker_adapter)
            found.setdefault(r.key, []).append(f"{ref} order {r.client_order_id} is {r.status}")
    async with ctx.db.transaction() as conn:
        for venue in retired:
            key = f"trading.retired_venue_exposure:{venue}"
            items = found.get(venue, [])
            if not items:
                await resolve_by_key(
                    conn, dedup_key=key, now=now, resolution="nothing left on the retired venue"
                )
                continue
            await raise_incident(
                conn,
                dedup_key=key,
                category=Category.TRADING,
                alert=Alert(
                    title=f"Positions or orders remain on retired venue {venue}",
                    severity="WARNING",
                    what_happened=f"{venue} is retired (no new prices), but: "
                    + "; ".join(items[:5])[:600],
                    verified="Internal positions and order records.",
                    uncertain="Their current value: the venue's prices are no longer fetched.",
                    risk_now="They can be neither valued nor protected by stops.",
                    action_taken="Nothing was changed.",
                    owner_action=f"Take {venue} out of COSMIC_RETIRED_VENUES for a moment, "
                    "close the position with an approved exit (Portfolio → Propose closing), "
                    "then retire it again.",
                ),
                now=now,
                detail={"venue": venue, "items": items[:20]},
            )
    return found


def register(registry: Registry, ctx: WorkerContext) -> None:
    ctx.services.setdefault("startup_hooks", []).append(startup)

    @registry.handler("trading.cycle")
    async def cycle(ctx: WorkerContext, _p: dict[str, Any]) -> None:
        await services(ctx).execution.run_cycle()

    @registry.handler("paper.tick")
    async def tick(ctx: WorkerContext, _p: dict[str, Any]) -> None:
        await services(ctx).paper.tick()

    @registry.handler("paper.book_check")
    async def book_check(ctx: WorkerContext, _p: dict[str, Any]) -> None:
        await check_real_book(ctx)

    def book_on(c: WorkerContext) -> bool:
        return c.settings.market_data_enabled and "BINANCE" not in c.settings.retired_venues

    # Its own job, so a slow book never delays the paper venue's matching (S41).
    registry.every(Periodic("paper.book_check", 10, PRIORITY_BACKGROUND, {}, book_on))

    @registry.handler("trading.expire")
    async def expire(ctx: WorkerContext, _p: dict[str, Any]) -> None:
        async with ctx.db.transaction() as conn:
            await expire_sweep(conn, now=ctx.clock.now())
            # A live mode never outlives its last live activation (ADR-034).
            await live.enforce(conn, ctx.clock.now())

    @registry.handler("broker.health")
    async def broker_health(ctx: WorkerContext, _p: dict[str, Any]) -> None:
        """Broker Connections (S83): each connected account's health from its terminal's report,
        incidents while it is not OK, and a terminal that restarted signed out signed in again.
        First, the owner is told of an MT5 reconnect that has not ended (S141a)."""
        from cosmic.trading import bridge_sync, connections

        try:
            late = await bridge_sync.late_reconnects(ctx.db, ctx.clock.now())
            if late:
                log.warning("bridge_reconnect_lasts", bridges=late)
        except Exception as exc:  # never in the way of the accounts' health
            log.error("late_reconnects_failed", error=type(exc).__name__, detail=str(exc)[:200])
        await connections.check_health(ctx.db, ctx.clock.now())

    @registry.handler("trading.reconcile")
    async def reconcile(ctx: WorkerContext, p: dict[str, Any]) -> None:
        svc = services(ctx)
        if p.get("account_id"):
            await svc.reconciler.reconcile(
                uuid.UUID(str(p["account_id"])), trigger=str(p.get("trigger", "manual"))
            )
        else:
            await svc.reconcile_all(trigger="scheduled")

    @registry.handler("trading.equity_snapshot")
    async def equity(ctx: WorkerContext, _p: dict[str, Any]) -> None:
        await record_equity(ctx)

    @registry.handler("trading.emergency_followup")
    async def emergency_followup(ctx: WorkerContext, p: dict[str, Any]) -> None:
        """Cancel unfilled entries (per emergency policy) and reconcile, after a portal stop."""
        svc = services(ctx)
        actor = Actor.user(p["user_id"]) if p.get("user_id") else Actor.system("killswitch")
        for order_id in p.get("entry_orders", []):
            await svc.execution.request_cancel(
                uuid.UUID(str(order_id)),
                reason="emergency stop: cancel unfilled entry",
                actor=actor,
            )
        await svc.reconcile_all(trigger="emergency_stop")

    @registry.handler("trading.cancel_order")
    async def cancel_order(ctx: WorkerContext, p: dict[str, Any]) -> None:
        await services(ctx).execution.request_cancel(
            uuid.UUID(str(p["order_id"])),
            reason="cancelled by operator",
            actor=Actor.user(p["user_id"]) if p.get("user_id") else None,
        )

    @registry.handler("trading.open_sandbox_account")
    async def sandbox_account(ctx: WorkerContext, p: dict[str, Any]) -> None:
        await open_sandbox(ctx, p)

    @registry.handler("trading.open_live_account")
    async def live_account(ctx: WorkerContext, p: dict[str, Any]) -> None:
        await open_live(ctx, p)

    @registry.handler("trading.retired_venues")
    async def retired_venues_check(ctx: WorkerContext, _p: dict[str, Any]) -> None:
        await retired_venue_exposure(ctx)

    registry.every(Periodic("trading.retired_venues", 600, PRIORITY_SAFETY))

    @registry.handler("live.key_check")
    async def live_key_check(ctx: WorkerContext, _p: dict[str, Any]) -> None:
        await check_live_key(ctx)

    registry.every(Periodic("live.key_check", 6 * 3600, PRIORITY_SAFETY))
    registry.every(Periodic("trading.cycle", 5, PRIORITY_TRADING))
    registry.every(Periodic("paper.tick", 10, PRIORITY_TRADING))
    registry.every(Periodic("trading.expire", 30, PRIORITY_SAFETY))
    registry.every(Periodic("trading.reconcile", 300, PRIORITY_SAFETY))
    registry.every(Periodic("broker.health", 30, PRIORITY_SAFETY))
    registry.every(Periodic("trading.equity_snapshot", 300, PRIORITY_TRADING))
