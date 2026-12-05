"""The usual gap between a market's price and its reference market's (S135, the owner's choice of
2026-12-05, "compare to its usual gap").

R10 compares the price a trade is decided on with a second, independent price. Gold at Exness has
no second gold price since the robots left HFM (ADR-046): its reference is Binance's PAXG/USDT
(``REFERENCE_PAIRS``), a gold-backed coin priced in Tether, which does not sit on gold's price.
Over the week of 2026-11-30 it slid from about 0.2 % to 0.6 % below Exness's gold, past R10's
0.5 % (2026-12-04 from 16:00 UTC: 96 to 99 % of the minutes), and R10 refused all 20 of Robot
B's setups that afternoon and evening. A reference market is therefore compared after its usual
gap is taken off, so that only a sudden change of more than the limit is refused.

- The usual gap: the median of (reference - own) / own over their most recent ``USUAL_MINUTES``
  shared minutes within ``LOOKBACK`` (each side's stored quotes, as minute means). A weekend has
  no shared minutes, so Monday's open is compared with Friday's gap.
- Fewer than ``MIN_MINUTES`` shared minutes: no usual gap, the raw comparison as before.
- At most ``MAX_GAP_BPS`` either way: a reference further than that is not taken as usual.
- Measured by the worker every 5 minutes (``market.usual_gaps``), off the robots' one-second
  path (about 0.1 s a measurement on production); one older than ``FRESH`` is measured again
  where it is needed.
- Only a reference market is corrected, never a second venue of the same pair."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.db.schema_market import instruments, venues
from cosmic.sources.registry import MIRROR_VENUES, REFERENCE_PAIRS

USUAL_MINUTES = 1440  # a day of shared prices
LOOKBACK = timedelta(days=7)
MIN_MINUTES = 120
MAX_GAP_BPS = Decimal(150)
FRESH = timedelta(minutes=30)

_SQL = text(
    """
    with own as (
      select date_trunc('minute', source_ts) m, avg((bid + ask) / 2) mid from quotes
      where instrument_id = :own and source_ts > :since and source_ts <= :now
        and bid > 0 and ask >= bid
      group by 1),
    ref as (
      select date_trunc('minute', source_ts) m, avg((bid + ask) / 2) mid from quotes
      where instrument_id = :ref and source_ts > :since and source_ts <= :now
        and bid > 0 and ask >= bid
      group by 1),
    shared as (
      select (ref.mid - own.mid) / own.mid * 10000 g from own join ref on ref.m = own.m
      order by own.m desc limit :minutes)
    select percentile_disc(0.5) within group (order by g) med, count(*) n from shared
    """
)


@dataclass(frozen=True)
class Gap:
    """How far the reference usually sits from the market, in bps of the market's price
    (negative: below it), over ``minutes`` shared minutes, measured at ``at``."""

    bps: Decimal
    minutes: int
    at: datetime


_measured: dict[tuple[uuid.UUID, uuid.UUID], tuple[datetime, Gap | None]] = {}


async def measure(
    conn: AsyncConnection, own: uuid.UUID, ref: uuid.UUID, now: datetime
) -> Gap | None:
    """The usual gap of ``ref`` from ``own`` now, measured from the stored quotes (and kept)."""
    row = (
        await conn.execute(
            _SQL,
            {"own": own, "ref": ref, "since": now - LOOKBACK, "now": now, "minutes": USUAL_MINUTES},
        )
    ).one()
    gap = None
    if row.med is not None and int(row.n) >= MIN_MINUTES:
        bps = max(-MAX_GAP_BPS, min(MAX_GAP_BPS, Decimal(row.med)))
        gap = Gap(bps.quantize(Decimal("0.01")), int(row.n), now)
    _measured[(own, ref)] = (now, gap)
    return gap


async def usual(conn: AsyncConnection, own: uuid.UUID, ref: uuid.UUID, now: datetime) -> Gap | None:
    """The usual gap as last measured, or measured now when that is older than ``FRESH``."""
    kept = _measured.get((own, ref))
    if kept is not None and timedelta(0) <= now - kept[0] < FRESH:
        return kept[1]
    return await measure(conn, own, ref, now)


def forget() -> None:
    """Every kept measurement (tests)."""
    _measured.clear()


async def refresh(conn: AsyncConnection, now: datetime) -> int:
    """Measure every tradable market against each of its reference markets (the worker, every
    5 minutes). Mirrors and simulated venues are neither (``md._pair_views``)."""
    real = (
        select(instruments.c.id, instruments.c.pair_key)
        .join(venues, venues.c.id == instruments.c.venue_id)
        .where(venues.c.kind != "SIMULATED", venues.c.key.not_in(MIRROR_VENUES))
    )
    rows = list(await conn.execute(real))
    tradable = {
        r.id
        for r in await conn.execute(
            select(instruments.c.id).where(instruments.c.tradable.is_(True))
        )
    }
    done = 0
    for own in rows:
        if own.id not in tradable or own.pair_key not in REFERENCE_PAIRS:
            continue
        for ref in rows:
            if ref.pair_key in REFERENCE_PAIRS[own.pair_key]:
                await measure(conn, own.id, ref.id, now)
                done += 1
    return done
