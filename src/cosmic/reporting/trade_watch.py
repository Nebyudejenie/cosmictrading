"""The Trade Monitor's messages (TM-1, ADR-064; the owner's plan: "Telegram tells you once per trade
when it reaches +1R, when it comes near its stop, or when a news window starts while it is open").

Each is told once. Robots A, C and D take the same signal, so their trades on it are told in one
message, when the first of them gets there; a trade of Robot B is told by itself, with its rule's
label. A news window is told once, with every trade open at that moment. They only inform: nothing
here changes a trade, and the owner's "trades" switch and quiet hours hold them back like any other
message of a trade. Pure: ``monitor.read`` read the trades."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from decimal import Decimal

from cosmic.reporting import monitor
from cosmic.reporting.autopsy import ounces
from cosmic.reporting.monitor import Watched
from cosmic.trading import news

KIND = "trade_watch"
KEY = "trade-watch"
GAINED = Decimal(1)  # R: as much ahead as it risks
NEAR = Decimal("0.75")  # of the way from its entry to its stop
ENDING = "Demo accounts, virtual money. /trades shows them now."


def _and(names: Sequence[str]) -> str:
    """ "Robot A", "Robots A and C", "Robots A, C and D"."""
    letters = sorted({n.removeprefix("Robot ") for n in names})
    if len(letters) == 1:
        return f"Robot {letters[0]}"
    return f"Robots {', '.join(letters[:-1])} and {letters[-1]}"


def _guarded(found: Sequence[Watched]) -> list[str]:
    """What holds them, only as the broker's own record has it now."""
    bad = [f"⚠️ {w.robot}: {w.guard[0]}" for w in found if w.guard is not None and w.guard[1]]
    if bad:
        return bad
    if any(w.guard is None for w in found):
        return []
    whose = "their stops and targets" if len(found) > 1 else "its stop and its target"
    return [f"{found[0].broker} holds {whose}; nothing was changed."]


def _labels(found: Sequence[Watched]) -> list[str]:
    """ "Robot B: Gold's Clock, EXPERIMENT: no evidence in the lab", of each that has one."""
    return [f"{w.robot}: {w.label}" for w in found if w.label]


def _chance(found: Sequence[Watched]) -> list[str]:
    """The chance now, by the first of them that has one (they share the signal, so nearly the
    same one)."""
    w = next((w for w in found if not isinstance(w.chance, str)), None)
    return [] if w is None else [f"Chance now: {monitor.chance(w)}."]


def _gained(found: Sequence[Watched]) -> str:
    names = _and([w.robot for w in found])
    return "\n".join(
        [
            f"📈 {names}: {found[0].trade.side} of gold, +1 R reached",
            *_labels(found),
            *[
                f"{w.robot}, {ounces(w.trade.ounces)}: best so far {monitor.of_r(w, w.best)}; now "
                f"{monitor.of_r(w, w.made(w.out))}"
                for w in found
            ],
            "1 R is what a trade risks: at its best it was that much ahead.",
            *_chance(found),
            *_guarded(found),
            ENDING,
        ]
    )


def _near(found: Sequence[Watched]) -> str:
    names = _and([w.robot for w in found])
    lines = [f"📉 {names}: {found[0].trade.side} of gold, near its stop", *_labels(found)]
    for w in found:
        away = "not known" if w.to_stop is None else f"{w.to_stop:,.2f} USD of price"
        now = monitor.of_r(w, w.made(w.out))
        lines.append(f"{w.robot}, {ounces(w.trade.ounces)}: now {now}; its stop is {away} away")
    lines.append(
        "At least three quarters of the way to the stop is gone. The stop is there to end the loss."
    )
    return "\n".join([*lines, *_chance(found), *_guarded(found), ENDING])


def _news(r: news.Release, found: Sequence[Watched], clock: Callable[[datetime], str]) -> str:
    return "\n".join(
        [
            f"📰 A news window has started: {r.what}, {clock(r.start)} to {clock(r.end)} your time",
            "Open now:",
            *[f"{monitor.held_words(w)}: {monitor.of_r(w, w.made(w.out))}" for w in found],
            *_labels(found),
            "No new trade opens in it. An open one stays: around news the price can jump past a "
            "stop, and then it closes at the next price.",
            *_guarded(found),
            ENDING,
        ]
    )


def due(
    found: Sequence[Watched], now: datetime, clock: Callable[[datetime], str]
) -> list[tuple[str, str]]:
    """The messages these trades call for now, each with the key it is told once by."""
    out = []
    groups: dict[str, list[Watched]] = {}
    for w in found:
        groups.setdefault(w.group, []).append(w)
    for key, of in groups.items():
        best = [w.r(w.best) for w in of]
        if any(r is not None and r >= GAINED for r in best):
            out.append((f"{KEY}:gained:{key}", _gained(of)))
        if any(w.now_r is not None and w.now_r <= -NEAR for w in of):
            out.append((f"{KEY}:near-stop:{key}", _near(of)))
    r = news.window_at(now)
    before = [w for w in found if r is not None and w.opened < r.start]
    if r is not None and before:
        out.append((f"{KEY}:news:{r.start:%Y-%m-%dT%H:%M}", _news(r, before, clock)))
    return out
