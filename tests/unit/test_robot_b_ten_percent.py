"""S134, the owner's choice of 2026-12-04 ("take 10 % of the balance for each trade"): Robot B
on its own Exness demo risks 10 % of its balance at each trade, never more than 10 % of the
money its START granted (at most 100 USD); its run's other limits follow from it; every other
rule, and a Robot B run granted before (2 USD a trade), is sized as before."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal

import pytest

from cosmic.core.errors import ConflictError
from cosmic.gold import hfm_demo, probability
from cosmic.trading import mandates

D = Decimal
NOW = datetime(2026, 12, 4, 15, 0, tzinfo=UTC)
GOLD = "CFD:XAU/USD@EXNESS"


def _mandate(capital: str, risk_pct: str, max_loss: str, rule: str = mandates.GOLD_M1) -> object:
    return mandates.Mandate(
        id=uuid.uuid4(),
        account_id=uuid.uuid4(),
        strategy_key=rule,
        timeframe="1h",
        instruments=(GOLD,),
        max_loss_per_trade=D(max_loss),
        max_trades_per_day=5,
        max_open_positions=2,
        daily_loss_limit=D(max_loss) * 3,
        status="ACTIVE",
        granted_by=uuid.uuid4(),
        granted_at=NOW,
        expires_at=NOW + timedelta(days=3650),
        ended_at=None,
        end_reason=None,
        capital=D(capital),
        risk_pct=D(risk_pct),
    )


def _ounces(budget: Decimal) -> Decimal:
    """Whole ounces of Exness gold (bid 3728.34, ask 3728.48 on 2026-12-04) whose loss at Robot
    B's stop stays within ``budget``."""
    lv = probability.levels(probability.MODEL, "BUY", D("3728.34"), D("3728.48"), D("0.01"))
    assert not isinstance(lv, str)
    assert lv.limit - lv.stop == D("2.00")  # 1.90 stop + 0.10 entry allowance, an ounce
    qty, _ = hfm_demo.size(budget, D(10), D(100), lv.limit, lv.stop, D(0), D(1))
    return qty


def test_robot_bs_start_grants_10_percent_of_the_balance_its_demo_holds() -> None:
    full = hfm_demo.robot_b_terms("exness-demo-1", GOLD)
    assert (full.capital, full.risk_pct, full.max_loss_per_trade) == (D(100), D(10), D(10))
    # its day is 30 USD, its rule's own (the owner's decision of 2026-12-14)
    assert (full.daily_loss_limit, full.total_limit, full.max_open_positions) == (D(30), D(60), 2)
    now = hfm_demo.robot_b_terms("exness-demo-1", GOLD, D("98.11"))  # its balance today
    assert (now.max_loss_per_trade, now.daily_loss_limit, now.total_limit) == (
        D("9.81"),
        D(30),
        D("58.86"),
    )
    assert mandates.max_risk(mandates.GOLD_M1) == 10
    with pytest.raises(ConflictError, match=r"between 0\.1 % and 10 %"):
        mandates.terms_from_money(
            account_alias="exness-demo-1",
            money=D(100),
            care="NORMAL",
            mode="AUTO",
            instruments=(GOLD,),
            strategy_key=mandates.GOLD_M1,
            risk_pct=D(11),
        )


@pytest.mark.parametrize("left", ["49.99", "40", "12.50"])
def test_robot_b_starts_again_on_less_than_50_usd(left: str) -> None:
    """After its stop for good (60 % of 100 USD lost) its demo holds about 40 USD, and its 30 USD
    day was more than it could lose in all: every START was refused (Qodo's sixth review of
    PR #10). Its stored day term is then that stop, which comes first; the day the checks keep
    is its rule's own, 30 USD (tests/unit/test_robots_own_day.py)."""
    terms = hfm_demo.robot_b_terms("exness-demo-1", GOLD, D(left))
    total = (D(left) * D("0.6")).quantize(D("0.01"), ROUND_DOWN)
    assert terms.daily_loss_limit == terms.total_limit == total < D(30)
    assert terms.max_loss_per_trade == (D(left) / 10).quantize(D("0.01"), ROUND_DOWN)


def test_each_trade_risks_10_percent_of_the_balance_at_that_trade_never_more() -> None:
    m = _mandate("98.11", "10", "9.81")
    assert hfm_demo.of_balance(m)  # type: ignore[arg-type]
    for balance, budget, ounces in (
        ("98.11", "9.81", 4),  # today: 4 ounces, 8.00 at the stop
        ("90.11", "9.01", 4),  # after a loss of 8.00
        ("79.00", "7.90", 3),  # after more: the trade shrinks with the balance
        ("120.00", "9.81", 4),  # after wins: never more than its START's 10 %
        ("15.00", "1.50", 0),  # too small for one ounce at its stop: no trade
    ):
        got = hfm_demo.trade_budget(m, D(balance))  # type: ignore[arg-type]
        assert got == D(budget), balance
        assert _ounces(got) == ounces, balance


def test_a_run_granted_before_and_every_other_rule_are_sized_as_before() -> None:
    before = _mandate("100", "2", "2")  # Robot B's run since S125: 2 USD a trade
    robot_a = _mandate("100", "30", "30", mandates.GOLD_TREND_BUY)
    for m, cap in ((before, D(2)), (robot_a, D(30))):
        assert not hfm_demo.of_balance(m)  # type: ignore[arg-type]
        assert hfm_demo.trade_budget(m, D("98.11")) == cap  # type: ignore[arg-type]
    assert _ounces(D(2)) == 1


def test_robot_b_at_10_percent_may_hold_its_trades_on_margin_and_no_other_run_more() -> None:
    """Its run's own cap on what its open trades may be worth (the money times this), the same
    as its demo's own margin limit in the risk policy."""
    assert mandates.exposure((GOLD,), mandates.GOLD_M1, D(10)) == 500
    assert hfm_demo.ROBOT_B_LEVERAGE == mandates.M1_SHARE_EXPOSURE
    assert mandates.exposure((GOLD,), mandates.GOLD_M1, D(2)) == 50  # its run before
    assert mandates.exposure((GOLD,), mandates.GOLD_TREND_BUY, D(30)) == 50  # Robot A
    assert mandates.exposure((GOLD,)) == 10  # any other CFD rule
    m = _mandate("98.11", "10", "9.81")
    assert m.money_cap == D("49055.00")  # type: ignore[attr-defined]
    # two of its trades at once: 2 × 4 ounces at 3,728.48 is 29,827.84, within it
    assert 2 * 4 * D("3728.48") <= m.money_cap  # type: ignore[attr-defined,operator]
