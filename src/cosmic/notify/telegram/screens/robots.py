"""/robots (S136), in the registry since T1: its own builder as before, read-only and within
Telegram's limits. /why and /status, there from the start too, have their own screens since T2."""

from __future__ import annotations

from cosmic.notify.telegram import robots
from cosmic.notify.telegram.screens.common import Ask, Screen, Shown


async def _robots(ask: Ask) -> Shown:
    assert ask.conn is not None
    return Shown(await robots.card(ask.conn, ask.now))


ROBOTS = Screen("robots", "🤖 Robots now", "See", _robots, cache_seconds=15)
