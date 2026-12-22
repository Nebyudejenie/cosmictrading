"""What an alarm leaves behind, as the owner meets it: its incident, and the messages queued for
the portal and for Telegram (S141e: tests for the alarms that had none)."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select, update

from cosmic.db.engine import Database
from cosmic.db.schema import incidents, notifications, users

BOTH = ("PORTAL", "TELEGRAM")


@dataclass(frozen=True)
class Alarm:
    severity: str
    category: str
    status: str
    title: str
    resolution: str | None
    says: dict[str, str]  # the answers of its newest message
    sent: tuple[tuple[str, str], ...]  # (channel, severity) of each message, oldest first


def told(*severities: str) -> tuple[tuple[str, str], ...]:
    """One message a channel for each of these severities, in this order."""
    return tuple((channel, severity) for severity in severities for channel in BOTH)


async def on_telegram(db: Database) -> None:
    """The owner's Telegram is linked, as it is in production."""
    async with db.transaction() as conn:
        await conn.execute(update(users).values(telegram_user_id=4_242))


async def alarm(db: Database, key: str) -> Alarm | None:
    """The newest incident under ``key`` and what was sent about it; None when there was none."""
    async with db.connect() as conn:
        row = (
            await conn.execute(
                select(incidents)
                .where(incidents.c.dedup_key == key)
                .order_by(incidents.c.opened_at.desc(), incidents.c.id.desc())
                .limit(1)
            )
        ).first()
        if row is None:
            return None
        sent = list(
            await conn.execute(
                select(notifications.c.channel, notifications.c.payload)
                .where(notifications.c.payload["incident_id"].astext == str(row.id))
                .order_by(notifications.c.created_at, notifications.c.id)
            )
        )
    return Alarm(
        severity=row.severity,
        category=row.category,
        status=row.status,
        title=row.title,
        resolution=row.resolution,
        says=dict(sent[-1].payload["alert"]) if sent else {},
        sent=tuple((n.channel, n.payload["alert"]["severity"]) for n in sent),
    )


async def texts(db: Database, channel: str = "TELEGRAM") -> list[str]:
    """What the robots told the owner on one channel, oldest first."""
    async with db.connect() as conn:
        return list(
            await conn.scalars(
                select(notifications.c.payload["text"].astext)
                .where(notifications.c.kind == "gold_sim", notifications.c.channel == channel)
                .order_by(notifications.c.created_at, notifications.c.id)
            )
        )
