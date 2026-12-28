"""S151c (Robots C and D, part 3): their rules, sizing and limits as code, the owner's request
and answers of 2026-12-22 (ADR-061). Nothing runs them yet (S151d, S151e).

- C risks 2 % of its balance a trade, never more than 200 USD; D 10 %, never more than 1,000;
  rounded DOWN to the volume step, a WAIT when one step is too big (never rounded up), within
  their demo's value and margin limits and their mandate's money cap.
- Their daily stop is 6 % / 30 % of their balance at 00:00 UTC, by R08's own formula.
- They stop for good 50 % / 80 % below their best; their total stop never acts first.
- Robot D's demo ALONE may go past the demo limits (80 %, 500,000 USD of gold, 30 % a day).
- Their governor and edge sizing are OFF; the research auto-trader never runs their rules."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from pydantic import ValidationError

from cosmic.core.errors import ConflictError
from cosmic.gold import controls, learning, trend_cd
from cosmic.gold.controls import Controls, Results
from cosmic.gold.trend_cd import ROBOT_C, ROBOT_D, Size
from cosmic.gold.trend_test import BelowBest
from cosmic.research.library import catalog
from cosmic.trading import flags, mandates, policy
from cosmic.trading.brokers import mt5_bridge
from cosmic.trading.mandates import Mandate, MandateTerms, Usage, entry_refusal
from cosmic.trading.policy import DEFAULT_POLICY, AccountLimits, RiskPolicyParams, policy_hash
from cosmic.trading.risk import checks
from cosmic.trading.risk.checks import Status
from tests.risk_factory import account

C, DD = mandates.GOLD_TREND_C, mandates.GOLD_TREND_D
A, B = mandates.GOLD_TREND_BUY, mandates.GOLD_M1
NOW = datetime(2026, 12, 28, 12, tzinfo=UTC)
# The worked example of the 2026-12-22 plan: ask 4,100.000, the stop 14.200 below, the entry's
# limit 0.300 above the ask: a loss of 14.500 an ounce at the stop; Exness's 1-ounce step.
LIMIT, PER_OZ, STEP = D("4100.300"), D("14.500"), D(1)


def _size(p: trend_cd.RobotProfile, base: str | None, **kw: object) -> Size | str:
    args: dict[str, object] = {
        "max_loss": p.loss_cap,
        "base": None if base is None else D(base),
        "limit": LIMIT,
        "per_unit": PER_OZ,
        "step": STEP,
    }
    args.update(kw)
    return trend_cd.size(p, **args)  # type: ignore[arg-type]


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


# --- their keys, names and settings ---------------------------------------------------------


def test_their_keys_terminals_and_names_match_the_released_parts() -> None:
    assert DD == "gold_trend_d"  # the literal migration 0045 lets risk up to 10 %
    assert C == "gold_trend_c"
    assert mandates.ROBOT_C_ADAPTER == mt5_bridge.ADAPTER_EXNESS_4
    assert mandates.ROBOT_D_ADAPTER == mt5_bridge.ADAPTER_EXNESS_5
    assert (policy.ROBOT_C_DEMO, policy.ROBOT_D_DEMO) == (
        mt5_bridge.BRIDGE_EXNESS_4,
        mt5_bridge.BRIDGE_EXNESS_5,
    )
    assert mandates.ROBOT_CD_BY_ADAPTER == {
        mt5_bridge.ADAPTER_EXNESS_4: C,
        mt5_bridge.ADAPTER_EXNESS_5: DD,
    }
    assert (ROBOT_C.robot, ROBOT_D.robot) == ("ROBOT_C", "ROBOT_D")  # migration 0045's names


def test_the_owners_settings() -> None:
    c, d = mandates.ROBOTS_CD[C], mandates.ROBOTS_CD[DD]
    assert (c.risk_pct, c.loss_cap, c.day_pct, c.stop_pct) == (D(2), D(200), D(6), D(50))
    assert (d.risk_pct, d.loss_cap, d.day_pct, d.stop_pct) == (D(10), D(1000), D(30), D(80))
    assert (ROBOT_C.notional, ROBOT_C.leverage) == (D(100_000), D(50))  # today's demo limits
    assert (ROBOT_D.notional, ROBOT_D.leverage) == (D(500_000), D(100))  # D's demo alone past them
    assert (ROBOT_C.terminal, ROBOT_D.terminal) == ("terminal 4", "terminal 5")
    assert trend_cd.AMOUNT == 10_000


def test_their_names_are_last_so_the_default_rule_stays() -> None:
    keys = list(mandates.AUTO_RULES)
    assert keys[-2:] == [C, DD]
    assert keys[0] == "gold_reading"
    assert mandates.AUTO_RULES[C].startswith("Robot C: ")
    assert mandates.AUTO_RULES[DD].startswith("Robot D: ")


def test_risk_exposure_and_their_own_day() -> None:
    assert (mandates.max_risk(C), mandates.max_risk(DD)) == (D(2), D(10))
    assert mandates.exposure((mandates.ROBOT_CD_GOLD,), C, D(2)) == 50
    assert mandates.exposure((mandates.ROBOT_CD_GOLD,), DD, D(10)) == 50
    assert {C, DD} <= mandates.ROBOT_RULES
    assert C not in mandates.RULE_DAILY_LOSS_LIMIT and DD not in mandates.RULE_DAILY_LOSS_LIMIT
    assert C not in mandates.GOLD_HFM_RULES and DD not in mandates.CAP_COUNTS_FILLS
    for key, pct in ((C, "2.01"), (DD, "10.01")):
        terms = trend_cd.terms_for(trend_cd.profile_of(key), D(10_000)).model_dump()
        with pytest.raises(ValidationError):
            MandateTerms.model_validate(terms | {"risk_pct": D(pct)})


def test_governor_and_edge_sizing_are_off_by_name() -> None:
    for key in (C, DD):
        assert flags.ADAPTIVE_RISK[key] is flags.Mode.OFF
        assert flags.GOVERNOR[key] is flags.Mode.OFF
        assert flags.adaptive_risk(key) is flags.Mode.OFF
        assert flags.governor(key) is flags.Mode.OFF


def test_their_names_and_records() -> None:
    assert controls.EXNESS_NAMES[C] == "Robot C (Exness demo 4)"
    assert controls.EXNESS_NAMES[DD] == "Robot D (Exness demo 5)"
    assert learning.RECORDS[C].robot == "Robot C" and learning.RECORDS[DD].robot == "Robot D"
    trend = learning.RECORDS[A]
    for key in (C, DD):  # Robot A's rule, so Robot A's tested record
        r = learning.RECORDS[key]
        assert (r.p_win, r.break_even, r.where) == (trend.p_win, trend.break_even, trend.where)


def test_the_research_auto_trader_never_runs_their_rules() -> None:
    assert C not in catalog.BY_KEY and DD not in catalog.BY_KEY


def test_any_other_rule_has_no_profile() -> None:
    for key in (A, B, "gold_reading", "turtle_20_10"):
        with pytest.raises(ConflictError):
            trend_cd.profile_of(key)


# --- what START grants ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("p", "money", "per_trade", "daily"),
    [
        (ROBOT_C, "10000", "200", "600.00"),
        (ROBOT_C, "5000", "200", "300.00"),
        (ROBOT_C, "9876.54", "200", "592.59"),
        (ROBOT_C, "20000", "200", "1200.00"),  # grown past START: its cap, its share a day
        (ROBOT_D, "10000", "1000", "3000.00"),
        (ROBOT_D, "5000", "1000", "1500.00"),
    ],
)
def test_the_terms_its_start_grants(
    p: trend_cd.RobotProfile, money: str, per_trade: str, daily: str
) -> None:
    t = trend_cd.terms_for(p, D(money))
    assert t.account_alias == p.alias and t.strategy_key == p.key
    assert t.instruments == ("CFD:XAU/USD@EXNESS",)
    assert (t.max_loss_per_trade, t.daily_loss_limit) == (D(per_trade), D(daily))
    assert (t.capital, t.total_loss_limit, t.risk_pct) == (D(money), D(money), p.risk_pct)
    assert (t.max_open_positions, t.days, t.mode, t.timeframe) == (1, 3650, "AUTO", "1h")
    assert not t.auto_renew


def test_start_money_holds_one_full_losing_trade_and_has_no_10000_ceiling() -> None:
    """Its START money is its demo's whole balance (its grant refuses any other), so a balance
    grown past 10,000 still starts; less than one full losing trade never does, nor more than
    any mandate may manage (a clear refusal, not a validation error)."""
    for p, too_little in ((ROBOT_C, "199.99"), (ROBOT_D, "999.99")):
        for money in ("0", "-1", too_little):
            with pytest.raises(ConflictError, match="too little"):
                trend_cd.terms_for(p, D(money))
        with pytest.raises(ConflictError, match="more than an auto-trader may manage"):
            trend_cd.terms_for(p, D("1000000.01"))
        assert trend_cd.terms_for(p, D(1_000_000)).capital == D(1_000_000)
        assert trend_cd.terms_for(p, p.loss_cap).capital == p.loss_cap
        big = trend_cd.terms_for(p, D("25000.50"))
        assert big.max_loss_per_trade == p.loss_cap
        day = {ROBOT_C.key: D("1500.03"), ROBOT_D.key: D(5000)}[p.key]  # 30 %: at most 5,000
        assert big.daily_loss_limit == day


def test_the_stored_daily_term_is_never_a_third_stop_and_the_total_never_acts_first() -> None:
    for p in (ROBOT_C, ROBOT_D):
        m = _mandate(trend_cd.terms_for(p, D(10_000)))
        assert m.daily_cap is None
        # a day lost past the stored term: the % (R08, its own step) judges, not the term
        assert entry_refusal(m, Usage(0, 0, -m.daily_loss_limit * 3), m.max_loss_per_trade) is None
        # the mandate's total stop never applies to them, from ANY START balance it accepts (the
        # reviews: D started below 5,000, e.g. again after its own 80 % stop, was ended by it
        # first): even with all but a cent of its money lost, only its own stop for good ends it
        starts = {
            ROBOT_C.key: ("200", "300", "399.99", "400", "9500", "10000", "20000.37"),
            ROBOT_D.key: ("1000", "2000", "3000", "4999.99", "5000", "10000", "20000.37"),
        }
        for start in starts[p.key]:
            ms = _mandate(trend_cd.terms_for(p, D(start)))
            assert not ms.total_stops
            for lost in (D(start) * p.stop_pct / 100, D(start) - D("0.01")):
                u = Usage(0, 0, D(0), D(0), -lost.quantize(D("0.01")))
                assert entry_refusal(ms, u, ms.max_loss_per_trade) is None, (p.key, start, lost)
        # the loss a trade and one trade at a time still bind
        assert "exceeds" in str(entry_refusal(m, Usage(0, 0, D(0)), m.max_loss_per_trade + 1))
        assert "at most 1" in str(entry_refusal(m, Usage(0, 1, D(0)), D(1)))
    # Robot A keeps its 100 USD day and its total stop
    a = _mandate(trend_cd.terms_for(ROBOT_C, D(10_000)).model_copy(update={"strategy_key": A}))
    assert a.total_stops
    assert "reached the 100.00 limit" in str(entry_refusal(a, Usage(0, 0, D(-100)), D(1)))
    total = entry_refusal(a, Usage(0, 0, D(0), D(0), D("-9800.01")), a.max_loss_per_trade)
    assert "would take the total loss past your limit of 10,000.00" in str(total)


async def test_the_total_stop_never_ends_robot_c_or_d(monkeypatch: pytest.MonkeyPatch) -> None:
    """``stop_due`` (the worker's stop for good by the total loss limit) passes Robots C and D
    by, however much they lost, and still ends Robot A's mandate (the reviews of S151c)."""
    c = _mandate(trend_cd.terms_for(ROBOT_C, D(1_000)))
    d = _mandate(trend_cd.terms_for(ROBOT_D, D(1_000)))
    a = _mandate(trend_cd.terms_for(ROBOT_C, D(1_000)).model_copy(update={"strategy_key": A}))
    ended: list[str] = []

    async def active(_conn: object, _now: object) -> list[Mandate]:
        return [c, d, a]

    async def used(_conn: object, m: Mandate, _now: object) -> Usage:
        return Usage(0, 0, D(0), D(0), -(m.capital or D(0)) + D("0.01"))  # all but a cent lost

    async def nothing(*_a: object, **_k: object) -> D:
        return D(0)

    async def end(_conn: object, *, mandate_id: uuid.UUID, **_k: object) -> bool:
        ended.append(next(m.strategy_key for m in (c, d, a) if m.id == mandate_id))
        return True

    monkeypatch.setattr(mandates, "active_mandates", active)
    monkeypatch.setattr(mandates, "usage", used)
    monkeypatch.setattr(mandates, "swap_reserve", nothing)
    monkeypatch.setattr(mandates, "end", end)
    assert await mandates.stop_due(object(), NOW) == 1  # type: ignore[arg-type]
    assert ended == [A]


# --- the account's own limits and Robot D's lock --------------------------------------------


def test_their_demo_accounts_own_limits() -> None:
    c, d = trend_cd.account_limits(ROBOT_C, NOW), trend_cd.account_limits(ROBOT_D, NOW)
    assert c.model_dump() == {
        "account": "exness-demo-4",
        "max_drawdown_pct": D(50),
        "max_open_risk_pct": D(3),
        "max_order_notional": D(100_000),
        "max_position_notional": D(100_000),
        "max_gross_exposure": D(100_000),
        "margin_leverage": D(50),
        "drawdown_from": NOW,
        "max_daily_loss_pct": D(6),
    }
    assert d.model_dump() == {
        "account": "exness-demo-5",
        "max_drawdown_pct": D(80),
        "max_open_risk_pct": D(15),
        "max_order_notional": D(500_000),
        "max_position_notional": D(500_000),
        "max_gross_exposure": D(500_000),
        "margin_leverage": D(100),
        "drawdown_from": NOW,
        "max_daily_loss_pct": D(30),
    }
    p = DEFAULT_POLICY.model_copy(update={"account_limits": (c, d)})
    assert len(policy_hash(p)) == 64
    assert p.for_account("exness-demo-5", "SANDBOX").max_order_notional == 500_000
    for kind in ("LIVE", "PAPER"):  # never real money, never paper: the policy's own
        assert p.for_account("exness-demo-5", kind) == p
        assert p.daily_loss_limit("exness-demo-5", kind, D(10_000)) == p.max_daily_loss


@pytest.mark.parametrize(
    "alias", ["exness-demo", "exness-demo-1", "exness-demo-2", "exness-demo-4", "hfm-demo-2"]
)
@pytest.mark.parametrize(
    "too_much",
    [
        {"max_drawdown_pct": "60.01"},
        {"max_order_notional": "100000.01"},
        {"max_position_notional": "100000.01"},
        {"max_gross_exposure": "100000.01"},
        {"max_daily_loss_pct": "6.01"},
    ],
)
def test_only_robot_ds_demo_may_go_past_the_demo_limits(
    alias: str, too_much: dict[str, str]
) -> None:
    base = {"account": alias, "max_drawdown_pct": "50", "max_open_risk_pct": "20"}
    AccountLimits.model_validate(
        base
        | {
            "max_drawdown_pct": "60",
            "max_order_notional": "100000",
            "max_position_notional": "100000",
            "max_gross_exposure": "100000",
            "max_daily_loss_pct": "6",
        }
    )
    with pytest.raises(ValidationError, match="only Robot D's own demo"):
        AccountLimits.model_validate(base | too_much)
    # and a whole policy carrying such a row is refused (a stored one would fail closed)
    with pytest.raises(ValidationError):
        RiskPolicyParams.model_validate(
            {**DEFAULT_POLICY.model_dump(), "account_limits": [base | too_much]}
        )


def test_robot_ds_demo_takes_its_ceilings_and_no_more() -> None:
    d = {"account": "exness-demo-5", "max_drawdown_pct": "80", "max_open_risk_pct": "15"}
    AccountLimits.model_validate(
        d
        | {
            "max_order_notional": "500000",
            "max_position_notional": "500000",
            "max_gross_exposure": "500000",
            "margin_leverage": "100",
            "max_daily_loss_pct": "30",
        }
    )
    for too_much in ({"max_drawdown_pct": "80.01"}, {"max_order_notional": "500000.01"}):
        with pytest.raises(ValidationError):
            AccountLimits.model_validate(d | too_much)


# --- size --------------------------------------------------------------------------------------


def test_the_worked_examples_at_10000() -> None:
    assert _size(ROBOT_C, "10000.00") == Size(D(13), D("200.00"), D("188.50"), D("53303.900"))
    assert _size(ROBOT_D, "10000.00") == Size(D(68), D("1000.00"), D("986.00"), D("278820.400"))


def test_rounded_down_never_up() -> None:
    assert _size(ROBOT_D, "9850.00") == Size(D(67), D("985.00"), D("971.50"), D("274720.100"))
    c = _size(ROBOT_C, "9876.54")
    assert isinstance(c, Size) and (c.ounces, c.budget) == (D(13), D("197.53"))


def test_capped_by_its_demos_gold_and_its_margin() -> None:
    small = {"per_unit": D("4.000")}
    c, d = _size(ROBOT_C, "10000", **small), _size(ROBOT_D, "10000", **small)
    assert isinstance(c, Size) and (c.ounces, c.notional) == (D(24), D("98407.200"))
    assert isinstance(d, Size) and (d.ounces, d.notional) == (D(121), D("496136.300"))
    margin = _size(ROBOT_D, "2500.00", **small)  # 100 x 2,500 of gold at most
    assert isinstance(margin, Size) and (margin.ounces, margin.notional) == (D(60), D("246018.000"))


def test_capped_by_the_mandates_money_left() -> None:
    capped = _size(ROBOT_D, "10000", money_cap=D(500_000), open_value=D(300_000))
    assert isinstance(capped, Size) and capped.ounces == 48  # 200,000 / 4,100.30


def test_a_wait_when_one_step_is_too_big() -> None:
    assert isinstance(_size(ROBOT_C, "10000", per_unit=D("200.000")), Size)
    assert "WAIT" in str(_size(ROBOT_C, "10000", per_unit=D("200.010")))
    assert isinstance(_size(ROBOT_D, "10000", per_unit=D("1000.000")), Size)
    assert "WAIT" in str(_size(ROBOT_D, "10000", per_unit=D("1000.010")))
    # Robot A would send one step here (rounded up); Robot C never risks past its 2 %
    wait = _size(ROBOT_C, "5000.01", per_unit=D("150"))
    assert isinstance(wait, str) and wait.startswith("WAIT — Robot C's smallest trade (1 oz)")
    assert "its 2 % of 5,000.01 (100.00)" in wait
    # its demo's smallest trade above one step
    tiny = {"step": D("0.01"), "minimum": D("0.1")}
    assert isinstance(_size(ROBOT_C, "10000", per_unit=D("1000"), **tiny), Size)
    assert "WAIT" in str(_size(ROBOT_C, "10000", per_unit=D("2500"), **tiny))


def test_a_wait_when_its_balance_or_the_price_is_unknown() -> None:
    assert _size(ROBOT_C, None) == (
        "WAIT — its balance is not known now (a price or a booking is missing)"
    )
    for kw in ({"limit": D(0)}, {"per_unit": D(0)}, {"step": D(0)}):
        assert "WAIT — nothing to size from" in str(_size(ROBOT_D, "10000", **kw))
    assert "WAIT — nothing to size from" in str(_size(ROBOT_D, "0"))


def test_its_budget_is_in_whole_cents_and_odd_figures_wait() -> None:
    s = _size(ROBOT_C, "10000", max_loss=D("150.009"), per_unit=D("15.0009"))
    assert isinstance(s, Size) and s.budget == D("150.00") and s.ounces == 9
    assert s.risk == D("135.01") <= s.budget
    nan = "WAIT — a figure to size from is not a number"
    assert _size(ROBOT_D, "NaN") == nan
    for bad in ({"per_unit": D("Infinity")}, {"money_cap": D("NaN")}):
        assert _size(ROBOT_D, "10000", **bad) == nan


def test_never_past_its_mandates_loss_a_trade() -> None:
    s = _size(ROBOT_C, "10000", max_loss=D("150.00"))
    assert isinstance(s, Size) and s.budget == D("150.00") and s.ounces == 10


@pytest.mark.parametrize("p", [ROBOT_C, ROBOT_D])
def test_its_loss_is_never_above_its_share_on_a_grid(p: trend_cd.RobotProfile) -> None:
    for base in ("1234.56", "9999.99", "10000", "12345.67", "777"):
        for per in ("0.731", "3.333", "14.5", "27.019", "99.999"):
            for step in ("1", "0.1", "0.01"):
                s = _size(p, base, per_unit=D(per), step=D(step))
                if isinstance(s, Size):
                    assert s.risk <= s.budget <= D(base) * p.risk_pct / 100
                    assert s.risk <= p.loss_cap
                    assert (s.ounces / D(step)) % 1 == 0
                    assert s.notional <= p.notional and s.notional <= p.leverage * D(base)


# --- the daily stop -----------------------------------------------------------------------------


def test_the_daily_stop_is_its_share_of_the_balance_at_midnight() -> None:
    assert trend_cd.day_limit(ROBOT_C, D("10000")) == D("600.00")
    assert trend_cd.day_limit(ROBOT_C, D("9999.99")) == D("599.99")
    assert trend_cd.day_limit(ROBOT_D, D("10000")) == D("3000.00")
    assert trend_cd.day_limit(ROBOT_D, D("12345.67")) == D("3703.70")
    assert trend_cd.day_limit(ROBOT_C, D("-5")) == 0
    assert trend_cd.day_limit(ROBOT_C, None) is None


@pytest.mark.parametrize("p", [ROBOT_C, ROBOT_D])
def test_the_robot_and_r08_agree_to_the_cent(p: trend_cd.RobotProfile) -> None:
    """The robot's own daily stop and R08 take the same day's start (equity less today's
    results) and the same rounding, with a BUY open (its cash far below its balance), a SELL
    open, after a gain and after a loss."""
    pol = DEFAULT_POLICY.model_copy(update={"account_limits": (trend_cd.account_limits(p, NOW),)})
    for equity, realized, unrealized in (
        ("10000", "0", "0"),
        ("10150.25", "200", "-49.75"),  # a gain first, a BUY open and losing
        ("9400", "-500", "-100"),
        ("8765.43", "-1234.57", "0"),
        ("7000", "-3000", "0"),  # D at its 30 % to the cent (the review: D never failed here)
        ("7000.01", "-2999.99", "0"),
        ("7100", "-2800", "-100"),  # a trade open: R08 and its own stop count it alike
    ):
        state = account(
            alias=p.alias,
            kind="SANDBOX",
            equity=D(equity),
            realized_pnl_today=D(realized),
            unrealized_pnl=D(unrealized),
            cash_available=D("-43303.90"),  # a BUY booked as fully paid: never the start
        )
        start = state.day_start_balance
        assert start == D(equity) - D(realized) - D(unrealized)
        own = trend_cd.day_limit(p, start)
        assert own == pol.daily_loss_limit(p.alias, "SANDBOX", start)
        assert own is not None
        lost = start - D(equity)
        verdict = checks.loss_limits(state, pol.for_account(p.alias, "SANDBOX")).status
        assert (verdict is Status.FAIL) == (lost >= own)


@pytest.mark.parametrize(
    ("p", "start", "equity", "risk", "verdict"),
    [
        (ROBOT_C, "10000", "9600", "196", None),
        (ROBOT_C, "10000", "9596", "196", None),  # 404 + 196 = 600: at the limit, not past it
        (ROBOT_C, "10000", "9595", "196", "would take today past"),
        (ROBOT_C, "10000", "9400", "1", "stopped for today"),
        (ROBOT_C, "10000", "10450", "200", None),  # a day that gained: nothing lost
        # D on 10,000: after two full losses (1,900) a third (810) fits; after three (2,710) a
        # fourth (729) would end the day at 34.4 %: it waits, so the day never passes 30 %
        (ROBOT_D, "10000", "8100", "810", None),
        (ROBOT_D, "10000", "7290", "729", "would take today past"),
        (ROBOT_D, "10000", "7000", "1", "stopped for today"),
        (ROBOT_D, None, "7000", "1", "not known now"),
        (ROBOT_D, "10000", None, "1", "not known now"),
    ],
)
def test_one_more_full_loss_never_passes_its_daily_limit(
    p: trend_cd.RobotProfile, start: str | None, equity: str | None, risk: str, verdict: str | None
) -> None:
    got = trend_cd.day_room(
        p, None if start is None else D(start), None if equity is None else D(equity), D(risk)
    )
    if verdict is None:
        assert got is None
    else:
        assert got is not None and got.startswith("WAIT — ") and verdict in got


def test_robot_as_day_steps_never_judge_c_and_d_by_the_fixed_term() -> None:
    """Robots A's and B's own daily steps judge by the mandate's fixed term; for C and D that
    term is a record of START only (the reviews of S151c): ``day_room`` refuses their entries
    (fail closed), and ``day_stop`` says nothing (the morning report and the board read it: it
    must not show them stopped every day, nor stopped by the fixed term after a big loss)."""
    for p in (ROBOT_C, ROBOT_D):
        m = _mandate(trend_cd.terms_for(p, D(10_000)))
        nothing = Results(D(0), D(0), D(0), D(0), 0)
        lost = Results(-m.daily_loss_limit * 2, D(0), D(0), D(0), 0)
        assert controls.day_stop(m, Controls(m.id), nothing) is None
        assert controls.day_stop(m, Controls(m.id), lost) is None
        assert controls.day_room(m, nothing, D(1)) == controls.SHARE_DAY
    a = _mandate(trend_cd.terms_for(ROBOT_C, D(10_000)).model_copy(update={"strategy_key": A}))
    assert controls.day_room(a, Results(D(0), D(0), D(0), D(0), 0), D(1)) is None


def test_the_day_start_balance_is_unknown_while_a_part_is() -> None:
    for missing in ("equity", "realized_pnl_today", "unrealized_pnl"):
        assert account(**{missing: None}).day_start_balance is None


# --- the stop for good ------------------------------------------------------------------------


def test_the_stop_for_good_at_50_and_80_below_the_best() -> None:
    best = D("10000")
    assert trend_cd.breaker(ROBOT_C, BelowBest(D("5000.01"), best)) is None
    stop = trend_cd.breaker(ROBOT_C, BelowBest(D("5000"), best))
    assert stop == (
        "its demo's equity 5,000.00 is 50.00 % below its best since START (10,000.00): Robot C "
        "stops for good 50 % below its best; an open trade keeps the stop-loss and target its "
        "broker holds; it does not start again by itself"
    )
    assert trend_cd.breaker(ROBOT_D, BelowBest(D("2000.01"), best)) is None
    d = trend_cd.breaker(ROBOT_D, BelowBest(D("2000"), best))
    assert d is not None and "Robot D stops for good 80 % below its best" in d
