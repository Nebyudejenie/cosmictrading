"""Each robot's measured edge, for AdaptiveRisk (S137, Directive v3 §3).

Until the counterfactual labeller (v3 §5) measures every signal at 1:1.5, 1:2 and 1:3, these are
the robots' own existing measurements, in R after costs:

- **Robot B** (``robot_b``): its model's forward outcomes on its own setups (``predictions
  .accuracy``: the take-profit before the stop-loss, a candle at a time, since 2026-11-11). A
  trade at its shape makes ``p x b - (1 - p)`` R; the lower bound takes ``p``'s one-sided 95 %
  Wilson bound.
- **Robot A** (``robot_a``): its tested record (lab Run 8 trial 24, ``trend_sim``) for this side,
  the regime of this stop distance shrunk toward the side's whole record (``SHRINK`` = 50 trades),
  the lower bound by its t (the side's spread of results).

Statistics, not money: the inputs are floats and counts; what AdaptiveRisk receives is Decimal."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.gold import learning, predictions, probability
from cosmic.trading.adaptive_risk import EdgeStats

Z95 = 1.645  # one-sided 95 %
SHRINK = 50
# Robot B's edge is measured over all its scored setups (82 to 166 ms on production, 2026-12-06):
# kept for this long, off its one-second path (the owner's speed rule, S87)
FRESH = timedelta(minutes=10)
_kept: dict[str, tuple[datetime, EdgeStats | None]] = {}
_Q = Decimal("0.0001")


def _q(x: Decimal) -> Decimal:
    return x.quantize(_Q, ROUND_HALF_UP)


def of_rate(n: int, p: Decimal, b: Decimal) -> EdgeStats:
    """A target-first rate ``p`` on ``n`` decided trades at ``b`` to 1 (after costs)."""
    lo, _ = learning.wilson(round(p * n), n, z=Z95)
    return EdgeStats(n, _q(p * b - (1 - p)), _q(lo * b - (1 - lo)))


async def robot_b(
    conn: AsyncConnection, now: datetime, model: probability.Model | None = None
) -> EdgeStats | None:
    """Robot B's edge from its model's forward outcomes on its own setups; None before any.
    Measured again when the kept one is older than ``FRESH``."""
    model = model or probability.MODEL
    kept = _kept.get(model.version)
    if kept is not None and timedelta(0) <= now - kept[0] < FRESH:
        return kept[1]
    acc = await predictions.accuracy(conn, model)
    stats = (
        of_rate(acc.setups, acc.setups_happened, model.target / model.risk)
        if acc.setups and acc.setups_happened is not None
        else None
    )
    _kept[model.version] = (now, stats)
    return stats


def forget() -> None:
    """Every kept measurement (tests)."""
    _kept.clear()


def robot_a(side: str, distance: Decimal) -> EdgeStats:
    """Robot A's edge on this side at this stop distance, from its tested record."""
    from cosmic.gold import trend_sim  # its record imports Robot B's module, which imports this

    rec = trend_sim.SIDES[side]
    reg = rec.regime(distance)
    n = max(reg.trades, 1)
    shrunk = (reg.trades * reg.expected_r + SHRINK * rec.expected_r) / (reg.trades + SHRINK)
    sd = (
        abs(rec.expected_r / rec.t) * Decimal(rec.trades).sqrt()
        if rec.t
        else Decimal(1)  # no t: an R's usual spread for a 1:2 trade
    )
    return EdgeStats(
        reg.trades, _q(shrunk), _q(shrunk - Decimal(str(Z95)) * sd / Decimal(n).sqrt())
    )
