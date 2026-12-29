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

Both take the locks the robot's own decision takes, in its order (``controls.decision_locks``), so
none of them undoes another."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.errors import ConflictError
from cosmic.gold import controls, robot_setup
from cosmic.gold.robot_setup import Spec
from cosmic.identity.service import Principal
from cosmic.trading import mandates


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


async def _locked(
    conn: AsyncConnection, now: datetime, spec: Spec
) -> tuple[mandates.Mandate, controls.Controls] | None:
    """Its run on its own demo and the run's rules, read under its decision's own locks."""
    for m in await robot_setup.running(conn, now, spec):  # one at most: an account has one run
        await controls.decision_locks(conn, m.id)
        ctl = await controls.get(conn, m.id)
        if ctl is not None and (await mandates.get_mandate(conn, m.id)).active(now):
            return m, ctl
    return None


async def pause(
    conn: AsyncConnection, *, spec: Spec, principal: Principal, now: datetime
) -> int | None:
    """PAUSE: how many entries not sent yet were withdrawn; None when it was not running, and then
    nothing is changed (a robot that paused itself, or stopped for good, keeps its reason)."""
    found = await _locked(conn, now, spec)
    if found is None or found[1].status != controls.RUNNING:
        return None
    m, _ = found
    withdrawn = await controls.withdraw_entries(conn, m, controls.BY_THE_OWNER, now)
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
        raise ConflictError(f"{spec.name}'s status changed at this moment: press again")
    return withdrawn


async def resume(conn: AsyncConnection, *, spec: Spec, principal: Principal, now: datetime) -> None:
    """RESUME after the owner's own PAUSE; anything else is refused (``not_resumed``)."""
    found = await _locked(conn, now, spec)
    refused = not_resumed(spec.name, found[1] if found is not None else None)
    if found is None or refused is not None:
        raise ConflictError(refused or f"{spec.name} is not running")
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
        raise ConflictError(f"{spec.name}'s status changed at this moment: ask again")
