"""T1 (the owner's plan of 2026-12-25): the bot's button menu, its screens' registry, commands with
their arguments, /news in the owner's time, and no full account number in any message."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from cosmic.notify.telegram import menu, screens
from cosmic.notify.telegram.handlers import HELP, MOVED, command
from cosmic.notify.telegram.mask import mask
from cosmic.notify.telegram.runner import COMMANDS
from cosmic.notify.telegram.screens import facts, news
from cosmic.notify.telegram.screens.common import (
    DATA_LIMIT,
    GROUPS,
    MORE,
    TEXT_LIMIT,
    Ask,
    fit,
    your_time,
)
from cosmic.trading import news as calendar

# The prefixes of the bot's other buttons (S136 and before): a menu button never takes one.
OTHER_PREFIXES = ("rb", "v", "a", "p", "r", "rc", "c", "k", "ct", "al")


def test_the_menu_s_buttons_are_telegram_s_size_and_each_opens_something() -> None:
    rows = menu.menu_buttons()
    pressed = [d for row in rows for _, d in row]
    assert rows and all(1 <= len(row) <= 2 for row in rows)
    assert menu.fits(rows) and all(len(d.encode()) <= DATA_LIMIT for d in pressed)
    assert len(pressed) == len(set(pressed))
    for d in pressed:
        kind, _, ref = d.partition(":")
        assert kind == menu.PREFIX and kind not in OTHER_PREFIXES
        assert ref in screens.SCREENS or d in (menu.APPROVALS, menu.STOP)
    for key, screen in screens.SCREENS.items():  # every screen's own buttons too
        assert menu.fits(menu.under(key)) and len(menu.under(key)) == 1 + screen.by_robot
    assert menu.fits([[("x", "y" * DATA_LIMIT)]]) and not menu.fits([[("x", "y" * 65)]])
    assert not menu.fits([[("x", "")]])


def test_the_menu_shows_only_what_is_live_and_its_groups_in_order() -> None:
    assert all(s.group in GROUPS for s in screens.SCREENS.values())
    assert list(screens.SCREENS) == [
        *("status", "robots", "robot", "trades", "today", "week", "race", "health"),
        *("why", "lasttrade", "gold", "news", "lesson", "explain", "pause", "resume", "alerts"),
    ]
    text = menu.menu_text()
    assert text.startswith("Your robots and your money.") and "your time (UTC+3)" in text
    assert text.endswith("See · Understand · Learn · Control · Alerts")
    labels = [label for row in menu.menu_buttons() for label, _ in row]
    assert labels == [
        "📋 Status",
        "🤖 Robots now",
        "🪪 One robot's card",
        "📈 Open trades",
        "📆 Today",
        "🗓 This week",
        "🏎 Robot race",
        "🩺 System health",
        "🗳 Trades waiting for you",
        "❓ Why (no) trade",
        "🏁 Last trade",
        "🥇 Gold now",
        "📅 News windows",
        "🎓 Lesson of the day",
        "📖 Explain a word",
        "⏸ Pause a robot",
        "▶ Resume a robot",
        "🛑 Emergency stop",
        "🔔 Choose your messages",
    ]
    leads_to = {to for row in menu.menu_buttons() for _, to in row}
    assert len(leads_to) == len(labels)  # no two buttons do the same


def test_a_screen_of_one_robot_has_the_four_letters_and_marks_the_one_shown() -> None:
    last = ("☰ Menu", "m:menu")
    assert menu.under("why") == [
        [("A", "m:why:A"), ("B", "m:why:B"), ("C", "m:why:C"), ("D", "m:why:D")],
        [("🔄 Refresh", "m:why"), last],
    ]
    assert menu.under("robot", "B") == [
        [("A", "m:robot:A"), ("· B ·", "m:robot:B"), ("C", "m:robot:C"), ("D", "m:robot:D")],
        [("🔄 Refresh", "m:robot:B"), last],  # the same robot again, not all of them
    ]
    assert menu.under("today") == [[("🔄 Refresh", "m:today"), last]]
    of_one_robot = [k for k, s in screens.SCREENS.items() if s.by_robot]
    assert of_one_robot == ["robot", "why", "lasttrade", "pause", "resume"]


@pytest.mark.exness_market  # four robots, as shipped
@pytest.mark.parametrize(
    ("said", "letter"),
    [
        ("a", "A"),
        (" D ", "D"),
        ("robot c", "C"),
        ("Robot B", "B"),
        ("", ""),
        ("e", ""),
        ("ab", ""),
        ("robot", ""),
        ("1; DROP TABLE", ""),
    ],
)
def test_a_robot_is_named_by_its_letter_and_anything_else_is_no_robot(
    said: str, letter: str
) -> None:
    assert facts.letter_of(said) == letter
    spec = facts.spec_of(said)
    assert (spec.name if spec else "") == (f"Robot {letter}" if letter else "")


@pytest.mark.parametrize(
    ("typed", "found"),
    [
        ("/robots", ("/robots", "")),
        ("/robot a", ("/robot", "a")),
        ("/why@CosmicTradingBot  B ", ("/why", "B")),
        ("/STOP someone is trading", ("/stop", "someone is trading")),
        ("hello", ("hello", "")),
        ("", ("", "")),
    ],
)
def test_a_command_and_what_follows_it(typed: str, found: tuple[str, str]) -> None:
    assert command(typed) == found


def test_the_command_list_and_the_help() -> None:
    names = [c for c, _ in COMMANDS]
    assert names[:3] == ["status", "robots", "start"]
    assert set(screens.SCREENS) <= set(names)  # every screen can be typed too
    assert not set(names) & {m[1:] for m in MOVED}  # the old boards left Telegram
    assert all(c.islower() and c.isalpha() and 3 <= len(d) <= 256 for c, d in COMMANDS)
    assert HELP.startswith("Your robots and your money, on demand:\n/status — everything on one")
    for said in (*(f"/{key}" for key in screens.SCREENS), "/start", "/stop <reason>"):
        assert said in HELP
    for gone in MOVED:
        assert gone not in HELP


def test_a_long_answer_is_cut_at_telegram_s_limit_and_says_where_the_rest_is() -> None:
    assert fit("short") == "short"
    long = fit("x" * 5000)
    assert len(long) == TEXT_LIMIT and long.endswith(MORE)
    assert fit("y" * TEXT_LIMIT) == "y" * TEXT_LIMIT


def test_the_owner_s_time() -> None:
    assert your_time(datetime(2026, 12, 26, 13, 30, tzinfo=UTC)) == "Sat 26 Dec 16:30 your time"


async def _news(now: datetime) -> str:
    return (await news.NEWS.build(Ask(None, now, settings=None, args=""))).text  # type: ignore[arg-type]


async def test_news_lists_the_next_windows_in_the_owner_s_time() -> None:
    text = await _news(datetime(2026, 12, 25, 9, 0, tzinfo=UTC))
    lines = text.split("\n")
    assert lines[0].startswith("📅 News windows: no new robot trade in them")
    shown = [x for x in lines if x.startswith("• ")]
    assert len(shown) == news.SHOWN
    first = next(r for r in calendar.RELEASES if r.start > datetime(2026, 12, 25, 9, tzinfo=UTC))
    assert shown[0] == (
        f"• {your_time(first.start)} to {first.end.astimezone(news.OWNER_ZONE):%H:%M}: {first.what}"
    )
    assert "NOW:" not in text and lines[-1] == f"Rule: {calendar.RULE}."


async def test_news_says_when_a_window_is_open_now() -> None:
    r = calendar.RELEASES[3]
    text = await _news(r.at)
    assert f"NOW: {r.what}, no new trade until {r.end.astimezone(news.OWNER_ZONE):%H:%M}" in text


async def test_news_warns_as_the_calendar_ends_and_after_it() -> None:
    soon = await _news(datetime(2027, 12, 20, tzinfo=UTC))
    assert "The calendar is known to 01 Jan 2028; next year's dates are needed." in soon
    after = await _news(datetime(2028, 1, 2, tzinfo=UTC))
    assert "The calendar ends here: every new robot trade waits" in after
    assert "next year's dates are needed." not in after and "• " not in after


@pytest.mark.parametrize(
    ("said", "shown"),
    [
        ("account 251234567 at Exness", "account …4567 at Exness"),  # a login, plain
        ("ticket #9876543210.", "ticket #…3210."),
        ("trade T-20261010-7F3K closed", "trade T-20261010-7F3K closed"),  # a date: kept
        ("backup cosmic-20261225T060340Z", "backup cosmic-20261225T060340Z"),
        ("balance 1234567.89 USD", "balance 1234567.89 USD"),  # an amount: kept
        ("price 0.123456789", "price 0.123456789"),
        ("up to 500,000 USD", "up to 500,000 USD"),
        ("risk 123456 USD", "risk 123456 USD"),  # 6 digits: kept
        ("at 16:30, 26 Dec 2026", "at 16:30, 26 Dec 2026"),
    ],
)
def test_long_plain_numbers_show_their_last_four_digits(said: str, shown: str) -> None:
    assert mask(said) == shown


def test_a_stored_login_is_masked_wherever_it_stands_even_short() -> None:
    known = {"77123", "251234567", "12"}  # "12" is too short to look for: amounts would suffer
    assert mask("Exness77123 refused", known) == "Exness…7123 refused"
    assert mask("nickname 'demo 251234567'", known) == "nickname 'demo …4567'"
    assert mask("771234 and 0.77123", known) == "771234 and 0.77123"  # in numbers: kept
    assert mask("12 trades", known) == "12 trades"
