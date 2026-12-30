"""The bot's screens (T1, the owner's plan of 2026-12-25): one registry, so every screen gets the
same guards, and a later screen is one new file and one line here, never a change to the bot's
handlers or runner.

``show`` runs a screen:
- reading only: its transaction is READ ONLY (``Database.read_only``), so PostgreSQL refuses any
  write or row lock, and each statement may take at most ``STATEMENT_TIMEOUT`` (the robots use
  the same database);
- from a short cache when the screen says so (a heavy reading pressed twice is read once);
- within Telegram's 4,096 characters (``fit``);
- and when it fails, in fixed words (``NOT_DONE``): its error is logged, never shown."""

from __future__ import annotations

import time
import uuid
from dataclasses import replace

from sqlalchemy import text

from cosmic.core.clock import Clock
from cosmic.core.config import Settings
from cosmic.core.logs import get_logger
from cosmic.db.engine import Database
from cosmic.notify.telegram.screens import (
    alerts,
    control,
    facts,
    gold,
    health,
    lasttrade,
    learn,
    news,
    periods,
    race,
    robot_card,
    robots,
    status,
    trades,
    why,
)
from cosmic.notify.telegram.screens.common import (
    GROUPS,
    NOT_DONE,
    Ask,
    Screen,
    Shown,
    fit,
)

log = get_logger(__name__)
STATEMENT_TIMEOUT = "3s"

# In the menu's order, group by group.
SCREENS: dict[str, Screen] = {
    s.key: s
    for s in (
        status.STATUS,
        robots.ROBOTS,
        robot_card.ROBOT,
        trades.TRADES,
        periods.TODAY,
        periods.WEEK,
        race.RACE,
        health.HEALTH,
        why.WHY,
        lasttrade.LASTTRADE,
        gold.GOLD,
        news.NEWS,
        learn.LESSON,
        learn.EXPLAIN,
        control.PAUSE,
        control.RESUME,
        alerts.ALERTS,
    )
}
assert all(s.group in GROUPS for s in SCREENS.values())


class Cache:
    """The last reading of each cached screen, for its ``cache_seconds``, or until the owner
    changes something (``clear``, T6)."""

    def __init__(self) -> None:
        self._kept: dict[tuple[str, str], tuple[float, Shown]] = {}
        self.turn = 0  # one more at each ``clear``

    def get(self, key: tuple[str, str], seconds: int) -> Shown | None:
        kept = self._kept.get(key)
        if kept is None or time.monotonic() - kept[0] > seconds:
            return None
        return kept[1]

    def put(self, key: tuple[str, str], shown: Shown, turn: int) -> None:
        """Kept, unless something changed since its reading began (``turn`` then)."""
        if turn == self.turn:
            self._kept[key] = (time.monotonic(), shown)

    def clear(self) -> None:
        self._kept.clear()
        self.turn += 1


async def show(
    screen: Screen,
    *,
    db: Database,
    clock: Clock,
    settings: Settings,
    args: str = "",
    cache: Cache | None = None,
    user_id: uuid.UUID | None = None,
) -> Shown:
    """The screen now, read-only and within Telegram's limits; never raises."""
    if screen.by_robot:  # "a", "A" and "robot a" are one reading; anything else is no robot
        args = facts.letter_of(args)
    key = (screen.key, args)
    if cache is not None and screen.cache_seconds:
        kept = cache.get(key, screen.cache_seconds)
        if kept is not None:
            return kept
    turn = cache.turn if cache is not None else 0
    try:
        if screen.reads_db:
            with db.read_only():
                async with db.connect() as conn:
                    await conn.execute(text(f"SET LOCAL statement_timeout = '{STATEMENT_TIMEOUT}'"))
                    shown = await screen.build(Ask(conn, clock.now(), settings, args, user_id))
                    await conn.rollback()
        else:
            shown = await screen.build(Ask(None, clock.now(), settings, args, user_id))
    except Exception as exc:  # a screen's trouble is told in fixed words, never as its error
        log.warning("telegram_screen_failed", screen=screen.key, error=type(exc).__name__)
        return Shown(NOT_DONE)
    shown = replace(shown, text=fit(shown.text))
    if cache is not None and screen.cache_seconds:
        cache.put(key, shown, turn)
    return shown


__all__ = ["SCREENS", "STATEMENT_TIMEOUT", "Cache", "Screen", "Shown", "show"]
