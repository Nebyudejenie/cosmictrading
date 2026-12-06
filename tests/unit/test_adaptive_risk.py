"""AdaptiveRisk (Directive v3 §3): each robot sizes its own trades from its measured edge."""

from __future__ import annotations

from decimal import Decimal as D

from hypothesis import given, settings
from hypothesis import strategies as st

from cosmic.trading.adaptive_risk import (
    CONSTANTS,
    MIN_TRADES,
    Branch,
    EdgeStats,
    Kind,
    KindConstants,
    RiskChoice,
    choose,
    constants,
)

OZ = D(1)  # Exness's gold: 0.01 lot = 1 ounce, its step and its minimum (Day-0 report §4)
ROBOT_B_LOSS = EdgeStats(28_144, D("-0.19"), D("-0.20"))  # S126's audit, m1-prob-1
ROBOT_A_TEST = EdgeStats(284, D("0.159"), D("0.021"))  # Run 8 trial 24 BUY, test period
ROBOT_A_ALL = EdgeStats(372, D("0.177"), D("0.056"))  # the same, 4 years


def robot_b(
    equity: str, edge: EdgeStats | None, kind: Kind = Kind.DEMO, **kw: object
) -> RiskChoice:
    """Robot B's trade shape: a 1.90 stop, 0.10 slippage and Exness's 0.14 spread, target 4.00."""
    args: dict[str, object] = {
        "kind": kind,
        "equity": D(equity),
        "entry": D("3640.00"),
        "stop": D("3638.10"),
        "take_profit": D("3644.00"),
        "cost_per_unit": D("0.24"),
        "step": OZ,
        "minimum": OZ,
        "open_risk": D(0),
        "edge": edge,
    }
    args.update(kw)
    return choose(**args)  # type: ignore[arg-type]


def robot_a(
    equity: str, edge: EdgeStats | None, kind: Kind = Kind.DEMO, **kw: object
) -> RiskChoice:
    """Robot A's median trade: an 11.84 stop at 1:2, 0.30 slippage and the 0.14 spread."""
    args: dict[str, object] = {
        "kind": kind,
        "equity": D(equity),
        "entry": D("3640.00"),
        "stop": D("3628.16"),
        "take_profit": D("3663.68"),
        "cost_per_unit": D("0.44"),
        "step": OZ,
        "minimum": OZ,
        "open_risk": D(0),
        "edge": edge,
    }
    args.update(kw)
    return choose(**args)  # type: ignore[arg-type]


def test_robot_b_with_its_negative_edge_trades_the_probe_at_the_smallest_trade() -> None:
    # 0.5 % of 98.11 is 0.49, below one ounce's 2.14 at the stop; a demo allows the smallest
    # trade up to 3 % (2.94), so Robot B learns at 1 ounce instead of 4 at 10 %.
    c = robot_b("98.11", ROBOT_B_LOSS)
    assert c.branch is Branch.MIN_LOT
    assert (c.quantity, c.risk_cash, c.risk_pct, c.target_pct) == (
        OZ,
        D("2.14"),
        D("2.18"),
        D("0.5000"),
    )
    assert c.reason.startswith(
        "unproven: edge LCB -0.200 R (n=28144, mean -0.190 R); probe size 0.50 %"
    )
    assert "a demo allows it up to 3.00 %" in c.reason


def test_an_unproven_edge_never_trades_a_real_account() -> None:
    for edge in (ROBOT_B_LOSS, None, EdgeStats(MIN_TRADES - 1, D("0.5"), D("0.3"))):
        c = robot_b("10000", edge, Kind.REAL)
        assert (c.branch, c.quantity) == (Branch.REJ_NO_EDGE, D(0))
        assert c.refused


def test_robot_a_cannot_trade_at_100_and_sizes_itself_at_10000() -> None:
    # Day-0 report §6: one ounce at its median stop risks 12.28 % of 100, over the 3 % exception.
    small = robot_a("100", ROBOT_A_TEST)
    assert small.branch is Branch.REJ_SIZE_BELOW_MIN
    assert "the smallest trade would risk 12.28 %, over 3.00 %" in small.reason
    # At 10,000: the test period's LCB +0.021 R gives a quarter Kelly of 0.28 %: 2 ounces;
    # the 4 years' +0.056 R gives 0.74 %: 6 ounces.
    test = robot_a("10000", ROBOT_A_TEST)
    assert (test.branch, test.quantity, test.target_pct) == (Branch.EDGE, D(2), D("0.2774"))
    assert test.risk_cash == D("24.56")
    full = robot_a("10000", ROBOT_A_ALL)
    assert (full.branch, full.quantity) == (Branch.EDGE, D(6))
    assert "p 36.51 % (implied by the LCB); quarter Kelly 0.74 %" in full.reason


def test_a_calibrated_probability_is_used_when_given() -> None:
    c = robot_a("10000", ROBOT_A_ALL, p_cal=D("0.40"))
    assert c.p_used == D("0.40")
    assert "(calibrated)" in c.reason
    no_bet = robot_a("10000", ROBOT_A_ALL, p_cal=D("0.30"))  # below its break-even after costs
    assert (no_bet.branch, no_bet.quantity) == (Branch.REJ_NO_EDGE, D(0))
    assert no_bet.reason.endswith("Kelly says no bet")


def test_a_big_edge_is_capped_at_the_ceiling_and_the_heat() -> None:
    huge = EdgeStats(5_000, D("0.9"), D("0.8"))
    c = robot_a("10000", huge)
    assert c.branch is Branch.CEILING
    assert c.target_pct == D("5.0000")
    assert c.risk_cash <= D(500)
    real = robot_a("10000", huge, Kind.REAL)
    assert real.target_pct == D("2.0000") and real.risk_cash <= D(200)
    # Open trades already risking 900 of the demo's 10 % heat leave 100 for this one.
    hot = robot_a("10000", huge, open_risk=D(900))
    assert hot.risk_cash <= D(100) and hot.quantity == D(8)
    full = robot_a("10000", huge, open_risk=D(1000))
    assert full.branch is Branch.REJ_HEAT and full.quantity == D(0)


def test_the_governor_only_shrinks() -> None:
    base = robot_a("10000", ROBOT_A_ALL)
    half = robot_a("10000", ROBOT_A_ALL, governor=D("0.5"))
    more = robot_a("10000", ROBOT_A_ALL, governor=D("2"))
    assert half.quantity < base.quantity
    assert more.quantity == base.quantity  # a multiplier above 1 is never applied
    assert "governor x0.5" in half.reason


def test_configuration_lowers_the_constants_and_never_raises_them() -> None:
    higher = KindConstants(D("0.5"), D("0.1"), D("0.2"), D("0.9"))
    assert constants(Kind.DEMO, higher) == CONSTANTS[Kind.DEMO]
    lower = KindConstants(D("0.01"), D("0.001"), D("0.01"), D("0.02"))
    assert constants(Kind.DEMO, lower) == lower
    c = robot_b("98.11", ROBOT_B_LOSS, lower=lower)  # 1 % of 98.11 is below one ounce's 2.14
    assert c.branch is Branch.REJ_SIZE_BELOW_MIN


def test_bad_inputs_are_refused() -> None:
    assert robot_b("0", ROBOT_B_LOSS).branch is Branch.REJ_INPUT
    assert robot_b("100", ROBOT_B_LOSS, stop=D("3640.00")).branch is Branch.REJ_INPUT
    assert robot_b("100", ROBOT_B_LOSS, take_profit=D("3640.00")).branch is Branch.REJ_INPUT


EDGES = st.one_of(
    st.none(),
    st.builds(
        EdgeStats,
        st.integers(0, 5_000),
        st.decimals(D("-1"), D("2"), places=3),
        st.decimals(D("-1"), D("1.5"), places=3),
    ),
)


@settings(max_examples=400, deadline=None)
@given(
    kind=st.sampled_from(list(Kind)),
    equity=st.decimals(D("10"), D("100000"), places=2),
    stop=st.decimals(D("0.5"), D("40"), places=2),
    rr=st.sampled_from([D("1.5"), D("2"), D("3")]),
    cost=st.decimals(D("0"), D("1"), places=2),
    open_risk=st.decimals(D("0"), D("5000"), places=2),
    edge=EDGES,
    p_cal=st.one_of(st.none(), st.decimals(D("0"), D("1"), places=3)),
    governor=st.decimals(D("0"), D("1"), places=2),
)
def test_properties(
    kind: Kind,
    equity: D,
    stop: D,
    rr: D,
    cost: D,
    open_risk: D,
    edge: EdgeStats | None,
    p_cal: D | None,
    governor: D,
) -> None:
    k = CONSTANTS[kind]
    entry = D("3000")
    common = {
        "kind": kind,
        "equity": equity,
        "entry": entry,
        "stop": entry - stop,
        "take_profit": entry + stop * rr,
        "cost_per_unit": cost,
        "step": OZ,
        "minimum": OZ,
        "open_risk": open_risk,
        "edge": edge,
        "p_cal": p_cal,
    }
    c = choose(governor=governor, **common)  # type: ignore[arg-type]
    loss = c.quantity * (stop + cost)
    # Never beyond the ceiling, nor beyond the heat left by the open trades.
    assert loss <= equity * k.ceiling
    assert loss <= max(equity * k.heat - open_risk, D(0))
    # An unproven or negative edge: the probe size (or the demo's smallest trade) or nothing.
    if edge is None or edge.n < MIN_TRADES or edge.lcb95 <= 0:
        assert c.branch in {
            Branch.PROBE,
            Branch.MIN_LOT,
            Branch.REJ_SIZE_BELOW_MIN,
            Branch.REJ_NO_EDGE,
            Branch.REJ_HEAT,
        }
        assert loss <= max(equity * k.probe, equity * k.probe_max)
        if kind is Kind.REAL:
            assert c.quantity == 0
    # After a loss the governor's multiplier can only fall: the size never rises.
    smaller = choose(governor=governor / 2, **common)  # type: ignore[arg-type]
    assert smaller.quantity <= c.quantity
    if c.refused:
        assert c.quantity == 0


def test_robot_a_at_10000_bets_a_quarter_of_its_many_outcome_kelly_in_calm_markets() -> None:
    """S138 (Reply #1 of 2026-12-06): Robot A's learning run. Its 284 tested BUY results of
    2025-2026, moved to the calm regime's lower bound (+0.105 R), give a Kelly of 5.36 %: a
    quarter is 1.34 %, 16 ounces at an 8.00 stop. Elsewhere its edge is unproven: the probe."""
    from cosmic.gold import edge, trend_sim
    from cosmic.trading import adaptive_risk

    buy = trend_sim.SIDES["BUY"]
    assert sum(n for _, n in buy.outcomes) == 284

    def at(distance: str) -> adaptive_risk.RiskChoice:
        d = D(distance)
        return adaptive_risk.choose(
            kind=adaptive_risk.Kind.DEMO,
            equity=D(10_000),
            entry=D(4200),
            stop=D(4200) - d,
            take_profit=D(4200) + 2 * d,
            cost_per_unit=D("0.30"),
            step=D(1),
            minimum=D(1),
            open_risk=D(0),
            edge=edge.robot_a("BUY", d),
            outcomes=buy.outcomes,
        )

    calm = at("8")
    assert calm.branch is adaptive_risk.Branch.EDGE and calm.quantity == 16
    assert calm.kelly is not None and D("0.053") < calm.kelly < D("0.054")
    assert "Kelly on its 284 tested results moved to the LCB" in calm.reason
    normal = at("12")
    assert normal.branch is adaptive_risk.Branch.PROBE and normal.quantity == 4
