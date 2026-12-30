"""What the bot does once the owner confirmed a /pause, or sent their code for a /resume (T6, the
owner's answer of 2026-12-25; the questions are in ``screens/control``).

The only two things done to a robot from Telegram, both in ``gold.owner_controls``. The robot is
its letter's fixed ``Spec``: the emergency stop apart (``handlers``), nothing else here trades,
changes a limit, or touches an account. Each act is one short transaction that waits at most three
seconds for each lock and five for any statement, and ends with its audit record, so it never holds
up another robot's decision; what the robot does now is read after it, apart. Whatever fails before
that changes nothing."""

from __future__ import annotations

import time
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
from cosmic.notify.telegram.screens import control as questions
from cosmic.notify.telegram.screens import facts, words
from cosmic.notify.telegram.screens.common import Button, Shown, clock

log = get_logger(__name__)
LOCK_WAIT = text("SELECT set_config('lock_timeout', '3000ms', true)")
AT_MOST = text("SELECT set_config('statement_timeout', '5000ms', true)")
ENDED = ("55P03", "57014")  # PostgreSQL's lock_not_available, and a statement that took too long
BUSY = "the robots decide at this moment"
ACT_SECONDS = 10.0  # a RESUME whose locks and checks took longer is not done: it asks again
READ_MS = 3000  # what is read after an act, a statement


@asynccontextmanager
async def _act(db: Database) -> AsyncIterator[AsyncConnection]:
    """One act: all of it or nothing, and never long behind a decision."""
    try:
        async with db.transaction() as conn:
            await conn.execute(LOCK_WAIT)
            await conn.execute(AT_MOST)
            yield conn
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) in ENDED:
            raise ConflictError(BUSY) from None
        raise


async def _now(db: Database, now: datetime, spec: Spec) -> tuple[facts.Now | None, list[str]]:
    """The robot after the act, and what holds every robot; None when it could not be read (the
    act is done all the same)."""
    try:
        with db.read_only(at_most_ms=READ_MS):
            async with db.connect() as conn:
                n = await facts.read(conn, now, spec)
                return n, await questions.held_for_all(conn, n)
    except Exception as exc:
        log.warning("telegram_robot_failed", robot=spec.name, error=type(exc).__name__)
        return None, []


def _spec(letter: str) -> Spec:
    spec = facts.spec_of(letter)
    if spec is None:
        raise ConflictError("no such robot")
    return spec


def _doing(n: facts.Now | None) -> str:
    return "see /status" if n is None else " ".join(facts.state(n))


def _after(letter: str, first: Button) -> list[list[Button]]:
    return [[first, ("🪪 Its card", menu.data("robot", letter))], [menu.BACK]]


def _other(n: facts.Now | None, spec: Spec, letter: str) -> Button:
    """The button that undoes what the robot does now: a pause while it runs, else a resume."""
    if n is not None and n.ctl is not None and n.ctl.status == controls.PAUSED:
        return (f"▶ Resume {spec.name}", menu.data("resume", letter))
    if n is not None and n.ctl is not None and n.ctl.status == controls.RUNNING:
        return (f"⏸ Pause {spec.name}", menu.data("pause", letter))
    return ("⏸ Another robot", menu.data("pause"))


async def over(db: Database, at: Clock, letter: str) -> Shown:
    """Cancel, pressed under a /resume that waits for no code any more: it was answered, it is too
    old, or another question came after it. Nothing is undone, so what is true now is said."""
    spec = _spec(letter)
    n, _ = await _now(db, at.now(), spec)
    return Shown(
        f"That question was over already, so Cancel changed nothing. {spec.name} now: {_doing(n)}.",
        _after(letter, _other(n, spec, letter)),
    )


async def pause(db: Database, at: Clock, p: Principal, letter: str) -> Shown:
    """The robot paused now, or why there was nothing to pause."""
    spec = _spec(letter)
    if not p.has(Capability.MANAGE_APPROVED_POSITION):
        raise PermissionDeniedError("you may not pause a robot")
    try:
        async with _act(db) as conn:
            done = await owner_controls.pause(conn, spec=spec, principal=p, at=at)
    except ConflictError as exc:
        raise ConflictError(f"{exc.message}. Nothing was changed: press CONFIRM again") from None
    n, _ = await _now(db, at.now(), spec)
    if done is None:
        if n is not None and n.ctl is not None and n.ctl.status == controls.RUNNING:
            why = f"{spec.name} started at this very moment, so it was not paused: press again."
        else:
            why = f"There was nothing to pause. {spec.name}: {_doing(n)}."
        return Shown(why, _after(letter, _other(n, spec, letter)))
    lines = [f"⏸ {spec.name} is paused since {clock(done.at, done.at)}: it opens no new trade."]
    if done.withdrawn:
        lines.append("An order it had not sent yet was withdrawn.")
    if done.on_its_way:
        lines.append(
            f"One order was sent just before and may still fill: {spec.broker} then holds its stop "
            "and its target."
        )
    if n is not None and n.held:
        lines.append("Its open trade stays open; /trades shows its stop and target.")
    lines.append(f"It stays paused until you resume it: /resume {letter}, with your 6-digit code.")
    resumes: Button = (f"▶ Resume {spec.name}", menu.data("resume", letter))
    return Shown("\n".join(lines), _after(letter, resumes))


async def resume(db: Database, at: Clock, settings: Settings, p: Principal, letter: str) -> Shown:
    """The robot running again. ``p``: the principal ``codes.check`` gave back, fresh by the code.
    What the question checked is asked again behind the robot's own locks, just before it is done:
    minutes may have passed since."""
    spec, started = _spec(letter), time.monotonic()
    require(p, Capability.APPROVE_TRADE, now=at.now(), settings=settings)  # as the portal's RESUME
    try:
        async with _act(db) as conn:

            async def check() -> str | None:
                unsafe = await questions.unsafe(conn, await facts.read(conn, at.now(), spec))
                late = time.monotonic() - started > ACT_SECONDS
                return unsafe if unsafe is not None else BUSY if late else None

            done = await owner_controls.resume(conn, spec=spec, principal=p, at=at, check=check)
    except ConflictError as exc:
        raise ConflictError(words.in_owner_time(short(exc.message, 300), at.now())) from None
    n, held = await _now(db, at.now(), spec)
    lines = [f"▶ {spec.name} is resumed since {clock(done, done)}.", f"Now: {_doing(n)}."]
    lines += [f"⚠️ {x}" for x in held]
    pauses: Button = (f"⏸ Pause {spec.name}", menu.data("pause", letter))
    return Shown("\n".join(lines), _after(letter, pauses))
