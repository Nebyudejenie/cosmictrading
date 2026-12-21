"""AdaptiveRisk: each robot sizes its own trades from its measured edge (Directive v3 §3; the
owner's decision of 2026-12-06: "the robot decides the lot size and the amount by itself, like an
expert, no static amount").

One pure function, ``choose``, for both robots in place of a fixed percentage. Pure and Decimal
only: no database, no clock, no floats. It can only make a trade smaller than every limit outside
it (the mandate, the risk policy, the broker's own rules), never larger.

The formula (v3 §3):

- ``b`` is the target's distance over the stop's; ``c`` the trade's costs (spread, slippage
  allowance, fees, an ounce) over the stop's distance; ``b_net = (b - c) / (1 + c)``.
- ``p`` is the calibrated probability of the target first when there is one, else the one
  implied by the edge's lower bound: an edge of ``lcb`` R at ``b_net`` to 1 is
  ``p = (1 + lcb) / (1 + b_net)``.
- Kelly ``p - (1 - p) / b_net``; the expert's bet is a quarter of it, never below 0.
- ``r = min(quarter Kelly, CEILING) x the governor's multiplier`` (at most 1: a loss never
  raises it).
- **Unproven** (no statistics, fewer than ``MIN_TRADES`` trades, or a lower bound at or below 0):
  ``r = PROBE`` (a demo's 0.5 %; on a real account 0: no trade).
- The budget is ``min(equity x r, equity x HEAT - open risk)``; the quantity is the whole volume
  steps whose loss at the stop, costs included, fits it.
- Below the broker's minimum: refused (``REJ_SIZE_BELOW_MIN``), except on a demo where the
  minimum's own loss is at most ``PROBE_MAX`` of the equity (and fits the heat). A trade the
  formula would not take at all (``r`` = 0) is never rounded up to the minimum.

The constants per account kind are the directive's table; configuration may lower them, never
raise them (``constants``)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, fields, replace
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, localcontext
from enum import StrEnum
from typing import Final

ZERO, ONE, HUNDRED = Decimal(0), Decimal(1), Decimal(100)
QUARTER = Decimal("0.25")
MIN_TRADES = 30  # fewer measured trades than this: the edge is unproven, whatever its sign


class Kind(StrEnum):
    DEMO = "DEMO"
    REAL = "REAL"


VIRTUAL = frozenset({"PAPER", "SANDBOX"})  # accounts of virtual money (``accounts.kind``)


def kind_of(account_kind: str) -> Kind:
    """A paper or sandbox (demo) account is DEMO; every other account is REAL (fails safe)."""
    return Kind.DEMO if account_kind in VIRTUAL else Kind.REAL


@dataclass(frozen=True)
class KindConstants:
    """Fractions of the equity (0.05 = 5 %)."""

    ceiling: Decimal  # the most one trade may risk
    probe: Decimal  # an unproven edge's trade
    probe_max: Decimal  # the most the broker's smallest trade may risk when the budget is below it
    heat: Decimal  # the most all of a robot's open trades may risk together


CONSTANTS: Final[dict[Kind, KindConstants]] = {
    # PROBE_MAX on a demo: 5 %, its ceiling, since the owner's command of 2026-12-21 ("both robots
    # trade now, with the balance they have"); 3 % before, which from 2026-12-18 refused Robot B's
    # smallest trade at 65.29 USD (3.06 %). Never above the ceiling: no trade risks more.
    Kind.DEMO: KindConstants(Decimal("0.05"), Decimal("0.005"), Decimal("0.05"), Decimal("0.10")),
    Kind.REAL: KindConstants(Decimal("0.02"), ZERO, ZERO, Decimal("0.03")),
}


def constants(kind: Kind, lower: KindConstants | None = None) -> KindConstants:
    """The kind's constants, each lowered to ``lower``'s where that is smaller (never raised)."""
    base = CONSTANTS[kind]
    if lower is None:
        return base
    return replace(
        base,
        **{
            f.name: max(ZERO, min(getattr(base, f.name), getattr(lower, f.name)))
            for f in fields(KindConstants)
        },
    )


@dataclass(frozen=True)
class EdgeStats:
    """A robot's measured edge for this setting and regime, in R after costs."""

    n: int
    mean_r: Decimal
    lcb95: Decimal  # the one-sided 95 % lower bound of the mean
    # S139b (Qodo's review of S137+S138): a target-first rate's edge is measured at its own
    # reward to risk (Robot B's model, 2 to 1 before the spread); ``choose`` takes the rate back
    # at that ratio and judges it at the trade's own, after its costs. None: measured in R.
    b: Decimal | None = None


class Branch(StrEnum):
    EDGE = "EDGE"  # a quarter of Kelly
    CEILING = "CEILING"  # a quarter of Kelly, capped at the ceiling
    PROBE = "PROBE"  # unproven: the probe size
    MIN_LOT = "MIN_LOT"  # the broker's smallest trade, within PROBE_MAX on a demo
    REJ_SIZE_BELOW_MIN = "REJ_SIZE_BELOW_MIN"
    REJ_NO_EDGE = "REJ_NO_EDGE"  # unproven on a real account, or Kelly says no bet
    REJ_HEAT = "REJ_HEAT"  # the robot's open trades already risk its heat
    REJ_INPUT = "REJ_INPUT"  # no equity, no stop distance or no reward


REFUSED = frozenset(
    {Branch.REJ_SIZE_BELOW_MIN, Branch.REJ_NO_EDGE, Branch.REJ_HEAT, Branch.REJ_INPUT}
)


@dataclass(frozen=True)
class RiskChoice:
    branch: Branch
    quantity: Decimal  # in the instrument's units (ounces), a whole number of volume steps
    risk_cash: Decimal  # the loss at the stop, costs included, of that quantity
    risk_pct: Decimal  # risk_cash as a percentage of the equity
    target_pct: Decimal  # the formula's r, as a percentage, before rounding to steps
    p_used: Decimal | None
    kelly: Decimal | None
    reason: str

    @property
    def refused(self) -> bool:
        return self.branch in REFUSED


def _pct(x: Decimal) -> str:
    return f"{(x * HUNDRED).quantize(Decimal('0.01'), ROUND_HALF_UP)} %"


def _r(x: Decimal) -> str:
    return f"{x.quantize(Decimal('0.001'), ROUND_HALF_UP):+} R"


def steps(budget: Decimal, per_unit: Decimal, step: Decimal) -> Decimal:
    """The whole volume steps that lose at most ``budget`` at ``per_unit`` a unit: never rounded
    up, 0 when nothing fits."""
    if budget <= 0 or per_unit <= 0 or step <= 0:
        return ZERO
    return (budget / per_unit / step).to_integral_value(ROUND_DOWN) * step


def lcb_after_costs(edge: EdgeStats, b_net: Decimal) -> Decimal:
    """An edge's lower bound at a trade's own reward to risk after its costs (S139b): a rate
    measured at its own ratio (``edge.b``) is taken back at that ratio and judged at ``b_net``;
    an edge measured in R is its own lower bound."""
    if not edge.b:
        return edge.lcb95
    p = (ONE + edge.lcb95) / (ONE + edge.b)
    return p * b_net - (ONE - p)


def choose(
    *,
    kind: Kind,
    equity: Decimal,
    entry: Decimal,
    stop: Decimal,
    take_profit: Decimal,
    cost_per_unit: Decimal,
    step: Decimal,
    minimum: Decimal,
    open_risk: Decimal,
    edge: EdgeStats | None,
    p_cal: Decimal | None = None,
    governor: Decimal = ONE,
    lower: KindConstants | None = None,
    outcomes: Sequence[tuple[Decimal, int]] | None = None,
    min_trades: int = MIN_TRADES,
) -> RiskChoice:
    """The trade's size and why, for a robot whose equity (the smaller of its balance and its
    equity) is ``equity``. ``cost_per_unit`` is everything a unit loses besides the stop's
    distance (spread, slippage allowance, fees both ways); ``step`` and ``minimum`` are the
    broker's volume step and smallest trade in the same units; ``open_risk`` is what the
    robot's open trades lose at their stops. ``outcomes``: the robot's measured results in R after
    costs, as (R, how many), when they end in many sizes (Robot A's timed exits): its Kelly is
    then ``kelly_outcomes`` on them moved to the edge's lower bound (Reply #1 of 2026-12-06).
    ``min_trades``: the measured trades an edge needs before it counts (never fewer than
    ``MIN_TRADES``; Robot A's: 100, the owner's rule of 2026-12-06)."""
    k = constants(kind, lower)
    distance = abs(entry - stop)
    reward = abs(take_profit - entry)
    per_unit = distance + max(cost_per_unit, ZERO)

    def out(
        branch: Branch,
        qty: Decimal,
        target: Decimal,
        p: Decimal | None,
        kelly: Decimal | None,
        why: str,
    ) -> RiskChoice:
        cash = (qty * per_unit).quantize(Decimal("0.01"), ROUND_HALF_UP)
        pct = (cash / equity * HUNDRED).quantize(Decimal("0.01")) if equity > 0 else ZERO
        return RiskChoice(
            branch, qty, cash, pct, (target * HUNDRED).quantize(Decimal("0.0001")), p, kelly, why
        )

    if equity <= 0 or distance <= 0 or reward <= 0 or step <= 0 or minimum <= 0:
        return out(
            Branch.REJ_INPUT, ZERO, ZERO, None, None, "no equity, stop, target or volume step"
        )
    multiplier = min(max(governor, ZERO), ONE)
    b = reward / distance
    c = max(cost_per_unit, ZERO) / distance
    b_net = (b - c) / (ONE + c)
    needed = max(min_trades, MIN_TRADES)
    # a rate measured at its own reward to risk: its lower bound's win rate, and the edge that
    # gives at this trade's reward after its costs (S139b)
    p_rate = (ONE + edge.lcb95) / (ONE + edge.b) if edge is not None and edge.b else None
    lcb = lcb_after_costs(edge, b_net) if edge is not None else ZERO
    proven = edge is not None and edge.n >= needed and lcb > 0
    stats = (
        f"edge LCB {_r(edge.lcb95)} (n={edge.n}, mean {_r(edge.mean_r)})"
        + (f", fewer than the {needed} trades it needs" if edge.n < needed else "")
        + (f"; at this trade's {b_net:.2f} to 1 after costs, {_r(lcb)}" if p_rate else "")
        if edge is not None
        else "no measured edge"
    )
    p: Decimal | None = None
    kelly: Decimal | None = None
    if not proven:
        target = k.probe * multiplier
        branch = Branch.PROBE
        why = f"unproven: {stats}; probe size {_pct(k.probe)}"
        if target <= 0:
            return out(
                Branch.REJ_NO_EDGE,
                ZERO,
                ZERO,
                None,
                None,
                f"{why}: no trade on a {kind.value.lower()} account",
            )
    else:
        assert edge is not None
        if outcomes:
            kelly = kelly_outcomes(outcomes, edge.lcb95)
            r_edge = QUARTER * max(kelly, ZERO)
            why = (
                f"{stats}; Kelly on its {sum(n for _, n in outcomes)} measured results moved to "
                f"the LCB {_pct(kelly)}; quarter Kelly {_pct(r_edge)}"
            )
        else:
            if b_net <= 0:
                return out(
                    Branch.REJ_NO_EDGE,
                    ZERO,
                    ZERO,
                    None,
                    None,
                    f"{stats}; the costs eat the reward",
                )
            if p_cal is not None:
                p = p_cal
            elif p_rate is not None:
                p = p_rate
            else:
                p = (ONE + edge.lcb95) / (ONE + b_net)
            p = min(max(p, ZERO), ONE)
            kelly = p - (ONE - p) / b_net
            r_edge = QUARTER * max(kelly, ZERO)
            source = "calibrated" if p_cal is not None else "implied by the LCB"
            why = f"{stats}; p {_pct(p)} ({source}); quarter Kelly {_pct(r_edge)}"
        if r_edge <= 0:
            return out(Branch.REJ_NO_EDGE, ZERO, ZERO, p, kelly, f"{why}: Kelly says no bet")
        branch = Branch.CEILING if r_edge > k.ceiling else Branch.EDGE
        if branch is Branch.CEILING:
            why += f", capped at the ceiling {_pct(k.ceiling)}"
        target = min(r_edge, k.ceiling) * multiplier
    if multiplier < ONE:
        why += f"; governor x{multiplier.normalize():f}"
    room = equity * k.heat - max(open_risk, ZERO)
    if room <= 0:
        return out(
            Branch.REJ_HEAT,
            ZERO,
            target,
            p,
            kelly,
            f"{why}; open trades already risk the heat {_pct(k.heat)}",
        )
    budget = min(equity * target, room)
    qty = steps(budget, per_unit, step)
    if qty >= minimum:
        return out(branch, qty, target, p, kelly, f"{why} → risk {_pct(target)}")
    smallest = minimum * per_unit
    if target > 0 and k.probe_max > 0 and smallest <= equity * k.probe_max and smallest <= room:
        return out(
            Branch.MIN_LOT,
            minimum,
            target,
            p,
            kelly,
            f"{why}; below the smallest trade, which risks {_pct(smallest / equity)} "
            f"(a demo allows it up to {_pct(k.probe_max)})",
        )
    return out(
        Branch.REJ_SIZE_BELOW_MIN,
        ZERO,
        target,
        p,
        kelly,
        f"{why}; the smallest trade would risk {_pct(smallest / equity)}, over "
        f"{_pct(k.probe_max) if k.probe_max > 0 else 'the budget'}",
    )


def kelly_outcomes(
    outcomes: Sequence[tuple[Decimal, int]], target_mean: Decimal | None = None
) -> Decimal:
    """Full Kelly for trades that end in many sizes of result (Robot A: its target, its stop and
    its 24-hour exits; the owner and the reviewer, Reply #1 of 2026-12-06): the fraction ``f``
    that maximises the mean of ln(1 + f x R) over the robot's own out-of-sample outcomes, given
    as (R, how many times). With ``target_mean`` (the edge's lower bound) every R is first moved
    down by the same amount so that their mean is that bound, so the bet is sized on the cautious
    edge. 0 when that mean is not above 0; 1 when no outcome loses.

    The mean of R / (1 + f x R) falls as ``f`` rises, from the mean of R at 0 towards minus
    infinity just below 1 / (the worst loss), so the maximum is found by halving that interval
    (Decimal, 50 digits): for two outcomes it is p - (1 - p) / b' to well within 1e-9."""
    with localcontext() as ctx:
        ctx.prec = 50
        n = sum(k for _, k in outcomes)
        if n <= 0:
            return ZERO
        mean = sum((r * k for r, k in outcomes), ZERO) / n
        shift = mean - target_mean if target_mean is not None else ZERO
        rs = [(r - shift, k) for r, k in outcomes if k > 0]
        if sum((r * k for r, k in rs), ZERO) / n <= 0:
            return ZERO
        worst = min(r for r, _ in rs)
        if worst >= 0:
            return ONE
        lo, hi = ZERO, ONE / -worst

        def slope(f: Decimal) -> Decimal:
            return sum((k * r / (ONE + f * r) for r, k in rs), ZERO) / n

        for _ in range(200):
            mid = (lo + hi) / 2
            if slope(mid) > 0:
                lo = mid
            else:
                hi = mid
        return +((lo + hi) / 2)
