"""How often a trade that stood where an open one stands now went on to its target before its stop
(TM-1; the owner's plan of 2026-12-13: "the robot's new probability that the target comes before
the stop. It uses the robot's own model; where no model fits an open trade, it says 'not
calibrated' instead of a guess").

The rule of Robots A, C and D has a measured record for a new trade (``trend_sim``); this is the
same for one already open. The rule's own 2,096 trades on Exness's 15-minute candles from August
2021 to August 2026 (the lab's Run 16: the owner's option a of 2026-12-21, which they trade; its
signals, costs and 24-hour limit unchanged) were read at every 15-minute close while they were
open. For where a trade stood, in quarters of R, and for how long it had been open, in stretches
of six hours, the table has:
- the share of those moments that went on to the target;
- the share that went to the stop; the rest was closed by the rule's 24-hour limit;
- how many different trades stood there.

- **Checked on years it had not seen:** the same table made of 2021 to 2024 said 39.6 % on 2025 and
  2026, and 41.9 % happened; by tenths of what it says it was 2.8 points off on average. Each year
  read from the other years: 3.0 to 6.5 points off. So it is right to a few points, not to one.
- A place where fewer than 50 trades stood is read together with the next quarter towards the entry.
- **A description of what happened, never advice:** no robot reads it, and no order depends on it.
- **Not calibrated:** Robot B (its 1-minute rule has a record for a new trade only), and a trade
  whose stop or target is not the one its rule set.

A table is a reviewed, versioned constant: a new one comes only by a code change with its own
evidence (the lab's ``monitor/odds.py`` and ``odds_table.py``). Pure: no database and no clock."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal

from cosmic.gold import trend_buy
from cosmic.trading import mandates

VERSION = "m15-open-1"
RULES = frozenset({mandates.GOLD_TREND_BUY, *mandates.ROBOTS_CD})  # Robots A, C and D
TRADES = 2096  # the trades it was measured on
QUARTER = Decimal("0.25")
STRETCH = timedelta(hours=6)
STOP_AT, TARGET_AT = Decimal(-1), trend_buy.REWARD  # in R from the entry, as the rule sets them

# (the target first, the stop first: in % of the moments there; how many different trades stood
# there), a row for each quarter of R, a column for each six hours open
TABLE: tuple[tuple[tuple[int, int, int], ...], ...] = (
    ((7, 90, 334), (4, 93, 108), (1, 98, 50), (7, 63, 72)),  # -1.00 to -0.75 R
    ((13, 81, 783), (12, 79, 203), (4, 85, 78), (8, 62, 72)),  # -0.75 to -0.50 R
    ((21, 70, 1187), (18, 72, 285), (17, 66, 122), (8, 54, 66)),  # -0.50 to -0.25 R
    ((28, 62, 1485), (32, 59, 326), (29, 49, 154), (13, 35, 75)),  # -0.25 to 0.00 R
    ((35, 52, 1419), (37, 48, 358), (40, 40, 175), (16, 25, 92)),  # 0.00 to +0.25 R
    ((42, 45, 1142), (44, 40, 355), (37, 38, 178), (23, 17, 89)),  # +0.25 to +0.50 R
    ((52, 36, 871), (52, 31, 330), (49, 24, 176), (28, 18, 93)),  # +0.50 to +0.75 R
    ((60, 30, 671), (63, 21, 281), (53, 19, 153), (32, 15, 81)),  # +0.75 to +1.00 R
    ((67, 23, 461), (71, 13, 229), (61, 15, 131), (47, 14, 65)),  # +1.00 to +1.25 R
    ((77, 16, 326), (74, 12, 164), (70, 12, 105), (56, 10, 79)),  # +1.25 to +1.50 R
    ((85, 11, 214), (86, 5, 113), (80, 5, 73), (70, 5, 56)),  # +1.50 to +1.75 R
    ((85, 11, 231), (87, 5, 121), (83, 4, 82), (69, 5, 56)),  # +1.75 to +2.00 R
)


@dataclass(frozen=True)
class Odds:
    """What became of the rule's past trades that stood here, in percent."""

    target: int  # went on to their target first
    stop: int  # went to their stop first
    trades: int  # how many different ones stood here

    @property
    def time(self) -> int:
        """Closed by the rule's 24-hour limit."""
        return 100 - self.target - self.stop


def read(r: Decimal, open_for: timedelta) -> Odds | None:
    """For a trade at ``r`` (its result now in R) that has been open for ``open_for``; None where
    nothing was measured: at its stop, at its target, or past its 24 hours."""
    if not STOP_AT <= r < TARGET_AT or not timedelta(0) <= open_for < trend_buy.HOLD:
        return None
    return Odds(*TABLE[int((r - STOP_AT) / QUARTER)][open_for // STRETCH])
