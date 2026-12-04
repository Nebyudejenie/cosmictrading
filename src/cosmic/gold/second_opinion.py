"""The AI's second opinion, as the gold engine uses it (S68): it may only stop a new trade.

The opinion is written by ``cosmic.ai.gold_opinion`` (never imported here: the engine reads the
stored row). A fresh opinion that recommends WAIT, or the other direction, stops a BUY or SELL
the rules wanted, with the AI's own reason; it never starts, sizes or closes a trade. Without a
fresh opinion (no free AI configured, or none for ``FRESH``) the rules trade alone, as the owner
chose on 2026-11-04.

On a demo in learning mode (S133, the owner's choice of 2026-12-04, "make the trade happen"),
where every setup opens by itself, the same disagreement is a note on the trade instead: it is
recorded with the trade and shown, and it stops nothing. Since START (2026-11-30) the opinion
had said WAIT 347 times in 348 and stopped every setup but one."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.db.schema_gold import ai_gold_opinions

FRESH = timedelta(minutes=15)


async def latest(conn: AsyncConnection) -> Any | None:
    return (
        await conn.execute(select(ai_gold_opinions).order_by(desc(ai_gold_opinions.c.at)).limit(1))
    ).first()


async def fresh(conn: AsyncConnection, now: datetime) -> Any | None:
    """The latest opinion when it is fresh enough to count now, or None."""
    row = await latest(conn)
    return None if row is None or now - row.at > FRESH else row


def _says(row: Any) -> str:
    return (
        f"the AI's second opinion ({row.model_id}, {row.at:%H:%M} UTC) says "
        f"{row.recommendation}: {row.why}"
    )


def stop(row: Any, side: str) -> str | None:
    """Why a fresh opinion (``fresh``) stops this ``side`` (BUY or SELL), or None."""
    if row is None or row.recommendation == side:
        return None
    return f"WAIT — {_says(row)}"


async def veto(conn: AsyncConnection, side: str, now: datetime) -> str | None:
    """Why the AI stops this ``side`` (BUY or SELL) now, or None."""
    return stop(await fresh(conn, now), side)


def note(row: Any, side: str) -> str | None:
    """A fresh opinion's disagreement with this ``side`` as a note on a trade that still opens
    (learning mode on a demo, S133), or None when it agrees."""
    if row is None or row.recommendation == side:
        return None
    return (  # one full stop after the AI's own reason, which may end with one (S134)
        f"NOTE — {_says(row).rstrip('. ')}. A note only: on the demo in learning mode every setup "
        "opens (your choice of 2026-12-04)"
    )
