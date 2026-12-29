"""/health (T2, the owner's request of 2026-12-25: "the System health page in short"): the same
parts as that page (``reporting.system_health``), the red ones first with why, the green ones
counted. What belongs only to the portal, behind its sign-in, is left out: the watchdog's address
and the backup bucket's name and key, even in part."""

from __future__ import annotations

import re

from cosmic.notify.telegram.robots import short
from cosmic.notify.telegram.screens import words
from cosmic.notify.telegram.screens.common import Ask, Screen, Shown, your_time
from cosmic.reporting import system_health
from cosmic.reporting.system_health import Part

NOT_HERE = "Website"  # its page answers there; this answer comes from the bot
WIDTH = 210
_PRIVATE = re.compile(r"(?:address …\S*|bucket \S+, key …\S*); ")
_KEY_BELOW = re.compile(r"type your B2 key below")


async def read(ask: Ask) -> list[Part]:
    assert ask.conn is not None
    found = await system_health.parts(ask.conn, ask.settings, ask.now)
    return [p for p in found if p.name != NOT_HERE]


def detail(p: Part, ask: Ask) -> str:
    """Why a part is red, for a phone."""
    text = _KEY_BELOW.sub(
        "type your B2 key on the portal's System health page", _PRIVATE.sub("", p.detail)
    )
    return short(words.in_owner_time(text, ask.now), WIDTH)


def in_short(parts: list[Part]) -> str:
    """One line for /status: how many are green, and the red ones' names."""
    red = [p.name for p in parts if not p.ok]
    if not red:
        return f"System: all {len(parts)} parts green"
    said = ", ".join(red[:4]) + (f" and {len(red) - 4} more" if len(red) > 4 else "")
    return f"System: {len(parts) - len(red)} of {len(parts)} green · red: {said}"


async def build(ask: Ask) -> Shown:
    parts = await read(ask)
    red = [p for p in parts if not p.ok]
    lines = [f"🩺 System health · {your_time(ask.now)}"]
    if red:
        lines.append(f"🔴 {len(red)} need{'s' if len(red) == 1 else ''} a look:")
        lines += [f"• {p.name}: {detail(p, ask)}" for p in red]
        lines.append(f"✅ The other {len(parts) - len(red)} are green.")
    else:
        lines.append(f"✅ All {len(parts)} parts are green.")
    lines.append("Each part, with when it last worked: the portal's System health page.")
    return Shown("\n".join(lines))


HEALTH = Screen("health", "🩺 System health", "See", build, cache_seconds=30)
