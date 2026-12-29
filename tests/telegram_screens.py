"""The bot's screens as the bot shows them: by the registry (``screens.show``), so read-only, with
its time limit and within Telegram's length."""

from __future__ import annotations

from cosmic.core.clock import Clock
from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.notify.telegram import screens
from cosmic.notify.telegram.screens.common import NOT_DONE, TEXT_LIMIT


async def said(db: Database, clock: Clock, settings: Settings, key: str, args: str = "") -> str:
    """What /``key`` ``args`` answers now; never the words for a screen that failed."""
    shown = await screens.show(
        screens.SCREENS[key], db=db, clock=clock, settings=settings, args=args
    )
    assert shown.text and shown.text != NOT_DONE, (key, args)
    assert len(shown.text) <= TEXT_LIMIT, (key, args, len(shown.text))
    return shown.text


def line(text: str, start: str) -> str:
    """The one line of an answer that begins so."""
    (found,) = [x for x in text.split("\n") if x.strip().startswith(start)]
    return found.strip()
