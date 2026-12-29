"""/race (T9, the owner's request of 2026-12-25: "A vs B vs C vs D side by side"): the robots' race
now. The daily message's own table (``reporting.race``), read when the owner asks, in their time;
nothing is worked out here a second time."""

from __future__ import annotations

from dataclasses import replace

from cosmic.notify.telegram.screens import words
from cosmic.notify.telegram.screens.common import OWNER_ZONE, Ask, Screen, Shown
from cosmic.reporting import race

NONE_YET = "🏁 No robot has started yet: the race shows them from their START on."


async def build(ask: Ask) -> Shown:
    assert ask.conn is not None
    rows = await race.side_by_side(ask.conn, ask.now)
    if not rows:
        return Shown(NONE_YET)
    rows = [
        replace(r, note=words.in_owner_time(r.note, ask.now)) if r.note is not None else r
        for r in rows
    ]
    said = race.message(rows, ask.now, OWNER_ZONE, "your time")
    first, last = said["table"]
    return Shown(said["text"], table=(first, last))


RACE = Screen("race", "🏎 Robot race", "See", build, cache_seconds=60)
