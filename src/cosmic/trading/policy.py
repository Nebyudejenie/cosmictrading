"""Versioned risk policy (V6 §1806, §1815). Immutable versions; changes are new rows.

Every limit has documented semantics (TRD-31): measurement source, currency,
timezone/session boundary, reset, fee and unrealised-P&L treatment, and the action
when the data needed to evaluate it is unavailable (always: block new exposure).
"""

from __future__ import annotations

from datetime import datetime
from decimal import ROUND_DOWN, Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.audit.service import Actor, record
from cosmic.core.config import Settings
from cosmic.core.errors import ConflictError, ValidationFailedError
from cosmic.core.ids import uuid7
from cosmic.core.jsonutil import canonical_hash, to_jsonable
from cosmic.db.schema_market import assets, instruments, venues
from cosmic.db.schema_trading import risk_policies
from cosmic.identity.capabilities import Capability
from cosmic.identity.service import Principal, require


class BlackoutWindow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    start: datetime
    end: datetime
    reason: str = Field(min_length=3, max_length=200)

    @model_validator(mode="after")
    def _order(self) -> BlackoutWindow:
        if self.end <= self.start:
            raise ValueError("blackout end must be after start")
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise ValueError("blackout times must be timezone-aware")
        return self


class EmergencyPolicy(BaseModel):
    """What the kill switch does to outstanding orders and positions (V6 §1817)."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    cancel_unfilled_entries: bool = True
    cancel_protective_orders: Literal[False] = False
    liquidate_positions: Literal[False] = False


class VenueFee(BaseModel):
    """The owner's fee assumption for one venue, in bps of notional (B-08)."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    venue: str = Field(pattern=r"^[A-Z][A-Z0-9_]{1,30}$")
    bps: Decimal = Field(ge=0, le=500)


class VenueMargin(BaseModel):
    """A venue whose CFDs a demo account may hold on margin (S99, the owner's choice of
    2026-11-17 to keep the HFM demo at 100 USD): the position's value may reach ``max_leverage``
    times the account's equity, and only that share of it is held back from the free cash."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    venue: str = Field(pattern=r"^[A-Z][A-Z0-9_]{1,30}$")
    max_leverage: Decimal = Field(gt=1, le=50)


# Margin is for demo accounts only, by a reviewed code constant: a policy cannot extend it to
# real money (whose trades stay fully paid until a separate decision of the owner).
MARGIN_ACCOUNT_KINDS = frozenset({"SANDBOX"})
MAX_MARGIN_LEVERAGE = Decimal(50)

Pct = Decimal

# A demo account's own loss limits (S110), never more than these, and for demo accounts only, by
# a reviewed code constant: a policy cannot extend them to real money.
ACCOUNT_LIMIT_KINDS = frozenset({"SANDBOX"})
# S151b: 80 (was 60) for Robot D's own demo, which stops for good 80 % below its best (the
# owner's answer of 2026-12-22, demo only). The accounts that took the old ceiling keep 60 by
# their own constants (hfm_demo.ROBOT_B_DRAWDOWN_PCT, EXNESS_DRAWDOWN_PCT below).
MAX_ACCOUNT_DRAWDOWN_PCT = Decimal(80)
MAX_ACCOUNT_OPEN_RISK_PCT = Decimal(75)
# A demo account's own size limits (S134), never more than these: the value of one order, of
# its position and of everything it holds, and the leverage its CFDs may be held at on margin.
# S151b: 500,000 (was 100,000) for Robot D's own demo, "up to 500,000 USD of gold per order"
# (the owner's answer of 2026-12-22, demo only); Robot A keeps 100,000 by its own constant
# (trend_test.LEARNING_NOTIONAL).
MAX_ACCOUNT_NOTIONAL = Decimal(500_000)
MAX_ACCOUNT_MARGIN_LEVERAGE = Decimal(500)
# S151b: a demo account's own daily loss limit, a % of its balance at the day's start, never more
# than this: Robot C 6 %, Robot D 30 % (the owner's request of 2026-12-22).
MAX_ACCOUNT_DAILY_LOSS_PCT = Decimal(30)
# S151c: the demo accounts of Robots C and D (their bridges' names, S151a), and the ceilings every
# demo account but Robot D's keeps (the owner's answer of 2026-12-22: "Robot D's demo ALONE may go
# past today's demo limits ... locked to that demo, never real"): S151b raised the field limits
# above for D's sake; these hold every other account to what it could have before (60 %, 100,000
# USD of gold) and to Robot C's 6 % a day. Every policy stored before S151b keeps them by
# construction (its fields could not pass them), so no stored version becomes invalid.
ROBOT_C_DEMO = "exness-demo-4"
ROBOT_D_DEMO = "exness-demo-5"
ROBOT_DEMOS = frozenset({ROBOT_C_DEMO, ROBOT_D_DEMO})  # never opened by hand under these names
DEMO_DRAWDOWN_PCT = Decimal(60)
DEMO_NOTIONAL = Decimal(100_000)
DEMO_DAILY_LOSS_PCT = Decimal(6)
# Added to an account's own limits after policies were stored (S134): left out of the hash while
# unset, so the hashes of the versions stored before stay valid. Never give them a default but
# None.
ACCOUNT_LIMITS_ADDED_LATER = (
    "max_order_notional",
    "max_position_notional",
    "max_gross_exposure",
    "margin_leverage",
    "drawdown_from",  # S139a
    "max_daily_loss_pct",  # S151b
)


class AccountLimits(BaseModel):
    """One demo account's own loss limits in place of the policy's (S110, the owner's choice of
    2026-11-20 for Robot A's own HFM demo, "real demo orders at 1 oz"): the largest drop below its
    best (R08) and the loss at once if every stop is hit (R19). HFM's smallest gold trade at that
    robot's stop is about 10 to 25 USD of 100, which the policy's 20 % and 4 % would refuse.

    Since S134 (the owner's choice of 2026-12-04 for Robot B's own Exness demo, "take 10 % of the
    balance for each trade") it may also have its own size limits: the largest order (R05),
    position (R06) and exposure (R07), and the leverage its CFDs are held at on a venue that
    allows margin at all (R06, R07). At Robot B's stop (2.00 an ounce) 10 % of about 100 USD is
    4 to 5 ounces of gold, some 15,000 to 25,000 USD of it: more than the policy's 5,000 an order
    and 50 × the account. Unset (None): the policy's own, as before."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    account: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,40}$")
    max_drawdown_pct: Pct = Field(gt=0, le=MAX_ACCOUNT_DRAWDOWN_PCT)
    max_open_risk_pct: Pct = Field(gt=0, le=MAX_ACCOUNT_OPEN_RISK_PCT)
    max_order_notional: Decimal | None = Field(default=None, gt=0, le=MAX_ACCOUNT_NOTIONAL)
    max_position_notional: Decimal | None = Field(default=None, gt=0, le=MAX_ACCOUNT_NOTIONAL)
    max_gross_exposure: Decimal | None = Field(default=None, gt=0, le=MAX_ACCOUNT_NOTIONAL)
    margin_leverage: Decimal | None = Field(default=None, gt=1, le=MAX_ACCOUNT_MARGIN_LEVERAGE)
    # S139a (Qodo's review): R08 counts this account's best from then, when later than its
    # money's last restart: Robot A's learning run, from its START (its run's own stop counts
    # from there too), so an earlier run's best never stops a new one. Unset: from the restart.
    drawdown_from: datetime | None = None
    # S151b: its own daily loss limit (R08), a % of its balance at the day's start (00:00 UTC):
    # Robots C and D, whose limit is 6 % and 30 % of their balance, not the policy's USD amount
    # (``max_daily_loss``). Unset: the policy's, as before.
    max_daily_loss_pct: Pct | None = Field(default=None, gt=0, le=MAX_ACCOUNT_DAILY_LOSS_PCT)

    @model_validator(mode="after")
    def _only_robot_d_past_the_demo_ceilings(self) -> AccountLimits:
        """S151c: Robot D's demo alone (``ROBOT_D_DEMO``) may stop 80 % below its best, hold
        500,000 USD of gold and lose 30 % a day; every other account stays within the demo
        ceilings it had (``DEMO_*``). Checked whenever a policy is built, stored or read.

        Not locked here, as before S151b: the margin (``margin_leverage``, up to 500 x for any
        demo; Robot B's has used it) and the loss at once (``max_open_risk_pct``)."""
        if self.account == ROBOT_D_DEMO:
            return self
        over: list[str] = []
        if self.max_drawdown_pct > DEMO_DRAWDOWN_PCT:
            over.append(
                f"a drop of {self.max_drawdown_pct} % below its best (at most {DEMO_DRAWDOWN_PCT})"
            )
        for name, value in (
            ("an order", self.max_order_notional),
            ("a position", self.max_position_notional),
            ("all it holds", self.max_gross_exposure),
        ):
            if value is not None and value > DEMO_NOTIONAL:
                over.append(f"{name} of {value:,} USD (at most {DEMO_NOTIONAL:,})")
        if self.max_daily_loss_pct is not None and self.max_daily_loss_pct > DEMO_DAILY_LOSS_PCT:
            over.append(
                f"a daily loss of {self.max_daily_loss_pct} % (at most {DEMO_DAILY_LOSS_PCT})"
            )
        if over:
            raise ValueError(
                f"only Robot D's own demo ({ROBOT_D_DEMO}) may go past the demo limits: "
                f"{self.account} asks for " + "; ".join(over)
            )
        return self


def share_of_day(day_start: Decimal, pct: Decimal) -> Decimal:
    """``pct`` of a day's start (none left when that is nothing or less), in cents rounded down:
    never a cent more than the %. R08's own daily limit and Robots C's and D's daily stop both
    take it from here (S151c), so the robot and the check never disagree by a cent."""
    whole = max(day_start, Decimal(0)) * pct / Decimal(100)
    return whole.quantize(Decimal("0.01"), ROUND_DOWN)


class RiskPolicyParams(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    allowed_instruments: tuple[str, ...]
    allowed_venues: tuple[str, ...]
    allowed_quote_currencies: tuple[str, ...]
    # STOP_LIMIT: an entry that waits at the venue for the price to reach its level (S123, the
    # owner's Exness demo); only a venue whose bridge holds it there ever receives one.
    allowed_order_types: tuple[Literal["LIMIT", "STOP_LIMIT"], ...] = ("LIMIT",)
    allowed_time_in_force: tuple[Literal["GTC", "IOC", "GTD"], ...] = ("GTC", "GTD", "IOC")
    allow_short: Literal[False] = False
    max_leverage: Decimal = Decimal(1)

    max_order_notional: Decimal = Field(gt=0)
    max_position_notional: Decimal = Field(gt=0)
    max_gross_exposure: Decimal = Field(gt=0)
    max_concentration_pct: Pct = Field(gt=0, le=100)
    max_daily_loss: Decimal = Field(gt=0)
    max_drawdown_pct: Pct = Field(gt=0, le=100)
    max_loss_streak: int = Field(ge=1, le=100)
    max_open_orders: int = Field(ge=1, le=100)
    # Added after policies were stored (directive Phase 5). Conservative defaults apply to
    # policies stored before; never change these defaults (add a new field instead).
    max_open_positions: int = Field(default=3, ge=1, le=50)
    max_open_risk_pct: Pct = Field(default=Decimal(3), gt=0, le=100)

    max_price_age_seconds: int = Field(ge=5, le=3600)
    allow_delayed_data: bool
    max_spread_bps: Decimal = Field(gt=0)
    require_cross_source_check: bool = True
    max_cross_source_deviation_bps: Decimal = Field(gt=0)
    require_venue_status: bool = True
    max_slippage_bps: Decimal = Field(ge=0)
    max_cost_bps: Decimal = Field(gt=0)
    rounding_tolerance_bps: Decimal = Field(ge=0)
    fee_bps_assumption: Decimal = Field(ge=0)
    # Per-venue fee assumptions (B-08), e.g. Binance's confirmed schedule; venues not listed use
    # fee_bps_assumption. Added after policies existed: hashed only when set (policy_hash).
    venue_fees: tuple[VenueFee, ...] = ()
    # Venues where a CFD may be sold first, a genuine short (S66): never spot, never a venue not
    # allowed above. Empty: no short anywhere (R04). Added later: hashed only when set.
    short_venues: tuple[str, ...] = ()
    # Venues whose CFDs a demo account holds on margin (S99); empty: every trade fully paid, as
    # always. Added later: hashed only when set.
    margin_venues: tuple[VenueMargin, ...] = ()
    # Demo accounts with their own loss limits (S110); empty: the limits above everywhere, as
    # always. Added later: hashed only when set.
    account_limits: tuple[AccountLimits, ...] = ()

    approval_ttl_seconds: int = Field(ge=60, le=86400)
    intent_ttl_seconds: int = Field(ge=60, le=7 * 86400)
    reconciliation_max_age_seconds: int = Field(ge=60, le=86400)
    blackout_windows: tuple[BlackoutWindow, ...] = ()

    risk_per_trade_pct: Pct = Field(gt=0, le=10)
    uncertainty_haircut_pct: Pct = Field(ge=0, lt=100)
    protective_retry_max: int = Field(ge=0, le=5)
    emergency: EmergencyPolicy = EmergencyPolicy()

    @field_validator("max_leverage")
    @classmethod
    def _no_leverage(cls, v: Decimal) -> Decimal:
        if v != 1:
            raise ValueError("leverage is not supported (spot only, max_leverage must be 1)")
        return v

    @field_validator("venue_fees")
    @classmethod
    def _one_fee_per_venue(cls, v: tuple[VenueFee, ...]) -> tuple[VenueFee, ...]:
        venues = [f.venue for f in v]
        if len(set(venues)) != len(venues):
            raise ValueError("venue_fees lists a venue twice")
        return tuple(sorted(v, key=lambda f: f.venue))

    @field_validator("short_venues")
    @classmethod
    def _short_venues(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        names = tuple(dict.fromkeys(x.strip().upper() for x in v if x.strip()))
        if any(not x.replace("_", "").isalnum() for x in names):
            raise ValueError("short_venues: write venue keys such as EXNESS")
        return tuple(sorted(names))

    def shorts_allowed(self, venue: str, asset_class: str) -> bool:
        """A short (selling a CFD first) on this venue: only a CFD, and only on a listed venue."""
        return asset_class == "CFD" and venue in self.short_venues

    @field_validator("margin_venues")
    @classmethod
    def _one_margin_per_venue(cls, v: tuple[VenueMargin, ...]) -> tuple[VenueMargin, ...]:
        venues = [m.venue for m in v]
        if len(set(venues)) != len(venues):
            raise ValueError("margin_venues lists a venue twice")
        return tuple(sorted(v, key=lambda m: m.venue))

    def margin_for(self, venue: str, asset_class: str, account_kind: str) -> Decimal | None:
        """The leverage a position may be held at on this venue (S99), or None: fully paid.
        Only a CFD, only on a listed venue, only on a demo account."""
        if asset_class != "CFD" or account_kind not in MARGIN_ACCOUNT_KINDS:
            return None
        return next((m.max_leverage for m in self.margin_venues if m.venue == venue), None)

    @field_validator("account_limits")
    @classmethod
    def _one_limit_per_account(cls, v: tuple[AccountLimits, ...]) -> tuple[AccountLimits, ...]:
        names = [x.account for x in v]
        if len(set(names)) != len(names):
            raise ValueError("account_limits lists an account twice")
        return tuple(sorted(v, key=lambda x: x.account))

    def for_account(self, alias: str, account_kind: str) -> RiskPolicyParams:
        """The policy as it applies to one account (S110): a demo account listed in
        ``account_limits`` has its own largest drop and open risk, and those of its own size
        limits it has (S134); every other account, and any account that is not a demo, has the
        policy's own."""
        if account_kind not in ACCOUNT_LIMIT_KINDS:
            return self
        own = next((x for x in self.account_limits if x.account == alias), None)
        if own is None:
            return self
        update: dict[str, Any] = {
            "max_drawdown_pct": own.max_drawdown_pct,
            "max_open_risk_pct": own.max_open_risk_pct,
        }
        for key in ("max_order_notional", "max_position_notional", "max_gross_exposure"):
            value = getattr(own, key)
            if value is not None:
                update[key] = value
        if own.margin_leverage is not None:
            # Only on the venues that allow margin at all, and only for this one account. Built
            # without validation: the account's leverage was checked against its own ceiling
            # (MAX_ACCOUNT_MARGIN_LEVERAGE) when the policy was stored, and this copy is only
            # ever used for its checks, never stored.
            update["margin_venues"] = tuple(
                VenueMargin.model_construct(venue=m.venue, max_leverage=own.margin_leverage)
                for m in self.margin_venues
            )
        return self.model_copy(update=update)

    def own_limits_of(self, alias: str, account_kind: str) -> AccountLimits | None:
        """The account's own limits that apply to it (a demo account listed), or None."""
        if account_kind not in ACCOUNT_LIMIT_KINDS:
            return None
        return next((x for x in self.account_limits if x.account == alias), None)

    def daily_loss_limit(
        self, alias: str, account_kind: str, day_start: Decimal | None
    ) -> Decimal | None:
        """R08's daily loss limit for one account, in its money (S151b): a demo account whose
        own limits set a % has that % of ``day_start``, its balance when the day began (none
        left when that is nothing or less); every other account has the policy's
        ``max_daily_loss``. None only when the % applies and the day's start is unknown. In
        cents, rounded down: never a cent more than the %."""
        own = self.own_limits_of(alias, account_kind)
        if own is None or own.max_daily_loss_pct is None:
            return self.max_daily_loss
        if day_start is None:
            return None
        return share_of_day(day_start, own.max_daily_loss_pct)

    def drawdown_from(self, alias: str, account_kind: str) -> datetime | None:
        """From when R08 counts this account's best (S139a), when its own limits say."""
        own = self.own_limits_of(alias, account_kind)
        return None if own is None else own.drawdown_from

    def same_for_account(self, other: RiskPolicyParams, alias: str, account_kind: str) -> bool:
        """Whether ``other`` checks this account exactly as this policy does: every rule that
        applies to it, its own limits included, the same; only another account's own limits may
        differ (Qodo's S139a review: Robot A's own stop never voids Robot B's approval)."""

        def applied(p: RiskPolicyParams) -> tuple[RiskPolicyParams, AccountLimits | None]:
            own = p.own_limits_of(alias, account_kind)
            return p.for_account(alias, account_kind).model_copy(update={"account_limits": ()}), own

        return applied(self) == applied(other)

    def fee_bps_for(self, venue: str) -> Decimal:
        """The fee assumption for one venue: its own entry, else the general assumption."""
        return next((f.bps for f in self.venue_fees if f.venue == venue), self.fee_bps_assumption)

    @model_validator(mode="after")
    def _consistent(self) -> RiskPolicyParams:
        if self.max_order_notional > self.max_position_notional:
            raise ValueError("max_order_notional cannot exceed max_position_notional")
        if self.max_position_notional > self.max_gross_exposure:
            raise ValueError("max_position_notional cannot exceed max_gross_exposure")
        if self.approval_ttl_seconds > self.intent_ttl_seconds:
            raise ValueError("approval TTL cannot exceed intent TTL")
        stray = [v for v in self.short_venues if v not in self.allowed_venues]
        if stray:
            raise ValueError(f"short_venues must be allowed venues: {', '.join(stray)}")
        stray = [m.venue for m in self.margin_venues if m.venue not in self.allowed_venues]
        if stray:
            raise ValueError(f"margin_venues must be allowed venues: {', '.join(stray)}")
        for x in self.account_limits:  # S134: an account's own sizes keep the same order
            order = x.max_order_notional or self.max_order_notional
            position = x.max_position_notional or self.max_position_notional
            gross = x.max_gross_exposure or self.max_gross_exposure
            if not order <= position <= gross:
                raise ValueError(
                    f"account_limits {x.account}: its largest order cannot exceed its largest "
                    "position, nor that its largest exposure"
                )
        return self


# New installations only (an existing policy is never replaced). Binance is the paper venue
# (ADR-027); Coinbase entries are inert once COINBASE is retired (its instruments are then not
# tradable) and keep the recorded test fixtures valid.
DEFAULT_POLICY = RiskPolicyParams(
    allowed_instruments=(
        "SPOT:BTC/USDT@BINANCE",
        "SPOT:PAXG/USDT@BINANCE",
        "SPOT:BTC/USD@COINBASE",
        "SPOT:ETH/USD@COINBASE",
    ),
    allowed_venues=("BINANCE", "COINBASE"),
    allowed_quote_currencies=("USDT", "USD"),
    max_order_notional=Decimal(500),
    max_position_notional=Decimal(1000),
    max_gross_exposure=Decimal(2000),
    max_concentration_pct=Decimal(50),
    max_daily_loss=Decimal(100),
    max_drawdown_pct=Decimal(10),
    max_loss_streak=4,
    max_open_orders=10,
    max_price_age_seconds=120,
    allow_delayed_data=True,  # paper only; live requires explicit operator acceptance (TRD-39)
    max_spread_bps=Decimal(25),
    max_cross_source_deviation_bps=Decimal(50),
    max_slippage_bps=Decimal(20),
    max_cost_bps=Decimal(100),
    rounding_tolerance_bps=Decimal(10),
    fee_bps_assumption=Decimal(60),  # ASSUMPTION pending venue fee confirmation (B-08)
    approval_ttl_seconds=900,
    intent_ttl_seconds=3600,
    reconciliation_max_age_seconds=900,
    risk_per_trade_pct=Decimal(1),
    uncertainty_haircut_pct=Decimal(25),
    protective_retry_max=2,
)

LIMIT_SEMANTICS: dict[str, dict[str, str]] = {
    "max_order_notional": {
        "measure": "quantity × approved limit price",
        "currency": "quote currency (USD)",
        "boundary": "per order",
        "fees": "excluded (checked separately in max_cost_bps)",
        "unrealised": "n/a",
        "unavailable": "block new exposure",
    },
    "max_position_notional": {
        "measure": "post-trade position quantity × reference price (limit price for the new order)",
        "currency": "USD",
        "boundary": "per instrument, point in time",
        "fees": "excluded",
        "unrealised": "marked at latest fresh quote",
        "unavailable": "block new exposure",
    },
    "max_gross_exposure": {
        "measure": "Σ |position × mark| + open exposure-increasing orders + this order",
        "currency": "USD",
        "boundary": "per account, point in time",
        "fees": "excluded",
        "unrealised": "marked at latest fresh quote",
        "unavailable": "block new exposure",
    },
    "max_concentration_pct": {
        "measure": "post-trade position notional / account equity",
        "currency": "USD",
        "boundary": "point in time",
        "fees": "excluded",
        "unrealised": "included in equity",
        "unavailable": "block new exposure",
    },
    "max_open_positions": {
        "measure": "instruments held (at least one lot) or with a resting buy, after this trade",
        "currency": "n/a (a count)",
        "boundary": "per account, point in time",
        "fees": "n/a",
        "unrealised": "n/a",
        "unavailable": "block new exposure",
    },
    "max_open_risk_pct": {
        "measure": "Σ loss if every stop is hit: held quantity × (mark − stop-limit) for stopped "
        "quantity, the full mark value for unstopped quantity, plus resting entries and this "
        "trade at their own stops (the full notional when they have none); ÷ equity",
        "currency": "account currency, as % of equity",
        "boundary": "per account, point in time",
        "fees": "excluded",
        "unrealised": "marked at the latest fresh quote; gaps can lose more than this",
        "unavailable": "block new exposure",
    },
    "max_daily_loss": {
        "measure": "−(realised P&L since 00:00 UTC + current unrealised P&L), fees included",
        "currency": "USD",
        "boundary": "UTC calendar day (crypto trades 24/7)",
        "fees": "included",
        "unrealised": "included",
        "unavailable": "block new exposure",
    },
    "max_drawdown_pct": {
        "measure": "(high-water mark − equity) / high-water mark from equity snapshots",
        "currency": "USD",
        "boundary": "since account creation, never resets automatically",
        "fees": "included",
        "unrealised": "included",
        "unavailable": "block new exposure",
    },
    "max_loss_streak": {
        "measure": "consecutive closed round trips with negative realised P&L",
        "currency": "count",
        "boundary": "resets on a winning round trip",
        "fees": "included",
        "unrealised": "excluded",
        "unavailable": "block new exposure",
    },
}


# The owner's 100 USD demo (S100; the owner, 2026-11-18: "20 % and 10 in a row"): R08's
# account-wide limits, so that their own rules decide first (2 USD a trade, 6 USD a day, a pause
# after 3 losses in a row; their October rule: stop for good at -20 USD). At 100 USD the
# defaults (10 %, 4) stopped every new trade 10 USD below the best or 2 losses after the 2
# the account already had, until the policy changed.
HUNDRED_AMOUNT = Decimal(100)
HUNDRED_DRAWDOWN_PCT = Decimal(20)
HUNDRED_LOSS_STREAK = 10


def hundred_limits(p: RiskPolicyParams) -> dict[str, Decimal | int]:
    """R08's limits to raise for the owner's 100 USD rules: only those below them, so a limit the
    owner set higher is never lowered."""
    out: dict[str, Decimal | int] = {}
    if p.max_drawdown_pct < HUNDRED_DRAWDOWN_PCT:
        out["max_drawdown_pct"] = HUNDRED_DRAWDOWN_PCT
    if p.max_loss_streak < HUNDRED_LOSS_STREAK:
        out["max_loss_streak"] = HUNDRED_LOSS_STREAK
    return out


# The owner's Exness demo (S119, ADR-042): the portal's orders tested there, on the PDF plan.
EXNESS_VENUE = "EXNESS"
EXNESS_GOLD = "CFD:XAU/USD@EXNESS"
EXNESS_LEVERAGE = Decimal(50)  # as HFM's demo: a gold trade on margin, never more than this
EXNESS_OPEN_RISK_PCT = Decimal(20)  # the PDF plan: two trades of 10 % open at once
# The PDF plan has no drawdown stop: the cap as it was. S151b: kept at 60 by its own number when
# the cap rose to 80 for Robot D, so the owner's demo never changes by it.
EXNESS_DRAWDOWN_PCT = Decimal(60)


def exness_demo_changes(p: RiskPolicyParams, alias: str) -> dict[str, Any]:
    """What the policy needs for trades on the owner's Exness demo account ``alias``: Exness
    and its gold allowed, a short allowed there (SELL), an order that waits for gold to reach its
    level (a pending order, S123), held on margin like HFM's demo, no fee
    beyond the spread, and that one account's own limits for the PDF plan. Only what is missing
    is added; nothing else changes. Empty when nothing is missing."""
    out: dict[str, Any] = {}
    if EXNESS_VENUE not in p.allowed_venues:
        out["allowed_venues"] = (*p.allowed_venues, EXNESS_VENUE)
    if EXNESS_GOLD not in p.allowed_instruments:
        out["allowed_instruments"] = (*p.allowed_instruments, EXNESS_GOLD)
    if EXNESS_VENUE not in p.short_venues:
        out["short_venues"] = (*p.short_venues, EXNESS_VENUE)
    if "STOP_LIMIT" not in p.allowed_order_types:  # S123: a pending order at a level
        out["allowed_order_types"] = (*p.allowed_order_types, "STOP_LIMIT")
    if all(m.venue != EXNESS_VENUE for m in p.margin_venues):
        out["margin_venues"] = (
            *(m.model_dump() for m in p.margin_venues),
            {"venue": EXNESS_VENUE, "max_leverage": EXNESS_LEVERAGE},
        )
    if all(f.venue != EXNESS_VENUE for f in p.venue_fees):
        out["venue_fees"] = (
            *(f.model_dump() for f in p.venue_fees),
            {"venue": EXNESS_VENUE, "bps": Decimal(0)},
        )
    if all(x.account != alias for x in p.account_limits):
        out["account_limits"] = (
            *(x.model_dump() for x in p.account_limits),
            {
                "account": alias,
                "max_drawdown_pct": EXNESS_DRAWDOWN_PCT,
                "max_open_risk_pct": EXNESS_OPEN_RISK_PCT,
            },
        )
    return out


# Fields added after policies were stored, with their defaults. Left out of the hash while
# they hold the default, so the hashes of existing policy versions stay valid (active_policy
# re-checks them and fails closed). A default here must never change.
ADDED_LATER: dict[str, Any] = {
    "venue_fees": (),
    "short_venues": (),
    "margin_venues": (),
    "account_limits": (),
    "max_open_positions": 3,
    "max_open_risk_pct": Decimal(3),
}


def _stored(params: RiskPolicyParams) -> dict[str, Any]:
    """The policy as it is kept: an account's own limits added later are left out while unset
    (S151b, its review). The version before them reads such a row as it did; with the key and
    a null it refused the whole policy, which then blocked every new trade (fail closed) after
    a rollback. Read back, a missing key is None again."""
    data = params.model_dump(mode="python")
    data["account_limits"] = tuple(
        {k: v for k, v in row.items() if not (k in ACCOUNT_LIMITS_ADDED_LATER and v is None)}
        for row in data["account_limits"]
    )
    return data


def policy_hash(params: RiskPolicyParams) -> str:
    data = _stored(params)
    for key, default in ADDED_LATER.items():
        if data[key] == default:
            del data[key]
    return canonical_hash(data)


async def active_policy(conn: AsyncConnection) -> tuple[int, RiskPolicyParams]:
    row = (
        await conn.execute(select(risk_policies).where(risk_policies.c.active.is_(True)))
    ).first()
    if row is None:
        raise ConflictError("no active risk policy; risk checks cannot pass (fail closed)")
    try:
        params = RiskPolicyParams.model_validate(row.params)
    except ValueError:
        raise ConflictError("active risk policy is invalid (fail closed)") from None
    if policy_hash(params) != row.params_hash:
        raise ConflictError("active risk policy failed its integrity check (fail closed)")
    return int(row.version), params


async def policy_at(conn: AsyncConnection, version: int) -> RiskPolicyParams | None:
    """A stored version of the policy, checked as the active one is; None when it is missing,
    invalid or fails its integrity check (its caller then fails closed)."""
    row = (
        await conn.execute(select(risk_policies).where(risk_policies.c.version == version))
    ).first()
    if row is None:
        return None
    try:
        params = RiskPolicyParams.model_validate(row.params)
    except ValueError:
        return None
    return params if policy_hash(params) == row.params_hash else None


async def versions_after(conn: AsyncConnection, version: int, until: int) -> list[int]:
    """The policy versions stored after ``version``, up to ``until`` included, in order."""
    return [
        int(v)
        for v in await conn.scalars(
            select(risk_policies.c.version)
            .where(risk_policies.c.version > version, risk_policies.c.version <= until)
            .order_by(risk_policies.c.version)
        )
    ]


async def ensure_default_policy(conn: AsyncConnection, now: datetime) -> int:
    """Create version 1 if no policy exists. Returns the active version."""
    existing = (
        await conn.execute(select(risk_policies.c.version).where(risk_policies.c.active.is_(True)))
    ).first()
    if existing is not None:
        return int(existing.version)
    await _insert(
        conn,
        version=1,
        params=DEFAULT_POLICY,
        reason="default conservative paper policy",
        created_by="system",
        now=now,
    )
    await record(
        conn,
        action="risk_policy.created",
        actor=Actor.system("policy"),
        occurred_at=now,
        entity_type="risk_policy",
        entity_id="1",
        payload={"version": 1},
    )
    return 1


async def _insert(
    conn: AsyncConnection,
    *,
    version: int,
    params: RiskPolicyParams,
    reason: str,
    created_by: str,
    now: datetime,
) -> None:
    await conn.execute(
        risk_policies.insert().values(
            id=uuid7(),
            version=version,
            params=to_jsonable(_stored(params)),
            params_hash=policy_hash(params),
            active=True,
            reason=reason,
            created_by=created_by,
            created_at=now,
        )
    )


ALLOWLISTS = ("allowed_instruments", "allowed_venues", "allowed_quote_currencies")


async def check_new_allowlist_entries(
    conn: AsyncConnection, current: RiskPolicyParams | None, new: RiskPolicyParams
) -> None:
    """Entries added to an allowlist must exist, an added instrument must be tradable, and its
    venue and quote currency must be allowed too (otherwise R04 refuses every proposal). A fee
    may only be set for a known venue (a misspelt one would silently change nothing)."""
    old = current.model_dump() if current is not None else {}
    added = {k: [v for v in getattr(new, k) if v not in old.get(k, ())] for k in ALLOWLISTS}
    problems: list[str] = []
    fee_venues = [f.venue for f in new.venue_fees]
    known_venues = {
        r.key
        for r in await conn.execute(
            select(venues.c.key).where(venues.c.key.in_(added["allowed_venues"] + fee_venues))
        )
    }
    problems += [f"unknown venue {v}" for v in added["allowed_venues"] if v not in known_venues]
    problems += [f"fee for unknown venue {v}" for v in fee_venues if v not in known_venues]
    known_assets = {
        r.symbol
        for r in await conn.execute(
            select(assets.c.symbol).where(assets.c.symbol.in_(added["allowed_quote_currencies"]))
        )
    }
    problems += [
        f"unknown currency {c}" for c in added["allowed_quote_currencies"] if c not in known_assets
    ]
    quote = assets.alias("quote")
    rows = {
        r.canonical_key: r
        for r in await conn.execute(
            select(
                instruments.c.canonical_key, instruments.c.tradable, venues.c.key, quote.c.symbol
            )
            .join(venues, venues.c.id == instruments.c.venue_id)
            .join(quote, quote.c.id == instruments.c.quote_asset_id)
            .where(instruments.c.canonical_key.in_(added["allowed_instruments"]))
        )
    }
    for key in added["allowed_instruments"]:
        r = rows.get(key)
        if r is None:
            problems.append(f"unknown instrument {key}")
        elif not r.tradable:
            problems.append(f"{key} is not tradable (no adapter trades it)")
        else:
            if r.key not in new.allowed_venues:
                problems.append(f"{key} also needs venue {r.key} allowed")
            if r.symbol not in new.allowed_quote_currencies:
                problems.append(f"{key} also needs currency {r.symbol} allowed")
    if problems:
        raise ValidationFailedError("; ".join(problems))


async def change_policy(
    conn: AsyncConnection,
    *,
    principal: Principal,
    new_params: dict[str, Any],
    reason: str,
    now: datetime,
    settings: Settings,
    expected_version: int | None = None,
) -> int:
    """Separate authenticated workflow (TRD-11): capability, fresh MFA, reason.

    Non-retroactive: approvals bind the policy version, so a change invalidates them; since
    S139a only for the accounts whose own rules it changed (``same_for_account``: another
    account's own limits alone leave an approval valid, its checks run again at sending).
    ``expected_version``: the version the change was worked out from; refused if another
    change came first (a second tab, a double click).
    """
    require(principal, Capability.CHANGE_RISK_LIMITS, now=now, settings=settings)
    if len(reason.strip()) < 10:
        raise ValidationFailedError("a reason of at least 10 characters is required")
    try:
        params = RiskPolicyParams.model_validate(new_params)
    except ValueError as exc:
        raise ValidationFailedError(f"invalid policy: {exc}") from None
    current = (
        await conn.execute(
            select(risk_policies).where(risk_policies.c.active.is_(True)).with_for_update()
        )
    ).first()
    if expected_version is not None and (current is None or current.version != expected_version):
        raise ConflictError("the risk policy changed since this page was shown: look again")
    if current is not None and current.params_hash == policy_hash(params):
        raise ConflictError("the new policy is identical to the active one")
    await check_new_allowlist_entries(
        conn,
        RiskPolicyParams.model_validate(current.params) if current is not None else None,
        params,
    )
    version = (current.version + 1) if current is not None else 1
    if current is not None:
        await conn.execute(
            update(risk_policies).where(risk_policies.c.id == current.id).values(active=False)
        )
    await _insert(
        conn,
        version=version,
        params=params,
        reason=reason.strip(),
        created_by=str(principal.user_id),
        now=now,
    )
    await record(
        conn,
        action="risk_policy.changed",
        actor=principal.actor,
        occurred_at=now,
        entity_type="risk_policy",
        entity_id=str(version),
        payload={
            "from_version": current.version if current else None,
            "to_version": version,
            "reason": reason,
        },
    )
    return version
