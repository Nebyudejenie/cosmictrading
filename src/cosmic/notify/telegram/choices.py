"""The owner's choice of Telegram messages (T8): what they switched off, and their quiet hours.

``Choices.silent`` says why a message is held back, or None: it is sent. It asks
``categories.of`` first, so a safety message never reaches the owner's choices at all. A message
held back is recorded SKIPPED with its reason and never waits, so no alarm takes it for a stopped
Telegram; the portal keeps it. What quiet hours held back is counted in one message when they are
over (``while_quiet``)."""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.audit.service import record
from cosmic.core.ids import uuid7
from cosmic.db.schema import notifications, telegram_alert_prefs
from cosmic.identity.service import Principal
from cosmic.notify import categories
from cosmic.notify.categories import LESSONS, MUTED, QUIET, RACE, REPORTS, SWITCHES, TRADES
from cosmic.reporting.hfm_home import ADDIS

SUMMARY = "quiet_summary"
OFF = "off"
# The owner's quiet hours, in their time: a button each, nothing to type.
PRESETS: dict[str, tuple[int, int] | None] = {
    OFF: None,
    "22-07": (22 * 60, 7 * 60),
    "23-07": (23 * 60, 7 * 60),
    "00-08": (0, 8 * 60),
}


def hours(quiet: tuple[int, int]) -> str:
    """ "22:00 to 07:00"."""
    first, last = quiet
    return f"{first // 60:02d}:{first % 60:02d} to {last // 60:02d}:{last % 60:02d}"


@dataclass(frozen=True)
class Choices:
    muted: frozenset[str] = frozenset()
    quiet: tuple[int, int] | None = None  # minutes of the owner's day: from, to

    def quiet_at(self, at: datetime) -> bool:
        if self.quiet is None:
            return False
        there = at.astimezone(ADDIS)
        minute = there.hour * 60 + there.minute
        first, last = self.quiet
        return first <= minute < last if first < last else minute >= first or minute < last

    def silent(self, kind: str, payload: Mapping[str, Any], at: datetime) -> str | None:
        """Why this message is not sent now (``MUTED`` or ``QUIET``), or None: it is sent."""
        switch = categories.of(kind, payload)
        if switch is None:
            return None
        if switch in self.muted:
            return MUTED
        return QUIET if self.quiet_at(at) else None


EVERYTHING = Choices()  # what holds until the owner chooses: every message, at once


async def read(conn: AsyncConnection) -> dict[uuid.UUID, Choices]:
    """Each user's choices; a user without any gets ``EVERYTHING``."""
    p = telegram_alert_prefs.c
    return {
        r.user_id: Choices(
            frozenset(r.muted),
            (r.quiet_from, r.quiet_to) if r.quiet_from is not None else None,
        )
        for r in await conn.execute(select(p.user_id, p.muted, p.quiet_from, p.quiet_to))
    }


async def of(conn: AsyncConnection, user_id: uuid.UUID) -> Choices:
    return (await read(conn)).get(user_id, EVERYTHING)


@dataclass(frozen=True)
class Change:
    """One press: a switch with the state it is to have, or the quiet hours. The state, never
    "the other one": a button pressed twice, or an old one, does what it says."""

    switch: str = ""
    on: bool = True
    quiet: str = ""  # one of PRESETS

    @property
    def ref(self) -> str:
        if self.quiet:
            return f"quiet:{self.quiet}"
        return f"{'on' if self.on else OFF}:{self.switch}"


def asked(ref: str) -> Change | None:
    """The change a button stands for ("off:trades", "quiet:22-07"); None for anything else."""
    what, _, name = ref.partition(":")
    if what == "quiet" and name in PRESETS:
        return Change(quiet=name)
    if what in ("on", OFF) and name in SWITCHES:
        return Change(name, what == "on")
    return None


async def change(conn: AsyncConnection, p: Principal, to: Change, now: datetime) -> Choices:
    """The owner's choices after this change, stored and audited when it changed something. The
    user's row is locked while it is worked out, so two presses at once both count."""
    t = telegram_alert_prefs
    await conn.execute(
        pg_insert(t).values(user_id=p.user_id, updated_at=now).on_conflict_do_nothing()
    )
    row = (await conn.execute(select(t).where(t.c.user_id == p.user_id).with_for_update())).one()
    muted, quiet = set(row.muted), (row.quiet_from, row.quiet_to)
    if to.quiet:
        quiet = PRESETS[to.quiet] or (None, None)
    elif to.on:
        muted.discard(to.switch)
    else:
        muted.add(to.switch)
    after = Choices(frozenset(muted), quiet if quiet[0] is not None else None)
    if muted == set(row.muted) and quiet == (row.quiet_from, row.quiet_to):
        return after
    await conn.execute(
        t.update()
        .where(t.c.user_id == p.user_id)
        .values(
            muted=[s for s in SWITCHES if s in muted],
            quiet_from=quiet[0],
            quiet_to=quiet[1],
            updated_at=now,
        )
    )
    await record(
        conn,
        action="telegram.alerts_changed",
        actor=p.actor,
        occurred_at=now,
        entity_type="user",
        entity_id=p.user_id,
        payload={
            "switched_off": [s for s in SWITCHES if s in muted],
            "quiet_hours": hours(after.quiet) if after.quiet else "off",
        },
    )
    return after


_COUNTED = {
    TRADES: ("about a trade", "about trades"),
    REPORTS: ("report", "reports"),
    RACE: ("about the race", "about the race"),
    LESSONS: ("lesson", "lessons"),
}


def summary(held: Counter[str]) -> str:
    """ "🌙 While quiet: 4 messages (3 about trades, 1 report). ..." """
    n = sum(held.values())
    parts = [f"{held[s]} {_COUNTED[s][0 if held[s] == 1 else 1]}" for s in SWITCHES if held[s]]
    return (
        f"🌙 While quiet: {n} message{'s' if n != 1 else ''} ({', '.join(parts)}). "
        f"{'They are' if n != 1 else 'It is'} on the portal, under Alerts."
    )


async def while_quiet(conn: AsyncConnection, now: datetime) -> bool:
    """One message for what quiet hours held back since the last one, once they are over. True
    while something may still wait: a user's quiet hours are not over yet."""
    chosen = await read(conn)
    over = [user_id for user_id, c in chosen.items() if not c.quiet_at(now)]
    if not over:
        return bool(chosen)
    n = notifications.c
    told = (
        select(n.user_id, func.max(n.created_at).label("at"))
        .where(n.kind == SUMMARY)
        .group_by(n.user_id)
        .subquery()
    )
    rows = await conn.execute(
        select(n.user_id, n.kind, func.count().label("count"), func.max(n.tried_at).label("last"))
        .select_from(notifications.outerjoin(told, told.c.user_id == n.user_id))
        .where(
            n.user_id.in_(over),
            n.channel == "TELEGRAM",
            n.status == "SKIPPED",
            n.last_error == QUIET,
            n.tried_at > func.coalesce(told.c.at, text("'-infinity'::timestamptz")),
        )
        .group_by(n.user_id, n.kind)
    )
    held: dict[uuid.UUID, Counter[str]] = {}
    last: dict[uuid.UUID, datetime] = {}
    for r in rows:
        switch = categories.of(r.kind, {"category": TRADES})  # each of these had one
        held.setdefault(r.user_id, Counter())[switch or TRADES] += int(r.count)
        last[r.user_id] = max(last.get(r.user_id, r.last), r.last)
    for user_id, counted in held.items():
        await conn.execute(
            pg_insert(notifications)
            .values(
                id=uuid7(),
                user_id=user_id,
                channel="TELEGRAM",  # what it counts is on the portal already
                kind=SUMMARY,
                payload={"text": summary(counted)},
                status="PENDING",
                dedup_key=f"{SUMMARY}:{user_id}:{last[user_id].isoformat()}",
                created_at=now,
            )
            .on_conflict_do_nothing(index_elements=[notifications.c.dedup_key])
        )
    return len(over) < len(chosen)
