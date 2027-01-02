"""Robots C and D (S151c, ADR-061): Robot A's rule at a share of the balance.

The owner's request and answers of 2026-12-22: two robots on Robot A's rule and signals (its
4-hour trend and 15-minute trigger, the same entries at the same time, so A, C and D compare
fairly), each on its own Exness Pro demo of 10,000 USD: Robot C on terminal 4 risks 2 % of its
balance a trade, never more than 200 USD; Robot D on terminal 5 risks 10 %, never more than
1,000 USD. Each stops for the day after losing a share of its balance at 00:00 UTC (C 6 %, D
30 %) and for good a drop below its best (C 50 %, D 80 %). Robot D's demo ALONE may go past the
demo limits (80 %, 500,000 USD of gold an order, margin up to 100 x), never real money. The
governor is off for both, and they stand apart from Robot A's pause and stops.

Since GC-1 (ADR-065) Robot B's Gold's Clock has its limits here too: another rule
(``golds_clock``), the same kind of limits, shares of its balance at each trade, at 00:00 UTC and
below its best (``mandates.SHARE_ROBOTS``, the owner's plan of 2027-01-02).

S151d's setup (``robot_setup``) reads the profiles, and ``terms_for`` to judge the money a demo
opens with; their step (``trend_cd_step``, S151e) sizes and stops by it; the owner's START, OFF,
PAUSE and RESUME are ``trend_cd_start``. What it holds, each piece pure and tested where it can be:
- each robot's profile (``PROFILES``): its settings from ``mandates.SHARE_ROBOTS``, its demo's
  name from the policy (``ROBOT_C_DEMO``, ``ROBOT_D_DEMO``) and its demo's own limits;
- the terms its START grants (``terms_for``): its demo's whole balance as its money (as Robot
  A's START gives it all of its demo's, ``venue_balance.manage_all``), its USD cap as its loss a
  trade (its share of the balance at each trade is its size's job), one trade at a time, its
  total stop its whole money (its own stop for good acts first), until stopped;
- its demo account's own limits in the risk policy (``account_limits``), written with the
  owner's code only for that robot's own demo account (``own_limits``);
- its size (``size``): its share of the balance at each trade, never above its cap, its demo's
  value and margin limits or its mandate's money cap; rounded DOWN to the volume step, and a
  WAIT when one step is too big, never rounded up (Robot A's own sizing rounds up to one step);
- its daily stop (``day_limit``, ``day_room``): its share of its balance at 00:00 UTC, by the
  formula R08 uses (``AccountState.day_start_balance``, ``policy.share_of_day``), a ceiling one
  more full loss never passes (as Robots A's and B's daily limits, ``controls.day_room``);
- its stop for good (``breaker``): its drop below its best since START, as Robot A's;
- all of these now, in one reading (``standing``), and its START (``start``).

Prices: C and D decide at the same Exness price as Robot A, and their own
terminals' prices are never written into the shared Exness quotes that every robot's checks read
(S151a's isolation)."""

from __future__ import annotations

import contextlib
import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.config import Settings
from cosmic.core.errors import ConflictError
from cosmic.gold import controls, sim
from cosmic.gold.trend_test import BelowBest
from cosmic.identity.service import Principal
from cosmic.trading import context_builder, mandates
from cosmic.trading.accounts import Account
from cosmic.trading.policy import (
    DEMO_NOTIONAL,
    MAX_ACCOUNT_NOTIONAL,
    ROBOT_C_DEMO,
    ROBOT_D_DEMO,
    AccountLimits,
    RiskPolicyParams,
    active_policy,
    change_policy,
    share_of_day,
)

CENT = Decimal("0.01")
ZERO = Decimal(0)
AMOUNT = Decimal(10_000)  # each demo's money when opened (the owner's request of 2026-12-22)
CLOCK_AMOUNT = Decimal(50_000)  # Robot B's for Gold's Clock (their "yes to the plan", 2027-01-02)
ROBOT_B_DEMO = "exness-demo-1"  # Robot B's own demo, open since December 2026
MAX_MONEY = Decimal(1_000_000)  # the most a mandate's money may be (``MandateTerms.capital``)


@dataclass(frozen=True)
class RobotProfile:
    """Everything that tells Robot C from Robot D (and both from Robot A), and the limits of
    Robot B's Gold's Clock."""

    key: str  # its rule's key in the mandates
    robot: str  # its name in the robots' starts (migration 0045)
    label: str
    alias: str  # its demo account's name
    adapter: str  # its demo account's terminal (the only one it is granted on)
    terminal: str
    risk_pct: Decimal  # of its balance at each trade
    loss_cap: Decimal  # USD a trade at most
    day_pct: Decimal  # of its balance at 00:00 UTC: no new trade after losing it in a day
    stop_pct: Decimal  # below its best since START: it stops for good
    notional: Decimal  # its demo's gold an order, a position and in all, at most (R05 to R07)
    leverage: Decimal  # its demo's margin, x its equity (R06, R07)
    open_risk_pct: Decimal  # its demo's loss at once if every stop is hit, % of equity (R19)
    a_day: int | None = None  # its trades a day at most; None: as many as its rule gives
    amount: Decimal = AMOUNT  # what its demo should hold for its START
    way_out: str = "24-hour exit"  # its rule's own close, for the owner's words
    decided: str = "the owner's answers of 2026-12-22"  # whose limits these are, for the records

    @property
    def clock(self) -> bool:
        """Gold's Clock: Robot B's own rule, not Robot A's."""
        return self.key == mandates.GOLD_CLOCK


def _profile(key: str, robot: str, alias: str, **own: Any) -> RobotProfile:
    r = mandates.SHARE_ROBOTS[key]
    return RobotProfile(
        key=key,
        robot=robot,
        label=r.label,
        alias=alias,
        adapter=r.adapter,
        terminal=r.terminal,
        risk_pct=r.risk_pct,
        loss_cap=r.loss_cap,
        day_pct=r.day_pct,
        stop_pct=r.stop_pct,
        a_day=r.a_day,
        **own,
    )


# Robot C keeps every demo limit of today (100,000 USD of gold, 50 x); Robot D's demo alone goes
# past them (500,000, 100 x; the policy's lock, ``AccountLimits``). The loss at once (R19) is
# 1.5 x its share a trade: one trade and its rounding. One trade at a time is its mandate's
# ``max_open_positions`` (1): above 10,000 its USD cap is below its share, and R19 alone would
# let a second trade through.
ROBOT_C = _profile(
    mandates.GOLD_TREND_C,
    "ROBOT_C",
    ROBOT_C_DEMO,
    notional=DEMO_NOTIONAL,
    leverage=Decimal(50),
    open_risk_pct=Decimal(3),
)
ROBOT_D = _profile(
    mandates.GOLD_TREND_D,
    "ROBOT_D",
    ROBOT_D_DEMO,
    notional=MAX_ACCOUNT_NOTIONAL,
    leverage=Decimal(100),
    open_risk_pct=Decimal(15),
)
# Gold's Clock holds at most the gold its own balance can pay: its size sees to that at each trade
# (``golds_clock_step``), and its demo's own limits stop it at START's 50,000 whatever its size
# says. Its margin is the least the policy can write above none (2 x), never its limit.
ROBOT_B_CLOCK = _profile(
    mandates.GOLD_CLOCK,
    "ROBOT_B",
    ROBOT_B_DEMO,
    notional=CLOCK_AMOUNT,
    leverage=Decimal(2),
    open_risk_pct=Decimal("0.75"),
    amount=CLOCK_AMOUNT,
    way_out="close at 02:00 New York",
    decided='the owner\'s "yes to the plan" of 2027-01-02',
)
PROFILES = {p.key: p for p in (ROBOT_C, ROBOT_D, ROBOT_B_CLOCK)}


def profile_of(key: str) -> RobotProfile:
    """A share robot's profile by its rule (``mandates.SHARE_ROBOTS``); any other rule is refused
    (fail closed)."""
    found = PROFILES.get(key)
    if found is None:
        raise ConflictError(f"rule {key} has no limits of its own balance's shares")
    return found


def _share(money: Decimal, pct: Decimal) -> Decimal:
    return (money * pct / 100).quantize(CENT, ROUND_DOWN)


def terms_for(p: RobotProfile, money: Decimal) -> mandates.MandateTerms:
    """What its START grants on its own demo: ``money``, its demo's whole balance (its grant
    refuses any other amount), its USD cap as its loss a trade, one trade at a time, its rule's
    own trades a day (Gold's Clock one, the others no cap), until stopped.

    - Its loss a trade is its cap, not its share of ``money``: its size takes its share of its
      balance at each trade (``size``), so a balance grown past START's risks up to its cap, as
      the owner's rule says (the review of S151c).
    - Its stored total is its whole money, a record of START only: the mandate's total stop does
      not apply to these robots (``Mandate.total_stops``), so only their own stop for good
      (``breaker``, 50 % / 80 % below their best, Gold's Clock's 15 %) ends them (the owner's
      answers of 2026-12-22 and 2027-01-02). Its money must still hold one full losing trade (the
      grant's own rule), so C starts with 200 or more and D with 1,000 or more.
    - Its daily term is a record of START only: its daily stop is its share of its balance at
      00:00 UTC (``day_room``, R08)."""
    per_trade = p.loss_cap
    if money > MAX_MONEY:
        raise ConflictError(
            f"{money:,.2f} is more than an auto-trader may manage ({MAX_MONEY:,.2f}): {p.label}'s "
            f"demo should hold about {p.amount:,.0f}"
        )
    if money < per_trade:
        raise ConflictError(
            f"{money:,.2f} is too little for {p.label}: its money must hold one full losing trade "
            f"({per_trade:,.2f})"
        )
    daily = mandates.share_day_term(money, p.day_pct)
    if daily < mandates.SMALLEST_RISK:
        raise ConflictError(f"{money:,.2f} is too little for {p.label}'s daily share")
    return mandates.MandateTerms(
        account_alias=p.alias,
        strategy_key=p.key,
        instruments=(mandates.ROBOT_CD_GOLD,),
        max_loss_per_trade=per_trade,
        # without its own, kept as granted and never read
        max_trades_per_day=p.a_day or mandates.MONEY_TRADES_PER_DAY,
        max_open_positions=1,
        daily_loss_limit=daily,
        days=mandates.UNTIL_STOPPED_DAYS,
        capital=money,
        risk_pct=p.risk_pct,
        mode="AUTO",
        total_loss_limit=money,
        timeframe=mandates.HOURLY,
    )


def account_limits(p: RobotProfile, since: datetime) -> AccountLimits:
    """Its demo account's own limits in the risk policy: new trades stop its stop-for-good %
    below its best since ``since`` (its START), and after losing its daily % of its balance at
    00:00 UTC; its own value, margin and loss-at-once limits."""
    return AccountLimits(
        account=p.alias,
        max_drawdown_pct=p.stop_pct,
        max_open_risk_pct=p.open_risk_pct,
        max_order_notional=p.notional,
        max_position_notional=p.notional,
        max_gross_exposure=p.notional,
        margin_leverage=p.leverage,
        drawdown_from=since,
        max_daily_loss_pct=p.day_pct,
    )


async def own_limits(
    conn: AsyncConnection,
    *,
    p: RobotProfile,
    principal: Principal,
    account: Account,
    now: datetime,
    settings: Settings,
) -> bool:
    """Its demo account's own limits (``account_limits``, counted from ``now``, its START),
    with the owner's code, for that robot's own demo account only: a demo (SANDBOX) on its own
    terminal under its own name; anything else is refused before the policy is read. True when
    the policy changed."""
    if account.kind != "SANDBOX" or account.broker_adapter != p.adapter or account.alias != p.alias:
        raise ConflictError(
            f"{p.label}'s own limits go to its own demo account only ({p.alias} on {p.terminal})"
        )
    version, policy = await active_policy(conn)
    own = account_limits(p, since=now)
    if own in policy.account_limits:
        return False
    params = policy.model_dump()
    params["account_limits"] = [
        x.model_dump() for x in policy.account_limits if x.account != p.alias
    ] + [own.model_dump()]
    await change_policy(
        conn,
        principal=principal,
        new_params=params,
        reason=(
            f"{p.label} on its own demo ({p.alias}, {p.terminal}), {p.decided}: "
            f"for that demo account alone, new trades stop {p.stop_pct} % below its "
            f"best since this START and after losing {p.day_pct} % of its balance at 00:00 UTC in "
            f"a day; an order, a position and all its gold of up to {p.notional:,} USD, on margin "
            f"at up to {p.leverage} x its equity, {p.open_risk_pct} % of its equity at risk at "
            "once; every other account keeps its own limits; with the owner's code"
        )[:500],
        now=now,
        settings=settings,
        expected_version=version,
    )
    return True


@dataclass(frozen=True)
class Size:
    """A trade that fits: its ounces (whole volume steps), its budget, the loss at its stop
    (rounded up to the cent, never above the budget) and its value at the entry's limit."""

    ounces: Decimal
    budget: Decimal
    risk: Decimal
    notional: Decimal


def _steps(amount: Decimal, per_unit: Decimal, step: Decimal) -> Decimal:
    """The whole volume steps ``amount`` allows at ``per_unit`` a unit: never rounded up."""
    if amount <= ZERO:
        return ZERO
    return (amount / per_unit / step).to_integral_value(ROUND_DOWN) * step


def size(
    p: RobotProfile,
    *,
    max_loss: Decimal,
    base: Decimal | None,
    limit: Decimal,
    per_unit: Decimal,
    step: Decimal,
    minimum: Decimal | None = None,
    money_cap: Decimal | None = None,
    open_value: Decimal = ZERO,
) -> Size | str:
    """Its trade at this signal, or the WAIT that says why none fits.

    ``base`` is its balance now (Robot B's ``balance_base``: the smaller of its books' balance
    and its equity; None while unknown); ``max_loss`` its mandate's loss a trade; ``limit`` the
    entry's limit price; ``per_unit`` the loss an ounce at its stop (the stop's distance, the
    entry's slippage and the fees); ``step`` and ``minimum`` its demo's volume step and smallest
    trade; ``money_cap`` its mandate's money cap, less ``open_value`` already held.

    Its budget is its share of the base, never above its cap or its mandate's loss a trade. Its
    ounces are the fewest of what the budget, its demo's value limit, its margin and the money
    cap allow, each rounded down to the step; fewer than one step (or its smallest trade) is a
    WAIT, never one step that loses more than its share."""
    if base is None:
        return "WAIT — its balance is not known now (a price or a booking is missing)"
    numbers = (max_loss, base, limit, per_unit, step, minimum or step, money_cap or ZERO)
    if not all(n.is_finite() for n in (*numbers, open_value)):
        return "WAIT — a figure to size from is not a number"
    if base <= ZERO or limit <= ZERO or per_unit <= ZERO or step <= ZERO:
        return (
            f"WAIT — nothing to size from (balance {base:,.2f}, limit {limit}, "
            f"loss an ounce {per_unit}, step {step})"
        )
    share = _share(base, p.risk_pct)
    budget = min(max_loss, p.loss_cap, share).quantize(CENT, ROUND_DOWN)  # whole cents
    caps = {
        f"its {p.risk_pct} % of {base:,.2f} ({budget:,.2f})": _steps(budget, per_unit, step),
        f"its demo's {p.notional:,} USD of gold": _steps(p.notional, limit, step),
        f"its margin of {p.leverage} x {base:,.2f}": _steps(p.leverage * base, limit, step),
    }
    if money_cap is not None:
        caps[f"its money cap ({money_cap - open_value:,.2f} left)"] = _steps(
            money_cap - open_value, limit, step
        )
    why, ounces = min(caps.items(), key=lambda kv: kv[1])
    smallest = max(step, minimum or step)
    if ounces < smallest:
        return (
            f"WAIT — {p.label}'s smallest trade ({smallest} oz) would pass {why}: one ounce loses "
            f"{per_unit} at its stop and is worth {limit:,}"
        )
    risk = (ounces * per_unit).quantize(CENT, ROUND_UP)
    if risk > budget:  # cannot happen: ounces x per_unit <= budget, a whole number of cents
        return f"WAIT — its loss at the stop ({risk}) would pass its budget ({budget})"
    return Size(ounces, budget, risk, ounces * limit)


def day_limit(p: RobotProfile, day_start: Decimal | None) -> Decimal | None:
    """Its daily stop now: its daily % of its balance at 00:00 UTC (``day_start``, as R08 has
    it: ``AccountState.day_start_balance``), in cents rounded down; None while unknown (its step
    then WAITs, never falling back to a fixed amount)."""
    return None if day_start is None else share_of_day(day_start, p.day_pct)


def day_room(
    p: RobotProfile, day_start: Decimal | None, equity: Decimal | None, risk: Decimal
) -> str | None:
    """Why this entry may not open today, or None: its daily limit (``day_limit``) is reached,
    or a full loss on it (``risk``) would take the day past it. A ceiling never passed by one
    more trade, as Robots A's and B's daily limits (``controls.day_room``); R08 stops it at the
    limit too. The day's loss is its balance at 00:00 UTC less its equity now (``day_start``
    and ``equity`` from ``AccountState``), as R08 counts it; unknown is a WAIT."""
    limit = day_limit(p, day_start)
    if limit is None or day_start is None or equity is None:
        return "WAIT — its balance at 00:00 UTC is not known now, so its daily stop is not either"
    lost = max(day_start - equity, ZERO)
    where = f"its {p.day_pct} % of {day_start:,.2f}, its balance at 00:00 UTC"
    if lost >= limit:
        return (
            f"WAIT — stopped for today: today's loss {lost:,.2f} reached its daily limit of "
            f"{limit:,.2f} ({where}); it starts again by itself at 00:00 UTC"
        )
    if lost + risk > limit:
        return (
            f"WAIT — a full loss on this trade ({risk:,.2f}) would take today past its daily limit "
            f"of {limit:,.2f} ({where}; lost so far {lost:,.2f})"
        )
    return None


def breaker(p: RobotProfile, b: BelowBest) -> str | None:
    """Why it stops for good now: its demo's equity its stop-for-good % or more below its best
    since START (C 50 %, D 80 %, Gold's Clock 15 %; the only stops that end it for good), or
    None."""
    if b.pct < p.stop_pct:
        return None
    return (
        f"its demo's equity {b.equity:,.2f} is {b.pct:.2f} % below its best since START "
        f"({b.best:,.2f}): {p.label} stops for good {p.stop_pct} % below its best; an open trade "
        "keeps the stop-loss and target its broker holds; it does not start again by itself"
    )


@dataclass(frozen=True)
class Standing:
    """Its demo's money now against its own limits (S151e): the one reading its step, and what
    shows it, judge by, so they never disagree. None: a figure is not known now."""

    p: RobotProfile
    equity: Decimal | None
    balance: Decimal | None  # what its next trade's share is taken of (``balance_base``'s rule)
    day_start: Decimal | None  # its balance at 00:00 UTC, as R08 has it
    below: BelowBest | None
    streak: int  # its account's losing trades in a row
    lock: int | None  # as many lock the account (R08); None without a sound risk policy

    @property
    def risk_now(self) -> Decimal | None:
        """The most a trade risks now: its share of its balance, never above its cap."""
        if self.balance is None:
            return None
        return max(min(self.p.loss_cap, _share(self.balance, self.p.risk_pct)), ZERO)

    @property
    def day_limit(self) -> Decimal | None:
        return day_limit(self.p, self.day_start)

    @property
    def lost_today(self) -> Decimal | None:
        if self.day_start is None or self.equity is None:
            return None
        return max(self.day_start - self.equity, ZERO)

    @property
    def room_today(self) -> Decimal | None:
        limit, lost = self.day_limit, self.lost_today
        return None if limit is None or lost is None else max(limit - lost, ZERO)

    @property
    def stopped_today(self) -> str | None:
        """Its daily limit reached: why it opens nothing more today (None while unknown)."""
        limit, lost = self.day_limit, self.lost_today
        if limit is None or lost is None or lost < limit:
            return None
        return day_room(self.p, self.day_start, self.equity, ZERO)

    @property
    def day_full(self) -> str | None:
        """Its limit is not reached, but one more full loss would pass it, so ``day_room`` refuses
        a trade of its full size: the usual end of a bad day, after three full losses. For when it
        holds no trade; None while a figure is not known."""
        left, risk = self.room_today, self.risk_now
        if left is None or risk is None or left >= risk or self.stopped_today is not None:
            return None
        return (
            f"{left:,.2f} of today's limit is left, less than one more full loss (up to "
            f"{risk:,.2f}): a full-size trade waits until 00:00 UTC"
        )

    @property
    def stop_line(self) -> Decimal | None:
        """The equity at which it stops for good, in cents rounded up."""
        if self.below is None:
            return None
        return (self.below.best * (100 - self.p.stop_pct) / 100).quantize(CENT, ROUND_UP)

    @property
    def breach(self) -> str | None:
        return None if self.below is None else breaker(self.p, self.below)

    @property
    def locked(self) -> str | None:
        """Its account's lock after losing trades in a row (R08; the owner keeps it on for both,
        2026-12-28), in words; R08 itself is the lock."""
        if self.lock is None or self.streak < self.lock:
            return None
        return (
            f"WAIT — the account is locked: {self.streak} losing trades in a row (your limit is "
            f"{self.lock}); it opens nothing more on this demo"
        )


async def standing(
    conn: AsyncConnection,
    p: RobotProfile,
    account: Account,
    m: mandates.Mandate,
    now: datetime,
    *,
    policy: RiskPolicyParams | None = None,
) -> Standing:
    """Its standing now. ``policy``: the risk policy its caller already read; without it the
    active one, and without a sound one its lock stays unknown (a page still shows)."""
    if policy is None:
        with contextlib.suppress(ConflictError):
            _, policy = await active_policy(conn)
    state = await context_builder.account_state(conn, account, now, policy=policy)
    fresh = context_builder.fresh_count(account)
    hwm, streak = await context_builder.loss_history(
        conn, account.id, since=m.granted_at, fresh=fresh
    )
    balance = below = None
    if state.equity is not None:
        # as ``trend_test.below_best``: never below the money it started with
        best = max(hwm if hwm is not None else state.equity, state.equity, m.capital or ZERO)
        below = BelowBest(state.equity, best)
        if state.unrealized_pnl is not None:
            balance = min(state.equity, state.equity - state.unrealized_pnl)
    return Standing(
        p=p,
        equity=state.equity,
        balance=balance,
        day_start=state.day_start_balance,
        below=below,
        streak=streak,
        lock=None if policy is None else policy.max_loss_streak,
    )


async def start(
    conn: AsyncConnection,
    *,
    p: RobotProfile,
    account: Account,
    principal: Principal,
    money: Decimal,
    now: datetime,
    settings: Settings,
) -> uuid.UUID:
    """Its START, in the caller's one transaction, with the owner's code: its demo's own limits,
    its mandate on ``money`` (its demo's whole balance) and its rules, all counted from the same
    moment. Called by ``trend_cd_start.start`` alone, which checks everything first."""
    await own_limits(conn, p=p, principal=principal, account=account, now=now, settings=settings)
    granted = await mandates.grant(
        conn, principal=principal, terms=terms_for(p, money), now=now, settings=settings
    )
    await controls.create(
        conn,
        controls.Controls(
            granted, pause_after_losses=sim.PAUSE_AFTER_LOSSES, take_profit_r=Decimal(2)
        ),
        now=now,
        actor=principal.actor,
    )
    return granted
