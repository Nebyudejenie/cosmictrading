"""/pause and /resume (T6, the owner's request of 2026-12-25 and their answer to the plan): the
questions. They only read, like every screen; what the owner then confirms is done in
``notify/telegram/control``.

- **/pause A** asks once; its CONFIRM button acts (no code: a pause only takes risk away, and must
  be fast). The button carries the robot's letter and the minute it was asked, nothing else.
- **/resume A** first says whether it can be done here: only a pause the owner made, only while the
  robot's terminal reports the robot's own demo, and only when Exness holds the stop and the target
  of every trade still open. Then it asks for the 6-digit code (``Shown.asks_code``)."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.gold import controls, owner_controls, sim
from cosmic.notify.telegram.robots import short
from cosmic.notify.telegram.screens import facts, trades, words
from cosmic.notify.telegram.screens.common import Ask, Button, Screen, Shown, clock, your_time
from cosmic.trading.authority import get_state
from cosmic.trading.modes import Mode

PREFIX = "ct"  # its buttons' data; the menu's begin with "m"
VALID = timedelta(minutes=3)  # a question, and the wait for a code
CANCEL: Button = ("✖ Cancel", f"{PREFIX}:no")
AS_BEFORE = "Its daily limit, the news guard and every other check stay as they are."


def confirm_button(letter: str, now: datetime) -> Button:
    return (f"CONFIRM: pause Robot {letter}", f"{PREFIX}:pause:{letter}:{int(now.timestamp()):x}")


def asked_at(stamp: str, now: datetime) -> bool:
    """Whether the question with this stamp is still valid: asked in the last three minutes."""
    try:
        age = now.timestamp() - int(stamp, 16)
    except ValueError:
        return False
    return -1 <= age <= VALID.total_seconds()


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
    n = await facts.read(ask.conn, ask.now, spec)
    mark, doing = facts.state(n)
    if n.ctl is None or n.ctl.status != controls.RUNNING:
        return Shown(f"⏸ Pause {n.name}?\n\nThere is nothing to pause: {mark} {doing}.")
    return Shown(
        "\n".join(
            [
                f"⏸ Pause {n.name}?",
                "",
                f"Now: {mark} {doing}.",
                f"After CONFIRM it opens no new trade until you resume it (/resume {n.letter}, "
                "with your 6-digit code).",
                *await _held(ask.conn, n),
                "The other robots go on as they are.",
                "",
                "This question is valid for 3 minutes.",
            ]
        ),
        [[confirm_button(n.letter, ask.now)]],
    )


async def refusal(conn: AsyncConnection, n: facts.Now) -> str | None:
    """Why this robot cannot be resumed from Telegram now, in the owner's words, or None."""
    refused = owner_controls.not_resumed(n.name, n.ctl)
    if refused is not None:
        return words.in_owner_time(refused, n.at)
    fresh = n.term is not None and n.term.at is not None and n.at - n.term.at <= sim.FRESH
    if not fresh or n.term is None or n.term.snap is None:
        why = facts.terminal_trouble(n) or f"{n.spec.terminal} has no fresh report"
        return f"{why}, so I cannot check that it is on {n.name}'s own demo"
    for h in n.held:
        said, bad = await trades.held_at_broker(conn, n, h)
        if bad:
            return f"a trade of {n.name} is still open and {said}"
    return None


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
    lines += [f"⚠️ {x}" for x in await _stays(conn, n)]
    lines += [
        "",
        "Send your 6-digit code now, as a message of its own (within 3 minutes). I delete that "
        "message at once.",
    ]
    return Shown("\n".join(lines), [[CANCEL]], asks_code=f"resume:{n.letter}")


async def _stays(conn: AsyncConnection, n: facts.Now) -> list[str]:
    """What still keeps the robot from trading after a RESUME: it never lifts these."""
    out = []
    locked = facts.locked(n)
    if locked is not None:
        out.append(f"It stays {locked}: it opens nothing more, resumed or not.")
    mode = (await get_state(conn)).mode
    if mode in (Mode.EMERGENCY_STOP, Mode.PROTECTION_ONLY):
        out.append("The emergency stop stays on: no robot trades until you end it in the portal.")
    return out


PAUSE = Screen("pause", "⏸ Pause a robot", "Control", pause, by_robot=True)
RESUME = Screen("resume", "▶ Resume a robot", "Control", resume, by_robot=True)
