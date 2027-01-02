"""What a robot last decided, and what came of each of its setups (T2), for /status, /why and
/robot: its own record of each candle (``gold_hfm_decisions``) beside the entry it led to, that
entry's order and its closed trade. One statement for a list, however long the robot's record."""

from __future__ import annotations

import uuid
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.money import ZERO
from cosmic.db.schema_execution import orders, post_trade_reviews, trade_intents
from cosmic.db.schema_gold import gold_hfm_decisions
from cosmic.notify.telegram.robots import num, ounces, short
from cosmic.notify.telegram.screens import words
from cosmic.notify.telegram.screens.common import clock, signed
from cosmic.reporting.morning import FILLED
from cosmic.trading import mandates
from cosmic.trading.hand_close import closed_by_owner

SIDES = ("BUY", "SELL")
# Robots A, C and D decide every 15 minutes; Robot B's Gold's Clock once a day (``facts.coming``
# says when next)
RECENT = timedelta(minutes=20)
WIDTH = 190


@dataclass(frozen=True)
class Seen:
    """One decision, and the trade it led to, if any."""

    at: datetime
    side: str  # BUY, SELL or WAIT
    action: str  # WAIT, PROPOSED, REFUSED or EXIT
    why: str  # the decision's own line, as recorded
    size: Decimal | None
    intent_id: uuid.UUID | None = None
    status: str | None = None  # the entry's
    reason: str | None = None
    order: str | None = None  # its order's
    price: Decimal | None = None  # as filled
    net: Decimal | None = None  # its closed trade's, after costs
    by_owner: bool = False


async def _read(
    conn: AsyncConnection, runs: tuple[uuid.UUID, ...], n: int, *, setups: bool
) -> list[Seen]:
    if not runs:
        return []
    d, i, o, r = gold_hfm_decisions.c, trade_intents.c, orders.c, post_trade_reviews.c
    q = (
        select(
            d.at,
            d.decision,
            d.action,
            d.reasons,
            d.ounces,
            d.intent_id,
            i.status,
            i.status_reason,
            o.status.label("order_status"),
            o.filled_qty,
            o.avg_fill_price,
            r.realized_pnl,
            closed_by_owner(i.id).label("by_owner"),
        )
        .select_from(gold_hfm_decisions)
        .outerjoin(trade_intents, i.id == d.intent_id)
        .outerjoin(orders, (o.intent_id == i.id) & (o.purpose == "ENTRY"))
        .outerjoin(post_trade_reviews, r.intent_id == i.id)
        .where(d.mandate_id.in_(runs))
    )
    if setups:
        q = q.where(d.decision.in_(SIDES))
    return [
        Seen(
            at=x.at,
            side=x.decision,
            action=x.action,
            why=words.first_cause(x.reasons),
            size=x.filled_qty if x.filled_qty else x.ounces,
            intent_id=x.intent_id,
            status=x.status,
            reason=x.status_reason,
            order=x.order_status,
            price=x.avg_fill_price if x.filled_qty else None,
            net=None if x.realized_pnl is None else Decimal(str(x.realized_pnl)),
            by_owner=bool(x.by_owner),
        )
        for x in await conn.execute(q.order_by(desc(d.at)).limit(n))
    ]


async def last(conn: AsyncConnection, runs: tuple[uuid.UUID, ...]) -> Seen | None:
    """Its newest decision, a setup or not."""
    found = await _read(conn, runs, 1, setups=False)
    return found[0] if found else None


async def setups(conn: AsyncConnection, runs: tuple[uuid.UUID, ...], n: int) -> list[Seen]:
    """Its newest setups (a BUY or a SELL signal), the newest first."""
    return await _read(conn, runs, n, setups=True)


def result(net: Decimal) -> str:
    word = "won" if net > ZERO else "lost" if net < ZERO else "ended even,"
    return f"{word} {signed(net)} USD"


def came(s: Seen, held: Collection[uuid.UUID] = ()) -> str:
    """What came of one decision that is not a plain WAIT, in plain words. ``held``: its entries
    that still hold gold; one filled and closed, but not booked yet, is not called open."""
    if "closing the " in s.why:  # its rule's exit, not an entry
        if s.action == "EXIT":
            hours = " after 24 hours, as its rule says" if "24 hours" in s.why else ""
            if "02:00 New York" in s.why:
                hours = " at its time, 02:00 New York, as its rule says"
            return f"closed its trade{hours}"
        return f"its close was refused ({words.refused(s.why, s.at)}); it tries again"
    if s.action == "WAIT":
        return f"not traded: {words.plain(s.why, s.at)}"
    if s.action == "REFUSED":
        return f"not traded: {words.refused(s.reason or s.why, s.at)}"
    if s.net is not None:
        return f"closed by you, {signed(s.net)} USD" if s.by_owner else result(s.net)
    if s.order in FILLED:
        then = "open now" if s.intent_id in held else "its result is being booked"
        return f"filled at {num(s.price)}, {then}"
    if s.status in mandates.IN_FLIGHT:
        return "on its way to the broker"
    if "EXPIRED" in (s.reason or "") or s.order == "EXPIRED":
        return "not filled: the price moved past its entry limit"
    return f"not filled: {words.refused(s.reason or 'no reason given', s.at)}"


def line(s: Seen, now: datetime, held: Collection[uuid.UUID] = ()) -> str:
    """A setup on one line: "Mon 28 Dec 17:30 SELL 3 oz: not filled: ..."."""
    size = f" {ounces(s.size)}" if s.size else ""
    side = f" {s.side}{size}" if s.side in SIDES else ""
    return short(f"{clock(s.at, now)}{side}: {came(s, held)}", WIDTH)


def decided(s: Seen | None, now: datetime, held: Collection[uuid.UUID] = ()) -> str:
    """Its newest decision as one line: when, and what it waits for or did."""
    if s is None:
        return "it has not decided yet"
    if s.side not in SIDES and s.action == "WAIT":
        waits = "waits" if now - s.at <= RECENT else "waited"  # a closed market: not "now"
        return short(f"{clock(s.at, now)} {waits}: {words.plain(s.why, s.at)}", WIDTH)
    return line(s, now, held)
