"""The bot's button menu (T1, the owner's request of 2026-12-25: "/start shows a button menu ...
so I never need to type commands").

The menu lists the registered screens by group (See, Understand, Learn, Control, Alerts; a group
with nothing live yet is not shown), plus what is not a screen: the trades waiting for a decision
and the emergency stop. A press opens its screen in the same message (the runner edits it), with
Refresh and Menu under it, so the chat is not flooded; under a screen of one robot (T2) stand the
four robots' letters, ``m:why:A``. Every button's data starts with ``m:``, which no other button of
the bot uses (rb, v, a, p, r, rc, c, k, ct, al), and fits Telegram's 64 bytes."""

from __future__ import annotations

from cosmic.notify.telegram.screens import SCREENS
from cosmic.notify.telegram.screens.common import DATA_LIMIT, GROUPS, Button
from cosmic.notify.telegram.screens.facts import LETTERS

PREFIX = "m"
MENU = f"{PREFIX}:menu"
APPROVALS = f"{PREFIX}:approvals"
STOP = f"{PREFIX}:stop"
BACK: Button = ("☰ Menu", MENU)
# Not screens: the trades waiting (cards with their own buttons) and the emergency stop.
EXTRA: dict[str, list[Button]] = {
    "See": [("🗳 Trades waiting for you", APPROVALS)],
    "Control": [("🛑 Emergency stop", STOP)],
}
TITLE = (
    "Your robots and your money. Press a button; it opens here, with Refresh and Menu under it.\n"
    "Times are your time (UTC+3). Demo accounts only: real money is never touched from here."
)


def data(key: str, args: str = "") -> str:
    return f"{PREFIX}:{key}" + (f":{args}" if args else "")


def letters(key: str, chosen: str = "") -> list[Button]:
    """A button for each robot, opening this screen for it; the one shown now is marked."""
    return [(f"· {x} ·" if x == chosen else x, data(key, x)) for x in LETTERS]


def menu_buttons() -> list[list[Button]]:
    """Two buttons a row, group by group, in the groups' order."""
    rows: list[list[Button]] = []
    for group in GROUPS:
        items = [(s.label, data(s.key)) for s in SCREENS.values() if s.in_menu and s.group == group]
        items += EXTRA.get(group, [])
        rows += [items[i : i + 2] for i in range(0, len(items), 2)]
    return rows


def menu_text() -> str:
    groups = [
        g for g in GROUPS if any(s.in_menu and s.group == g for s in SCREENS.values()) or g in EXTRA
    ]
    return TITLE + "\n" + " · ".join(groups)


def under(key: str, args: str = "") -> list[list[Button]]:
    """The buttons under an opened screen: the robots' letters where it shows one robot, look
    again (not under a fixed text), or back to the menu."""
    screen = SCREENS[key]
    again = [("🔄 Refresh", data(key, args))] if screen.refresh else []
    last = [*again, BACK]
    return [letters(key, args), last] if screen.by_robot else [last]


def fits(buttons: list[list[Button]]) -> bool:
    """Every button's data within Telegram's 64 bytes (one too long and Telegram refuses the
    whole message)."""
    return all(0 < len(d.encode()) <= DATA_LIMIT for row in buttons for _, d in row)
