"""A trade the owner closed by hand in MT5 (S141c, the owner's rule of 2026-12-11).

The owner closed Robot A's trade T-20261209-AEKW by hand, on purpose, to see what the robot makes
of it. The close is booked from the broker's own deal (``reconcile.adopt_venue_close``, S71), and
it counts where money counts: the books, the day's result, the losses in a row, the account's
stops and every risk check. It does not count where the robot is judged: its record, its win
rate, its results in R, its chance of a win, its learning card and the edge that sizes it. The
robot did not choose that exit.

The mark is the exit's own first event (``MARK``), written as the deal is booked, so it is read
the same for trades closed before S141c: a review is append-only and keeps what it said."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.db.schema_execution import order_events, orders

MARK = "closed_by_hand"  # the key of the exit's first event: the broker's deal it was booked from


def closed_by_owner(intent_id: Any) -> ColumnElement[bool]:
    """Whether the owner closed this trade, or a part of it, by hand in MT5: one of its exits was
    booked from the broker's deal made by hand. A part counts too: the robot did not choose
    that exit either."""
    return (
        select(order_events.c.order_id)
        .join(orders, orders.c.id == order_events.c.order_id)
        .where(
            orders.c.intent_id == intent_id,
            orders.c.purpose == "EXIT",
            order_events.c.detail.has_key(MARK),
        )
        .exists()
    )


async def hand_exits(conn: AsyncConnection, intent_id: Any) -> set[uuid.UUID]:
    """The exits of this trade booked from the owner's deals by hand (their order ids): a part
    closed by anything else (its stop, its target, its rule) is the robot's own (the review)."""
    found = await conn.scalars(
        select(order_events.c.order_id)
        .join(orders, orders.c.id == order_events.c.order_id)
        .where(
            orders.c.intent_id == intent_id,
            orders.c.purpose == "EXIT",
            order_events.c.detail.has_key(MARK),
        )
    )
    return set(found)
