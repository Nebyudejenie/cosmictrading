"""S151b: a demo account's own daily loss limit, a % of its balance at the day's start (Robots C
6 % and D 30 %, the owner's request of 2026-12-22), and the demo ceilings Robot D needs (the
owner's answer of 2026-12-22: stop for good 80 % below its best, up to 500,000 USD of gold an
order). Nothing of Robots A and B or the owner's demo changes by it."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from cosmic.gold import hfm_demo, trend_test
from cosmic.trading.policy import (
    ACCOUNT_LIMITS_ADDED_LATER,
    DEFAULT_POLICY,
    EXNESS_DRAWDOWN_PCT,
    MAX_ACCOUNT_DAILY_LOSS_PCT,
    MAX_ACCOUNT_DRAWDOWN_PCT,
    MAX_ACCOUNT_NOTIONAL,
    AccountLimits,
    RiskPolicyParams,
    exness_demo_changes,
    policy_hash,
)
from cosmic.trading.queries import loss_limit_rows
from cosmic.trading.risk import checks
from cosmic.trading.risk.checks import Status
from tests.risk_factory import account

D = Decimal
C_DEMO, D_DEMO = "exness-demo-4", "exness-demo-5"


def own(alias: str, pct: str | None, drawdown: str | None = None) -> AccountLimits:
    """S151c: Robot D's demo alone may stop 80 % below its best (the policy's lock); every other
    demo here at Robot C's 50."""
    return AccountLimits(
        account=alias,
        max_drawdown_pct=D(drawdown or ("80" if alias == D_DEMO else "50")),
        max_open_risk_pct=D(75),
        max_daily_loss_pct=None if pct is None else D(pct),
    )


def with_own(*rows: AccountLimits) -> RiskPolicyParams:
    return DEFAULT_POLICY.model_copy(update={"account_limits": rows})


def r08(p: RiskPolicyParams, alias: str, kind: str, lost: str, **kw: Any) -> checks.CheckResult:
    """R08 as the engine judges it (``policy.for_account``), for an account that began the day at
    10,000 and has lost ``lost`` since (realised), so its equity now is 10,000 - lost."""
    state = account(
        alias=alias,
        kind=kind,
        equity=D(10_000) - D(lost),
        high_water_mark=D(10_000),
        realized_pnl_today=-D(lost),
        unrealized_pnl=D(0),
        **kw,
    )
    return checks.loss_limits(state, p.for_account(alias, kind))


@pytest.mark.parametrize(
    ("alias", "pct", "under", "at"),
    [(C_DEMO, "6", "599.99", "600.00"), (D_DEMO, "30", "2999.99", "3000.00")],
)
def test_a_demos_own_percent_of_the_days_start_stops_new_trades(
    alias: str, pct: str, under: str, at: str
) -> None:
    p = with_own(own(alias, pct))
    assert r08(p, alias, "SANDBOX", under).status is Status.PASS
    stopped = r08(p, alias, "SANDBOX", at)
    assert stopped.status is Status.FAIL
    assert stopped.message == (
        f"daily loss {D(at):.2f} reached limit {D(at):.2f} ({pct} % of the day's start 10000.00)"
    )
    # with an open trade's loss counted as the policy's own limit counts it
    state = account(
        alias=alias,
        kind="SANDBOX",
        equity=D(10_000) - D(at),
        high_water_mark=D(10_000),
        realized_pnl_today=D(0),
        unrealized_pnl=-D(at),
    )
    assert checks.loss_limits(state, p.for_account(alias, "SANDBOX")).status is Status.FAIL


def test_the_days_start_is_the_balance_at_midnight_also_after_a_gain() -> None:
    """The owner's answer of 2026-12-22: a % of the balance at 00:00 UTC. A day that gained first
    does not raise the limit: 10,000 at midnight, +200 closed and an open trade's +100, then that
    trade falls to -800: the day has lost 600, its limit still 6 % of 10,000."""

    def c(realized: str, unrealized: str) -> checks.CheckResult:
        state = account(
            alias=C_DEMO,
            kind="SANDBOX",
            equity=D(10_000) + D(realized) + D(unrealized),
            high_water_mark=D(10_300),
            realized_pnl_today=D(realized),
            unrealized_pnl=D(unrealized),
        )
        return checks.loss_limits(state, with_own(own(C_DEMO, "6")).for_account(C_DEMO, "SANDBOX"))

    assert c("200", "100").status is Status.PASS
    assert c("200", "-799.99").status is Status.PASS
    stopped = c("200", "-800")
    assert stopped.status is Status.FAIL
    assert stopped.message.endswith("reached limit 600.00 (6 % of the day's start 10000.00)")


def test_unset_it_is_the_policys_amount_as_before() -> None:
    """An account's own limits without the % (Robots A and B, the owner's demo): R08 keeps the
    policy's 100 USD and its words, byte for byte."""
    p = with_own(own(C_DEMO, None))
    assert p.max_daily_loss == 100
    assert r08(p, C_DEMO, "SANDBOX", "99.99").status is Status.PASS
    stopped = r08(p, C_DEMO, "SANDBOX", "100")
    assert (stopped.status, stopped.message) == (Status.FAIL, "daily loss 100.00 reached limit 100")
    assert r08(DEFAULT_POLICY, "paper-main", "PAPER", "100").message == (
        "daily loss 100.00 reached limit 100"
    )


@pytest.mark.parametrize(
    ("alias", "kind"),
    [(D_DEMO, "LIVE"), (D_DEMO, "PAPER"), ("exness-demo-1", "SANDBOX"), ("hfm-real", "LIVE")],
)
def test_never_on_real_money_a_paper_account_or_another_demo(alias: str, kind: str) -> None:
    """Only the listed demo account: the same name on a real or paper account, or another demo,
    keeps the policy's 100 USD (by the code's ACCOUNT_LIMIT_KINDS, never by a policy)."""
    p = with_own(own(D_DEMO, "30"))
    assert p.daily_loss_limit(alias, kind, D(10_000)) == 100
    assert r08(p, alias, kind, "100").status is Status.FAIL
    assert r08(p, alias, kind, "99.99").status is Status.PASS


def test_the_limit_is_in_cents_rounded_down_and_nothing_once_the_day_began_at_nothing() -> None:
    p = with_own(own(C_DEMO, "6"))
    assert p.daily_loss_limit(C_DEMO, "SANDBOX", D("123.45")) == D("7.40")  # 7.407 -> 7.40
    assert p.daily_loss_limit(C_DEMO, "SANDBOX", D("0")) == 0
    assert p.daily_loss_limit(C_DEMO, "SANDBOX", D("-5")) == 0
    assert p.daily_loss_limit(C_DEMO, "SANDBOX", None) is None
    # a demo that began the day at nothing or less takes no new trade
    blown = account(
        alias=C_DEMO,
        kind="SANDBOX",
        equity=D(0),
        high_water_mark=D(10_000),
        realized_pnl_today=D(0),
        unrealized_pnl=D(0),
    )
    assert checks.loss_limits(blown, p.for_account(C_DEMO, "SANDBOX")).status is Status.FAIL


def test_the_ceilings_robot_d_needs_and_no_more() -> None:
    assert (MAX_ACCOUNT_DRAWDOWN_PCT, MAX_ACCOUNT_NOTIONAL, MAX_ACCOUNT_DAILY_LOSS_PCT) == (
        80,
        500_000,
        30,
    )
    base: dict[str, Any] = {"account": D_DEMO, "max_drawdown_pct": "80", "max_open_risk_pct": "75"}
    AccountLimits.model_validate(
        base
        | {
            "max_order_notional": "500000",
            "max_position_notional": "500000",
            "max_gross_exposure": "500000",
            "max_daily_loss_pct": "30",
        }
    )
    for too_much in (
        {"max_drawdown_pct": "80.01"},
        {"max_order_notional": "500000.01"},
        {"max_position_notional": "500000.01"},
        {"max_gross_exposure": "500000.01"},
        {"max_daily_loss_pct": "30.01"},
        {"max_daily_loss_pct": "0"},
        {"max_daily_loss_pct": "-1"},
    ):
        with pytest.raises(ValueError):
            AccountLimits.model_validate(base | too_much)


def test_stored_policies_keep_their_hash_and_the_percent_is_hashed_once_set() -> None:
    """Added after policies were stored: left out of the hash while unset, so production's
    stored versions still pass active_policy's integrity check (which fails closed)."""
    assert "max_daily_loss_pct" in ACCOUNT_LIMITS_ADDED_LATER
    stored = {"account": "exness-demo-1", "max_drawdown_pct": "60", "max_open_risk_pct": "20"}
    p = RiskPolicyParams.model_validate({**DEFAULT_POLICY.model_dump(), "account_limits": [stored]})
    assert policy_hash(p) == policy_hash(
        RiskPolicyParams.model_validate(
            {
                **DEFAULT_POLICY.model_dump(),
                "account_limits": [stored | {"max_daily_loss_pct": None}],
            }
        )
    )
    assert policy_hash(p) != policy_hash(
        RiskPolicyParams.model_validate(
            {
                **DEFAULT_POLICY.model_dump(),
                "account_limits": [stored | {"max_daily_loss_pct": "6"}],
            }
        )
    )


# The hashes of these policies at a398a58, before S151b (computed there, 2026-12-25): Robot B's
# and Robot A's own limits (learning run and not) and the owner's Exness demo's PDF plan.
ROBOTS_BEFORE = "18b43d65dd500bfa311aeb7d23072aeea3e748b0f4171187f89a1955b55d4b94"
EXNESS_BEFORE = "7793953041c2eec55234e16f835ffff1a217fc13ed7a886267e043f55ee79ac5"


def test_robots_a_and_b_and_the_owners_demo_keep_their_limits_exactly() -> None:
    """The constants that copied the old ceilings now have their own numbers, so raising the
    ceilings for Robot D raises nothing of A, B or the owner's demo."""
    assert (hfm_demo.ROBOT_B_DRAWDOWN_PCT, EXNESS_DRAWDOWN_PCT) == (60, 60)
    assert trend_test.LEARNING_NOTIONAL == 100_000
    since = datetime(2026, 12, 21, 13, 39, tzinfo=UTC)
    rows = (
        hfm_demo.robot_b_limits("exness-demo-1"),
        trend_test.account_limits("exness-demo-2", learning=True, since=since),
        trend_test.account_limits("hfm-demo-2"),
    )
    assert all(r.max_daily_loss_pct is None for r in rows)
    p = DEFAULT_POLICY.model_copy(
        update={"account_limits": tuple(sorted(rows, key=lambda x: x.account))}
    )
    assert policy_hash(p) == ROBOTS_BEFORE
    ex = RiskPolicyParams.model_validate(
        {**DEFAULT_POLICY.model_dump(), **exness_demo_changes(DEFAULT_POLICY, "exness-demo")}
    )
    assert policy_hash(ex) == EXNESS_BEFORE
    assert ex.daily_loss_limit("exness-demo", "SANDBOX", D(10_000)) == ex.max_daily_loss


def test_the_portfolio_page_shows_the_limit_the_check_uses() -> None:
    """The portfolio page's limits (queries.loss_limit_rows) judge as R08 does: a demo with its
    own 30 % shows 3,000.00 USD on a day that began at 10,000; the policy's 100 otherwise."""
    p = with_own(own(D_DEMO, "30"))
    lost = account(
        alias=D_DEMO,
        kind="SANDBOX",
        equity=D(9_000),
        high_water_mark=D(10_000),
        realized_pnl_today=D(-600),
        unrealized_pnl=D(-400),
    )
    rows = loss_limit_rows(p, D_DEMO, "SANDBOX", "USD", lost, D(10))
    assert rows[0] == {"name": "Daily loss", "value": 1000, "limit": D("3000.00"), "unit": "USD"}
    assert rows[1]["limit"] == 80
    assert loss_limit_rows(p, D_DEMO, "LIVE", "USD", lost, D(10))[0]["limit"] == 100
    unknown = account(alias=D_DEMO, kind="SANDBOX", unrealized_pnl=None)
    assert loss_limit_rows(p, D_DEMO, "SANDBOX", "USD", unknown, None)[0]["limit"] is None
