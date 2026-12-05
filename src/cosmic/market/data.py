"""Read models over market data with explicit freshness labels."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import Select, desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.errors import NotFoundError
from cosmic.core.labels import DataLabel
from cosmic.core.money import BPS
from cosmic.db.schema_market import assets, bars, instruments, quotes, sources, venue_status, venues
from cosmic.market import usual_gap
from cosmic.sources.freshness import age_seconds, classify
from cosmic.sources.registry import MIRROR_VENUES, REFERENCE_PAIRS


@dataclass(frozen=True)
class QuoteView:
    instrument_id: uuid.UUID
    canonical_key: str
    source_key: str
    bid: Decimal | None
    ask: Decimal | None
    last: Decimal | None
    source_ts: datetime | None
    ingested_at: datetime | None
    label: DataLabel
    age_seconds: float | None

    @property
    def mid(self) -> Decimal | None:
        if self.bid is None or self.ask is None:
            return None
        return (self.bid + self.ask) / 2

    @property
    def spread_bps(self) -> Decimal | None:
        m = self.mid
        if m is None or m == 0 or self.bid is None or self.ask is None:
            return None
        return (self.ask - self.bid) / m * BPS


@dataclass(frozen=True)
class Bar:
    open_time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    is_complete: bool


@dataclass(frozen=True)
class InstrumentView:
    id: uuid.UUID
    canonical_key: str
    pair_key: str
    venue_key: str
    base: str
    quote: str
    tick_size: Decimal | None
    lot_size: Decimal | None
    min_qty: Decimal | None
    max_qty: Decimal | None
    min_notional: Decimal | None
    status: str
    tradable: bool
    metadata_fetched_at: datetime | None
    asset_class: str = "CRYPTO_SPOT"
    metadata: dict[str, Any] | None = None  # the venue's raw rules, as last ingested


@dataclass(frozen=True)
class Deviation:
    pair_key: str
    bps: Decimal | None
    label: DataLabel  # DELAYED when both sides are fresh; otherwise STALE/UNKNOWN
    quotes: tuple[QuoteView, ...]
    # S135: the reference market's usual gap taken off before comparing (bps of the market's
    # price, negative: below it), or None when it was compared as it is
    usual_gap_bps: Decimal | None = None


async def instrument_by_key(conn: AsyncConnection, canonical_key: str) -> InstrumentView:
    base_a = assets.alias("base_a")
    quote_a = assets.alias("quote_a")
    row = (
        await conn.execute(
            select(
                instruments,
                venues.c.key.label("venue_key"),
                base_a.c.symbol.label("base"),
                quote_a.c.symbol.label("quote"),
            )
            .join(venues, venues.c.id == instruments.c.venue_id)
            .join(base_a, base_a.c.id == instruments.c.base_asset_id)
            .join(quote_a, quote_a.c.id == instruments.c.quote_asset_id)
            .where(instruments.c.canonical_key == canonical_key)
        )
    ).first()
    if row is None:
        raise NotFoundError(f"unknown instrument {canonical_key}")
    return _instrument(row)


async def instrument_by_id(conn: AsyncConnection, instrument_id: uuid.UUID) -> InstrumentView:
    key = (
        await conn.execute(
            select(instruments.c.canonical_key).where(instruments.c.id == instrument_id)
        )
    ).scalar_one_or_none()
    if key is None:
        raise NotFoundError("unknown instrument")
    return await instrument_by_key(conn, key)


async def list_instruments(conn: AsyncConnection) -> list[InstrumentView]:
    keys = [
        r.canonical_key
        for r in await conn.execute(
            select(instruments.c.canonical_key).order_by(
                instruments.c.pair_key, instruments.c.canonical_key
            )
        )
    ]
    return [await instrument_by_key(conn, k) for k in keys]


def _instrument(row: Any) -> InstrumentView:
    return InstrumentView(
        id=row.id,
        canonical_key=row.canonical_key,
        pair_key=row.pair_key,
        venue_key=row.venue_key,
        base=row.base,
        quote=row.quote,
        tick_size=row.tick_size,
        lot_size=row.lot_size,
        min_qty=row.min_qty,
        max_qty=row.max_qty,
        min_notional=row.min_notional,
        status=row.status,
        tradable=row.tradable,
        metadata_fetched_at=row.metadata_fetched_at,
        asset_class=row.asset_class,
        metadata=row.metadata,
    )


def latest_quote_statement(instrument_id: uuid.UUID) -> Select[Any]:
    """An instrument's quote with the newest source time. Read from ``quotes_latest``
    backwards, one entry (S92): it is asked for every order and many times a trading cycle."""
    return (
        select(
            quotes,
            sources.c.key.label("source_key"),
            sources.c.freshness_limit_seconds,
            sources.c.latency_class,
            sources.c.enabled,
            instruments.c.canonical_key,
        )
        .join(sources, sources.c.id == quotes.c.source_id)
        .join(instruments, instruments.c.id == quotes.c.instrument_id)
        .where(quotes.c.instrument_id == instrument_id)
        .order_by(desc(quotes.c.source_ts))
        .limit(1)
    )


async def latest_quote(conn: AsyncConnection, instrument_id: uuid.UUID, now: datetime) -> QuoteView:
    """Most recent quote for an instrument from its own venue's source, with a label."""
    row = (await conn.execute(latest_quote_statement(instrument_id))).first()
    if row is None:
        key = (
            await conn.execute(
                select(instruments.c.canonical_key).where(instruments.c.id == instrument_id)
            )
        ).scalar_one_or_none() or "?"
        return QuoteView(
            instrument_id, key, "-", None, None, None, None, None, DataLabel.UNAVAILABLE, None
        )
    label = classify(
        row.source_ts,
        now,
        row.freshness_limit_seconds,
        latency_class=row.latency_class,
        enabled=row.enabled,
    )
    return QuoteView(
        instrument_id=instrument_id,
        canonical_key=row.canonical_key,
        source_key=row.source_key,
        bid=row.bid,
        ask=row.ask,
        last=row.last,
        source_ts=row.source_ts,
        ingested_at=row.ingested_at,
        label=label,
        age_seconds=age_seconds(row.source_ts, now),
    )


async def _pair_views(
    conn: AsyncConnection,
    pair_key: str,
    now: datetime,
    own_venue: str | None = None,
    *,
    simulated: bool = False,
) -> list[QuoteView]:
    """The pair's venues, without mirrors (a copy of a venue's price is not a second price) and
    without simulated venues (a test network's book is no independent price; audit 2026-11-03),
    except ``own_venue``: an instrument there is still compared with the market. ``simulated``:
    only the simulated venues other than ``own_venue``, the last resort."""
    independent = venues.c.kind != "SIMULATED"
    if own_venue is not None:  # never compared with NULL: a NULL would match nothing
        independent = or_(independent, venues.c.key == own_venue)
    ids = [
        r.id
        for r in await conn.execute(
            select(instruments.c.id)
            .join(venues, venues.c.id == instruments.c.venue_id)
            .where(
                instruments.c.pair_key == pair_key,
                venues.c.key.not_in(MIRROR_VENUES),
                ~independent if simulated else independent,
            )
            .order_by(instruments.c.canonical_key)
        )
    ]
    return [await latest_quote(conn, i, now) for i in ids]


async def cross_source_deviation(
    conn: AsyncConnection, pair_key: str, now: datetime, *, venue_key: str | None = None
) -> Deviation:
    """Mid-price deviation across venues quoting the same pair (DATA cross-check). A pair with
    fewer than two fresh venues is compared with its reference pairs (REFERENCE_PAIRS), and only
    when no independent market is fresh either (HFM's weekend, venues retired) with a simulated
    venue's book, as before the audit: a test network copies its exchange's prices, so it can
    tell a missing price but not a wrong one. ``venue_key``: the venue of the instrument being
    checked, kept even when simulated."""
    views = tuple(await _pair_views(conn, pair_key, now, venue_key))

    def fresh_of(vs: tuple[QuoteView, ...]) -> list[QuoteView]:
        return [v for v in vs if v.label is DataLabel.DELAYED and v.mid is not None]

    pairs = (pair_key, *REFERENCE_PAIRS.get(pair_key, ()))
    own_views = views
    if len(fresh_of(views)) < 2:
        for ref in pairs[1:]:
            views += tuple(await _pair_views(conn, ref, now))
    references = {v.instrument_id for v in views[len(own_views) :]}
    if len(fresh_of(views)) < 2:
        for pair in pairs:
            views += tuple(await _pair_views(conn, pair, now, venue_key, simulated=True))
    fresh = fresh_of(views)
    if len(fresh) < 2:
        label = DataLabel.UNKNOWN if len(views) < 2 else DataLabel.STALE
        return Deviation(pair_key, None, label, views)
    mids: list[Decimal] = []
    gap: Decimal | None = None
    # S135: a reference market is compared with the instrument's own after its usual gap is
    # taken off (``usual_gap``), where the instrument's own venue is known and fresh.
    own = next(
        (
            v
            for v in fresh_of(own_views)
            if venue_key is not None and v.canonical_key.endswith(f"@{venue_key}")
        ),
        None,
    )
    for v in fresh:
        assert v.mid is not None
        usual = (
            await usual_gap.usual(conn, own.instrument_id, v.instrument_id, now)
            if own is not None and v.instrument_id in references
            else None
        )
        if usual is None:
            mids.append(v.mid)
        else:
            gap = usual.bps
            mids.append(v.mid / (1 + usual.bps / BPS))
    lo, hi = min(mids), max(mids)
    return Deviation(pair_key, (hi - lo) / lo * BPS, DataLabel.DELAYED, views, gap)


async def median_spread(
    conn: AsyncConnection,
    instrument_id: uuid.UUID,
    now: datetime,
    window: timedelta,
    *,
    fallback: int = 2_000,
    fallback_window: timedelta = timedelta(days=7),
) -> Decimal | None:
    """The median spread of an instrument's stored quotes over ``window`` before ``now``, as a
    fraction of the price. With none in the window (a market closed for the weekend), the
    median of its last ``fallback`` quotes within ``fallback_window``; None when it has none
    that recent (the caller then states its assumption)."""
    mid = (quotes.c.ask + quotes.c.bid) / 2
    valid = (
        quotes.c.instrument_id == instrument_id,
        quotes.c.source_ts <= now,
        quotes.c.bid > 0,
        quotes.c.ask >= quotes.c.bid,
    )
    median = func.percentile_cont(0.5).within_group((quotes.c.ask - quotes.c.bid) / mid)
    value = await conn.scalar(select(median).where(*valid, quotes.c.source_ts > now - window))
    if value is None and fallback > 0:
        recent = (
            select(quotes.c.bid, quotes.c.ask)
            .where(*valid, quotes.c.source_ts > now - fallback_window)
            .order_by(desc(quotes.c.source_ts))
            .limit(fallback)
            .subquery()
        )
        value = await conn.scalar(
            select(
                func.percentile_cont(0.5).within_group(
                    (recent.c.ask - recent.c.bid) / ((recent.c.ask + recent.c.bid) / 2)
                )
            )
        )
    return Decimal(str(round(value, 8))) if value is not None else None


async def complete_bars(
    conn: AsyncConnection,
    instrument_id: uuid.UUID,
    timeframe: str,
    *,
    limit: int = 500,
    until: datetime | None = None,
) -> list[Bar]:
    """Completed bars only (oldest first). The still-open bar is never returned."""
    q = select(bars).where(
        bars.c.instrument_id == instrument_id,
        bars.c.timeframe == timeframe,
        bars.c.is_complete.is_(True),
    )
    if until is not None:
        q = q.where(bars.c.open_time < until)
    rows = await conn.execute(q.order_by(desc(bars.c.open_time)).limit(limit))
    out = [Bar(r.open_time, r.open, r.high, r.low, r.close, r.volume, r.is_complete) for r in rows]
    out.reverse()
    return out


def latest_venue_status_statement(venue_id: uuid.UUID) -> Select[Any]:
    """The venue's newest status row (any of its sources), read backwards on its own index."""
    newest = (
        select(venue_status.c.status, venue_status.c.ingested_at, venue_status.c.source_id)
        .where(venue_status.c.venue_id == venue_id)
        .order_by(desc(venue_status.c.ingested_at))
        .limit(1)
        .subquery()
    )
    return (
        select(newest.c.status, newest.c.ingested_at, sources.c.freshness_limit_seconds)
        .select_from(newest)
        .join(sources, sources.c.id == newest.c.source_id)
    )


async def latest_venue_status(
    conn: AsyncConnection, venue_key: str, now: datetime
) -> tuple[str, DataLabel]:
    # S126: the venue's id first, then its newest row read backwards on its own index. Joined by
    # the venue's key, the planner read and sorted every status row of the venue (110,000 for
    # HFM: 130 ms on each risk check, two or three times an order); now 0.3 ms.
    venue_id = await conn.scalar(select(venues.c.id).where(venues.c.key == venue_key))
    row = None
    if venue_id is not None:
        row = (await conn.execute(latest_venue_status_statement(venue_id))).first()
    if row is None:
        has_source = (
            await conn.execute(select(venues.c.status_source_key).where(venues.c.key == venue_key))
        ).scalar_one_or_none()
        return "UNKNOWN", DataLabel.UNAVAILABLE if has_source else DataLabel.NOT_CONFIGURED
    return row.status, classify(row.ingested_at, now, row.freshness_limit_seconds)


MID_MAX_AGE = timedelta(minutes=5)


async def mid_at(
    conn: AsyncConnection,
    instrument_id: uuid.UUID,
    at: datetime,
    *,
    max_age: timedelta = MID_MAX_AGE,
) -> Decimal | None:
    """Mid price from the latest quote at or before ``at``; None if none is recent enough.

    Used to attribute results after the fact (post-trade review), never for decisions.
    """
    row = (
        await conn.execute(
            select(quotes.c.bid, quotes.c.ask)
            .where(
                quotes.c.instrument_id == instrument_id,
                quotes.c.source_ts <= at,
                quotes.c.source_ts >= at - max_age,
            )
            .order_by(desc(quotes.c.source_ts))
            .limit(1)
        )
    ).first()
    if row is None or row.bid is None or row.ask is None:
        return None
    return (Decimal(row.bid) + Decimal(row.ask)) / 2
