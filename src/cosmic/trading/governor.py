"""The governor of Directive v3 §4: shrink after losses, never freeze, and only two hard breakers.

Pure Decimal arithmetic over a robot's closed trades, in time order:

- **The losing streak** (consecutive losing trades): 3 → x0.75, 5 → x0.5, 7 → x0.25. The step
  reached is held until two wins or a new equity high (``REARM_WINS``). No stop for a streak.
- **The drawdown from the peak:** under 5 % x1; 5–10 % x0.75; 10–20 % x0.5; 20 % and more x0.25.
- **The multiplier** is the smaller of the two: the worse rule decides, they do not compound.
- **The hard breakers, the only halts:**
  - a day's loss of 6 % of the server day's starting equity: no new entry until the next server
    day;
  - a drawdown of 30 % (demo) or 15 % (real) from the peak: SUSPENDED until the owner restarts.

Open trades are untouched by it (they keep their broker-held stop and target). It never raises a
size to recover a loss (no martingale): its multiplier is never above 1."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal

from cosmic.trading.adaptive_risk import Kind

ZERO = Decimal(0)
ONE = Decimal(1)
HUNDRED = Decimal(100)
# (losses in a row, multiplier), the worst first
STREAK = ((7, Decimal("0.25")), (5, Decimal("0.5")), (3, Decimal("0.75")))
# (drawdown from the peak at least, multiplier), the worst first
DRAWDOWN = (
    (Decimal("0.20"), Decimal("0.25")),
    (Decimal("0.10"), Decimal("0.5")),
    (Decimal("0.05"), Decimal("0.75")),
)
REARM_WINS = 2
DAY_LOSS = Decimal("0.06")
SUSPEND = {Kind.DEMO: Decimal("0.30"), Kind.REAL: Decimal("0.15")}


def _pct(x: Decimal) -> str:
    return f"{(x * HUNDRED).quantize(Decimal('0.01')).normalize():f} %"


def of_streak(losses: int) -> Decimal:
    """The streak ladder's multiplier for this many losses in a row."""
    return next((m for n, m in STREAK if losses >= n), ONE)


def of_drawdown(drawdown: Decimal) -> Decimal:
    """The drawdown ladder's multiplier for this fall from the peak (0.12 = 12 %)."""
    return next((m for d, m in DRAWDOWN if drawdown >= d), ONE)


@dataclass(frozen=True)
class State:
    """What the governor remembers (it survives restarts: rebuilt from the closed trades)."""

    kind: Kind
    equity: Decimal
    peak: Decimal
    losses: int = 0  # losing trades in a row now
    held: Decimal = ONE  # the streak step reached, held until it re-arms
    wins: int = 0  # wins since that step was reached
    day: date | None = None
    day_start: Decimal = ZERO
    suspended: bool = False

    @property
    def drawdown(self) -> Decimal:
        return (self.peak - self.equity) / self.peak if self.peak > 0 else ZERO


def start(kind: Kind, equity: Decimal) -> State:
    return State(kind, equity, equity, day_start=equity)


def on_day(s: State, day: date) -> State:
    """A new server day starts from the equity it opens with."""
    return s if s.day == day else replace(s, day=day, day_start=s.equity)


def closed(s: State, net: Decimal) -> State:
    """After a closed trade's net result (its money, after costs)."""
    equity = s.equity + net
    high = equity > s.peak
    peak = max(s.peak, equity)
    losses, held, wins = s.losses, s.held, s.wins
    if net < 0:
        losses += 1
        wins = 0
        held = min(held, of_streak(losses))
    elif net > 0:
        losses = 0
        wins += 1
    if held < ONE and (wins >= REARM_WINS or high):
        held, wins = ONE, 0
    out = replace(s, equity=equity, peak=peak, losses=losses, held=held, wins=wins)
    if out.drawdown >= SUSPEND[s.kind]:
        out = replace(out, suspended=True)
    return out


@dataclass(frozen=True)
class Verdict:
    multiplier: Decimal  # 0 when a breaker halts new entries
    halted: str | None  # why no new entry is allowed, or None
    why: str  # the multiplier's reason, in words


def verdict(s: State) -> Verdict:
    """For a new entry now (``on_day`` first)."""
    if s.suspended:
        return Verdict(
            ZERO,
            f"SUSPENDED: down {_pct(s.drawdown)} from its best (the breaker is "
            f"{_pct(SUSPEND[s.kind])}); the owner restarts it",
            "suspended",
        )
    if s.day_start > 0 and (s.day_start - s.equity) / s.day_start >= DAY_LOSS:
        return Verdict(
            ZERO,
            f"today's loss is {_pct((s.day_start - s.equity) / s.day_start)} of the day's start "
            f"(the breaker is {_pct(DAY_LOSS)}): no new entry until the next server day",
            "day breaker",
        )
    streak = s.held
    fall = of_drawdown(s.drawdown)
    m = min(streak, fall)
    parts = []
    if streak < ONE:
        parts.append(
            f"after {s.losses} losses in a row x{streak.normalize():f}"
            if s.losses
            else f"after a losing streak x{streak.normalize():f} (until {REARM_WINS} wins or a "
            "new best)"
        )
    if fall < ONE:
        parts.append(f"down {_pct(s.drawdown)} from its best x{fall.normalize():f}")
    return Verdict(m, None, "; ".join(parts) or "full size")
