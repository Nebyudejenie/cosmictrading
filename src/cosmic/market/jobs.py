"""Market-data jobs and schedules (polling well below published source limits)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core import exness_only
from cosmic.db.schema import incidents
from cosmic.db.schema_market import sources
from cosmic.db.schema_trading import bridge_fast, bridge_state
from cosmic.market import usual_gap
from cosmic.notify.alerts import Alert
from cosmic.ops.incidents import Category, raise_incident, resolve_by_key
from cosmic.sources.connectors.binance import (
    TESTNET_BASE_URL,
    BinanceConnector,
    BinancePingStatusConnector,
    BinanceStatusConnector,
)
from cosmic.sources.connectors.bitstamp import BitstampConnector
from cosmic.sources.connectors.coinbase import CoinbaseConnector
from cosmic.sources.connectors.statuspage import StatuspageConnector
from cosmic.sources.contract import MarketDataConnector, VenueStatusConnector
from cosmic.sources.http import make_client
from cosmic.sources.ingest import IngestService, ensure_registry
from cosmic.sources.registry import SOURCE_BY_KEY, source_retired
from cosmic.worker.context import WorkerContext
from cosmic.worker.queue import PRIORITY_DATA
from cosmic.worker.registry import Periodic, Registry

MARKET_SOURCES = (
    "coinbase_exchange_public",
    "bitstamp_public",
    "binance_public",
    "binance_testnet_public",
)
STATUS_SOURCES = ("coinbase_status", "binance_status", "binance_testnet_status")
NO_BARS = frozenset({"binance_testnet_public"})  # quotes only: research uses the real markets
# Daily bars feed the strategy library (research/library); hourly bars feed missions.
BAR_TIMEFRAMES = (("1h", 300), ("1d", 3600))
STALE_MULTIPLIER = 3
# The bridge's fast lane (S87) asks several times a second while it runs. Silent this long while
# the bridge still reports, it has stopped: the robot then opens nothing (S96).
LANE_SILENT = timedelta(seconds=60)
LANE_VERSION = 8  # the first bridge with the fast lane


def _enabled(ctx: WorkerContext) -> bool:
    return ctx.settings.market_data_enabled


def _retired(ctx: WorkerContext) -> frozenset[str]:
    return frozenset(ctx.settings.retired_venues)


def _live(source_key: str) -> Callable[[WorkerContext], bool]:
    """Polled only while market data is on and some venue it serves is not retired."""

    def enabled(ctx: WorkerContext) -> bool:
        return _enabled(ctx) and not source_retired(source_key, _retired(ctx))

    return enabled


def build_ingest_service(ctx: WorkerContext, transport: Any = None) -> IngestService:
    client = make_client(transport)
    ctx.services["http_client"] = client
    market: dict[str, MarketDataConnector] = {
        "coinbase_exchange_public": CoinbaseConnector(client),
        "bitstamp_public": BitstampConnector(client),
        "binance_public": BinanceConnector(client),
        "binance_testnet_public": BinanceConnector(
            client, base_url=TESTNET_BASE_URL, source_key="binance_testnet_public"
        ),
    }
    status_def = SOURCE_BY_KEY["coinbase_status"]
    status: dict[str, VenueStatusConnector] = {
        "coinbase_status": StatuspageConnector("coinbase_status", status_def.base_url, client),
        "binance_status": BinanceStatusConnector(client),
        "binance_testnet_status": BinancePingStatusConnector(client),
    }
    return IngestService(ctx.db, ctx.clock, market, status)


async def startup(ctx: WorkerContext) -> None:
    async with ctx.db.transaction() as conn:
        await ensure_registry(conn, ctx.clock.now(), retired_venues=_retired(ctx))
    if "ingest" not in ctx.services:
        ctx.services["ingest"] = build_ingest_service(ctx)


async def shutdown(ctx: WorkerContext) -> None:
    client = ctx.services.pop("http_client", None)
    if client is not None:
        await client.aclose()


def _ingest(ctx: WorkerContext) -> IngestService:
    service: IngestService = ctx.services["ingest"]
    return service


def register(registry: Registry, ctx: WorkerContext) -> None:
    ctx.services.setdefault("startup_hooks", []).append(startup)
    ctx.services.setdefault("shutdown_hooks", []).append(shutdown)

    @registry.handler("market.registry_sync")
    async def registry_sync(ctx: WorkerContext, _p: dict[str, Any]) -> None:
        async with ctx.db.transaction() as conn:
            await ensure_registry(conn, ctx.clock.now(), retired_venues=_retired(ctx))

    @registry.handler("market.ingest_quotes")
    async def ingest_quotes(ctx: WorkerContext, p: dict[str, Any]) -> None:
        await _ingest(ctx).ingest_quotes(str(p["source"]))

    @registry.handler("market.ingest_bars")
    async def ingest_bars(ctx: WorkerContext, p: dict[str, Any]) -> None:
        await _ingest(ctx).ingest_bars(str(p["source"]), str(p.get("timeframe", "1h")))

    @registry.handler("market.sync_instruments")
    async def sync_instruments(ctx: WorkerContext, p: dict[str, Any]) -> None:
        await _ingest(ctx).sync_instruments(str(p["source"]))

    @registry.handler("market.venue_status")
    async def venue_status_job(ctx: WorkerContext, p: dict[str, Any]) -> None:
        await _ingest(ctx).ingest_venue_status(str(p["source"]))

    @registry.handler("market.backfill_bars")
    async def backfill(ctx: WorkerContext, p: dict[str, Any]) -> None:
        await _ingest(ctx).backfill_bars(
            str(p["source"]), str(p.get("timeframe", "1h")), days=int(p.get("days", 90))
        )

    @registry.handler("market.freshness_check")
    async def freshness_check(ctx: WorkerContext, _p: dict[str, Any]) -> None:
        await check_source_freshness(ctx)

    @registry.handler("market.usual_gaps")
    async def usual_gaps(ctx: WorkerContext, _p: dict[str, Any]) -> None:
        """S135: each market's usual gap from its reference market, measured here so that the
        risk checks on the robots' one-second path read it as kept (``usual_gap``)."""
        async with ctx.db.connect() as conn:
            await usual_gap.refresh(conn, ctx.clock.now())

    for key in MARKET_SOURCES:
        live = _live(key)
        registry.every(Periodic("market.ingest_quotes", 60, PRIORITY_DATA, {"source": key}, live))
        for timeframe, every in () if key in NO_BARS else BAR_TIMEFRAMES:
            registry.every(
                Periodic(
                    "market.ingest_bars",
                    every,
                    PRIORITY_DATA,
                    {"source": key, "timeframe": timeframe},
                    live,
                )
            )
        registry.every(
            Periodic("market.sync_instruments", 21600, PRIORITY_DATA, {"source": key}, live)
        )
    for key in STATUS_SOURCES:
        registry.every(
            Periodic("market.venue_status", 300, PRIORITY_DATA, {"source": key}, _live(key))
        )
    registry.every(Periodic("market.freshness_check", 120, PRIORITY_DATA, {}, _enabled))
    registry.every(Periodic("market.usual_gaps", 300, PRIORITY_DATA, {}, _enabled))  # S135
    registry.every(Periodic("market.registry_sync", 3600, PRIORITY_DATA, {}, _enabled))


async def check_source_freshness(ctx: WorkerContext) -> None:
    """Open a DATA incident when a source has not succeeded within 3× its freshness limit. A
    bridge whose heartbeat stopped is one incident, not one per source it pushes (ADR-028)."""
    now = ctx.clock.now()
    async with ctx.db.connect() as conn:
        rows = [  # S139: HFM's sources are not watched while its code is dormant
            r
            for r in await conn.execute(select(sources).where(sources.c.enabled.is_(True)))
            if not exness_only.hidden(r.key)
        ]
    bridges: dict[str, list[Any]] = {}
    async with ctx.db.transaction() as conn:
        await rest_dormant_hfm(conn, now)
        for s in rows:
            if s.base_url.startswith("bridge:"):
                bridges.setdefault(s.base_url.removeprefix("bridge:"), []).append(s)
            else:
                await _source_freshness(conn, s, now)
        for bridge, srcs in sorted(bridges.items()):
            await _bridge_freshness(conn, bridge, srcs, now)
        await _lanes(conn, now)


DORMANT = "HFM's code is dormant: CosmicTrading uses Exness only (S139)"


async def rest_dormant_hfm(conn: AsyncConnection, now: datetime) -> int:
    """S139 (Exness only): an open incident about HFM's bridges, sources or accounts is closed
    while its code is dormant, since nothing of HFM's is watched or traded then. Returns how many
    were closed."""
    if exness_only.hfm():
        return 0
    closed = 0
    for r in await conn.execute(
        select(incidents.c.dedup_key).where(incidents.c.status != "RESOLVED")
    ):
        parts = (r.dedup_key or "").split(":")
        if len(parts) > 1 and exness_only.hidden(parts[1]):
            closed += await resolve_by_key(conn, dedup_key=r.dedup_key, now=now, resolution=DORMANT)
    return closed


def _stale(s: Any, now: datetime) -> bool:
    limit = timedelta(seconds=s.freshness_limit_seconds * STALE_MULTIPLIER)
    return s.last_success_at is None or now - s.last_success_at > limit


async def _source_freshness(conn: AsyncConnection, s: Any, now: datetime) -> None:
    key = f"data.source_stale:{s.key}"
    if not _stale(s, now):
        await resolve_by_key(conn, dedup_key=key, now=now, resolution="source fresh again")
        return
    limit = s.freshness_limit_seconds * STALE_MULTIPLIER
    await raise_incident(
        conn,
        dedup_key=key,
        category=Category.DATA,
        alert=Alert(
            title=f"Source {s.name}: no successful fetch in {limit}s",
            severity="WARNING",
            what_happened=f"{s.name} has not delivered data within three times its "
            "freshness limit.",
            verified=f"Last success: {s.last_success_at or 'never'}.",
            uncertain="Whether the source, the network or our connector is at fault.",
            risk_now="Prices from this source are STALE; checks that need them block new exposure.",
            action_taken="Data is labelled STALE; fetching keeps retrying on schedule.",
            owner_action="Check the source status page and the Sources page; no action is "
            "needed if it recovers by itself.",
        ),
        now=now,
        detail={"source": s.key, "last_success_at": s.last_success_at, "last_error": s.last_error},
    )


async def _lanes(conn: AsyncConnection, now: datetime) -> None:
    """Every trading bridge that has a fast lane, by its own report and its own lane (S141e). The
    robots' Exness terminals store their prices under the owner's demo's sources (S125), so a
    watch by source never looked at their lanes, and said of the owner's terminal, switched off,
    that it "still sends its report" (the robots' heartbeats kept the source fresh)."""
    for r in await conn.execute(
        select(
            bridge_fast.c.bridge,
            bridge_fast.c.received_at.label("heard"),
            bridge_state.c.received_at.label("reported"),
            bridge_state.c.snapshot["version"].astext.label("version"),
        )
        .join(bridge_state, bridge_state.c.bridge == bridge_fast.c.bridge)
        .order_by(bridge_fast.c.bridge)
    ):
        if not exness_only.hidden(r.bridge):  # HFM's are dormant: ``rest_dormant_hfm``
            await _lane_freshness(conn, r.bridge, r.heard, r.reported, r.version, now)


async def _lane_freshness(
    conn: AsyncConnection,
    bridge: str,
    heard: datetime,
    reported: datetime,
    version: str | None,
    now: datetime,
) -> None:
    """The bridge reports, but its fast lane is silent (S96). On 2026-11-17 the lanes stopped
    at 05:19 UTC and the report only at 05:59: for 40 minutes the robot could open nothing
    (an order must leave within a second, S87) and nothing said so. Only for a bridge that has
    a lane: one that used it (the server keeps lanes for trading bridges alone) and still runs
    a version that has it. A bridge silent altogether is one alarm of its own (its terminal's,
    ``broker.connection``, within a minute; or "not reporting"), never this one beside it."""
    key = f"data.fast_lane_silent:{bridge}"
    has_lane = str(version or "0").isdigit() and int(version or 0) >= LANE_VERSION
    if not has_lane or now - heard <= LANE_SILENT:
        await resolve_by_key(conn, dedup_key=key, now=now, resolution="the fast lane runs again")
        return
    if now - reported > LANE_SILENT:
        await resolve_by_key(
            conn, dedup_key=key, now=now, resolution="the whole bridge is silent: its own alarm"
        )
        return
    await raise_incident(
        conn,
        dedup_key=key,
        category=Category.DATA,
        alert=Alert(
            title=f"Bridge {bridge}: the fast lane is silent",
            severity="WARNING",
            what_happened=f"The bridge {bridge} still sends its report, but its fast lane (the "
            f"broker's newest prices up, orders down) has not asked for more than "
            f"{int(LANE_SILENT.total_seconds())} seconds.",
            verified=f"Its last request on the fast lane: {heard:%Y-%m-%d %H:%M:%S} UTC.",
            uncertain="Whether the bridge's window is held, or the bridge is stuck otherwise.",
            risk_now="No robot opens a trade there: its order could not leave for the broker "
            "within a second. Open positions keep the stop-losses the broker holds.",
            action_taken="Nothing is sent on the lane; the robot waits for it.",
            owner_action="On the Windows VM, click into the bridge's window and press Esc. If "
            "the lane stays silent, restart the bridge (bridge/README.md).",
        ),
        now=now,
        detail={"bridge": bridge, "last_lane_request_at": heard, "bridge_version": version},
    )


async def _bridge_freshness(
    conn: AsyncConnection, bridge: str, srcs: list[Any], now: datetime
) -> None:
    """A bridge is offline when its heartbeat (the VENUE_STATUS source it pushes) is stale: one
    incident, covering its prices too. While the heartbeat is fresh, stale prices are reported
    as a source of their own (for example while the market is closed)."""
    key = f"data.bridge_offline:{bridge}"
    beats = [s for s in srcs if s.data_class == "VENUE_STATUS"]
    if all(s.last_success_at is None for s in srcs):
        return  # a bridge that has never connected: nothing to watch yet
    if not beats or not any(_stale(s, now) for s in beats):
        await resolve_by_key(conn, dedup_key=key, now=now, resolution="the bridge reports again")
        for s in srcs:
            if s not in beats:
                await _source_freshness(conn, s, now)
            else:
                await resolve_by_key(
                    conn, dedup_key=f"data.source_stale:{s.key}", now=now, resolution="fresh"
                )
        return
    for s in srcs:  # symptoms of the same cause: folded into the bridge's incident
        await resolve_by_key(
            conn, dedup_key=f"data.source_stale:{s.key}", now=now, resolution=f"part of {key}"
        )
    last = max(s.last_success_at for s in beats if s.last_success_at is not None)
    await raise_incident(
        conn,
        dedup_key=key,
        category=Category.DATA,
        alert=Alert(
            title=f"Bridge {bridge} not reporting",
            severity="WARNING",
            what_happened=f"The bridge {bridge} has sent no heartbeat within three times its "
            "freshness limit, so neither its prices nor its account state are current.",
            verified=f"Last heartbeat: {last:%Y-%m-%d %H:%M:%S} UTC.",
            uncertain="Whether the computer, MetaTrader 5, the network or the bridge stopped.",
            risk_now="Its prices are STALE, so no new order goes to that venue. Open positions "
            "there keep the stop-losses the broker holds.",
            action_taken="Data is labelled STALE; the bridge is used again as soon as it reports.",
            owner_action="Check that the computer is on and awake, MetaTrader 5 is logged in and "
            "the bridge window is open (bridge/README.md).",
        ),
        now=now,
        detail={"bridge": bridge, "last_heartbeat_at": last},
    )
