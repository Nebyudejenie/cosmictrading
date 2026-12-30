"""The owner's PAUSE and RESUME of one of the four demo robots, by its name (T6, ADR-062: /pause
and /resume on Telegram), each in its caller's one transaction.

The robot is a fixed ``Spec`` and its run the one on its own demo account (``robot_setup.running``):
no account, run or number is ever taken from what was typed, so no real account can be reached.

- **PAUSE** (no code: it only takes risk away) stops new entries and withdraws one not sent yet; one
  already on its way finishes as its broker answers. An open trade keeps the stop-loss and target
  its broker holds, and its 24-hour exit still runs.
- **RESUME** (with the owner's code, which its caller checks) lifts a pause the OWNER made and
  nothing else: not one a robot made itself (its broker does not hold a stop), a target reached or
  a stop for good. It changes the robot's status only, as the portal's RESUME: its daily loss
  limit, its account's lock, the news guard and every risk check judge the next entry as before.

Both take the locks the robot's own decision takes, in its order (``controls.decision_locks``),
and judge behind them: none of them undoes another, and nothing changes between a check and its
act."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.clock import Clock
from cosmic.core.errors import ConflictError
from cosmic.db.schema import incidents
from cosmic.db.schema_execution import trade_intents
from cosmic.gold import controls, hfm_demo, robot_setup
from cosmic.gold.robot_setup import Spec
from cosmic.identity.service import Principal
from cosmic.trading import mandates


@dataclass(frozen=True)
class Paused:
    """What a PAUSE did."""

    at: datetime
    withdrawn: int  # entries not sent yet, taken back
    on_its_way: bool  # one already sent, its broker's answer not booked yet: it may still fill


def not_resumed(name: str, ctl: controls.Controls | None) -> str | None:
    """Why a RESUME from Telegram does not lift what stops this robot, in the owner's words; None
    for a pause the owner made. The Telegram screen says it, RESUME asks it again."""
    if ctl is None:
        return f"{name} is not running: only its START in the portal starts it"
    if ctl.status == controls.RUNNING:
        return f"{name} is not paused"
    if ctl.status in controls.SHUT:
        return (
            f"{name} stopped by its own rule ({ctl.status_reason}): that is decided in the portal"
        )
    if ctl.status_reason != controls.BY_THE_OWNER:
        return (
            f"{name} paused itself ({ctl.status_reason}): look at it in the portal first, and "
            "resume it there"
        )
    return None


async def hidden_pause(
    conn: AsyncConnection, name: str, m: mandates.Mandate, ctl: controls.Controls
) -> str | None:
    """The robot's own safety pause that the owner's pause hides, in their words; None without one.
    Robot B pauses itself when its broker does not hold the stop or target of an open trade, but
    writes that only while RUNNING (``hfm_demo``), so not during the owner's pause. Every such
    alarm still open since that pause began counts, one that ended with its trade too."""
    if m.strategy_key != mandates.GOLD_M1 or ctl.status_at is None:
        return None
    i = incidents.c
    keys = await conn.scalars(
        select(i.dedup_key).where(
            or_(*[i.dedup_key.startswith(p, autoescape=True) for p in hfm_demo.UNPROTECTED]),
            or_(i.resolved_at.is_(None), i.resolved_at >= ctl.status_at),
        )
    )
    code = await conn.scalar(
        select(trade_intents.c.trade_code)
        .where(
            trade_intents.c.id.in_([uuid.UUID(k.rsplit(":", 1)[1]) for k in keys]),
            trade_intents.c.account_id == m.account_id,
            trade_intents.c.details["mandate_id"].astext == str(m.id),
        )
        .order_by(trade_intents.c.id)
        .limit(1)
    )
    if code is None:
        return None
    return (
        f"the broker did not hold the stop or the target of {name}'s trade {code}, and it would "
        "have paused itself for that: look at it in the portal first, and resume it there"
    )


async def _sent(conn: AsyncConnection, m: mandates.Mandate) -> bool:
    """Whether an entry of this run is with its broker, the answer not booked yet."""
    found = await conn.scalar(
        select(trade_intents.c.id)
        .where(
            trade_intents.c.account_id == m.account_id,
            trade_intents.c.effect.in_(("OPEN", "INCREASE")),
            trade_intents.c.status == "EXECUTING",
            trade_intents.c.details["mandate_id"].astext == str(m.id),
        )
        .limit(1)
    )
    return found is not None


async def _locked(
    conn: AsyncConnection, at: Clock, spec: Spec
) -> tuple[mandates.Mandate, controls.Controls] | None:
    """Its run on its own demo and the run's rules, read under its decision's own locks. A run that
    ended while they were waited for (its START or its OFF at this moment) is looked for again, so
    a press never answers for the old one while a new one trades."""
    seen: list[uuid.UUID] | None = None
    for _ in range(3):
        runs = await robot_setup.running(conn, at.now(), spec)  # one at most for an account
        if not runs or [m.id for m in runs] == seen:
            return None
        seen = [m.id for m in runs]
        for m in runs:
            await controls.decision_locks(conn, m.id)
            ctl = await controls.get(conn, m.id)
            if ctl is not None and (await mandates.get_mandate(conn, m.id)).active(at.now()):
                return m, ctl
    raise ConflictError(f"{spec.name}'s run changed at this moment")


async def pause(
    conn: AsyncConnection, *, spec: Spec, principal: Principal, at: Clock
) -> Paused | None:
    """PAUSE; None when it was not running, and then nothing is changed (a robot that paused
    itself, or stopped for good, keeps its reason)."""
    found = await _locked(conn, at, spec)
    if found is None or found[1].status != controls.RUNNING:
        return None
    m, now = found[0], at.now()
    withdrawn = await controls.withdraw_entries(conn, m, controls.BY_THE_OWNER, now)
    on_its_way = await _sent(conn, m)
    changed = await controls.set_status(
        conn,
        m.id,
        controls.PAUSED,
        controls.BY_THE_OWNER,
        now=now,
        actor=principal.actor,
        only_from=controls.RUNNING,
    )
    if not changed:  # undo the withdrawal with it
        raise ConflictError(f"{spec.name}'s status changed at this moment")
    return Paused(now, withdrawn, on_its_way)


async def resume(
    conn: AsyncConnection,
    *,
    spec: Spec,
    principal: Principal,
    at: Clock,
    check: Callable[[], Awaitable[str | None]],
) -> datetime:
    """RESUME after the owner's own PAUSE; anything else is refused (``not_resumed``), and so is
    what ``check`` names, its caller's own conditions, asked behind the locks. When it was."""
    found = await _locked(conn, at, spec)
    refused = not_resumed(spec.name, found[1] if found is not None else None) or await check()
    if found is None or refused is not None:
        raise ConflictError(refused or f"{spec.name} is not running")
    now = at.now()
    changed = await controls.set_status(
        conn,
        found[0].id,
        controls.RUNNING,
        "resumed by the owner",
        now=now,
        actor=principal.actor,
        new_session=True,
        only_from=controls.PAUSED,
    )
    if not changed:
        raise ConflictError(f"{spec.name}'s status changed at this moment")
    return now
