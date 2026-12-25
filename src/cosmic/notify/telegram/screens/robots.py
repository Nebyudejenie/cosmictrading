"""The screens the bot had before its menu (S136), now in the registry (T1): /robots, /why and
/status, each from its own builder as before, read-only and within Telegram's limits."""

from __future__ import annotations

from cosmic.notify.telegram import robots
from cosmic.notify.telegram.screens.common import Ask, Screen, Shown
from cosmic.reporting.daily import health_lines


async def _robots(ask: Ask) -> Shown:
    assert ask.conn is not None
    return Shown(await robots.card(ask.conn, ask.now))


async def _why(ask: Ask) -> Shown:
    assert ask.conn is not None
    return Shown(await robots.why(ask.conn, ask.now))


async def _status(ask: Ask) -> Shown:
    assert ask.conn is not None
    return Shown("\n".join(await health_lines(ask.conn, ask.now)))


ROBOTS = Screen("robots", "🤖 Robots now", "See", _robots, cache_seconds=15)
WHY = Screen("why", "❓ Why (no) trade", "See", _why, cache_seconds=15)
STATUS = Screen("status", "🩺 Is everything running", "See", _status, cache_seconds=15)
