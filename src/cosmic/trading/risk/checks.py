"""Risk checks R01–R20 (doc 08 §3). Each is pure and returns PASS, FAIL or UNKNOWN."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any

from cosmic.core.labels import DataLabel
from cosmic.core.money import BPS, ZERO
from cosmic.trading import news
from cosmic.trading.modes import SIMULATED_ACCOUNT_KINDS, Operation, mode_permits
from cosmic.trading.policy import RiskPolicyParams
from cosmic.trading.precision import InstrumentRulesView, is_on_grid
from cosmic.trading.risk.context import AccountState, RiskContext, Stage
from cosmic.trading.risk.rooms import open_risk

HUNDRED = Decimal(100)


class Status(StrEnum):
    PASS = "PASS"  # noqa: S105 - check status  # nosec B105
    FAIL = "FAIL"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class CheckResult:
    code: str
    name: str
    status: Status
    message: str
    detail: dict[str, Any] = field(default_factory=dict)


Check = Callable[[RiskContext, RiskPolicyParams], CheckResult]


def _r(code: str, name: str, status: Status, message: str, **detail: Any) -> CheckResult:
    return CheckResult(code, name, status, message, detail)


def r01_mode(ctx: RiskContext, _p: RiskPolicyParams) -> CheckResult:
    op = Operation.OPEN_EXPOSURE if ctx.request.exposure_increasing else Operation.REDUCE_EXPOSURE
    ok, why = mode_permits(ctx.mode, op, account_kind=ctx.account.kind)
    return _r(
        "R01",
        "Mode permits operation",
        Status.PASS if ok else Status.FAIL,
        why,
        mode=ctx.mode.value,
        operation=op.value,
    )


def r02_account(ctx: RiskContext, _p: RiskPolicyParams) -> CheckResult:
    a = ctx.account
    if a.status != "ACTIVE":
        return _r("R02", "Account", Status.FAIL, f"account {a.alias} is {a.status}")
    if a.alias != ctx.request.account_alias:
        return _r("R02", "Account", Status.FAIL, "account does not match the request")
    if a.venue_key != ctx.instrument.venue_key:
        return _r(
            "R02",
            "Account",
            Status.FAIL,
            f"account trades on {a.venue_key}, not {ctx.instrument.venue_key}",
        )
    return _r("R02", "Account", Status.PASS, f"{a.kind.lower()} account {a.alias} is active")


def r03_integrity(ctx: RiskContext, p: RiskPolicyParams) -> CheckResult:
    return integrity(ctx.account, ctx.now, p)


def integrity(a: AccountState, now: datetime, p: RiskPolicyParams) -> CheckResult:
    """R03 from the account alone, so the readiness panel (S52) judges as the check does."""
    if a.reconciliation_status != "OK":
        return _r(
            "R03",
            "Account integrity",
            Status.FAIL,
            f"reconciliation is {a.reconciliation_status}; new exposure blocked until OK",
        )
    if a.last_reconciled_at is None or now - a.last_reconciled_at > timedelta(
        seconds=p.reconciliation_max_age_seconds
    ):
        return _r(
            "R03",
            "Account integrity",
            Status.UNKNOWN,
            "last successful reconciliation is too old or missing",
            last_reconciled_at=a.last_reconciled_at,
        )
    if (
        a.unknown_orders is None
        or a.cash_available is None
        or a.positions is None
        or a.open_orders is None
    ):
        return _r(
            "R03", "Account integrity", Status.UNKNOWN, "cash, positions or open orders are unknown"
        )
    if a.unknown_orders > 0:
        return _r(
            "R03",
            "Account integrity",
            Status.FAIL,
            f"{a.unknown_orders} order(s) in UNKNOWN_ORDER_STATE must be reconciled first",
        )
    return _r("R03", "Account integrity", Status.PASS, "account reconciled; no unknown orders")


def r04_permissions(ctx: RiskContext, p: RiskPolicyParams) -> CheckResult:
    r, i = ctx.request, ctx.instrument
    problems = []
    if i.canonical_key not in p.allowed_instruments:
        problems.append(f"{i.canonical_key} is not on the allowed instrument list")
    if i.venue_key not in p.allowed_venues:
        problems.append(f"venue {i.venue_key} is not allowed")
    if i.quote_currency not in p.allowed_quote_currencies:
        problems.append(f"currency {i.quote_currency} is not allowed")
    if r.order_type not in p.allowed_order_types:
        problems.append(f"order type {r.order_type} is not allowed")
    if r.time_in_force not in p.allowed_time_in_force:
        problems.append(f"time in force {r.time_in_force} is not allowed")
    if (
        r.side == "SELL"
        and r.exposure_increasing
        and not p.shorts_allowed(i.venue_key, i.asset_class)
    ):
        problems.append(
            "short selling is not allowed"
            + (" on spot" if i.asset_class != "CFD" else f" on {i.venue_key} (risk policy)")
        )
    if not i.tradable:
        problems.append(f"{i.canonical_key} is reference-only, not tradable")
    if problems:
        return _r("R04", "Instrument permissions", Status.FAIL, "; ".join(problems))
    return _r(
        "R04",
        "Instrument permissions",
        Status.PASS,
        "instrument, venue, currency and order type allowed",
    )


def r05_order_notional(ctx: RiskContext, p: RiskPolicyParams) -> CheckResult:
    n = ctx.request.notional
    status = Status.PASS if n <= p.max_order_notional else Status.FAIL
    return _r(
        "R05",
        "Order notional",
        status,
        f"order notional {n:.2f} vs limit {p.max_order_notional}",
        notional=n,
        limit=p.max_order_notional,
    )


def _position(ctx: RiskContext, key: str) -> Decimal:
    for pos in ctx.account.positions or ():
        if pos.instrument_key == key:
            return pos.quantity
    return ZERO


def r06_position(ctx: RiskContext, p: RiskPolicyParams) -> CheckResult:
    a, r = ctx.account, ctx.request
    if a.positions is None or a.equity is None:
        return _r(
            "R06", "Position and concentration", Status.UNKNOWN, "positions or equity unknown"
        )
    after = _position(ctx, r.instrument_key) + (r.quantity if r.side == "BUY" else -r.quantity)
    notional_after = abs(after) * r.limit_price  # a short is a position too (S66)
    if notional_after > p.max_position_notional:
        return _r(
            "R06",
            "Position and concentration",
            Status.FAIL,
            f"post-trade position {notional_after:.2f} exceeds {p.max_position_notional}",
            position_after=after,
            notional_after=notional_after,
        )
    if a.equity <= ZERO:
        return _r(
            "R06", "Position and concentration", Status.FAIL, "account equity is not positive"
        )
    lev = p.margin_for(ctx.instrument.venue_key, ctx.instrument.asset_class, a.kind)
    if lev is not None:
        # A demo CFD held on margin (S99): the position may reach ``lev`` times the equity; its
        # loss is bounded by its stop (R19), not by its value.
        times = notional_after / a.equity
        if times > lev:
            return _r(
                "R06",
                "Position and concentration",
                Status.FAIL,
                f"post-trade position {notional_after:.2f} is {times:.1f}× the account's equity "
                f"{a.equity:.2f}; on margin at most {lev.normalize():f}×",
                position_after=after,
                leverage=times,
            )
        return _r(
            "R06",
            "Position and concentration",
            Status.PASS,
            f"post-trade position {notional_after:.2f} ({times:.1f}× equity, on margin, at most "
            f"{lev.normalize():f}×)",
            position_after=after,
            leverage=times,
        )
    conc = notional_after / a.equity * HUNDRED
    if conc > p.max_concentration_pct:
        return _r(
            "R06",
            "Position and concentration",
            Status.FAIL,
            f"post-trade concentration {conc:.1f}% exceeds {p.max_concentration_pct}%",
            concentration_pct=conc,
        )
    return _r(
        "R06",
        "Position and concentration",
        Status.PASS,
        f"post-trade position {notional_after:.2f} ({conc:.1f}% of equity)",
        position_after=after,
        concentration_pct=conc,
    )


def _free_margin(ctx: RiskContext, p: RiskPolicyParams) -> Decimal | None:
    """What a demo account with CFDs on margin has free (S141b): its equity less what its open
    positions and its resting entries hold back, each at the policy's leverage (``margin_for``;
    anything else it holds, at its full value). A BUY and a SELL hold back the same. None when its
    equity or a mark is unknown.

    The books hold a CFD as if paid in full, so their cash alone cannot say it: with 1 ounce
    bought it is some 4,000 USD below zero, and a second BUY was always refused; with 1 ounce
    sold it is as much above, and said nothing."""
    a = ctx.account
    if a.equity is None or a.positions is None or a.open_orders is None:
        return None

    def held_back(instrument_key: str, value: Decimal) -> Decimal:
        asset_class = "CFD" if instrument_key.startswith("CFD:") else ""
        return value / (p.margin_for(a.venue_key, asset_class, a.kind) or Decimal(1))

    free = a.equity
    for pos in a.positions:
        if pos.quantity == ZERO:
            continue
        if pos.mark_price is None:
            return None
        free -= held_back(pos.instrument_key, abs(pos.quantity * pos.mark_price))
    for o in a.open_orders:
        if not o.reduce_only:
            free -= held_back(o.instrument_key, o.remaining_quantity * o.limit_price)
    return free


def r07_exposure_cash(ctx: RiskContext, p: RiskPolicyParams) -> CheckResult:
    a, r = ctx.account, ctx.request
    if a.positions is None or a.open_orders is None or a.cash_available is None:
        return _r(
            "R07", "Exposure and buying power", Status.UNKNOWN, "positions, orders or cash unknown"
        )
    gross = ZERO
    for pos in a.positions:
        if pos.quantity != ZERO:
            if pos.mark_price is None:
                return _r(
                    "R07",
                    "Exposure and buying power",
                    Status.UNKNOWN,
                    f"no fresh mark price for held {pos.instrument_key}",
                )
            gross += abs(pos.quantity * pos.mark_price)
    reserved = ZERO
    for o in a.open_orders:
        if not o.reduce_only:  # a resting entry, a buy or (S66) a short
            gross += o.remaining_quantity * o.limit_price
            reserved += o.remaining_quantity * o.limit_price
    gross_after = gross + r.notional
    if gross_after > p.max_gross_exposure:
        return _r(
            "R07",
            "Exposure and buying power",
            Status.FAIL,
            f"gross exposure after trade {gross_after:.2f} exceeds {p.max_gross_exposure}",
            gross_after=gross_after,
        )
    fees = r.notional * p.fee_bps_for(ctx.instrument.venue_key) / BPS
    # A new position needs its value in free cash, a short as a buy (kept as conservative as a
    # fully-paid buy, S66); closing one needs none. A demo CFD on margin (S99) needs its value
    # at the policy's leverage, never the broker's own (a far smaller share), out of what the
    # account has free on margin (S141b).
    lev = p.margin_for(ctx.instrument.venue_key, ctx.instrument.asset_class, a.kind)
    held_back = r.notional / lev if lev is not None else r.notional
    needed = held_back + fees if r.exposure_increasing else ZERO
    free = a.cash_available - reserved if lev is None else _free_margin(ctx, p)
    name = "free cash" if lev is None else "free margin"
    if free is None:
        return _r("R07", "Exposure and buying power", Status.UNKNOWN, "equity unknown")
    if needed > free:
        return _r(
            "R07",
            "Exposure and buying power",
            Status.FAIL,
            f"needs {needed:.2f} incl. estimated fees; {name} is {free:.2f}",
            free_cash=free,
        )
    return _r(
        "R07",
        "Exposure and buying power",
        Status.PASS,
        f"gross exposure after trade {gross_after:.2f}; {name} {free:.2f}",
        gross_after=gross_after,
    )


def r08_loss_limits(ctx: RiskContext, p: RiskPolicyParams) -> CheckResult:
    return loss_limits(ctx.account, p)


def loss_limits(a: AccountState, p: RiskPolicyParams) -> CheckResult:
    """R08 from the account alone, so the readiness panel (S52) judges as the check does."""
    realized, unrealized = a.realized_pnl_today, a.unrealized_pnl
    equity, hwm, streak = a.equity, a.high_water_mark, a.loss_streak
    if realized is None or unrealized is None or equity is None or hwm is None or streak is None:
        return _r(
            "R08",
            "Loss limits",
            Status.UNKNOWN,
            "P&L, equity, high-water mark or loss streak unknown",
        )
    day_loss = -(realized + unrealized)
    # S151b: a demo account's own % of its balance at the day's start (Robots C and D), else the
    # policy's amount. The day's start is today's equity less today's closed and open results:
    # the balance at 00:00 UTC (the owner's answer of 2026-12-22), with no deposit since; S151c:
    # one formula (``AccountState.day_start_balance``) for this check and the robots' own stop.
    start = a.day_start_balance
    if start is None:  # cannot happen: every part is known here; never pass without a start
        return _r("R08", "Loss limits", Status.UNKNOWN, "the day's start unknown")
    limit = p.daily_loss_limit(a.alias, a.kind, start)
    if limit is None:  # cannot happen: the start is known here; never pass without a limit
        return _r("R08", "Loss limits", Status.UNKNOWN, "daily loss limit unknown")
    if day_loss >= limit:
        own = p.own_limits_of(a.alias, a.kind)
        pct = None if own is None else own.max_daily_loss_pct
        return _r(
            "R08",
            "Loss limits",
            Status.FAIL,
            f"daily loss {day_loss:.2f} reached limit {p.max_daily_loss}"
            if pct is None
            else f"daily loss {day_loss:.2f} reached limit {limit:.2f} "
            f"({pct} % of the day's start {start:.2f})",
        )
    dd = (hwm - equity) / hwm * HUNDRED if hwm > ZERO else ZERO
    if dd >= p.max_drawdown_pct:
        return _r(
            "R08",
            "Loss limits",
            Status.FAIL,
            f"drawdown {dd:.2f}% reached limit {p.max_drawdown_pct}%",
        )
    if streak >= p.max_loss_streak:
        return _r(
            "R08",
            "Loss limits",
            Status.FAIL,
            f"{streak} consecutive losing trades (limit {p.max_loss_streak})",
        )
    return _r(
        "R08",
        "Loss limits",
        Status.PASS,
        f"daily loss {max(day_loss, ZERO):.2f}, drawdown {dd:.2f}%, loss streak {streak}",
    )


LIVE_QUOTE_MAX_AGE_SECONDS = 5  # ADR-034: real money trades only on the book just read
# A check's detail flag: it failed only because the price moved or aged (R09's age, R10's band).
PRICE_MOVED = "price_moved"
PROPOSE_AGAIN = "propose it again"  # the end of a real-money entry refused for its price's age


def live_price_too_old(quote_at: datetime, now: datetime) -> str | None:
    """Just before a real-money entry is sent: the venue's price it was checked on must still be
    at most 5 s old (ADR-034), or the order is not sent. None when it may go."""
    age = (now - quote_at).total_seconds()
    if 0 <= age <= LIVE_QUOTE_MAX_AGE_SECONDS:
        return None
    return (
        f"the venue's price was {age:.1f}s old when the order was ready to send (at most "
        f"{LIVE_QUOTE_MAX_AGE_SECONDS}s): {PROPOSE_AGAIN}"
    )


def r09_price_validity(ctx: RiskContext, p: RiskPolicyParams) -> CheckResult:
    m = ctx.market
    acceptable = {DataLabel.LIVE} | (
        {DataLabel.DELAYED}
        if p.allow_delayed_data and ctx.account.kind in SIMULATED_ACCOUNT_KINDS
        else set()
    )
    if m.quote_label not in acceptable:
        return _r(
            "R09",
            "Price validity and freshness",
            Status.FAIL,
            f"quote is {m.quote_label.value}; acceptable: {sorted(x.value for x in acceptable)}",
        )
    if m.quote_ts is None or m.mid is None:
        return _r("R09", "Price validity and freshness", Status.UNKNOWN, "no reference price")
    age = (ctx.now - m.quote_ts).total_seconds()
    limit = p.max_price_age_seconds
    if ctx.account.kind not in SIMULATED_ACCOUNT_KINDS:
        limit = min(limit, LIVE_QUOTE_MAX_AGE_SECONDS)
        if age < 0:
            return _r(
                "R09",
                "Price validity and freshness",
                Status.FAIL,
                f"the venue's price is stamped {-age:.1f}s in the future: the clock moved",
            )
    if age > limit:
        return _r(
            "R09",
            "Price validity and freshness",
            Status.FAIL,
            f"quote is {age:.0f}s old (limit {limit}s)",
            **{PRICE_MOVED: True},
        )
    return _r(
        "R09",
        "Price validity and freshness",
        Status.PASS,
        f"{m.quote_label.value} quote, {age:.0f}s old",
        age_s=age,
    )


def r10_market_conditions(ctx: RiskContext, p: RiskPolicyParams) -> CheckResult:
    m, r, i = ctx.market, ctx.request, ctx.instrument
    if i.status not in ("ONLINE", "LIMIT_ONLY"):
        return _r("R10", "Market conditions", Status.FAIL, f"instrument status is {i.status}")
    if p.require_venue_status:
        if (
            m.venue_status_label is not DataLabel.DELAYED
            and m.venue_status_label is not DataLabel.LIVE
        ):
            return _r(
                "R10",
                "Market conditions",
                Status.UNKNOWN,
                f"venue status is {m.venue_status_label.value}",
            )
        if m.venue_status != "OPERATIONAL":
            return _r("R10", "Market conditions", Status.FAIL, f"venue status is {m.venue_status}")
    mid = m.mid
    if mid is None or m.bid is None or m.ask is None:
        return _r("R10", "Market conditions", Status.UNKNOWN, "no bid/ask")
    spread = (m.ask - m.bid) / mid * BPS
    if spread > p.max_spread_bps:
        return _r(
            "R10",
            "Market conditions",
            Status.FAIL,
            f"spread {spread:.1f} bps exceeds {p.max_spread_bps}",
        )
    if not (r.price_band_low <= r.limit_price <= r.price_band_high):
        return _r(
            "R10",
            "Market conditions",
            Status.FAIL,
            "limit price is outside the approved price band",
        )
    if not (r.price_band_low <= mid <= r.price_band_high):
        return _r(
            "R10",
            "Market conditions",
            Status.FAIL,
            f"mid {mid:.2f} outside approved band {r.price_band_low}–{r.price_band_high}",
            **{PRICE_MOVED: True},
        )
    if p.require_cross_source_check:
        if m.deviation_label is not DataLabel.DELAYED or m.deviation_bps is None:
            return _r(
                "R10",
                "Market conditions",
                Status.UNKNOWN,
                f"cross-venue check unavailable ({m.deviation_label.value})",
            )
        usual = (  # S135: the reference market's usual gap, taken off first
            ""
            if m.deviation_usual_gap_bps is None
            else f" beyond the reference's usual gap of {m.deviation_usual_gap_bps:+.1f} bps"
        )
        if m.deviation_bps > p.max_cross_source_deviation_bps:
            return _r(
                "R10",
                "Market conditions",
                Status.FAIL,
                f"venues differ by {m.deviation_bps:.1f} bps{usual} "
                f"(limit {p.max_cross_source_deviation_bps})",
            )
    return _r(
        "R10",
        "Market conditions",
        Status.PASS,
        f"spread {spread:.1f} bps; price inside band",
        spread_bps=spread,
    )


def r11_costs(ctx: RiskContext, p: RiskPolicyParams) -> CheckResult:
    m, r = ctx.market, ctx.request
    if r.max_slippage_bps > p.max_slippage_bps:
        return _r(
            "R11",
            "Costs and slippage",
            Status.FAIL,
            f"slippage tolerance {r.max_slippage_bps} bps exceeds policy {p.max_slippage_bps}",
        )
    mid = m.mid
    if mid is None or m.bid is None or m.ask is None:
        return _r("R11", "Costs and slippage", Status.UNKNOWN, "cannot estimate spread cost")
    half_spread = (m.ask - m.bid) / mid * BPS / 2
    fee_bps = p.fee_bps_for(ctx.instrument.venue_key)
    total = fee_bps + r.max_slippage_bps + half_spread
    if total > p.max_cost_bps:
        return _r(
            "R11",
            "Costs and slippage",
            Status.FAIL,
            f"estimated cost {total:.1f} bps exceeds {p.max_cost_bps}",
        )
    return _r(
        "R11",
        "Costs and slippage",
        Status.PASS,
        f"est. cost {total:.1f} bps (fee {fee_bps} ASSUMPTION + slippage + half spread)",
        estimated_cost_bps=total,
    )


def r12_duplicates(ctx: RiskContext, p: RiskPolicyParams) -> CheckResult:
    a, r = ctx.account, ctx.request
    if a.open_orders is None:
        return _r("R12", "Duplicates and conflicts", Status.UNKNOWN, "open orders unknown")
    if r.exposure_increasing:
        # One direction per account and market (S141b): the books hold no short beside a long, nor
        # a long beside a short (``fills.apply_fill``), while a hedging MT5 account opens the one
        # beside the other. That fill could not be booked, and every account would be blocked.
        if a.positions is None:
            return _r("R12", "Duplicates and conflicts", Status.UNKNOWN, "positions unknown")
        holding = _position(ctx, r.instrument_key)
        if (holding < ZERO) if r.side == "BUY" else (holding > ZERO):
            return _r(
                "R12",
                "Duplicates and conflicts",
                Status.FAIL,
                f"a {'sold' if r.side == 'BUY' else 'bought'} position in this instrument is open: "
                "an account holds one direction at a time",
            )
    same = [o for o in a.open_orders if o.instrument_key == r.instrument_key and not o.reduce_only]
    if any(o.side == r.side for o in same):
        return _r(
            "R12",
            "Duplicates and conflicts",
            Status.FAIL,
            "an open order on the same instrument and side exists",
        )
    if same:
        return _r(
            "R12",
            "Duplicates and conflicts",
            Status.FAIL,
            "a conflicting open order on this instrument exists",
        )
    if len(a.open_orders) >= p.max_open_orders:
        return _r(
            "R12",
            "Duplicates and conflicts",
            Status.FAIL,
            f"{len(a.open_orders)} open orders (limit {p.max_open_orders})",
        )
    if ctx.stage is Stage.PRE_APPROVAL and a.active_intents_same_instrument_side > 0:
        return _r(
            "R12",
            "Duplicates and conflicts",
            Status.FAIL,
            "another proposal for this instrument and side is pending",
        )
    return _r("R12", "Duplicates and conflicts", Status.PASS, "no duplicate or conflicting orders")


def r13_blackout(ctx: RiskContext, p: RiskPolicyParams) -> CheckResult:
    """No new trade in a blackout window of the risk policy, nor in a news window (S141d, the
    owner's news guard, ``trading.news``: 15 minutes before and after the US jobs report, the CPI
    and GDP with PCE; from 15 minutes before to 90 minutes after the Fed's decision). After the
    news calendar's last known day, no new trade either: no news is never assumed. An exit never
    meets this check (``REDUCE_CHECKS``)."""
    for w in p.blackout_windows:
        if w.start <= ctx.now < w.end:
            return _r("R13", "Event blackout", Status.FAIL, f"inside blackout window: {w.reason}")
    release = news.window_at(ctx.now)
    if release is not None:
        return _r("R13", "Event blackout", Status.FAIL, f"inside a news window: {release.words}")
    if not news.known(ctx.now):
        return _r(
            "R13",
            "Event blackout",
            Status.UNKNOWN,
            f"the news calendar ends {news.KNOWN_UNTIL:%d %b %Y}: next year's dates are needed",
        )
    return _r("R13", "Event blackout", Status.PASS, "no blackout or news window active")


def next_blackout(ctx: RiskContext, p: RiskPolicyParams) -> datetime | None:
    """When the next window R13 holds new trades in begins after ``ctx.now``: the risk policy's
    own windows, the news windows (S141d) and the news calendar's end; None when none is ahead.
    An entry handed to the broker before it must be sent by then or not at all (Qodo's fifth
    review of PR #10: an order may wait in the terminal's queue)."""
    starts = [w.start for w in p.blackout_windows if w.start > ctx.now]
    upcoming = news.next_window(ctx.now)
    if upcoming is not None and upcoming.start > ctx.now:
        starts.append(upcoming.start)
    if news.known(ctx.now):
        starts.append(news.KNOWN_UNTIL)
    return min(starts, default=None)


def r14_authorization(ctx: RiskContext, _p: RiskPolicyParams) -> CheckResult:
    if ctx.stage is Stage.PRE_APPROVAL:
        return _r(
            "R14", "Authorization", Status.PASS, "not yet required (approval is requested next)"
        )
    auth = ctx.authorization
    if auth is None:
        return _r("R14", "Authorization", Status.FAIL, "no approval record")
    problems = []
    if auth.approval_status not in ("ACTIVE", "CONSUMED"):
        problems.append(f"approval is {auth.approval_status}")
    if auth.approval_expires_at is None or auth.approval_expires_at <= ctx.now:
        problems.append("approval has expired")
    if auth.intent_expires_at is None or auth.intent_expires_at <= ctx.now:
        problems.append("trade intent has expired")
    if not auth.packet_hash_matches:
        problems.append("approved packet hash does not match the trade")
    if not auth.policy_version_matches:
        problems.append("risk policy changed since approval")
    if not auth.operator_can_approve:
        problems.append("approving operator lacks APPROVE_TRADE")
    if problems:
        return _r("R14", "Authorization", Status.FAIL, "; ".join(problems))
    return _r(
        "R14", "Authorization", Status.PASS, "valid single-use approval for this exact packet"
    )


def r15_incidents(ctx: RiskContext, _p: RiskPolicyParams) -> CheckResult:
    return incidents_check(ctx.critical_incident_categories)


def incidents_check(categories: frozenset[str]) -> CheckResult:
    """R15 from the open critical incidents alone (shared with the readiness panel, S52)."""
    blocking = categories & {"SECURITY", "ACCOUNTING"}
    if blocking:
        return _r(
            "R15",
            "Security and accounting incidents",
            Status.FAIL,
            f"open critical incident(s): {', '.join(sorted(blocking))}",
        )
    return _r("R15", "Security and accounting incidents", Status.PASS, "no blocking incident")


def r16_precision(ctx: RiskContext, _p: RiskPolicyParams) -> CheckResult:
    i, r = ctx.instrument, ctx.request
    rules = InstrumentRulesView(
        i.canonical_key, i.tick_size, i.lot_size, i.min_qty, i.max_qty, i.min_notional
    )
    if i.tick_size is None or i.lot_size is None:
        return _r(
            "R16", "Precision and minimums", Status.UNKNOWN, "instrument tick/lot size unknown"
        )
    problems = []
    if not is_on_grid(rules, r.quantity, r.limit_price):
        problems.append("quantity or price is not on the venue's lot/tick grid")
    if i.min_qty is not None and r.quantity < i.min_qty:
        problems.append(f"quantity below minimum {i.min_qty}")
    if i.max_qty is not None and r.quantity > i.max_qty:
        problems.append(f"quantity above maximum {i.max_qty}")
    if i.min_notional is not None and r.notional < i.min_notional:
        problems.append(f"notional below minimum {i.min_notional}")
    if problems:
        return _r("R16", "Precision and minimums", Status.FAIL, "; ".join(problems))
    return _r(
        "R16",
        "Precision and minimums",
        Status.PASS,
        "quantity and price on grid and above minimums",
    )


PROTECTIVE = frozenset({"STOP_LOSS", "TAKE_PROFIT"})


def r17_reduce_bound(ctx: RiskContext, _p: RiskPolicyParams) -> CheckResult:
    """Reduce-only orders may never exceed the held quantity minus pending reduce orders.

    An approved exit replaces the protective orders of the entries it closes (they are
    cancelled before it is sent), so those orders are not counted against it.
    """
    a, r = ctx.account, ctx.request
    if a.positions is None or a.open_orders is None:
        return _r("R17", "Reduce-only bound", Status.UNKNOWN, "position or open orders unknown")
    held = _position(ctx, r.instrument_key)
    replaced = [
        o
        for o in a.open_orders
        if o.instrument_key == r.instrument_key
        and o.purpose in PROTECTIVE
        and o.intent_id is not None
        and o.intent_id in r.closes
    ]
    pending = sum(
        (
            o.remaining_quantity
            for o in a.open_orders
            if o.instrument_key == r.instrument_key
            and o.reduce_only
            and o.side == r.side
            and not any(o is x for x in replaced)
        ),
        ZERO,
    )
    # A sell reduces a long; a buy reduces a short (S66): never past zero, never the wrong way.
    size = held if r.side == "SELL" else -held
    if size <= ZERO:
        return _r(
            "R17",
            "Reduce-only bound",
            Status.FAIL,
            f"a {r.side} reduces a {'long' if r.side == 'SELL' else 'short'} position; "
            f"the position is {held}",
        )
    if r.quantity + pending > size:
        return _r(
            "R17",
            "Reduce-only bound",
            Status.FAIL,
            f"reduce quantity {r.quantity} + pending {pending} exceeds held {size}",
        )
    note = (
        f"; replaces {len(replaced)} protective order(s) of the entries it closes"
        if replaced
        else ""
    )
    return _r("R17", "Reduce-only bound", Status.PASS, f"within held quantity {size}{note}")


def r18_open_positions(ctx: RiskContext, p: RiskPolicyParams) -> CheckResult:
    """How many instruments the account holds at once, counting resting buys (they become
    positions when they fill) and this trade; a holding below one lot is dust."""
    a, r = ctx.account, ctx.request
    if a.positions is None or a.open_orders is None:
        return _r("R18", "Concurrent positions", Status.UNKNOWN, "positions or orders unknown")
    held = {
        x.instrument_key
        for x in a.positions
        if x.quantity != ZERO and (x.lot_size is None or abs(x.quantity) >= x.lot_size)
    }
    resting = {o.instrument_key for o in a.open_orders if not o.reduce_only}
    n = len(held | resting | {r.instrument_key})
    if n > p.max_open_positions:
        return _r(
            "R18",
            "Concurrent positions",
            Status.FAIL,
            f"{n} positions after this trade (held or with a resting buy) exceed "
            f"{p.max_open_positions}",
            positions_after=n,
        )
    return _r(
        "R18",
        "Concurrent positions",
        Status.PASS,
        f"{n} of at most {p.max_open_positions} positions after this trade",
        positions_after=n,
    )


def r19_open_risk(ctx: RiskContext, p: RiskPolicyParams) -> CheckResult:
    """The loss if every stop is hit, as a share of equity: stopped quantity down to its
    stop-limit, unstopped quantity at its full value, resting entries and this trade at their
    own stops (full notional without one). Gaps can lose more than this."""
    a, r = ctx.account, ctx.request
    if a.positions is None or a.open_orders is None or a.equity is None:
        return _r("R19", "Total open risk", Status.UNKNOWN, "positions, orders or equity unknown")
    if a.equity <= ZERO:
        return _r("R19", "Total open risk", Status.FAIL, "account equity is not positive")
    risk = open_risk(a)  # shared with the auto-trader's sizing (rooms.buy_room)
    if risk is None:
        unmarked = next((pos.instrument_key for pos in a.positions if pos.mark_price is None), "")
        return _r("R19", "Total open risk", Status.UNKNOWN, f"no fresh mark for {unmarked}")
    if r.side == "SELL":  # a short loses as the price rises to its stop (S66)
        loss = (
            r.quantity * max(r.stop_limit_price - r.limit_price, ZERO)
            if r.stop_limit_price is not None
            else r.notional  # no stop: its full value, as an unstopped buy
        )
    else:
        floor = r.stop_limit_price if r.stop_limit_price is not None else ZERO
        loss = r.quantity * max(r.limit_price - floor, ZERO)
    total = risk + (loss if r.exposure_increasing else ZERO)
    pct = total / a.equity * HUNDRED
    if pct > p.max_open_risk_pct:
        return _r(
            "R19",
            "Total open risk",
            Status.FAIL,
            f"the loss if every stop is hit would be {total:.2f} ({pct:.2f}% of equity), above "
            f"{p.max_open_risk_pct}%",
            open_risk=total,
            open_risk_pct=pct,
        )
    return _r(
        "R19",
        "Total open risk",
        Status.PASS,
        f"loss if every stop is hit: {total:.2f} ({pct:.2f}% of equity; at most "
        f"{p.max_open_risk_pct}%)",
        open_risk=total,
        open_risk_pct=pct,
    )


def r20_live_activation(ctx: RiskContext, _p: RiskPolicyParams) -> CheckResult:
    """Real money only under the owner's live activation, within its cap (ADR-034): holdings at
    their mark, resting entries at their limit, and this order."""
    name = "Real-money activation"
    if ctx.account.kind in SIMULATED_ACCOUNT_KINDS:
        return _r("R20", name, Status.PASS, "not real money: no live activation needed")
    act = ctx.live_activation
    if act is None or act.expires_at <= ctx.now:
        return _r("R20", name, Status.FAIL, "no live activation of this account is active (gate I)")
    if not act.contract_current:
        return _r(
            "R20",
            name,
            Status.FAIL,
            "the adapter's code has no PASSED contract run on the test network: run it again",
        )
    a = ctx.account
    if a.positions is None or a.open_orders is None:
        return _r("R20", name, Status.UNKNOWN, "holdings or open orders are unknown")
    held = ZERO
    for pos in a.positions:
        if pos.quantity == ZERO:
            continue
        if pos.mark_price is None:
            return _r("R20", name, Status.UNKNOWN, f"no fresh mark for {pos.instrument_key}")
        held += abs(pos.quantity * pos.mark_price)  # a short is committed money too (S141b)
    resting = sum(
        (o.remaining_quantity * o.limit_price for o in a.open_orders if not o.reduce_only),
        ZERO,
    )
    total = held + resting + ctx.request.notional
    if total > act.cap:
        return _r(
            "R20",
            name,
            Status.FAIL,
            f"holdings {held:.2f} + open entries {resting:.2f} + this order "
            f"{ctx.request.notional:.2f} = {total:.2f}, above the activation's cap {act.cap:.2f}",
            committed=total,
            cap=act.cap,
        )
    return _r(
        "R20",
        name,
        Status.PASS,
        f"{total:.2f} committed of the activation's {act.cap:.2f}, until "
        f"{act.expires_at:%Y-%m-%d %H:%M} UTC",
        committed=total,
        cap=act.cap,
    )


EXPOSURE_CHECKS: tuple[Check, ...] = (
    r01_mode,
    r02_account,
    r03_integrity,
    r04_permissions,
    r05_order_notional,
    r06_position,
    r07_exposure_cash,
    r08_loss_limits,
    r09_price_validity,
    r10_market_conditions,
    r11_costs,
    r12_duplicates,
    r13_blackout,
    r14_authorization,
    r15_incidents,
    r16_precision,
    r18_open_positions,
    r19_open_risk,
    r20_live_activation,
)
REDUCE_CHECKS: tuple[Check, ...] = (r01_mode, r02_account, r16_precision, r17_reduce_bound)
