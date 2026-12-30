"""T8, /alerts: the owner's quiet hours in their own time, the screen, and the daily lesson with
its three buttons (the owner's request of 2026-12-25)."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, date, datetime

import pytest

from cosmic.notify.categories import MUTED, QUIET, SWITCHES
from cosmic.notify.telegram import choices, lessons, menu, screens
from cosmic.notify.telegram.choices import Change, Choices
from cosmic.notify.telegram.runner import notification_text
from cosmic.notify.telegram.screens import alerts, learn
from cosmic.notify.telegram.screens.common import TEXT_LIMIT

NIGHT = (22 * 60, 7 * 60)
EARLY = (0, 8 * 60)


@pytest.mark.parametrize(
    ("quiet", "utc", "held"),
    [
        (NIGHT, (18, 59), False),  # 21:59 the owner's time
        (NIGHT, (19, 0), True),  # 22:00: from its first minute
        (NIGHT, (21, 0), True),  # midnight, the owner's
        (NIGHT, (0, 0), True),  # 03:00
        (NIGHT, (3, 59), True),  # 06:59
        (NIGHT, (4, 0), False),  # 07:00: over
        (NIGHT, (12, 0), False),
        (EARLY, (20, 59), False),  # 23:59
        (EARLY, (21, 0), True),
        (EARLY, (4, 59), True),
        (EARLY, (5, 0), False),  # 08:00, when the daily report is written
        (None, (0, 0), False),
    ],
)
def test_quiet_hours_are_the_owner_s_own_and_may_cross_midnight(
    quiet: tuple[int, int] | None, utc: tuple[int, int], held: bool
) -> None:
    at = datetime(2026, 12, 29, *utc, tzinfo=UTC)
    c = Choices(quiet=quiet)
    assert c.quiet_at(at) is held
    assert c.silent("order_fill", {}, at) == (QUIET if held else None)
    assert c.silent("incident", {}, at) is None and c.silent("a_new_kind", {}, at) is None


def test_what_is_switched_off_is_never_sent_and_nothing_else_is_held_back() -> None:
    noon = datetime(2026, 12, 29, 9, tzinfo=UTC)
    c = Choices(frozenset({"race"}), NIGHT)
    assert c.silent("robot_race", {}, noon) == c.silent("robot_race_chart", {}, noon) == MUTED
    assert c.silent("daily_report", {}, noon) is None
    night = datetime(2026, 12, 29, 22, tzinfo=UTC)
    assert c.silent("robot_race", {}, night) == MUTED  # not one of what quiet hours held back
    assert choices.EVERYTHING.silent("robot_race", {}, night) is None


def test_every_button_of_the_screen_does_what_it_says() -> None:
    at = datetime(2026, 12, 29, 19, 30, tzinfo=UTC)
    c = Choices(frozenset({"race", "lessons"}), NIGHT)
    shown = alerts.shown(c, "🔔", c.quiet_at(at))
    pressed = {label: data for row in shown.buttons for label, data in row}
    assert pressed == {
        "🔕 Trades off": "al:off:trades",
        "🔕 Reports off": "al:off:daily_report",
        "🔔 Robot race on": "al:on:race",
        "🔔 Lessons on": "al:on:lessons",
        "Never quiet": "al:quiet:off",
        "· 22–07 ·": "al:quiet:22-07",
        "23–07": "al:quiet:23-07",
        "00–08": "al:quiet:00-08",
    }
    assert menu.fits(shown.buttons) and len(shown.text) < 1200
    for data in pressed.values():
        to = choices.asked(data.removeprefix("al:"))
        assert to is not None and f"al:{to.ref}" == data
    for line in (
        "✅ Trades: sent, filled, closed, +1 R, near the stop",
        "🔕 Robot race (off): ",
        "🌙 Quiet hours: 22:00 to 07:00, your time (now).",
        "Always sent, in quiet hours too: every alarm, the emergency stop",
        "Every message stays on the portal",
    ):
        assert line in shown.text, line
    plain = alerts.shown(choices.EVERYTHING, "🔔", False)
    assert "Quiet hours: none." in plain.text and "(off)" not in plain.text
    assert "· Never quiet ·" in {label for row in plain.buttons for label, _ in row}


@pytest.mark.parametrize(
    "ref",
    ["", "off", "off:", "off:incident", "on:x", "quiet:", "quiet:1-2", "trades:off", "x:race"],
)
def test_nothing_else_can_be_switched_off_whatever_is_pressed(ref: str) -> None:
    assert choices.asked(ref) is None


def test_the_presets_are_whole_and_the_menu_has_its_group() -> None:
    assert list(choices.PRESETS) == ["off", "22-07", "23-07", "00-08"]
    for name, quiet in choices.PRESETS.items():
        assert quiet is None or choices.hours(quiet) == "{}:00 to {}:00".format(*name.split("-"))
    assert {Change(s, on=x).ref for s in SWITCHES for x in (True, False)} == {
        f"{x}:{s}" for s in SWITCHES for x in ("on", "off")
    }
    assert screens.SCREENS["alerts"].group == "Alerts"
    assert menu.menu_text().endswith("See · Understand · Learn · Control · Alerts")


def test_the_line_after_quiet_hours() -> None:
    assert choices.summary(Counter({"trades": 3, "daily_report": 1})) == (
        "🌙 While quiet: 4 messages (3 about trades, 1 report). They are on the portal, under "
        "Alerts."
    )
    assert choices.summary(Counter({"lessons": 1})) == (
        "🌙 While quiet: 1 message (1 lesson). It is on the portal, under Alerts."
    )


def test_the_daily_lesson_is_lesson_with_its_three_answers() -> None:
    n = lessons.number_on(date(2026, 12, 29))
    stored = lessons.message(n)
    assert stored["text"].startswith(f"🎓 Lesson {n} of 30 · ") and "Question: " in stored["text"]
    assert stored["text"].endswith("\n\nAnswer it in Telegram: /lesson.")  # as the portal shows it
    told = notification_text(lessons.KIND, stored)
    assert told == learn.lesson(n).text and told.endswith("Press 1, 2 or 3.")
    assert learn.buttons_of(stored) == [[(str(i), f"m:lesson:{n}:{i}") for i in (1, 2, 3)]]
    for k in range(1, 31):  # each of them, once answered too
        assert all(len(learn.lesson(k, a).text) < TEXT_LIMIT for a in (0, 1, 2, 3))
    for odd in ({"text": "kept", "lesson": 99}, {"text": "kept", "lesson": "x"}, {"text": "kept"}):
        assert notification_text(lessons.KIND, odd) == "kept" and learn.buttons_of(odd) == []
