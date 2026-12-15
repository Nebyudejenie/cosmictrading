from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from cosmic.core.labels import DataLabel
from cosmic.gold.hfm_demo import robot_b_limits
from cosmic.trading.modes import Mode
from cosmic.trading.policy import BlackoutWindow, VenueFee, VenueMargin
from cosmic.trading.risk import checks
from cosmic.trading.risk.checks import Status
from cosmic.trading.risk.context import (
    Effect,
    LiveActivationState,
    OpenOrderState,
    PositionState,
    Stage,
)
from cosmic.trading.risk.engine import evaluate
from tests.risk_factory import (
    KEY,
    NOW,
    POLICY,
    account,
    authorization,
    context,
    held,
    instrument,
    market,
    open_order,
    request,
)

D = Decimal


def status_of(code: str, decision: object) -> Status:
    return next(r.status for r in decision.results if r.code == code)  # type: ignore[attr-defined]


def test_baseline_passes_all_checks() -> None:
    d = evaluate(context(), POLICY)
    assert d.passed, d.plain_summary()
    assert [r.code for r in d.results] == [f"R{i:02d}" for i in (*range(1, 17), 18, 19, 20)]
    sub = evaluate(context(Stage.PRE_SUBMISSION), POLICY)
    assert sub.passed, sub.plain_summary()


@pytest.mark.parametrize(
    ("mode", "ok"),
    [
        (Mode.RESEARCH_ONLY, False),
        (Mode.PAPER_TRADING, True),
        (Mode.PROTECTION_ONLY, False),
        (Mode.EMERGENCY_STOP, False),
        (Mode.APPROVAL_REQUIRED, True),
    ],
)
def test_r01_mode_for_paper_account(mode: Mode, ok: bool) -> None:
    assert evaluate(context(mode=mode), POLICY).passed is ok


def test_r01_live_account_never_in_paper_or_research() -> None:  # AT-01, AT-02
    for mode in (Mode.RESEARCH_ONLY, Mode.PAPER_TRADING):
        d = evaluate(context(mode=mode, account=account(kind="LIVE")), POLICY)
        assert status_of("R01", d) is Status.FAIL


SCENARIOS: list[tuple[str, dict[str, object], str, Status]] = [
    ("disabled account", {"account": account(status="DISABLED")}, "R02", Status.FAIL),
    ("alias mismatch", {"request": request(account_alias="other")}, "R02", Status.FAIL),
    (
        "reconciliation required",
        {"account": account(reconciliation_status="REQUIRED")},
        "R03",
        Status.FAIL,
    ),
    (
        "reconciliation stale",
        {"account": account(last_reconciled_at=NOW - timedelta(hours=2))},
        "R03",
        Status.UNKNOWN,
    ),
    ("unknown orders", {"account": account(unknown_orders=1)}, "R03", Status.FAIL),
    ("cash unknown", {"account": account(cash_available=None)}, "R03", Status.UNKNOWN),
    (
        "not allowlisted",
        {
            "instrument": instrument(canonical_key="SPOT:DOGE/USD@COINBASE"),
            "request": request(instrument_key="SPOT:DOGE/USD@COINBASE"),
        },
        "R04",
        Status.FAIL,
    ),
    ("reference-only", {"instrument": instrument(tradable=False)}, "R04", Status.FAIL),
    ("market order", {"request": request(order_type="MARKET")}, "R04", Status.FAIL),
    ("short sale", {"request": request(side="SELL", effect=Effect.OPEN)}, "R04", Status.FAIL),
    ("notional too big", {"request": request(quantity=D("0.01"))}, "R05", Status.FAIL),
    ("position cap", {"account": account(positions=held("0.009"))}, "R06", Status.FAIL),
    (
        "concentration",
        {"account": account(equity=D("500"), high_water_mark=D("500"))},
        "R06",
        Status.FAIL,
    ),
    ("equity unknown", {"account": account(equity=None)}, "R06", Status.UNKNOWN),
    ("insufficient cash", {"account": account(cash_available=D("100"))}, "R07", Status.FAIL),
    (
        "no mark for holding",
        {"account": account(positions=held("0.001", mark=None))},
        "R07",
        Status.UNKNOWN,
    ),
    (
        "daily loss",
        {"account": account(realized_pnl_today=D("-80"), unrealized_pnl=D("-25"))},
        "R08",
        Status.FAIL,
    ),
    (
        "drawdown",
        {"account": account(equity=D("9000"), high_water_mark=D("10000"))},
        "R08",
        Status.FAIL,
    ),
    ("loss streak", {"account": account(loss_streak=4)}, "R08", Status.FAIL),
    ("pnl unknown", {"account": account(unrealized_pnl=None)}, "R08", Status.UNKNOWN),
    ("stale quote", {"market": market(quote_label=DataLabel.STALE)}, "R09", Status.FAIL),
    ("unknown quote", {"market": market(quote_label=DataLabel.UNKNOWN)}, "R09", Status.FAIL),
    (
        "old quote within label",
        {"market": market(quote_ts=NOW - timedelta(seconds=300))},
        "R09",
        Status.FAIL,
    ),
    ("halted", {"instrument": instrument(status="HALTED")}, "R10", Status.FAIL),
    ("venue degraded", {"market": market(venue_status="DEGRADED")}, "R10", Status.FAIL),
    (
        "venue status stale",
        {"market": market(venue_status_label=DataLabel.STALE)},
        "R10",
        Status.UNKNOWN,
    ),
    ("wide spread", {"market": market(bid=D("82700"), ask=D("83000"))}, "R10", Status.FAIL),
    ("price outside band", {"market": market(bid=D("84000"), ask=D("84001"))}, "R10", Status.FAIL),
    ("venues disagree", {"market": market(deviation_bps=D("80"))}, "R10", Status.FAIL),
    (
        "no cross-check",
        {"market": market(deviation_bps=None, deviation_label=DataLabel.STALE)},
        "R10",
        Status.UNKNOWN,
    ),
    ("slippage too wide", {"request": request(max_slippage_bps=D("50"))}, "R11", Status.FAIL),
    ("duplicate order", {"account": account(open_orders=(open_order(),))}, "R12", Status.FAIL),
    (
        "pending proposal",
        {"account": account(active_intents_same_instrument_side=1)},
        "R12",
        Status.FAIL,
    ),
    (
        "off-grid price",
        {"request": request(limit_price=D("83000.005"), price_band_high=D("83500"))},
        "R16",
        Status.FAIL,
    ),
    ("below min notional", {"instrument": instrument(min_notional=D("1000"))}, "R16", Status.FAIL),
    ("unknown lot size", {"instrument": instrument(lot_size=None)}, "R16", Status.UNKNOWN),
]


@pytest.mark.parametrize(
    ("name", "changes", "code", "expected"), SCENARIOS, ids=[s[0] for s in SCENARIOS]
)
def test_each_check_blocks(
    name: str, changes: dict[str, object], code: str, expected: Status
) -> None:
    d = evaluate(context(**changes), POLICY)  # type: ignore[arg-type]
    assert status_of(code, d) is expected, d.plain_summary()
    assert not d.passed
    assert code in d.plain_summary()


def test_r13_blackout() -> None:
    policy = POLICY.model_copy(
        update={
            "blackout_windows": (
                BlackoutWindow(
                    start=NOW - timedelta(hours=1), end=NOW + timedelta(hours=1), reason="FOMC"
                ),
            )
        }
    )
    d = evaluate(context(), policy)
    assert status_of("R13", d) is Status.FAIL and "FOMC" in d.plain_summary()


def test_r15_security_incident_blocks() -> None:
    d = evaluate(context(critical_incident_categories=frozenset({"SECURITY"})), POLICY)
    assert status_of("R15", d) is Status.FAIL
    assert evaluate(context(critical_incident_categories=frozenset({"DATA"})), POLICY).passed


@pytest.mark.parametrize(
    "auth_changes",
    [
        {"approval_status": "EXPIRED"},
        {"approval_status": "REVOKED"},
        {"approval_status": None},
        {"approval_expires_at": NOW - timedelta(seconds=1)},
        {"intent_expires_at": NOW},
        {"packet_hash_matches": False},
        {"policy_version_matches": False},
        {"operator_can_approve": False},
    ],
)
def test_r14_authorization_at_submission(auth_changes: dict[str, object]) -> None:  # AT-05, AT-07
    d = evaluate(context(Stage.PRE_SUBMISSION, authorization=authorization(**auth_changes)), POLICY)
    assert status_of("R14", d) is Status.FAIL and not d.passed


def test_r14_missing_authorization_record() -> None:
    d = evaluate(replace(context(Stage.PRE_SUBMISSION), authorization=None), POLICY)
    assert status_of("R14", d) is Status.FAIL


def test_reduce_only_path() -> None:
    reduce = request(side="SELL", effect=Effect.REDUCE, quantity=D("0.002"))
    ok = evaluate(context(request=reduce, account=account(positions=held("0.004"))), POLICY)
    assert ok.passed and [r.code for r in ok.results] == ["R01", "R02", "R16", "R17"]
    # Allowed even in EMERGENCY_STOP / PROTECTION_ONLY with stale data and no reconciliation
    for mode in (Mode.EMERGENCY_STOP, Mode.PROTECTION_ONLY):
        d = evaluate(
            context(
                mode=mode,
                request=reduce,
                market=market(quote_label=DataLabel.STALE),
                account=account(positions=held("0.004"), reconciliation_status="REQUIRED"),
            ),
            POLICY,
        )
        assert d.passed
    over = evaluate(
        context(
            request=reduce,
            account=account(
                positions=held("0.004"),
                open_orders=(open_order("SELL", "0.003", "90000", reduce_only=True),),
            ),
        ),
        POLICY,
    )
    assert status_of("R17", over) is Status.FAIL
    unknown = evaluate(context(request=reduce, account=account(positions=None)), POLICY)
    assert status_of("R17", unknown) is Status.UNKNOWN and not unknown.passed


def test_broken_check_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: object) -> object:
        raise RuntimeError("bug")

    monkeypatch.setattr(checks, "EXPOSURE_CHECKS", (checks.r01_mode, boom))
    from cosmic.trading.risk import engine

    monkeypatch.setattr(engine, "EXPOSURE_CHECKS", (checks.r01_mode, boom))
    d = evaluate(context(), POLICY)
    assert not d.passed and any("could not be evaluated" in r.message for r in d.results)


def test_stale_data_blocks_exposure_at14() -> None:
    for label in (DataLabel.STALE, DataLabel.UNKNOWN, DataLabel.UNAVAILABLE, DataLabel.SIMULATED):
        assert not evaluate(context(market=market(quote_label=label)), POLICY).passed


def test_delayed_data_not_acceptable_for_live_accounts() -> None:
    d = evaluate(context(mode=Mode.APPROVAL_REQUIRED, account=account(kind="LIVE")), POLICY)
    assert status_of("R09", d) is Status.FAIL


def test_test_network_accounts_are_checked_like_paper() -> None:
    """SANDBOX (ADR-026): virtual funds, so PAPER_TRADING permits it and delayed data is
    acceptable, exactly as for paper; the venue check still applies."""
    d = evaluate(context(account=account(kind="SANDBOX")), POLICY)
    assert status_of("R01", d) is Status.PASS and status_of("R09", d) is Status.PASS


@settings(max_examples=150, deadline=None)
@given(
    limit=st.decimals(min_value=D("1"), max_value=D("5000"), places=2),
    tighter=st.decimals(min_value=D("0.01"), max_value=D("1"), places=2),
    qty=st.decimals(min_value=D("0.0001"), max_value=D("0.05"), places=4),
)
def test_tighter_limits_never_unblock(limit: Decimal, tighter: Decimal, qty: Decimal) -> None:
    """Monotonicity: lowering max_order_notional can turn PASS into FAIL, never FAIL into PASS."""
    loose = POLICY.model_copy(update={"max_order_notional": limit})
    tight = POLICY.model_copy(update={"max_order_notional": limit * tighter})
    ctx = context(request=request(quantity=qty))
    if not evaluate(ctx, loose).passed:
        assert not evaluate(ctx, tight).passed


def test_costs_and_cash_use_the_venues_own_fee() -> None:
    """R11 and R07 charge the owner's fee for the instrument's venue (B-08), else the general
    assumption."""
    own = POLICY.model_copy(update={"venue_fees": (VenueFee(venue="COINBASE", bps=D("10")),)})
    general = next(r for r in evaluate(context(), POLICY).results if r.code == "R11")
    venue = next(r for r in evaluate(context(), own).results if r.code == "R11")
    assert f"fee {POLICY.fee_bps_assumption} ASSUMPTION" in general.message
    assert "fee 10 ASSUMPTION" in venue.message
    assert venue.detail["estimated_cost_bps"] < general.detail["estimated_cost_bps"]
    other = POLICY.model_copy(update={"venue_fees": (VenueFee(venue="BINANCE", bps=D("10")),)})
    assert next(r for r in evaluate(context(), other).results if r.code == "R11").message == (
        general.message
    )  # another venue's fee never applies


def _result(code: str, ctx: object, policy: object = POLICY) -> object:
    return next(r for r in evaluate(ctx, policy).results if r.code == code)  # type: ignore[arg-type,attr-defined]


def test_r18_counts_positions_and_resting_buys_but_not_dust() -> None:
    three = tuple(
        PositionState(f"SPOT:{c}/USD@COINBASE", D("1"), D("100"), D("0.01"))
        for c in ("ETH", "SOL", "XRP")
    )
    full = context(account=account(positions=three))
    assert status_of("R18", evaluate(full, POLICY)) is Status.FAIL  # a 4th instrument
    more = context(
        account=account(positions=(*three[:2], PositionState(KEY, D("0.001"), D("83000"))))
    )
    assert status_of("R18", evaluate(more, POLICY)) is Status.PASS  # adds to one already held
    dust = tuple(replace(p, quantity=D("0.001")) for p in three)  # below one lot (0.01)
    assert status_of("R18", evaluate(context(account=account(positions=dust)), POLICY)) is (
        Status.PASS
    )
    resting = context(
        account=account(
            positions=three[:2],
            open_orders=(open_order(key="SPOT:ADA/USD@COINBASE", qty="1", price="1"),),
        )
    )
    assert status_of("R18", evaluate(resting, POLICY)) is Status.FAIL  # the resting buy counts


def test_r19_counts_the_loss_if_every_stop_is_hit() -> None:
    # 0.1 BTC held at 83,000 with a stop-limit at 80,500: 250 at risk; this trade adds 8.40.
    stop = OpenOrderState(KEY, "SELL", D("0.1"), D("80500"), True, "STOP_LOSS")
    protected = context(account=account(positions=held("0.1"), open_orders=(stop,)))
    r = _result("R19", protected)
    assert r.status is Status.PASS and r.detail["open_risk"] == D("258.4")  # 2.58 % of equity
    assert "loss if every stop is hit" in r.message
    lower = replace(stop, limit_price=D("80000"))  # 300 + 8.40 = 3.08 %: over the 3 % limit
    tight = context(account=account(positions=held("0.1"), open_orders=(lower,)))
    assert status_of("R19", evaluate(tight, POLICY)) is Status.FAIL


def test_r19_blocks_unstopped_holdings_and_trades_without_a_stop() -> None:
    bare = context(account=account(positions=held("0.1")))  # 8,300 at risk: no stop
    assert status_of("R19", evaluate(bare, POLICY)) is Status.FAIL
    no_stop = context(request=request(stop_limit_price=None))  # 332 = 3.32 % of 10,000
    r = _result("R19", no_stop)
    assert r.status is Status.FAIL and "3.32% of equity" in r.message
    small = context(request=request(stop_limit_price=None, quantity=D("0.003")))  # 2.49 %
    assert status_of("R19", evaluate(small, POLICY)) is Status.PASS
    entry = OpenOrderState(KEY, "BUY", D("0.004"), D("83000"), False, "ENTRY", "i1", None)
    rest = context(account=account(open_orders=(entry,)))  # a resting entry without a stop
    assert status_of("R19", evaluate(rest, POLICY)) is Status.FAIL  # 332 + 8.40 > 300
    with_stop = replace(entry, stop_limit_price=D("80900"))
    assert status_of(
        "R19", evaluate(context(account=account(open_orders=(with_stop,))), POLICY)
    ) is (Status.PASS)
    unmarked = context(account=account(positions=held("0.1", mark=None)))
    assert status_of("R19", evaluate(unmarked, POLICY)) is Status.UNKNOWN
    assert not evaluate(unmarked, POLICY).passed  # unknown never passes for new exposure


def test_the_new_limits_are_owner_settings() -> None:
    looser = POLICY.model_copy(update={"max_open_risk_pct": D("90")})
    bare = context(account=account(positions=held("0.1")))
    assert status_of("R19", evaluate(bare, looser)) is Status.PASS
    wider = POLICY.model_copy(update={"max_open_positions": 10})
    three = tuple(
        PositionState(f"SPOT:{c}/USD@COINBASE", D("1"), D("100")) for c in ("ETH", "SOL", "XRP")
    )
    assert status_of("R18", evaluate(context(account=account(positions=three)), wider)) is (
        Status.PASS
    )


# ---- S99: a demo CFD on margin (the owner kept the HFM demo at 100 USD) -------------------------


def _hundred_usd_gold(qty: str = "1", kind: str = "SANDBOX") -> object:
    """1 ounce of HFM gold at 4,100 on a 100 USD demo account."""
    return context(
        request=request(
            instrument_key="CFD:XAU/USD@HFM",
            quantity=D(qty),
            limit_price=D("4100.00"),
            price_band_low=D("4090.00"),
            price_band_high=D("4110.00"),
            stop_limit_price=D("4098.00"),
        ),
        account=account(
            kind=kind,
            venue_key="HFM",
            cash_available=D("100"),
            equity=D("100"),
            high_water_mark=D("100"),
        ),
        instrument=instrument(
            canonical_key="CFD:XAU/USD@HFM",
            venue_key="HFM",
            asset_class="CFD",
            lot_size=D("1"),
            min_qty=D("1"),
            min_notional=None,
        ),
        market=market(bid=D("4099.90"), ask=D("4100.00"), last=D("4100.00")),
    )


def test_a_demo_cfd_on_margin_counts_its_value_at_the_policys_leverage_only() -> None:
    venues = tuple(dict.fromkeys((*POLICY.allowed_venues, "HFM")))
    limits = {
        "allowed_venues": venues,
        "max_order_notional": D(10000),
        "max_position_notional": D(10000),
        "max_gross_exposure": D(20000),
        "venue_fees": (VenueFee(venue="HFM", bps=D(0)),),  # HFM's demo charges no commission
    }
    paid = POLICY.model_copy(update=limits)
    margin = paid.model_copy(
        update={"margin_venues": (VenueMargin(venue="HFM", max_leverage=D(50)),)}
    )

    def status(code: str, ctx: object, policy: object) -> Status:
        return _result(code, ctx, policy).status  # type: ignore[attr-defined,no-any-return]

    # Fully paid (as always): 1 ounce of gold is 4,100 on a 100 USD account: refused twice.
    assert status("R06", _hundred_usd_gold(), paid) is Status.FAIL
    assert status("R07", _hundred_usd_gold(), paid) is Status.FAIL
    # On margin: 41 × the equity is within 50 ×, and 4,100 / 50 = 82 of the 100 is held back.
    r06 = _result("R06", _hundred_usd_gold(), margin)
    assert status("R06", _hundred_usd_gold(), margin) is Status.PASS
    assert "41.0× equity, on margin, at most 50×" in r06.message  # type: ignore[attr-defined]
    assert status("R07", _hundred_usd_gold(), margin) is Status.PASS
    # 2 ounces: 82 × the equity, more than 50 ×: refused.
    assert status("R06", _hundred_usd_gold("2"), margin) is Status.FAIL
    # Real money never: a LIVE account stays fully paid whatever the policy lists.
    assert status("R07", _hundred_usd_gold(kind="LIVE"), margin) is Status.FAIL
    assert margin.margin_for("HFM", "CRYPTO_SPOT", "SANDBOX") is None  # never spot
    assert margin.margin_for("BINANCE", "CFD", "SANDBOX") is None  # only a listed venue


def test_margin_is_capped_at_50_and_only_for_allowed_venues() -> None:
    with pytest.raises(ValueError):
        VenueMargin(venue="HFM", max_leverage=D(51))
    with pytest.raises(ValueError):
        POLICY.model_validate(
            {**POLICY.model_dump(), "margin_venues": ({"venue": "NOWHERE", "max_leverage": "10"},)}
        )
    with pytest.raises(ValueError):  # the spot rule itself is unchanged
        POLICY.model_validate({**POLICY.model_dump(), "max_leverage": "2"})


# ---- S134: Robot B's own Exness demo at 10 % of its balance a trade ------------------------------


def _robot_b_gold(qty: str = "4", alias: str = "exness-demo-1", kind: str = "SANDBOX") -> object:
    """``qty`` ounces of Exness gold at 3,728.48 on Robot B's 98.11 USD demo (2026-12-04), its
    stop 2.00 below: 4 ounces are 10 % of the balance (8.00 at the stop)."""
    return context(
        request=request(
            account_alias=alias,
            instrument_key="CFD:XAU/USD@EXNESS",
            quantity=D(qty),
            limit_price=D("3728.48"),
            price_band_low=D("3727.98"),
            price_band_high=D("3728.98"),
            stop_limit_price=D("3726.48"),
            time_in_force="IOC",
        ),
        account=account(
            alias=alias,
            kind=kind,
            venue_key="EXNESS",
            cash_available=D("98.11"),
            equity=D("98.11"),
            high_water_mark=D("100"),
        ),
        instrument=instrument(
            canonical_key="CFD:XAU/USD@EXNESS",
            venue_key="EXNESS",
            asset_class="CFD",
            lot_size=D("1"),
            min_qty=D("1"),
            min_notional=None,
        ),
        market=market(bid=D("3728.34"), ask=D("3728.48"), last=D("3728.40")),
    )


def test_robot_bs_ten_percent_trade_fits_its_own_demos_limits_and_no_other_account() -> None:
    # The policy as on production (v10): 5,000 an order, 10,000 held, 50 × on margin, 4 % at risk.
    production = POLICY.model_copy(
        update={
            "allowed_venues": (*POLICY.allowed_venues, "EXNESS"),
            "max_order_notional": D(5000),
            "max_position_notional": D(10000),
            "max_gross_exposure": D(20000),
            "max_open_risk_pct": D(4),
            "venue_fees": (VenueFee(venue="EXNESS", bps=D(0)),),
            "margin_venues": (VenueMargin(venue="EXNESS", max_leverage=D(50)),),
        }
    )
    own = production.model_copy(update={"account_limits": (robot_b_limits("exness-demo-1"),)})

    def status(code: str, ctx: object, policy: object) -> Status:
        return _result(code, ctx, policy).status  # type: ignore[attr-defined,no-any-return]

    # Without its own limits: 14,913.92 of gold is refused three times (and 8.15 % at risk).
    for code in ("R05", "R06", "R19"):
        assert status(code, _robot_b_gold(), production) is Status.FAIL, code
    # With them: 152 × its equity on margin (at most 500), 29.83 held back, 8.15 % at risk.
    for code in ("R05", "R06", "R07", "R19"):
        assert status(code, _robot_b_gold(), own) is Status.PASS, code
    r06 = _result("R06", _robot_b_gold(), own)
    assert "152.0× equity, on margin, at most 500×" in r06.message  # type: ignore[attr-defined]
    # Its second trade beside the first: 8 ounces held, 304 × its equity, still within 500.
    two = replace(
        _robot_b_gold(),  # type: ignore[type-var]
        account=replace(
            _robot_b_gold().account,  # type: ignore[attr-defined]
            positions=(PositionState("CFD:XAU/USD@EXNESS", D("4"), D("3728.40"), D("1")),),
        ),
    )
    assert status("R06", two, own) is Status.PASS
    # Never more than its own limit an order: 7 ounces are 26,099.36.
    assert status("R05", _robot_b_gold("7"), own) is Status.FAIL
    # Robot A's demo and a real account keep the policy's own limits.
    for other in (_robot_b_gold(alias="exness-demo-2"), _robot_b_gold(kind="LIVE")):
        assert status("R05", other, own) is Status.FAIL
        assert status("R06", other, own) is Status.FAIL


def _beside(side: str, open_oz: str, *, alias: str = "exness-demo-1", kind: str = "SANDBOX") -> Any:
    """1 ounce more of ``side`` on Robot B's demo, beside ``open_oz`` ounces (below 0: sold), the
    books' cash as they hold a CFD, paid in full: 1 ounce bought takes its whole value from it,
    1 ounce sold adds it."""
    base: Any = _robot_b_gold("1", alias=alias, kind=kind)
    mark = D("3728.40")
    stop = D("3726.48") if side == "BUY" else D("3730.48")
    return replace(
        base,
        request=replace(base.request, side=side, stop_limit_price=stop),
        account=replace(
            base.account,
            cash_available=D("98.11") - D(open_oz) * mark,
            positions=(PositionState("CFD:XAU/USD@EXNESS", D(open_oz), mark, D("1")),),
        ),
    )


def _on_margin() -> Any:
    """Exness's demos on margin at 50 x at most, Robot B's own at 500 x."""
    return POLICY.model_copy(
        update={
            "allowed_venues": (*POLICY.allowed_venues, "EXNESS"),
            "max_gross_exposure": D(20000),
            "venue_fees": (VenueFee(venue="EXNESS", bps=D(0)),),
            "margin_venues": (VenueMargin(venue="EXNESS", max_leverage=D(50)),),
            "account_limits": (robot_b_limits("exness-demo-1"),),
        }
    )


def test_a_second_trade_beside_an_open_one_is_judged_by_the_margin_left_bought_or_sold() -> None:
    """S141b: on 2026-12-08 Robot B's second BUY beside an open one was refused twice ("free cash
    is -3684.83"), while two SELLs were open at once the same evening. On a demo with CFDs on
    margin, what is free is its equity less the margin its trades hold: the same for both."""
    policy = _on_margin()

    def r07(ctx: Any) -> Any:
        return _result("R07", ctx, policy)

    # Its own demo, at most 500 x: 7.46 held by the open ounce, 90.65 free, 7.46 needed.
    for side, open_oz in (("BUY", "1"), ("SELL", "-1")):
        got = r07(_beside(side, open_oz))
        assert got.status is Status.PASS and "free margin 90.65" in got.message, (side, got)
    # At 50 x (a demo without limits of its own) an ounce holds 74.57: no room for a second one,
    # sold either (its sale's value used to count as free cash).
    for side, open_oz in (("BUY", "1"), ("SELL", "-1")):
        got = r07(_beside(side, open_oz, alias="exness-demo"))
        assert got.status is Status.FAIL, side
        assert got.message == "needs 74.57 incl. estimated fees; free margin is 23.54"
    # A resting entry holds back its margin too.
    resting = _beside("BUY", "1")
    order = OpenOrderState("CFD:XAU/USD@EXNESS", "BUY", D("1"), D("3700"), False)
    got = r07(replace(resting, account=replace(resting.account, open_orders=(order,))))
    assert got.status is Status.PASS and "free margin 83.25" in got.message
    # Its equity unknown: never assumed.
    unknown = _beside("BUY", "1")
    got = r07(replace(unknown, account=replace(unknown.account, equity=None)))
    assert got.status is Status.UNKNOWN
    # Real money stays paid in full, whatever the policy lists.
    got = r07(_beside("BUY", "1", kind="LIVE"))
    assert got.status is Status.FAIL and "free cash is -3630.29" in got.message


def test_an_account_holds_one_direction_at_a_time() -> None:
    """S141b: a hedging MT5 account would open a SELL beside a BUY (or a BUY beside a SELL). The
    books hold one direction: the second fill could not be booked, and every account would be
    blocked. The margin left (R07) would let both in."""
    policy = _on_margin()

    def r12(ctx: Any) -> Any:
        return _result("R12", ctx, policy)

    for side, open_oz, word in (("SELL", "1", "bought"), ("BUY", "-1", "sold")):
        against: Any = _beside(side, open_oz)
        assert _result("R07", against, policy).status is Status.PASS, side  # type: ignore[attr-defined]
        got = r12(against)
        assert got.status is Status.FAIL, side
        assert got.message == (
            f"a {word} position in this instrument is open: an account holds one direction at a time"
        )
        assert not evaluate(against, policy).passed
        # Any account: the owner's demo, real money.
        for other in ({"alias": "exness-demo"}, {"kind": "LIVE"}):
            assert r12(_beside(side, open_oz, **other)).status is Status.FAIL, (side, other)
        # Closing what is open is no new direction: an exit is not judged by this check.
        exit_ = replace(against, request=replace(against.request, effect=Effect.CLOSE))
        assert "R12" not in [r.code for r in evaluate(exit_, policy).results]
        # What it holds is unknown: never assumed.
        unknown = replace(against, account=replace(against.account, positions=None))
        assert r12(unknown).status is Status.UNKNOWN
    # The same direction, or nothing open.
    for side, open_oz in (("BUY", "1"), ("SELL", "-1"), ("BUY", "0"), ("SELL", "0")):
        assert r12(_beside(side, open_oz)).status is Status.PASS, (side, open_oz)


def test_a_short_counts_against_the_real_money_cap_as_a_long_does() -> None:
    """S141b: R20's cap is on the money committed, bought or sold (real trading stays off)."""
    act = LiveActivationState(
        cap=D("5000"), expires_at=NOW + timedelta(hours=1), contract_current=True
    )
    for side, open_oz in (("BUY", "1"), ("SELL", "-1")):
        ctx = replace(_beside(side, open_oz, kind="LIVE"), live_activation=act)
        got: Any = _result("R20", ctx)
        assert got.status is Status.FAIL and "holdings 3728.40" in got.message, (side, got)


def test_r10_says_when_a_reference_was_compared_after_its_usual_gap() -> None:
    """S135: beyond the reference's usual gap, the refusal says how far, and from what."""
    beyond = _result(
        "R10", context(market=market(deviation_bps=D("65.8"), deviation_usual_gap_bps=D("-60")))
    )
    assert beyond.status is Status.FAIL  # type: ignore[attr-defined]
    assert beyond.message == (  # type: ignore[attr-defined]
        "venues differ by 65.8 bps beyond the reference's usual gap of -60.0 bps (limit 50)"
    )
    within = context(market=market(deviation_bps=D("0.4"), deviation_usual_gap_bps=D("-60")))
    assert _result("R10", within).status is Status.PASS  # type: ignore[attr-defined]
