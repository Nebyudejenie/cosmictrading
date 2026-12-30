"""/alerts (T8, the owner's request of 2026-12-25): which messages come to Telegram, and the
owner's quiet hours. The screen only reads; a press is done by the bot (``choices.change``), and
the screen is shown again in the same message."""

from __future__ import annotations

from cosmic.notify.categories import LESSONS, RACE, REPORTS, SWITCHES, TRADES
from cosmic.notify.telegram import choices
from cosmic.notify.telegram.choices import OFF, PRESETS, Change, Choices
from cosmic.notify.telegram.screens.common import Ask, Button, Screen, Shown, your_time

PREFIX = "al"
SWITCH = {  # its name on a button, and what it is
    TRADES: (
        "Trades",
        "sent, filled, closed, +1 R, near the stop; and setups for your own trading",
    ),
    REPORTS: ("Reports", "the daily one, the weekly and the monthly"),
    RACE: ("Robot race", "the daily table, and Monday's picture"),
    LESSONS: ("Lessons", "the lesson of the day, at 18:00"),
}
ALWAYS = (
    "Always sent, in quiet hours too: every alarm, the emergency stop, a robot that paused, "
    "stopped or was locked, a trade that was refused, an order or a stop not confirmed, a trade "
    "you closed by hand, and trades waiting for your approval."
)


def _button(label: str, to: Change) -> Button:
    return (label, f"{PREFIX}:{to.ref}")


def shown(c: Choices, title: str, quiet_now: bool) -> Shown:
    lines = [title, ""]
    for key, (name, what) in SWITCH.items():
        off = key in c.muted
        lines.append(f"{'🔕' if off else '✅'} {name}{' (off)' if off else ''}: {what}")
    quiet = "none" if c.quiet is None else f"{choices.hours(c.quiet)}, your time"
    lines += [
        "",
        f"🌙 Quiet hours: {quiet}{' (now)' if quiet_now else ''}. In quiet hours these four are "
        "not sent; one line counts them afterwards.",
        "",
        ALWAYS,
        "",
        "Every message stays on the portal, under Alerts, whatever you choose.",
    ]
    switches = [_switch(key, name, key in c.muted) for key, (name, _) in SWITCH.items()]
    presets = [_preset(name, quiet == c.quiet) for name, quiet in PRESETS.items()]
    return Shown("\n".join(lines), [switches[:2], switches[2:], presets])


def _switch(key: str, name: str, is_off: bool) -> Button:
    """What pressing it does: "🔕 Trades off" while they come."""
    label = f"🔔 {name} on" if is_off else f"🔕 {name} off"
    return _button(label, Change(key, on=is_off))


def _preset(name: str, chosen: bool) -> Button:
    label = "Never quiet" if name == OFF else name.replace("-", "–")
    return _button(f"· {label} ·" if chosen else label, Change(quiet=name))


async def _alerts(ask: Ask) -> Shown:
    assert ask.conn is not None
    mine = choices.EVERYTHING if ask.user_id is None else await choices.of(ask.conn, ask.user_id)
    return shown(mine, f"🔔 Your messages · {your_time(ask.now)}", mine.quiet_at(ask.now))


ALERTS = Screen("alerts", "🔔 Choose your messages", "Alerts", _alerts)
assert tuple(SWITCH) == SWITCHES
