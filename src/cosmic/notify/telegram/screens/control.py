"""/pause and /resume (T6, the owner's request of 2026-12-25 and their answer to the plan): the
questions. They only read, like every screen; what the owner then confirms is done in
``notify/telegram/control``.

- **/pause A** asks once; its CONFIRM button acts (no code: a pause only takes risk away, and must
  be fast). The button carries the robot's letter and the minute it was asked, nothing else. What
  cannot be read never stands in its way: the question is asked all the same.
- **/resume A** first says whether it can be done here: only a pause the owner made, only while the
  robot's terminal reports the robot's own demo, and only when Exness holds the stop and the target
  of every trade still open (``unsafe``). Then it asks for the 6-digit code
  (``Shown.asks_code``)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.logs import get_logger
from cosmic.db.schema_execution import orders
from cosmic.gold import controls, hfm_demo, owner_controls, robot_setup, sim
from cosmic.market import data as md
from cosmic.notify.telegram.robots import short
from cosmic.notify.telegram.screens import facts, trades, words
from cosmic.notify.telegram.screens.common import Ask, Button, Screen, Shown, clock, your_time
from cosmic.trading.authority import get_state
from cosmic.trading.brokers import mt5_bridge
from cosmic.trading.modes import DESCRIPTIONS, Mode, Operation, mode_permits

log = get_logger(__name__)
PREFIX = "ct"  # its buttons' data; the menu's begin with "m"
VALID = timedelta(minutes=3)  # a question, and the wait for a code
AS_BEFORE = "Its daily limit, the news guard and every other check stay as they are."


def confirm_button(letter: str, now: datetime) -> Button:
    return (f"CONFIRM: pause Robot {letter}", f"{PREFIX}:pause:{letter}:{int(now.timestamp()):x}")


def cancel_button(letter: str) -> Button:
    return ("✖ Cancel", f"{PREFIX}:no:{letter}")


def asked_at(stamp: str, now: datetime) -> bool:
    """Whether the question with this stamp is still valid: asked in the last three minutes."""
    try:
        age = now.timestamp() - int(stamp, 16)
    except ValueError:
        return False
    return -1 <= age <= VALID.total_seconds()


LEFT_OPEN = "An open trade of it stays open, as it is."


def _since(ctl: controls.Controls, now: datetime) -> str:
    return f" since {clock(ctl.status_at, now)}" if ctl.status_at is not None else ""


async def _held(conn: AsyncConnection, n: facts.Now) -> list[str]:
    """What a PAUSE leaves as it is, and whether Exness holds each open trade's stop and target."""
    if not n.held:
        return ["It holds no open trade."]
    stay = "Its open trade stays open:" if len(n.held) == 1 else "Its open trades stay open:"
    return [stay, *[await trades.held_line(conn, n, h) for h in n.held]]


def paused_by_you(n: facts.Now) -> bool:
    return n.ctl is not None and owner_controls.not_resumed(n.name, n.ctl) is None


async def _all(ask: Ask, title: str, ends: str) -> Shown:
    """Each robot's state, and what the letters under it do."""
    conn = ask.conn
    assert conn is not None
    lines = [f"{title} · {your_time(ask.now)}", ""]
    for spec, n in await facts.each(conn, ask.now):
        if n is None:
            lines.append(facts.unread(spec))
            continue
        mark, doing = facts.state(n)
        since = _since(n.ctl, ask.now) if n.ctl is not None and mark == facts.PAUSED else ""
        lines.append(f"{mark} {n.name}: {doing}{since}")
    return Shown("\n".join([*lines, "", ends]))


async def pause(ask: Ask) -> Shown:
    spec = facts.spec_of(ask.args)
    if spec is None:
        return await _all(
            ask,
            "⏸ Pause a robot",
            "A paused robot opens no new trade until you resume it. Press its letter.",
        )
    assert ask.conn is not None
    letter = spec.name[-1]
    n, now, held = await _before(ask.conn, ask.now, spec)
    if n is not None and (n.ctl is None or n.ctl.status != controls.RUNNING):
        return Shown(f"⏸ Pause {spec.name}?\n\nThere is nothing to pause: {now}.")
    return Shown(
        "\n".join(
            [
                f"⏸ Pause {spec.name}?",
                "",
                f"Now: {now}.",
                f"After CONFIRM it opens no new trade until you resume it (/resume {letter}, "
                "with your 6-digit code).",
                *held,
                "The other robots go on as they are.",
                "",
                "This question is valid for 3 minutes.",
            ]
        ),
        [[confirm_button(letter, ask.now)]],
    )


async def _before(
    conn: AsyncConnection, now: datetime, spec: robot_setup.Spec
) -> tuple[facts.Now | None, str, list[str]]:
    """What /pause says of the robot now and of its open trades. Whatever of it cannot be read is
    said, and its CONFIRM is offered all the same: a pause only takes risk away, and the act reads
    the run again itself."""
    n = await facts.tried(conn, now, spec)
    if n is None:
        return None, "it could not be read; CONFIRM pauses it if it runs", [LEFT_OPEN]
    try:
        async with conn.begin_nested():
            return n, " ".join(facts.state(n)), await _held(conn, n)
    except Exception as exc:
        log.warning("telegram_robot_failed", robot=spec.name, error=type(exc).__name__)
        return n, "its state could not be read", [LEFT_OPEN]


async def refusal(conn: AsyncConnection, n: facts.Now) -> str | None:
    """Why this robot cannot be resumed from Telegram now, in the owner's words, or None."""
    refused = owner_controls.not_resumed(n.name, n.ctl)
    if refused is not None:
        return words.in_owner_time(refused, n.at)
    return await unsafe(conn, n)


async def unsafe(conn: AsyncConnection, n: facts.Now) -> str | None:
    """The owner's conditions for ending their own pause here (2026-12-25), asked with the question
    and again behind the robot's locks (``control.resume``). None when all of them hold: their
    pause hides none of the robot's own; its terminal reports its own demo now; no order of it is
    on its way; and Exness holds the stop and target of each of its open trades, every one of them
    in the books."""
    assert n.run is not None and n.ctl is not None and n.account is not None
    hidden = await owner_controls.hidden_pause(conn, n.name, n.run, n.ctl)
    if hidden is not None:
        return hidden
    fresh = n.term is not None and n.term.at is not None and n.at - n.term.at <= sim.FRESH
    if not fresh or n.term is None or n.term.snap is None:
        why = facts.terminal_trouble(n) or f"{n.spec.terminal} has no fresh report"
        return f"{why}, so I cannot check that it is on {n.name}'s own demo"
    inst = await md.instrument_by_key(conn, n.spec.gold)
    if await hfm_demo._in_flight(conn, n.account, inst.id):
        return f"an order of {n.name} is on its way: ask again in a minute"
    if await _not_booked(conn, n, n.term.snap.get("positions") or []):
        return (
            f"{n.spec.broker} holds a trade of {n.name} that is not in our books yet: ask again in "
            "a minute"
        )
    for h in n.held:
        said, bad = await trades.held_at_broker(conn, n, h)
        if bad:
            return f"a trade of {n.name} is still open and {said}"
    return None


async def _not_booked(
    conn: AsyncConnection, n: facts.Now, positions: Sequence[Mapping[str, Any]]
) -> bool:
    """Whether its terminal reports a position the system opened (never one the owner opened by
    hand) that is none of the trades the books hold open: its stop would go unchecked."""
    ours = {p.get("magic") for p in positions} - {mt5_bridge.HAND}
    if not ours:
        return False
    entries = await conn.scalars(
        select(orders.c.client_order_id).where(
            orders.c.intent_id.in_([h.intent_id for h in n.held]), orders.c.purpose == "ENTRY"
        )
    )
    return bool(ours - {mt5_bridge.magic(e) for e in entries})


async def resume(ask: Ask) -> Shown:
    spec = facts.spec_of(ask.args)
    if spec is None:
        return await _all(
            ask,
            "▶ Resume a robot",
            "Only a pause you made is lifted here, with your 6-digit code. Press its letter.",
        )
    conn = ask.conn
    assert conn is not None
    n = await facts.read(conn, ask.now, spec)
    title = f"▶ Resume {n.name}?"
    refused = await refusal(conn, n)
    if refused is not None:
        stays = " It stays paused." if paused_by_you(n) else ""
        return Shown(f"{title}\n\nNot now: {short(refused, 300)}.{stays}")
    assert n.ctl is not None
    _, doing = facts.state(n)
    lines = [
        title,
        "",
        f"Now: {doing}{_since(n.ctl, ask.now)}.",
        f"✅ {n.spec.terminal} reports {n.name}'s own demo.",
        "✅ Exness holds the stop and target of its open trade."
        if len(n.held) == 1
        else "✅ Exness holds the stop and target of its open trades."
        if n.held
        else "✅ It holds no open trade.",
        f"It then trades again by its own rule. {AS_BEFORE}",
    ]
    locked = facts.locked(n)
    if locked is not None:
        lines.append(f"⚠️ It stays {locked}: it opens nothing more, resumed or not.")
    lines += [f"⚠️ {x}" for x in await held_for_all(conn, n)]
    lines += [
        "",
        "Send your 6-digit code now, as a message of its own (within 3 minutes). I delete that "
        "message at once.",
    ]
    return Shown("\n".join(lines), [[cancel_button(n.letter)]], asks_code=f"resume:{n.letter}")


async def held_for_all(conn: AsyncConnection, n: facts.Now) -> list[str]:
    """What keeps every robot from trading, resumed or not: the emergency stop, or a mode in which
    no new trade opens. Empty while they may trade."""
    mode = (await get_state(conn)).mode
    kind = n.account.kind if n.account is not None else "SANDBOX"
    if mode_permits(mode, Operation.OPEN_EXPOSURE, account_kind=kind)[0]:
        return []
    if mode is Mode.EMERGENCY_STOP:
        return ["The emergency stop stays on: no robot trades until you end it in the portal."]
    said = DESCRIPTIONS[mode].rstrip(".")
    return [f"No robot trades now ({said}): you change that in the portal."]


PAUSE = Screen("pause", "⏸ Pause a robot", "Control", pause, by_robot=True)
RESUME = Screen("resume", "▶ Resume a robot", "Control", resume, by_robot=True)
