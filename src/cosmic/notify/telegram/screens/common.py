"""What every screen of the bot shares (T1): what a screen is given and gives back, the owner's
time, and Telegram's limits.

A screen only reads. The registry (``screens.show``) runs it in a READ ONLY transaction with a
time limit on each statement, so PostgreSQL itself refuses any write and a slow read never holds
the database the robots use; it cuts a long answer at Telegram's 4,096 characters, and a screen
that fails says so in fixed words, never with its error's text."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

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
    time now, the settings, what followed the command ("/robot a" gives "a"), and who asks."""

    conn: AsyncConnection | None
    now: datetime
    settings: Settings
    args: str = ""
    user_id: uuid.UUID | None = None  # T8: for what is this user's own (their choices)


@dataclass(frozen=True)
class Shown:
    text: str
    buttons: list[list[Button]] = field(default_factory=list)
    table: tuple[int, int] | None = None  # T9: its lines first..last are a table (one width)
    asks_code: str = ""  # T6: what the owner's next 6-digit code is for ("resume:A")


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
    by_robot: bool = False  # it takes a robot's letter ("/why a"); its buttons are under it
    takes_words: bool = False  # T7: something else may follow it: a word, a lesson's answer
    refresh: bool = True  # False: a fixed text, the same however often it is read


def your_time(at: datetime) -> str:
    """A moment as the owner reads it: "Sat 26 Dec 16:30 your time"."""
    return f"{at.astimezone(OWNER_ZONE):%a %d %b %H:%M} your time"


def clock(at: datetime, now: datetime) -> str:
    """The same, short, beside others on one screen: "16:30" today, else "Sat 26 Dec 16:30"."""
    there = at.astimezone(OWNER_ZONE)
    today = there.date() == now.astimezone(OWNER_ZONE).date()
    return f"{there:%H:%M}" if today else f"{there:%a %d %b %H:%M}"


def lasted(start: datetime, end: datetime) -> str:
    """How long it took: "42 s", "12 min", "3 h 05 min", "2 days 4 h"."""
    seconds = max(int((end - start).total_seconds()), 0)
    if seconds < 60:
        return f"{seconds} s"
    minutes, hours, days = seconds // 60, seconds // 3600, seconds // 86_400
    if hours == 0:
        return f"{minutes} min"
    if days == 0:
        return f"{hours} h {minutes % 60:02d} min"
    return f"{days} day{'s' if days != 1 else ''} {hours % 24} h"


def signed(value: Decimal) -> str:
    """A result in USD with its sign, to the cent: "+95.40", "-1,002.10"; "0.00" has none."""
    cents = value.quantize(Decimal("0.01"))
    return f"{cents:+,.2f}" if cents else "0.00"


def fit(text: str) -> str:
    """At most Telegram's 4,096 characters; a longer answer is cut and says where the rest is."""
    if len(text) <= TEXT_LIMIT:
        return text
    return text[: TEXT_LIMIT - len(MORE)].rstrip() + MORE
