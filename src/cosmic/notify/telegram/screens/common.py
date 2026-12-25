"""What every screen of the bot shares (T1): what a screen is given and gives back, the owner's
time, and Telegram's limits.

A screen only reads. The registry (``screens.show``) runs it in a READ ONLY transaction with a
time limit on each statement, so PostgreSQL itself refuses any write and a slow read never holds
the database the robots use; it cuts a long answer at Telegram's 4,096 characters, and a screen
that fails says so in fixed words, never with its error's text."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.config import Settings
from cosmic.reporting.hfm_home import ADDIS

Button = tuple[str, str]  # (label, callback_data)

# The owner's time (UTC+3, no daylight saving): the zone the portal already uses for them.
OWNER_ZONE = ADDIS
TEXT_LIMIT = 4096  # Telegram's longest message
DATA_LIMIT = 64  # Telegram's longest callback_data, in bytes
MORE = "\n… more in the portal."
NOT_DONE = "Not done: this screen could not be read now. Try again in a minute, or see the portal."
GROUPS = ("See", "Understand", "Learn", "Control", "Alerts")


@dataclass(frozen=True)
class Ask:
    """What a screen is given: a read-only connection (None for a screen that reads none), the
    time now, the settings, and what followed the command ("/robot a" gives "a")."""

    conn: AsyncConnection | None
    now: datetime
    settings: Settings
    args: str = ""


@dataclass(frozen=True)
class Shown:
    text: str
    buttons: list[list[Button]] = field(default_factory=list)


@dataclass(frozen=True)
class Screen:
    """One screen: the command ``/<key>`` and the menu's button ``m:<key>`` show it."""

    key: str
    label: str  # its button in the menu
    group: str  # one of GROUPS
    build: Callable[[Ask], Awaitable[Shown]]
    reads_db: bool = True
    cache_seconds: int = 0  # a heavy screen answers from its last reading for this long
    in_menu: bool = True


def your_time(at: datetime) -> str:
    """A moment as the owner reads it: "Sat 26 Dec 16:30 your time"."""
    return f"{at.astimezone(OWNER_ZONE):%a %d %b %H:%M} your time"


def fit(text: str) -> str:
    """At most Telegram's 4,096 characters; a longer answer is cut and says where the rest is."""
    if len(text) <= TEXT_LIMIT:
        return text
    return text[: TEXT_LIMIT - len(MORE)].rstrip() + MORE
