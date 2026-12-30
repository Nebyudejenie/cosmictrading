"""Trade Autopsy, part 3: each robot's week by cause (TA-3; the owner's request of 2026-12-25 and
their answers, ADR-063): how many of its closed trades each main label has, with their money and
their R, and its refused and missed signals by what stopped them.

- **Only main labels are counted**, so the labels add up to the trades; the other causes stand on
  each card.
- **A trade the owner closed or changed by hand** is in the money, and never in the robot's own
  wins, losses and R (ADR-055).
- **What the price did after a refused or missed signal** is SIMULATED and is never added up here:
  signals close together often end the same way.
- **A week** is Monday 00:00 UTC to the next Monday, the robots' week (``race.monday``), and a
  trade is in the week it closed in.

It only reads, and is never called from a robot's step."""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.money import ZERO
from cosmic.reporting import autopsy_facts, autopsy_signals_facts
from cosmic.reporting.autopsy import LABELS, Card, judge
from cosmic.reporting.autopsy_facts import ROBOTS, Robot
from cosmic.reporting.autopsy_signals_facts import Tally

LONG = timedelta(days=7)


@dataclass(frozen=True)
class Sum:
    """Some trades together."""

    trades: int = 0
    net: Decimal = ZERO  # after costs
    r: Decimal | None = None  # planned R, of the trades whose R is known; None: of none


def summed(cards: Iterable[Card]) -> Sum:
    found = list(cards)
    known = [r for c in found if (r := c.facts.result_r) is not None]
    return Sum(
        len(found),
        sum((c.facts.net for c in found), ZERO),
        sum(known, ZERO) if known else None,
    )


@dataclass(frozen=True)
class Week:
    """One robot's."""

    robot: str
    cards: tuple[Card, ...] = ()
    signals: Tally = field(default_factory=Tally)

    @property
    def labels(self) -> dict[str, Sum]:
        """Its trades by main label, in the owner's order; only the labels it has."""
        of = {label: [c for c in self.cards if c.label == label] for label in LABELS}
        return {label: summed(cards) for label, cards in of.items() if cards}

    @property
    def causes(self) -> Counter[str]:
        """How many of its trades have each main label."""
        return Counter(c.label for c in self.cards)

    @property
    def all(self) -> Sum:
        return summed(self.cards)

    @property
    def own(self) -> Sum:
        """Without the trades the owner closed or changed by hand."""
        return summed(c for c in self.cards if c.robots_own)

    @property
    def won(self) -> int:
        return sum(c.robots_own and c.facts.net > ZERO for c in self.cards)

    @property
    def lost(self) -> int:
        return sum(c.robots_own and c.facts.net < ZERO for c in self.cards)

    @property
    def empty(self) -> bool:
        s = self.signals
        return not (self.cards or s.refused or s.missed or s.others)


async def read(
    conn: AsyncConnection,
    since: datetime,
    until: datetime,
    robots: Collection[Robot] = ROBOTS,
) -> list[Week]:
    """Each of these robots' trades closed from ``since`` to ``until``, judged, and its signals of
    that time."""
    of: dict[str, list[Card]] = {r.name: [] for r in robots}
    for t in await autopsy_facts.between(conn, robots, since, until):
        of[t.robot].append(judge(t))
    signals = await autopsy_signals_facts.tally(conn, robots, since, until)
    return [Week(name, tuple(cards), signals.get(name, Tally())) for name, cards in of.items()]


def top(numbers: Counter[str], most: int = 2) -> str:
    """The most frequent of these, for the bot: "9 × a requote, 5 × too slow, 2 others"; what
    follows a colon in a name is left out."""
    found = numbers.most_common()
    said = [f"{n} × {what.split(':')[0]}" for what, n in found[:most]]
    rest = sum(n for _, n in found[most:])
    return ", ".join([*said, *([f"{rest} other{'s' if rest != 1 else ''}"] if rest else [])])
