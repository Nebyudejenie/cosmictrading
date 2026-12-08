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


def test_robot_b_s_rate_is_judged_at_each_trade_s_reward_after_its_costs() -> None:
    """S139b (Qodo's review of S137+S138): Robot B's edge is a target-first rate measured at its
    model's 2 to 1, before Exness's spread. A lower bound just above 0 there is below 0 at a
    trade's 1.76 to 1 after its costs: still unproven, so still the probe size. A rate that
    clears the costs is sized from that rate, never from the trade's own ratio."""
    thin = EdgeStats(600, D("0.10"), D("0.03"), D(2))  # its lower bound's rate: 34.3 %
    c = robot_b("10000", thin)
    assert c.branch is Branch.PROBE
    assert "at this trade's 1.76 to 1 after costs, -0.053 R; probe size 0.50 %" in c.reason
    strong = EdgeStats(600, D("0.50"), D("0.35"), D(2))  # its lower bound's rate: 45 %
    c = robot_b("10000", strong)
    assert c.branch in (Branch.EDGE, Branch.CEILING) and c.p_used == D("0.45")
    assert c.kelly is not None and c.kelly == D("0.45") - D("0.55") / (
        (D(4) / D("1.90") - D("0.24") / D("1.90")) / (1 + D("0.24") / D("1.90"))
    )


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


def _robot_a_at_10000(distance: str, measured: object) -> RiskChoice:
    from cosmic.gold import edge

    assert isinstance(measured, edge.Measured)
    d = D(distance)
    return choose(
        kind=Kind.DEMO,
        equity=D(10_000),
        entry=D(4200),
        stop=D(4200) - d,
        take_profit=D(4200) + 2 * d,
        cost_per_unit=D("0.30"),
        step=OZ,
        minimum=OZ,
        open_risk=D(0),
        edge=measured.stats,
        outcomes=measured.outcomes or None,
        min_trades=edge.ROBOT_A_MIN_TRADES,
    )


def test_robot_a_trades_the_probe_everywhere_until_100_demo_trades_prove_an_edge() -> None:
    """The owner's rule of 2026-12-06: the lab's trend trial failed its pre-registration, so its
    tested record is not evidence. Robot A's edge is its own demo trades in R, counted only from
    100 of them with a lower bound above 0 (or a reviewed Run 10 result)."""
    from cosmic.gold import edge

    nothing = edge.of_results([])
    assert nothing.stats is None and nothing.outcomes == ()
    calm = _robot_a_at_10000("8", nothing)  # a calm-market BUY: the probe too
    assert calm.branch is Branch.PROBE and calm.quantity == 6  # 50 USD / 8.30 an ounce
    assert calm.reason.startswith("unproven: no measured edge; probe size 0.5")
    assert _robot_a_at_10000("12", nothing).quantity == 4  # 50 / 12.30

    good_99 = edge.of_results([D(2)] * 45 + [D(-1)] * 54)
    assert good_99.stats is not None and good_99.stats.lcb95 > 0
    c = _robot_a_at_10000("8", good_99)
    assert c.branch is Branch.PROBE and c.quantity == 6
    assert "fewer than the 100 trades it needs" in c.reason

    good_100 = edge.of_results([D(2)] * 45 + [D(-1)] * 55)
    assert good_100.stats == EdgeStats(100, D("0.35"), D("0.1033"))
    assert good_100.outcomes == ((D(-1), 55), (D(2), 45))
    c = _robot_a_at_10000("8", good_100)
    assert c.branch is Branch.EDGE and 6 < c.quantity <= D(500) / D("8.30")
    assert "Kelly on its 100 measured results moved to the LCB" in c.reason

    poor_100 = edge.of_results([D(2)] * 40 + [D(-1)] * 60)  # +0.2 R, its lower bound below 0
    assert poor_100.stats is not None and poor_100.stats.lcb95 < 0
    assert _robot_a_at_10000("8", poor_100).branch is Branch.PROBE


def test_robot_a_s_results_are_binned_to_a_twentieth_of_r() -> None:
    from cosmic.gold import edge

    m = edge.of_results([D("0.512"), D("0.49"), D("-1.03"), D("1.976")])
    assert m.outcomes == ((D("-1.05"), 1), (D("0.5"), 2), (D("2"), 1))
    one = edge.of_results([D("-1")])
    assert one.stats is not None and one.stats.n == 1 and one.stats.lcb95 < one.stats.mean_r
