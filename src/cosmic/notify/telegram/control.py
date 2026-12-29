"""What the bot does once the owner confirmed a /pause, or sent their code for a /resume (T6, the
owner's answer of 2026-12-25; the questions are in ``screens/control``).

The only two things done to a robot from Telegram, both in ``gold.owner_controls``. The robot is
its letter's fixed ``Spec``: the emergency stop apart (``handlers``), nothing else here trades,
changes a limit, or touches an account. Each act is one short transaction that waits at most three
seconds for a lock and ends with its audit record, so it never holds up a robot's decision; what
the robot does now is read after it, apart. Whatever fails before that changes nothing."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.clock import Clock
from cosmic.core.config import Settings
from cosmic.core.errors import ConflictError, PermissionDeniedError
from cosmic.core.logs import get_logger
from cosmic.db.engine import Database
from cosmic.gold import controls, owner_controls
from cosmic.gold.robot_setup import Spec
from cosmic.identity.capabilities import Capability
from cosmic.identity.service import Principal, require
from cosmic.notify.telegram import menu
from cosmic.notify.telegram.robots import short
from cosmic.notify.telegram.screens import facts
from cosmic.notify.telegram.screens.common import Button, Shown, clock
from cosmic.notify.telegram.screens.control import refusal

log = get_logger(__name__)
LOCK_WAIT = text("SELECT set_config('lock_timeout', '3000ms', true)")
LOCK_REFUSED = "55P03"  # PostgreSQL's lock_not_available
BUSY = "the robots decide at this moment"


@asynccontextmanager
async def _act(db: Database) -> AsyncIterator[AsyncConnection]:
    """One act: all of it or nothing, and no longer than three seconds behind a decision."""
    try:
        async with db.transaction() as conn:
            await conn.execute(LOCK_WAIT)
            yield conn
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == LOCK_REFUSED:
            raise ConflictError(BUSY) from None
        raise


async def _now(db: Database, now: datetime, spec: Spec) -> facts.Now | None:
    """The robot after the act; None when it could not be read (the act is done all the same)."""
    try:
        with db.read_only():
            async with db.connect() as conn:
                return await facts.read(conn, now, spec)
    except Exception as exc:
        log.warning("telegram_robot_failed", robot=spec.name, error=type(exc).__name__)
        return None


def _spec(letter: str) -> Spec:
    spec = facts.spec_of(letter)
    if spec is None:
        raise ConflictError("no such robot")
    return spec


def _doing(n: facts.Now | None) -> str:
    return "see /status" if n is None else " ".join(facts.state(n))


def _after(letter: str, first: Button) -> list[list[Button]]:
    return [[first, ("🪪 Its card", menu.data("robot", letter))], [menu.BACK]]


async def pause(db: Database, at: Clock, p: Principal, letter: str) -> Shown:
    """The robot paused now, or why there was nothing to pause."""
    now, spec = at.now(), _spec(letter)
    if not p.has(Capability.MANAGE_APPROVED_POSITION):
        raise PermissionDeniedError("you may not pause a robot")
    try:
        async with _act(db) as conn:
            withdrawn = await owner_controls.pause(conn, spec=spec, principal=p, now=now)
    except ConflictError as exc:
        raise ConflictError(f"{exc.message}. Nothing was changed: press CONFIRM again") from None
    n = await _now(db, now, spec)
    resumable: Button = (f"▶ Resume {spec.name}", menu.data("resume", letter))
    if withdrawn is None:
        paused = n is not None and n.ctl is not None and n.ctl.status == controls.PAUSED
        return Shown(
            f"There was nothing to pause. {spec.name}: {_doing(n)}.",
            _after(letter, resumable if paused else ("⏸ Another robot", menu.data("pause"))),
        )
    lines = [f"⏸ {spec.name} is paused since {clock(now, now)}: it opens no new trade."]
    if withdrawn:
        lines.append("An order it had not sent yet was withdrawn.")
    if n is not None and n.held:
        lines.append("Its open trade stays open; /trades shows its stop and target.")
    lines.append(f"It stays paused until you resume it: /resume {letter}, with your 6-digit code.")
    return Shown("\n".join(lines), _after(letter, resumable))


async def resume(db: Database, at: Clock, settings: Settings, p: Principal, letter: str) -> Shown:
    """The robot running again; its code was right (``codes.check``). What the question checked is
    asked again here, just before it is done: minutes may have passed since."""
    now, spec = at.now(), _spec(letter)
    require(p, Capability.APPROVE_TRADE, now=now, settings=settings)  # as the portal's RESUME
    async with _act(db) as conn:
        refused = await refusal(conn, await facts.read(conn, now, spec))
        if refused is not None:
            raise ConflictError(short(refused, 300))
        await owner_controls.resume(conn, spec=spec, principal=p, now=now)
    return Shown(
        f"▶ {spec.name} is resumed since {clock(now, now)}.\n"
        f"Now: {_doing(await _now(db, now, spec))}.",
        _after(letter, (f"⏸ Pause {spec.name}", menu.data("pause", letter))),
    )
