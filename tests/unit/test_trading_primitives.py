from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from cosmic.core.errors import ValidationFailedError
from cosmic.core.jsonutil import canonical_hash, to_jsonable
from cosmic.trading import ledger
from cosmic.trading.modes import (
    DESCRIPTIONS,
    Mode,
    Operation,
    environment_of,
    mode_permits,
    selectable_targets,
)
from cosmic.trading.policy import (
    ADDED_LATER,
    DEFAULT_POLICY,
    LIMIT_SEMANTICS,
    AccountLimits,
    RiskPolicyParams,
    VenueFee,
    VenueMargin,
    policy_hash,
)
from cosmic.trading.precision import InstrumentRulesView, normalise
from cosmic.trading.sizing import size_long
from cosmic.trading.venue_terms import funding_text, protection_terms, session_text

D = Decimal
RULES = InstrumentRulesView(
    "SPOT:BTC/USD@COINBASE", D("0.01"), D("0.00000001"), D("0.00000001"), None, D("1")
)


def test_mode_matrix() -> None:
    assert not mode_permits(Mode.RESEARCH_ONLY, Operation.OPEN_EXPOSURE, account_kind="PAPER")[0]
    assert mode_permits(Mode.PAPER_TRADING, Operation.OPEN_EXPOSURE, account_kind="PAPER")[0]
    assert not mode_permits(Mode.PAPER_TRADING, Operation.OPEN_EXPOSURE, account_kind="LIVE")[0]
    assert not mode_permits(Mode.EMERGENCY_STOP, Operation.OPEN_EXPOSURE, account_kind="PAPER")[0]
    # SANDBOX (virtual funds on a test network, ADR-026) is authorised exactly like paper.
    for m in Mode:
        assert (
            mode_permits(m, Operation.OPEN_EXPOSURE, account_kind="SANDBOX")[0]
            == mode_permits(m, Operation.OPEN_EXPOSURE, account_kind="PAPER")[0]
        )
    assert (
        "test-network"
        in mode_permits(Mode.PAPER_TRADING, Operation.OPEN_EXPOSURE, account_kind="SANDBOX")[1]
    )
    for m in Mode:
        assert mode_permits(m, Operation.CANCEL, account_kind="PAPER")[0]
        assert mode_permits(m, Operation.REDUCE_EXPOSURE, account_kind="PAPER")[0]


def test_selectable_targets_offer_only_reachable_modes() -> None:
    cap = Mode.PAPER_TRADING
    assert selectable_targets(Mode.RESEARCH_ONLY, cap=cap, live_available=False) == [
        Mode.PAPER_TRADING,
        Mode.PROTECTION_ONLY,
    ]
    assert selectable_targets(Mode.PAPER_TRADING, cap=cap, live_available=False) == [
        Mode.RESEARCH_ONLY,
        Mode.PROTECTION_ONLY,
    ]
    # Live preconditions met but the deployment cap is still paper: nothing live is offered.
    assert not set(selectable_targets(Mode.PAPER_TRADING, cap=cap, live_available=True)) & {
        Mode.APPROVAL_REQUIRED,
        Mode.STRATEGY_AUTHORIZED,
    }
    assert Mode.APPROVAL_REQUIRED in selectable_targets(
        Mode.PAPER_TRADING, cap=Mode.STRATEGY_AUTHORIZED, live_available=True
    )
    assert Mode.EMERGENCY_STOP not in selectable_targets(
        Mode.PROTECTION_ONLY, cap=cap, live_available=False
    )
    assert set(DESCRIPTIONS) == set(Mode)


def test_default_policy_valid_and_semantics_documented() -> None:
    assert DEFAULT_POLICY.allowed_order_types == ("LIMIT",)
    assert DEFAULT_POLICY.allow_short is False and DEFAULT_POLICY.max_leverage == 1
    assert DEFAULT_POLICY.emergency.liquidate_positions is False
    for key in (
        "max_order_notional",
        "max_position_notional",
        "max_gross_exposure",
        "max_concentration_pct",
        "max_daily_loss",
        "max_drawdown_pct",
        "max_loss_streak",
    ):
        sem = LIMIT_SEMANTICS[key]
        assert {"measure", "currency", "boundary", "fees", "unrealised", "unavailable"} <= set(sem)
        assert sem["unavailable"] == "block new exposure"
    assert policy_hash(DEFAULT_POLICY) == policy_hash(
        RiskPolicyParams.model_validate(DEFAULT_POLICY.model_dump(mode="python"))
    )


@pytest.mark.parametrize(
    "change",
    [
        {"max_leverage": "2"},
        {"allow_short": True},
        {"allowed_order_types": ["MARKET"]},
        {"max_order_notional": "5000"},
        {"unexpected_field": 1},
        {"approval_ttl_seconds": 99999},
        {"emergency": {"liquidate_positions": True}},
        {"max_concentration_pct": "150"},
    ],
)
def test_policy_rejects_unsafe_values(change: dict[str, object]) -> None:
    data = DEFAULT_POLICY.model_dump(mode="python")
    data.update(change)
    with pytest.raises(ValidationError):
        RiskPolicyParams.model_validate(data)


def test_normalise_examples() -> None:
    n = normalise(RULES, "BUY", D("0.0040000099"), D("83000.019"), D("10"))
    assert n.ok and n.quantity == D("0.00400000") and n.limit_price == D("83000.01")
    s = normalise(RULES, "SELL", D("0.004"), D("83000.011"), D("10"))
    assert s.limit_price == D("83000.02")  # sells round up: never sell for less than asked
    coarse = InstrumentRulesView("X", D("0.01"), D("0.001"), D("0.001"), None, D("10"))
    bad = normalise(coarse, "BUY", D("0.0019"), D("83000"), D("10"))
    assert not bad.ok and any("rounding" in p for p in bad.problems)
    tiny = normalise(coarse, "BUY", D("0.0001"), D("83000"), D("10"))
    assert not tiny.ok


@settings(max_examples=200, deadline=None)
@given(
    qty=st.decimals(min_value=D("0.00001"), max_value=D("10"), places=10),
    price=st.decimals(min_value=D("1"), max_value=D("200000"), places=4),
)
def test_normalise_never_increases_exposure(qty: Decimal, price: Decimal) -> None:
    n = normalise(RULES, "BUY", qty, price, D("10"))
    assert n.quantity <= qty
    assert n.limit_price <= price
    assert n.quantity * n.limit_price <= qty * price


@settings(max_examples=200, deadline=None)
@given(
    equity=st.decimals(min_value=D("100"), max_value=D("1000000"), places=2),
    entry=st.decimals(min_value=D("10"), max_value=D("100000"), places=2),
    stop_pct=st.decimals(min_value=D("0.5"), max_value=D("30"), places=1),
    cash=st.decimals(min_value=D("0"), max_value=D("100000"), places=2),
)
def test_sizing_respects_every_cap(
    equity: Decimal, entry: Decimal, stop_pct: Decimal, cash: Decimal
) -> None:
    stop = entry * (1 - stop_pct / 100)
    r = size_long(
        equity=equity,
        entry=entry,
        stop=stop,
        risk_per_trade_pct=D("1"),
        uncertainty_haircut_pct=D("25"),
        lot_size=D("0.00000001"),
        min_qty=None,
        min_notional=D("1"),
        max_order_notional=D("500"),
        position_headroom_notional=D("1000"),
        cash_available=cash,
        fee_bps=D("60"),
    )
    assert r.quantity >= 0
    assert r.quantity * entry <= D("500")
    assert r.quantity * entry * (1 + D("0.006")) <= cash or r.quantity == 0
    assert r.quantity * (entry - stop) <= equity * D("0.01")


def test_sizing_invalid_stop_and_minimums() -> None:
    kw = dict(
        equity=D("10000"),
        risk_per_trade_pct=D("1"),
        uncertainty_haircut_pct=D("25"),
        lot_size=D("0.001"),
        min_qty=D("0.001"),
        min_notional=D("10"),
        max_order_notional=D("500"),
        position_headroom_notional=D("1000"),
        cash_available=D("10000"),
        fee_bps=D("60"),
    )
    assert size_long(entry=D("100"), stop=D("100"), **kw).quantity == 0  # type: ignore[arg-type]
    tiny = size_long(entry=D("83000"), stop=D("82000"), **{**kw, "max_order_notional": D("50")})  # type: ignore[arg-type]
    assert tiny.quantity == 0 and "minimum" in tiny.notes[-1]


def test_fill_entries_balance_and_signs() -> None:
    buy = ledger.fill_entries(
        side="BUY",
        base="BTC",
        quote="USD",
        quantity=D("0.004"),
        price=D("83000"),
        fee=D("1.99"),
        fee_asset="USD",
    )
    ledger.check_balanced(buy)
    assert ledger.Entry("POSITION", "BTC", D("0.004")) in buy
    assert ledger.Entry("CASH", "USD", D("-332.000")) in buy
    sell = ledger.fill_entries(
        side="SELL",
        base="BTC",
        quote="USD",
        quantity=D("0.004"),
        price=D("84000"),
        fee=D("2"),
        fee_asset="USD",
    )
    ledger.check_balanced(sell)
    assert ledger.Entry("CASH", "USD", D("336.000")) in sell
    with pytest.raises(ValidationFailedError):
        ledger.check_balanced([ledger.Entry("CASH", "USD", D("1"))])
    with pytest.raises(ValidationFailedError):
        ledger.fill_entries(
            side="BUY",
            base="BTC",
            quote="USD",
            quantity=D("0"),
            price=D("1"),
            fee=D("0"),
            fee_asset="USD",
        )


def test_fees_come_out_of_the_asset_they_are_charged_in() -> None:
    """ADR-026 §4: a Binance buy pays commission in the base asset; other assets (BNB) come
    out of the unmanaged holdings."""
    base_fee = ledger.fill_entries(
        side="BUY",
        base="BTC",
        quote="USDT",
        quantity=D("0.004"),
        price=D("83000"),
        fee=D("0.000004"),
        fee_asset="BTC",
    )
    ledger.check_balanced(base_fee)
    assert ledger.Entry("POSITION", "BTC", D("-0.000004")) in base_fee
    assert ledger.Entry("FEES", "BTC", D("0.000004")) in base_fee
    bnb = ledger.fill_entries(
        side="BUY",
        base="BTC",
        quote="USDT",
        quantity=D("0.004"),
        price=D("83000"),
        fee=D("0.00001"),
        fee_asset="BNB",
    )
    ledger.check_balanced(bnb)
    assert ledger.Entry("UNMANAGED", "BNB", D("-0.00001")) in bnb


def test_only_whole_lots_are_sellable() -> None:
    from cosmic.trading.proposals import sellable

    assert sellable(D("0.003996"), D("0.00001")) == D("0.00399")
    assert sellable(D("0.000006"), D("0.00001")) == 0  # dust
    assert sellable(D("0.004"), D("0.00001")) == D("0.004")
    assert sellable(D("0.003996"), None) == D("0.003996")  # unknown lot: unchanged


def test_environments_never_read_safer_than_they_are() -> None:
    assert environment_of("PAPER", "paper").code == "PAPER"
    assert environment_of("SANDBOX", "binance_spot_testnet").code == "TESTNET"
    assert environment_of("SANDBOX", "hfm_mt5_demo").code == "DEMO"
    assert environment_of("SANDBOX", "something_new").label == (
        "TESTNET — test venue (something_new), virtual funds"
    )
    for kind in ("LIVE", "", "paper"):  # anything not PAPER/SANDBOX is real money
        assert environment_of(kind, "paper").code == "LIVE"


def test_account_references_say_whether_the_money_is_real() -> None:
    """DIR-02: every alert and list names the account with its environment."""
    from cosmic.trading.modes import account_fields, account_ref, environment_short

    assert account_ref("hfm-demo", "SANDBOX", "hfm_mt5_demo") == "hfm-demo [SIMULATED · DEMO]"
    assert account_ref("paper-main", "PAPER", "paper") == "paper-main [SIMULATED · PAPER]"
    assert environment_short("SANDBOX", "binance_spot_testnet") == "SIMULATED · TESTNET"
    for kind in ("LIVE", "", "paper"):  # never safer than it is
        assert environment_short(kind, "paper") == "LIVE · real money"
    assert account_fields("x", "LIVE", "some_broker") == {
        "account": "x",
        "environment": "LIVE",
        "simulated": False,
        "account_ref": "x [LIVE · real money]",
    }


def test_venue_terms_describe_cfds_and_broker_stops() -> None:
    hfm = protection_terms("hfm_mt5_demo")
    assert hfm.stop_type.startswith("broker stop-loss on the position")
    assert "market price" in hfm.stop_type and "gap" in hfm.stop_fill
    assert protection_terms("paper").stop_type.startswith("STOP_LIMIT sell")
    assert session_text("CRYPTO_SPOT") == "24x7 (UTC)"
    assert "weekends" in session_text("CFD")
    assert funding_text("CRYPTO_SPOT", None) == "none (spot, no leverage)"
    swap = funding_text("CFD", {"swap_long": "-78.56", "swap_short": "0.0"})
    assert swap.startswith("overnight swap") and "long -78.56, short 0.0 per lot" in swap
    assert "At the last report" not in funding_text("CFD", {})


def test_stored_policies_keep_their_hash_after_fields_were_added() -> None:
    """active_policy re-checks each stored hash and fails closed: a field added later must not
    change the hash of a policy stored before it (which holds its default)."""
    later = (
        "venue_fees",
        "short_venues",
        "margin_venues",
        "account_limits",
        "max_open_positions",
        "max_open_risk_pct",
    )
    before = {k: v for k, v in DEFAULT_POLICY.model_dump(mode="python").items() if k not in later}
    assert policy_hash(DEFAULT_POLICY) == canonical_hash(before)
    for change in (
        {"venue_fees": (VenueFee(venue="BINANCE", bps=Decimal("10")),)},
        {"max_open_positions": 5},
        {"max_open_risk_pct": Decimal("2.5")},
        {"short_venues": ("HFM",)},  # S66: shorts allowed on a venue
        {"margin_venues": (VenueMargin(venue="HFM", max_leverage=Decimal(50)),)},  # S99
        {
            "account_limits": (
                AccountLimits(
                    account="hfm-demo-2",
                    max_drawdown_pct=Decimal(60),
                    max_open_risk_pct=Decimal(75),
                ),
            )
        },  # S110
    ):  # once changed from the default, it is hashed
        assert policy_hash(DEFAULT_POLICY.model_copy(update=change)) != policy_hash(DEFAULT_POLICY)


def test_a_demo_accounts_own_loss_limits_apply_to_it_alone() -> None:
    """S110: the owner's 60 % stop and room for one 1-ounce trade on Robot A's own HFM demo;
    never on another account, never on one that is not a demo, never above the code's ceiling."""
    own = AccountLimits(
        account="hfm-demo-2", max_drawdown_pct=Decimal(60), max_open_risk_pct=Decimal(75)
    )
    p = DEFAULT_POLICY.model_copy(update={"account_limits": (own,)})
    mine = p.for_account("hfm-demo-2", "SANDBOX")
    assert (mine.max_drawdown_pct, mine.max_open_risk_pct) == (60, 75)
    for alias, kind in (("hfm-demo", "SANDBOX"), ("hfm-demo-2", "LIVE"), ("hfm-demo-2", "PAPER")):
        other = p.for_account(alias, kind)
        assert other.max_drawdown_pct == DEFAULT_POLICY.max_drawdown_pct
        assert other.max_open_risk_pct == DEFAULT_POLICY.max_open_risk_pct
    for too_much in ({"max_drawdown_pct": 61}, {"max_open_risk_pct": 76}):
        with pytest.raises(ValueError):
            AccountLimits.model_validate(
                {"account": "hfm-demo-2", "max_drawdown_pct": 60, "max_open_risk_pct": 75}
                | too_much
            )
    with pytest.raises(ValueError, match="twice"):
        RiskPolicyParams.model_validate(
            {**DEFAULT_POLICY.model_dump(), "account_limits": [own.model_dump(), own.model_dump()]}
        )


def test_an_accounts_own_limits_stored_before_its_size_limits_keep_their_hash() -> None:
    """S134: an account's own size limits are hashed only when set, so the policy versions
    stored with S110's own limits (production's among them) still pass active_policy's
    integrity check, which fails closed."""
    stored = {"account": "hfm-demo-2", "max_drawdown_pct": "60", "max_open_risk_pct": "75"}
    p = RiskPolicyParams.model_validate({**DEFAULT_POLICY.model_dump(), "account_limits": [stored]})
    before = p.model_dump(mode="python")
    before["account_limits"] = [
        {"account": "hfm-demo-2", "max_drawdown_pct": D(60), "max_open_risk_pct": D(75)}
    ]
    for key, default in ADDED_LATER.items():
        if before[key] == default:
            del before[key]
    assert policy_hash(p) == canonical_hash(before)
    for change in ({"max_order_notional": D(25000)}, {"margin_leverage": D(500)}):
        row = p.account_limits[0].model_copy(update=change)
        assert policy_hash(p.model_copy(update={"account_limits": (row,)})) != policy_hash(p)


def test_an_accounts_best_counted_from_its_start_keeps_the_hashes_stored_before() -> None:
    """S139a (Qodo's review): from when R08 counts a demo's best is hashed only when set, so
    production's stored versions still pass active_policy's integrity check; once set, it is
    hashed, and it reads back from storage with the same hash."""
    stored = {"account": "exness-demo-2", "max_drawdown_pct": "60", "max_open_risk_pct": "75"}
    p = RiskPolicyParams.model_validate({**DEFAULT_POLICY.model_dump(), "account_limits": [stored]})
    assert p.account_limits[0].drawdown_from is None
    assert p.drawdown_from("exness-demo-2", "SANDBOX") is None
    since = datetime(2026, 12, 6, 14, 51, 7, 123456, tzinfo=UTC)
    row = p.account_limits[0].model_copy(update={"drawdown_from": since})
    q = p.model_copy(update={"account_limits": (row,)})
    assert policy_hash(q) != policy_hash(p)
    back = RiskPolicyParams.model_validate(to_jsonable(q.model_dump(mode="python")))
    assert back == q and policy_hash(back) == policy_hash(q)
    assert back.drawdown_from("exness-demo-2", "SANDBOX") == since
    for alias, kind in (("exness-demo-1", "SANDBOX"), ("exness-demo-2", "LIVE")):
        assert back.drawdown_from(alias, kind) is None  # its own account alone, a demo alone


def test_an_approval_stays_valid_when_only_another_accounts_own_limits_change() -> None:
    """S139a (Qodo's review): an approval binds the rules that check its own account. Robot A's
    own stop leaves Robot B's rules as they were; its own limits, or the policy's, do not; an
    account that is not a demo is never checked by a demo's own limits."""
    a = AccountLimits(account="exness-demo-2", max_drawdown_pct=D(60), max_open_risk_pct=D(75))
    b = AccountLimits(account="exness-demo-1", max_drawdown_pct=D(60), max_open_risk_pct=D(20))
    p = DEFAULT_POLICY.model_copy(update={"account_limits": (b, a)})
    since = datetime(2026, 12, 6, 14, 51, tzinfo=UTC)
    a_stopped = p.model_copy(
        update={
            "account_limits": (
                b,
                a.model_copy(update={"max_drawdown_pct": D(30), "drawdown_from": since}),
            )
        }
    )
    assert p.same_for_account(p, "exness-demo-1", "SANDBOX")
    assert a_stopped.same_for_account(p, "exness-demo-1", "SANDBOX")  # Robot B: unchanged
    assert not a_stopped.same_for_account(p, "exness-demo-2", "SANDBOX")  # Robot A: changed
    only_since = p.model_copy(
        update={"account_limits": (b, a.model_copy(update={"drawdown_from": since}))}
    )
    assert not only_since.same_for_account(p, "exness-demo-2", "SANDBOX")  # its R08's start
    b_tighter = p.model_copy(
        update={"account_limits": (b.model_copy(update={"max_open_risk_pct": D(10)}), a)}
    )
    assert not b_tighter.same_for_account(p, "exness-demo-1", "SANDBOX")
    globally = p.model_copy(update={"max_order_notional": D(400)})
    for alias, kind in (("exness-demo-1", "SANDBOX"), ("live-1", "LIVE")):
        assert not globally.same_for_account(p, alias, kind)
    assert a_stopped.same_for_account(p, "exness-demo-2", "LIVE")  # a demo's limits only


def test_a_demo_accounts_own_sizes_and_leverage_apply_to_it_alone() -> None:
    """S134: Robot B's demo holds its trades of 10 % (4 to 5 ounces of gold, 15,000 to 25,000
    USD of it) on margin at up to 500 × its equity; every other account, and one that is not a
    demo, keeps the policy's; never above the code's ceilings; its sizes stay in order."""
    own = {
        "account": "exness-demo-1",
        "max_drawdown_pct": "60",
        "max_open_risk_pct": "20",
        "max_order_notional": "25000",
        "max_position_notional": "50000",
        "max_gross_exposure": "50000",
        "margin_leverage": "500",
    }
    base = {
        **DEFAULT_POLICY.model_dump(),
        "allowed_venues": ["BINANCE", "COINBASE", "EXNESS"],
        "margin_venues": [{"venue": "EXNESS", "max_leverage": "50"}],
    }
    p = RiskPolicyParams.model_validate({**base, "account_limits": [own]})
    mine = p.for_account("exness-demo-1", "SANDBOX")
    assert (mine.max_order_notional, mine.max_position_notional, mine.max_gross_exposure) == (
        25000,
        50000,
        50000,
    )
    assert (mine.max_drawdown_pct, mine.max_open_risk_pct) == (60, 20)
    assert mine.margin_for("EXNESS", "CFD", "SANDBOX") == 500
    assert mine.margin_for("EXNESS", "CFD", "LIVE") is None  # real money never on margin
    assert mine.margin_for("BINANCE", "CFD", "SANDBOX") is None  # only where margin is allowed
    for alias, kind in (
        ("exness-demo-2", "SANDBOX"),
        ("exness-demo-1", "LIVE"),
        ("exness-demo-1", "PAPER"),
    ):
        assert p.for_account(alias, kind) is p
    assert p.margin_for("EXNESS", "CFD", "SANDBOX") == 50
    for too_much in (
        {"margin_leverage": "501"},
        {"max_order_notional": "100001"},
        {"max_gross_exposure": "0"},
    ):
        with pytest.raises(ValueError):
            AccountLimits.model_validate(own | too_much)
    for unordered in (
        {"max_order_notional": "60000"},
        {"max_position_notional": "60000"},
        {"max_position_notional": None, "max_gross_exposure": None},  # the policy's 1,000
    ):
        with pytest.raises(ValueError, match="its largest order cannot exceed"):
            RiskPolicyParams.model_validate({**base, "account_limits": [own | unordered]})


def test_venue_fees_are_validated_and_fall_back_to_the_general_fee() -> None:
    p = RiskPolicyParams.model_validate(
        {
            **DEFAULT_POLICY.model_dump(),
            "venue_fees": [{"venue": "HFM", "bps": "0"}, {"venue": "BINANCE", "bps": "10"}],
        }
    )
    assert [f.venue for f in p.venue_fees] == ["BINANCE", "HFM"]  # stored in one order
    assert p.fee_bps_for("BINANCE") == 10 and p.fee_bps_for("HFM") == 0
    assert p.fee_bps_for("COINBASE") == DEFAULT_POLICY.fee_bps_assumption
    for fees in (
        [{"venue": "BINANCE", "bps": "10"}, {"venue": "BINANCE", "bps": "5"}],
        [{"venue": "binance", "bps": "10"}],
        [{"venue": "BINANCE", "bps": "501"}],
        [{"venue": "BINANCE", "bps": "-1"}],
    ):
        with pytest.raises(ValidationError):
            RiskPolicyParams.model_validate({**DEFAULT_POLICY.model_dump(), "venue_fees": fees})


def test_failed_tests_are_counted_without_their_numbers() -> None:
    from cosmic.web.routes.library import failed_tests

    results = [
        {
            "tier": "REJECTED",
            "reasons": ["only 4 trades (minimum 10)", "deeper drawdown than buy-and-hold"],
        },
        {
            "tier": "WATCH",
            "reasons": ["timing skill not significant after 95% deflation (probability 0.41)"],
        },
        {
            "tier": "REJECTED",
            "reasons": [
                "only 7 trades (minimum 10)",
                "timing skill not significant after 95% deflation (probability 0.02)",
            ],
        },
        {"tier": "QUALIFIED", "reasons": ["passed every test"]},
    ]
    assert failed_tests(results) == [
        ("timing skill not significant after 95% deflation", 2),
        ("too few trades", 2),
        ("deeper drawdown than buy-and-hold", 1),
    ]
