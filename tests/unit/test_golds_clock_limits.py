"""GC-1 (Gold's Clock, ADR-065): Robot B's limits as the owner agreed them ("yes to the plan",
2027-01-02). At most 0.5 % of its balance a trade, rounded down; 1 % a day; one trade a day; for
good 15 % below its best; never more gold than its own balance can pay; on its own demo only."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from pydantic import ValidationError

from cosmic.core.errors import ConflictError
from cosmic.gold import controls, golds_clock, odds, robot_setup, trend_cd
from cosmic.gold.controls import Controls, Results
from cosmic.gold.trend_cd import ROBOT_B_CLOCK, Size
from cosmic.gold.trend_test import BelowBest
from cosmic.reporting import combined
from cosmic.research.library import catalog
from cosmic.trading import context_builder, flags, mandates
from cosmic.trading.accounts import Account
from cosmic.trading.brokers import mt5_bridge
from cosmic.trading.mandates import Mandate, MandateTerms, Usage, entry_refusal
from cosmic.trading.policy import DEFAULT_POLICY, policy_hash

CLOCK = mandates.GOLD_CLOCK
NOW = datetime(2027, 1, 4, 16, 0, 5, tzinfo=UTC)
STEP = D(1)


def _mandate(terms: MandateTerms) -> Mandate:
    return Mandate(
        uuid.uuid4(),
        uuid.uuid4(),
        terms.strategy_key,
        terms.timeframe,
        terms.instruments,
        terms.max_loss_per_trade,
        terms.max_trades_per_day,
        terms.max_open_positions,
        terms.daily_loss_limit,
        "ACTIVE",
        uuid.uuid4(),
        NOW,
        NOW + timedelta(days=terms.days),
        None,
        None,
        capital=terms.capital,
        risk_pct=terms.risk_pct,
        total_loss_limit=terms.total_loss_limit,
    )


def _size(balance: str, distance: str, bid: str = "3576.990") -> Size | str:
    """Its trade at that balance and average day, as its step asks for it."""
    at = golds_clock.levels(D(distance), D(bid), D(bid) + D("0.14"), D("0.001"), D("0.30"))
    assert isinstance(at, golds_clock.Levels)
    return trend_cd.size(
        ROBOT_B_CLOCK,
        max_loss=ROBOT_B_CLOCK.loss_cap,
        base=D(balance),
        limit=at.limit,
        per_unit=at.per_ounce,
        step=STEP,
        minimum=STEP,
        money_cap=D(balance),
    )


def _demo(adapter: str, kind: str = "SANDBOX") -> Account:
    return Account(uuid.uuid4(), "a", kind, "EXNESS", adapter, "USD", "ACTIVE", "OK", None, NOW)


# --- its key, its demo and its settings -----------------------------------------------------


def test_the_count_starts_again_on_its_own_demo_only(monkeypatch: pytest.MonkeyPatch) -> None:
    own = _demo(mandates.ROBOT_B_ADAPTER)
    assert not context_builder.fresh_count(own)  # its 1-minute rule is still that demo's
    monkeypatch.setattr(mandates, "ENDED_RULES", frozenset({mandates.GOLD_M1}))
    assert context_builder.fresh_count(own)
    assert not context_builder.fresh_count(_demo(mandates.ROBOT_B_ADAPTER, "LIVE"))
    others = {*mt5_bridge.BY_ADAPTER, "internal_paper", ""} - {mandates.ROBOT_B_ADAPTER}
    assert {"exness_mt5_demo_2", "exness_mt5_demo_4", "exness_mt5_demo_5"} <= others
    assert not any(context_builder.fresh_count(_demo(a)) for a in others)
    # and what every other account is asked names no run at all: as before GC-1
    asked = str(context_builder.counted(own.id))
    assert asked == "trade_intents.account_id = :account_id_1"
    assert "trading_mandates" in str(context_builder.counted(own.id, fresh=True))


def test_it_is_robot_b_on_its_own_demo() -> None:
    assert CLOCK == "gold_clock" == context_builder.FRESH_COUNT_RULE
    assert mandates.ROBOT_B_ADAPTER == mt5_bridge.ADAPTER_EXNESS_1
    p = ROBOT_B_CLOCK
    b = robot_setup.ROBOT_B
    assert (p.robot, p.label, p.alias) == (b.key, b.name, b.alias)
    assert (p.adapter, p.terminal) == (b.adapter, b.terminal)
    assert p.clock and not trend_cd.ROBOT_C.clock and not trend_cd.ROBOT_D.clock
    assert trend_cd.profile_of(CLOCK) is p


def test_the_owners_settings() -> None:
    r = mandates.SHARE_ROBOTS[CLOCK]
    assert (r.risk_pct, r.day_pct, r.stop_pct, r.a_day) == (D("0.5"), D(1), D(15), 1)
    assert r.loss_cap == D(500)  # 0.5 % of 100,000: no balance near 50,000 reaches it
    assert ROBOT_B_CLOCK.amount == D(50_000)
    assert mandates.AUTO_RULES[CLOCK].endswith(f"({golds_clock.NO_EVIDENCE})")
    assert mandates.max_risk(CLOCK) == D("0.5")
    assert flags.adaptive_risk(CLOCK) is flags.Mode.OFF and CLOCK in flags.ADAPTIVE_RISK
    assert flags.governor(CLOCK) is flags.Mode.OFF and CLOCK in flags.GOVERNOR
    assert controls.EXNESS_NAMES[CLOCK] == "Robot B (Exness demo 1)"


def test_it_trades_other_signals_than_robots_a_c_and_d() -> None:
    """So their combined exposure and their odds leave it out, and no research rule is it."""
    assert set(mandates.SHARE_ROBOTS) - set(mandates.ROBOTS_CD) == {CLOCK}
    assert CLOCK not in combined.RULES and CLOCK not in odds.RULES
    assert CLOCK not in catalog.BY_KEY
    assert all(CLOCK not in rules for rules in mandates.RULES_BY_TIMEFRAME.values())


def test_its_demo_takes_it_alone_once_the_one_minute_rule_is_closed(golds_clock: None) -> None:
    assert mandates.own_rule(mandates.ROBOT_B_ADAPTER) == CLOCK
    assert mandates.own_rule(mandates.ROBOT_C_ADAPTER) == mandates.GOLD_TREND_C
    assert mandates.own_rule("exness_mt5_demo_2") is None and mandates.own_rule(None) is None


# --- what its START grants ------------------------------------------------------------------


def test_the_terms_its_start_grants() -> None:
    t = trend_cd.terms_for(ROBOT_B_CLOCK, D(50_000))
    assert (t.account_alias, t.strategy_key) == ("exness-demo-1", CLOCK)
    assert t.instruments == ("CFD:XAU/USD@EXNESS",)
    assert (t.max_loss_per_trade, t.daily_loss_limit) == (D(500), D("500.00"))
    assert (t.capital, t.total_loss_limit, t.risk_pct) == (D(50_000), D(50_000), D("0.5"))
    assert (t.max_trades_per_day, t.max_open_positions) == (1, 1)
    assert (t.days, t.mode, t.timeframe, t.auto_renew) == (3650, "AUTO", "1h", False)
    m = _mandate(t)
    assert (m.own_day, m.total_stops, m.daily_cap) == (True, False, 1)
    assert m.money_cap == D(50_000)  # never more gold than its money can pay
    with pytest.raises(ValidationError):
        MandateTerms.model_validate(t.model_dump() | {"risk_pct": D("0.51")})
    with pytest.raises(ConflictError, match="too little"):
        trend_cd.terms_for(ROBOT_B_CLOCK, D("499.99"))


def test_one_trade_a_day_and_never_past_its_money() -> None:
    """The mandate's own locks, whatever its step decides."""
    m = _mandate(trend_cd.terms_for(ROBOT_B_CLOCK, D(50_000)))
    free = Usage(0, 0, D(0))
    assert entry_refusal(m, free, D("250"), D("49999")) is None
    assert entry_refusal(m, Usage(1, 0, D(0)), D("250")) == "today's one trade is made"
    assert "at most 1" in str(entry_refusal(m, Usage(0, 1, D(0)), D(1)))
    assert "exceeds 500.00" in str(entry_refusal(m, free, D("500.01")))
    assert "would be worth more than your 50,000.00" in str(
        entry_refusal(m, free, D("250"), D("50000.01"))
    )
    # its day is its share of its balance (R08, its own step), and no total ends it
    assert entry_refusal(m, Usage(0, 0, D(-1000), D(0), D(-49_000)), D("250")) is None


def test_its_demos_own_limits() -> None:
    own = trend_cd.account_limits(ROBOT_B_CLOCK, NOW)
    assert own.model_dump() == {
        "account": "exness-demo-1",
        "max_drawdown_pct": D(15),
        "max_open_risk_pct": D("0.75"),
        "max_order_notional": D(50_000),
        "max_position_notional": D(50_000),
        "max_gross_exposure": D(50_000),
        "margin_leverage": D(2),
        "drawdown_from": NOW,
        "max_daily_loss_pct": D(1),
    }
    p = DEFAULT_POLICY.model_copy(update={"account_limits": (own,)})
    assert len(policy_hash(p)) == 64
    assert p.for_account("exness-demo-1", "SANDBOX").max_drawdown_pct == D(15)
    assert p.daily_loss_limit("exness-demo-1", "SANDBOX", D(50_000)) == D("500.00")
    for kind in ("LIVE", "PAPER"):  # never real money, never paper: the policy's own
        assert p.for_account("exness-demo-1", kind) == p


# --- its size -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("balance", "distance", "ounces", "risk"),
    [
        ("50000", "89.63", 2, "180.14"),  # the plan's example: 250 USD allows 2.77 ounces
        ("50000", "77", 3, "232.32"),  # 2026's calmest day
        ("50000", "247", 1, "247.44"),  # and its wildest: still a trade
        ("25000", "89.63", 1, "90.07"),
        ("50000", "20", 12, "245.28"),
    ],
)
def test_at_most_half_a_percent_rounded_down(
    balance: str, distance: str, ounces: int, risk: str
) -> None:
    found = _size(balance, distance)
    assert isinstance(found, Size), found
    assert (found.ounces, found.risk) == (D(ounces), D(risk))
    assert found.risk <= D(balance) * D("0.005")


def test_10000_is_too_small_for_it() -> None:
    """What the plan told the owner: at today's stop one ounce is more than 0.5 % of 10,000."""
    for distance in ("77", "89.63", "247"):
        assert str(_size("10000", distance)).startswith(
            "WAIT — Robot B's smallest trade (1 oz) would pass its 0.5 % of 10,000.00 (50.00)"
        )
    assert str(_size("50000", "260")).startswith("WAIT — Robot B's smallest trade (1 oz)")


def test_never_more_gold_than_its_balance_can_pay() -> None:
    """A calm market would allow 16 ounces at its stop, 57,000 USD of gold: it takes 13."""
    found = _size("50000", "15")
    assert isinstance(found, Size)
    assert found.ounces == 13 and found.notional <= D(50_000) < 14 * D("3577.43")


# --- its day and its stop for good ----------------------------------------------------------


def test_its_day_ends_at_1_percent_of_its_balance_at_midnight() -> None:
    p, start = ROBOT_B_CLOCK, D(50_000)
    assert trend_cd.day_limit(p, start) == D("500.00")
    # yesterday's trade lost in full this morning (180), today's may lose 180 more
    assert trend_cd.day_room(p, start, D("49819.86"), D("180.14")) is None
    jumped = trend_cd.day_room(p, start, D("49600"), D("180.14"))  # it jumped past its stop
    assert jumped is not None and "would take today past its daily limit of 500.00" in jumped
    stopped = trend_cd.day_room(p, start, D("49500"), D("180.14"))
    assert stopped is not None and "stopped for today" in stopped
    m = _mandate(trend_cd.terms_for(p, start))  # the fixed-term steps of Robots A and B never judge
    lost = Results(D(-400), D(-400), D(-400), D(0), 3, 3)
    assert controls.day_stop(m, Controls(m.id, pause_after_losses=3), lost) is None
    assert controls.day_room(m, lost, D(1)) == controls.SHARE_DAY


def test_it_stops_for_good_15_percent_below_its_best() -> None:
    p = ROBOT_B_CLOCK
    assert trend_cd.breaker(p, BelowBest(D("43350.01"), D(51_000))) is None
    said = trend_cd.breaker(p, BelowBest(D(43_350), D(51_000)))
    assert said is not None and "Robot B stops for good 15 % below its best" in said
