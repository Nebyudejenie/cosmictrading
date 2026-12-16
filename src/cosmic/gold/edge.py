"""Each robot's measured edge, for AdaptiveRisk (S137, Directive v3 §3).

Until the counterfactual labeller (v3 §5) measures every signal at 1:1.5, 1:2 and 1:3, these are
the robots' own existing measurements, in R after costs:

- **Robot B** (``robot_b``): its model's forward outcomes on its own setups (``predictions
  .accuracy``: the take-profit before the stop-loss, a candle at a time, since 2026-11-11). A
  trade at its shape makes ``p x b - (1 - p)`` R; the lower bound takes ``p``'s one-sided 95 %
  Wilson bound. ``b`` is kept with it (S139b), so AdaptiveRisk judges that rate at each trade's
  own reward after its costs.
- **Robot A** (``robot_a``): its own closed Exness demo trades in R (S138, the owner's rule of
  2026-12-06: its tested record is not evidence for its size), counted only from
  ``ROBOT_A_MIN_TRADES``.

Statistics, not money: the inputs are floats and counts; what AdaptiveRisk receives is Decimal."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import Text, func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.db.schema_execution import post_trade_reviews, trade_intents, trading_mandates
from cosmic.db.schema_trading import accounts
from cosmic.gold import learning, predictions, probability
from cosmic.trading import mandates
from cosmic.trading.adaptive_risk import EdgeStats
from cosmic.trading.brokers.mt5_bridge import ADAPTER_EXNESS_2
from cosmic.trading.hand_close import closed_by_owner

Z95 = 1.645  # one-sided 95 %
# Robot B's edge is measured over all its scored setups (82 to 166 ms on production, 2026-12-06):
# kept for this long, off its one-second path (the owner's speed rule, S87)
FRESH = timedelta(minutes=10)
# S141f: measured again by the forward test's own job (``gold.predictions_score``, every 5 minutes)
# whenever it wrote outcomes, the only thing the edge reads, and whenever the kept one is this old,
# so a decision measures it inside its order's second only when none is kept yet (up to 5 minutes
# after a restart) or the job missed two passes (``FRESH``), as every decision did before.
REMEASURE = timedelta(minutes=4)
_kept: dict[str, tuple[datetime, EdgeStats | None]] = {}
_Q = Decimal("0.0001")


def _q(x: Decimal) -> Decimal:
    return x.quantize(_Q, ROUND_HALF_UP)


def of_rate(n: int, p: Decimal, b: Decimal) -> EdgeStats:
    """A target-first rate ``p`` on ``n`` decided trades at ``b`` to 1, the ratio kept with it
    (S139b): AdaptiveRisk judges the rate at each trade's own reward after its costs."""
    lo, _ = learning.wilson(round(p * n), n, z=Z95)
    return EdgeStats(n, _q(p * b - (1 - p)), _q(lo * b - (1 - lo)), b)


async def _measure_robot_b(conn: AsyncConnection, model: probability.Model) -> EdgeStats | None:
    setups, happened = await predictions.setups_record(conn, model)
    if not setups or happened is None:
        return None
    return of_rate(setups, happened, model.target / model.risk)


async def robot_b(
    conn: AsyncConnection, now: datetime, model: probability.Model | None = None
) -> EdgeStats | None:
    """Robot B's edge from its model's forward outcomes on its own setups; None before any.
    Measured again when the kept one is older than ``FRESH``."""
    model = model or probability.MODEL
    kept = _kept.get(model.version)
    if kept is not None and timedelta(0) <= now - kept[0] < FRESH:
        return kept[1]
    stats = await _measure_robot_b(conn, model)
    _kept[model.version] = (now, stats)
    return stats


def robot_b_due(now: datetime, model: probability.Model | None = None) -> bool:
    """Whether Robot B's kept edge is to be measured again now (``REMEASURE``): none kept, kept
    ``REMEASURE`` ago or longer, or kept at a moment after ``now`` (a clock set back)."""
    kept = _kept.get((model or probability.MODEL).version)
    return kept is None or not timedelta(0) <= now - kept[0] < REMEASURE


async def remeasure_robot_b(
    conn: AsyncConnection, now: datetime, model: probability.Model | None = None
) -> EdgeStats | None:
    """Robot B's edge measured now and kept (S141f), by the forward test's job, outside any
    order's second. Measured first and only then kept: a failed read leaves the kept one, which
    runs out at ``FRESH`` as before, and nothing reads an empty one meanwhile."""
    model = model or probability.MODEL
    stats = await _measure_robot_b(conn, model)
    _kept[model.version] = (now, stats)
    return stats


def forget() -> None:
    """Every kept measurement (tests)."""
    _kept.clear()
    _kept_a.clear()


# Robot A (the owner's rule of 2026-12-06): the lab's trend trial failed its pre-registration
# (t 2.12, random-entry p 0.115) and 2026 lost 0.110 R a trade, so its tested record is not
# evidence for its size. Its edge is its own Exness demo trades in R (the same at any size), and
# it counts only from 100 of them with a lower bound above 0; or from a reviewed Run 10 result.
ROBOT_A_MIN_TRADES = 100
_R_BIN = Decimal("0.05")


@dataclass(frozen=True)
class Measured:
    """An edge from a robot's own closed demo trades, and their results in R (to 0.05 R) for
    Kelly on many outcomes."""

    stats: EdgeStats | None
    outcomes: tuple[tuple[Decimal, int], ...] = ()


_kept_a: dict[str, tuple[datetime, Measured]] = {}


def of_results(rs: list[Decimal]) -> Measured:
    """n, the mean and its one-sided 95 % lower bound (by the results' own spread)."""
    n = len(rs)
    if n == 0:
        return Measured(None)
    mean = sum(rs, Decimal(0)) / n
    var = sum(((r - mean) ** 2 for r in rs), Decimal(0)) / (n - 1) if n > 1 else Decimal(1)
    lcb = mean - Decimal(str(Z95)) * var.sqrt() / Decimal(n).sqrt()
    bins = Counter((r / _R_BIN).quantize(Decimal(1), ROUND_HALF_UP) * _R_BIN for r in rs)
    return Measured(
        EdgeStats(n, _q(mean), _q(lcb)),
        tuple(sorted((k.normalize(), v) for k, v in bins.items())),
    )


async def robot_a(conn: AsyncConnection, now: datetime) -> Measured:
    """Robot A's edge from its own closed trades on its Exness demo, in R (each its net over what
    it would lose at its stop from its entry), not those the owner closed by hand in MT5 (S141c).
    Measured again when the kept one is older than ``FRESH``."""
    kept = _kept_a.get("robot_a")
    if kept is not None and timedelta(0) <= now - kept[0] < FRESH:
        return kept[1]
    filled = learning.entry_fills()  # S139b: R of what was really at risk
    rows = await conn.execute(
        select(
            post_trade_reviews.c.realized_pnl,
            func.coalesce(filled.c.qty, trade_intents.c.quantity).label("quantity"),
            func.coalesce(filled.c.price, trade_intents.c.limit_price).label("limit_price"),
            trade_intents.c.management_plan,
        )
        .select_from(post_trade_reviews)
        .join(trade_intents, trade_intents.c.id == post_trade_reviews.c.intent_id)
        .outerjoin(filled, filled.c.intent_id == trade_intents.c.id)
        .join(accounts, accounts.c.id == trade_intents.c.account_id)
        .join(
            trading_mandates,
            trading_mandates.c.id.cast(Text) == trade_intents.c.details["mandate_id"].astext,
        )
        .where(
            accounts.c.broker_adapter == ADAPTER_EXNESS_2,
            trading_mandates.c.strategy_key == mandates.GOLD_TREND_BUY,
            post_trade_reviews.c.realized_pnl.is_not(None),
            ~closed_by_owner(trade_intents.c.id),  # S141c: not an exit the robot chose
        )
    )
    rs = [
        r
        for r in (
            learning.result_in_r(
                Decimal(str(x.realized_pnl)), x.quantity, x.limit_price, x.management_plan
            )
            for x in rows
        )
        if r is not None
    ]
    measured = of_results(rs)
    _kept_a["robot_a"] = (now, measured)
    return measured
