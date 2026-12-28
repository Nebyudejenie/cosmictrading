"""The outside watchdog (S141e, the owner's request of 2026-12-11): every minute the worker tells
the owner's Healthchecks.io check that the system is alive, or that it is not well and why. If the
signal stops for the check's grace time (the server, the worker, the database, the home internet
or the power is down), Healthchecks.io tells the owner by email: who tells them when everything
here is down.

"Not well" is what Telegram cannot say itself: its own sending stopped (a message waiting more
than ``STUCK``, or ``FAILED_TO_ALARM`` messages failed with none sent since), or its sender (the
bot) silent for ``BOT_SILENT``. Then the check is told "failed" with the reason, and the owner
hears it by email. One message that failed alone is no alarm (S141e2, the owner's decision of
2026-12-23): it was tried six times over about 12 minutes first (``notify.telegram.runner``).

The ping address is the owner's: typed by them in the portal with their code (``set_address``),
sealed at once (``core.sealing``, bound to its row), shown afterwards only by its last four
characters, and opened only here, by the worker, to send the signal."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import String, any_, case, cast, func, literal, or_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.audit.service import Actor, record
from cosmic.core.config import Settings
from cosmic.core.errors import ValidationFailedError
from cosmic.core.ids import uuid7
from cosmic.core.sealing import Sealer
from cosmic.db.schema import notifications, ops_watchdog, users, worker_heartbeats
from cosmic.notify import watchdog as adapter
from cosmic.notify.alerts import Alert
from cosmic.ops.incidents import Category, raise_incident, resolve_by_key

PURPOSE = b"cosmic outside watchdog v1"
EVERY = 60  # seconds between signals
# A Telegram message waiting longer has outlived its retries (about 12 minutes): sending stopped.
STUCK = timedelta(minutes=15)
# Messages failed (each after all its tries) with none sent since: however long ago (the review:
# an hour's limit cleared the alarm while Telegram was still down, then raised it again).
FAILED_TO_ALARM = 2
BOT_SILENT = timedelta(minutes=5)
UNREACHABLE_FOR = timedelta(minutes=10)  # then an alarm here (the watchdog itself unreachable)
UNREACHABLE = "ops.watchdog_unreachable"


@dataclass(frozen=True)
class Watchdog:
    """The address in use, without the address."""

    id: uuid.UUID
    last4: str
    set_at: datetime
    last_ping_at: datetime | None
    last_fail_at: datetime | None
    last_error: str | None


def _bound(row_id: uuid.UUID) -> str:
    return f"ops_watchdog:{row_id}"


async def current(conn: AsyncConnection) -> Watchdog | None:
    row = (
        await conn.execute(select(ops_watchdog).where(ops_watchdog.c.removed_at.is_(None)))
    ).first()
    if row is None:
        return None
    return Watchdog(
        row.id, row.last4, row.set_at, row.last_ping_at, row.last_fail_at, row.last_error
    )


async def set_address(
    conn: AsyncConnection,
    settings: Settings,
    address: str,
    *,
    actor: Actor,
    user_id: Any,
    now: datetime,
) -> Watchdog:
    """The owner's new ping address, in place of the one in use (kept, marked removed)."""
    address = address.strip()
    why = adapter.problem(address)
    if why is not None:
        raise ValidationFailedError(f"that is not your check's ping address: {why}")
    await _remove(conn, user_id=user_id, now=now)
    await resolve_by_key(
        conn, dedup_key=UNREACHABLE, now=now, resolution="a new watchdog address was set"
    )
    row_id = uuid7()
    nonce, ciphertext = Sealer(settings, PURPOSE).seal(address, _bound(row_id))
    await conn.execute(
        ops_watchdog.insert().values(
            id=row_id,
            nonce=nonce,
            ciphertext=ciphertext,
            last4=address[-4:],
            set_at=now,
            set_by=user_id,
        )
    )
    await record(
        conn,
        action="ops.watchdog_set",
        actor=actor,
        occurred_at=now,
        entity_type="ops_watchdog",
        entity_id=row_id,
        payload={"ends_with": address[-4:]},
    )
    found = await current(conn)
    assert found is not None
    return found


async def _remove(conn: AsyncConnection, *, user_id: Any, now: datetime) -> uuid.UUID | None:
    gone: uuid.UUID | None = await conn.scalar(
        update(ops_watchdog)
        .where(ops_watchdog.c.removed_at.is_(None))
        .values(removed_at=now, removed_by=user_id)
        .returning(ops_watchdog.c.id)
    )
    return gone


async def remove(conn: AsyncConnection, *, actor: Actor, user_id: Any, now: datetime) -> bool:
    gone = await _remove(conn, user_id=user_id, now=now)
    if gone is not None:
        await resolve_by_key(  # nothing is sent any more: it can no longer be unreachable
            conn, dedup_key=UNREACHABLE, now=now, resolution="the watchdog's address was removed"
        )
        await record(
            conn,
            action="ops.watchdog_removed",
            actor=actor,
            occurred_at=now,
            entity_type="ops_watchdog",
            entity_id=gone,
            payload={},
        )
    return gone is not None


async def _address(
    conn: AsyncConnection, settings: Settings
) -> tuple[uuid.UUID, str, datetime] | None:
    """The address in use, opened, with when the watchdog last took a signal from it ("alive"
    or "failed": either way it was reached; the review), else when it was set."""
    row = (
        await conn.execute(
            select(
                ops_watchdog.c.id,
                ops_watchdog.c.nonce,
                ops_watchdog.c.ciphertext,
                ops_watchdog.c.last_ping_at,
                ops_watchdog.c.last_fail_at,
                ops_watchdog.c.set_at,
            ).where(ops_watchdog.c.removed_at.is_(None))
        )
    ).first()
    if row is None:
        return None
    address = Sealer(settings, PURPOSE).open(row.nonce, row.ciphertext, _bound(row.id))
    reached = max((t for t in (row.last_ping_at, row.last_fail_at) if t is not None), default=None)
    return None if address is None else (row.id, address, reached or row.set_at)


async def telegram_in_use(conn: AsyncConnection) -> bool:
    """Whether an owner here is linked to Telegram: only then is Telegram's sending judged
    (staging never runs the bot, and no one there is linked)."""
    linked = await conn.scalar(
        select(func.count()).where(
            users.c.is_active.is_(True),
            literal("OWNER") == any_(users.c.roles),
            users.c.telegram_user_id.is_not(None),
        )
    )
    return bool(linked)


async def not_well(conn: AsyncConnection, now: datetime) -> list[str]:
    """What the owner cannot hear on Telegram now: why the watchdog is told "failed". Nothing
    where no owner is linked to Telegram (``telegram_in_use``)."""
    out: list[str] = []
    if not await telegram_in_use(conn):
        return out
    waiting = await conn.scalar(
        select(func.min(notifications.c.created_at)).where(
            notifications.c.channel == "TELEGRAM", notifications.c.status == "PENDING"
        )
    )
    if waiting is not None and now - waiting > STUCK:
        minutes = int((now - waiting).total_seconds() // 60)
        out.append(f"Telegram messages have waited {minutes} min to be sent")
    failed_at = func.coalesce(notifications.c.tried_at, notifications.c.created_at)
    last_sent = (
        select(func.max(notifications.c.sent_at))
        .where(notifications.c.channel == "TELEGRAM", notifications.c.status == "SENT")
        .scalar_subquery()
    )
    # A report's messages (``part``, S151d) that failed together are one failure: one lost report
    # alone is no alarm, as when it was one message.
    one = case(
        (
            notifications.c.payload.has_key("part"),
            func.concat(
                notifications.c.user_id, ":", notifications.c.kind, ":", notifications.c.created_at
            ),
        ),
        else_=cast(notifications.c.id, String),
    )
    failed = await conn.scalar(
        select(func.count(one.distinct())).where(
            notifications.c.channel == "TELEGRAM",
            notifications.c.status == "FAILED",
            or_(last_sent.is_(None), failed_at > last_sent),
        )
    )
    if (failed or 0) >= FAILED_TO_ALARM:
        out.append(f"{failed} Telegram messages failed after all their tries, none sent since")
    beat = await conn.scalar(
        select(func.max(worker_heartbeats.c.last_beat_at)).where(
            worker_heartbeats.c.process == "bot"
        )
    )
    if beat is None or now - beat > BOT_SILENT:
        out.append("the Telegram sender (the bot) is silent")
    return out


async def tick(db: Any, settings: Settings, now: datetime) -> str | None:
    """One signal: None when there is no address, else what was sent ("alive" or "failed: …")
    or why it could not be sent. The network call is outside any transaction. When the
    watchdog itself cannot be reached for ``UNREACHABLE_FOR``, an alarm here says so (the owner
    then hears it on Telegram, if that works)."""
    async with db.connect() as conn:
        found = await _address(conn, settings)
        if found is None:
            return None
        reasons = await not_well(conn, now)
    row_id, address, since = found
    failure = "; ".join(reasons) if reasons else None
    error = await adapter.ping(address, failure=failure)
    async with db.transaction() as conn:
        values: dict[str, Any] = {"last_error": error}
        if error is None:
            values["last_ping_at" if failure is None else "last_fail_at"] = now
        await conn.execute(update(ops_watchdog).where(ops_watchdog.c.id == row_id).values(**values))
        if error is None:
            await resolve_by_key(
                conn, dedup_key=UNREACHABLE, now=now, resolution="the watchdog takes the signal"
            )
        elif now - since >= UNREACHABLE_FOR:
            await raise_incident(
                conn,
                dedup_key=UNREACHABLE,
                category=Category.OPS,
                alert=Alert(
                    title="The outside watchdog cannot be reached",
                    severity="WARNING",
                    what_happened=f"The server's alive signal has not reached your watchdog "
                    f"since {since:%d %b %H:%M} UTC: {error}.",
                    verified="Tried every minute by the worker.",
                    uncertain="Whether Healthchecks.io or the way out to it is down.",
                    risk_now="Your watchdog will tell you the system is down (by email), "
                    "though it may be up: a false alarm, not a missed one.",
                    action_taken="It keeps trying every minute.",
                    owner_action="Nothing if it ends by itself; else check your watchdog's "
                    "address on the System health page.",
                ),
                now=now,
            )
    if error is not None:
        return error
    return "alive" if failure is None else f"failed: {failure}"
