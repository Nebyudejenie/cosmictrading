"""Closed trades summed up (T3), for /robot, /today and /week. Pure: no database, no clock.

The owner's own closes (a trade they ended by hand in MT5) stay apart, as everywhere (S141c): their
money is in the net, for it is in the balance, but they are no win or loss of the robot's and no
part of its R. The longest row of losses counts them, as the lock of the account does (R08)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from cosmic.core.money import ZERO
from cosmic.notify.telegram.screens.common import signed
from cosmic.reporting.morning import Closed


@dataclass(frozen=True)
class Tally:
    won: int = 0
    lost: int = 0
    even: int = 0
    by_you: int = 0
    by_you_net: Decimal = ZERO
    net: Decimal = ZERO  # every trade's, after costs
    r: Decimal | None = None  # the robot's own trades' sum; None: none of them is known
    r_of: int = 0  # how many of its own trades that sum holds
    best: Decimal | None = None  # its biggest win; None: none
    worst: Decimal | None = None  # its biggest loss; None: none
    longest: int = 0  # the most losing trades in a row

    @property
    def own(self) -> int:
        return self.won + self.lost + self.even

    @property
    def trades(self) -> int:
        return self.own + self.by_you


def of(closed: Sequence[Closed]) -> Tally:
    """These trades, in the order they closed."""
    own = [t for t in closed if not t.by_owner]
    yours = [t.net for t in closed if t.by_owner]
    known = [t.r for t in own if t.r is not None]
    longest = row = 0
    for t in closed:
        row = row + 1 if t.net < ZERO else 0
        longest = max(longest, row)
    return Tally(
        won=sum(t.net > ZERO for t in own),
        lost=sum(t.net < ZERO for t in own),
        even=sum(t.net == ZERO for t in own),
        by_you=len(yours),
        by_you_net=sum(yours, ZERO),
        net=sum((t.net for t in closed), ZERO),
        r=sum(known, ZERO) if known else None,
        r_of=len(known),
        best=max((t.net for t in own if t.net > ZERO), default=None),
        worst=min((t.net for t in own if t.net < ZERO), default=None),
        longest=longest,
    )


def counted(n: int) -> str:
    return f"{n} trade{'' if n == 1 else 's'}"


def in_r(t: Tally) -> str:
    """ "+1.23 R", or "+1.23 R on 3 of its 4" when a trade's first stop is not on record."""
    if t.r is None:
        return "R not known"
    return f"{t.r:+.2f} R" + (f" on {t.r_of} of its {t.own}" if t.r_of < t.own else "")


def words(t: Tally) -> str:
    """ "3 trades: 1 won, 2 lost, -0.45 R": how many, what came of them, and in R; a trade the
    owner ended by hand apart, with its money. The net in USD is the caller's to say."""
    if not t.trades:
        return "no trade closed"
    parts = [f"{t.won} won", f"{t.lost} lost"] if t.own else []
    if t.even:
        parts.append(f"{t.even} even")
    if t.own:
        parts.append(in_r(t))
    if t.by_you:
        parts.append(f"{t.by_you} closed by you ({signed(t.by_you_net)} USD)")
    return f"{counted(t.trades)}: {', '.join(parts)}"
