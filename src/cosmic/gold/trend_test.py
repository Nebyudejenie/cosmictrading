"""Robot A on its own HFM demo (S98, the TEST robot; S110, the owner's choice of 2026-11-20:
"real way, not simulation", and "real demo orders at 1 oz"): the gold lab's best candidate
(``cosmic.gold.trend_buy``, BUY and its SELL mirror) as real orders on the second HFM demo account
(terminal 2), with virtual money.

- **Once per 15-minute candle and mandate** (``gold_hfm_decisions``), at the first fresh HFM price
  after the candle closed: the rule's reading on HFM's own 15-minute and 1-hour candles (the
  primary terminal's, the same market).
- **One trade at a time, HFM's smallest trade and never more** (1 ounce on a standard account):
  the stop-loss (2 × ATR14 of the 15-minute candles) and the take-profit (twice as far) travel
  with the order and are held by HFM; after 24 hours the robot closes what is still open.
- **Its risk:** that smallest trade's loss at the stop, with the entry's allowance and the fee
  both ways, stays within the mandate's loss per trade (the owner's: at most 30 USD of the 100 USD
  demo; about 10 to 25 at 2026's volatility). A market too volatile for that waits.
- **The owner's bands**, on the rule's record in markets as volatile as this one
  (``trend_sim.SIDES``, by the stop distance): below 30 % it rejects; otherwise it opens by itself
  where that record made money after costs (the owner approved its trades once, at START: their
  section 5, automatic only with a positive expected value), and leaves the trade where it did
  not. Either way the owner is told, on Telegram, what it did and why. **On a demo in learning
  mode** (S124, ``gold.learning``, the owner's choice of 2026-11-28) it takes every signal by
  itself, below 30 % and without a positive record too; its money limits still hold.
- **The owner's rules** (``gold.controls``): the daily loss limit (100 USD, its rule's own since
  2026-12-14) is never passed by one more trade and stops it for the rest of the day only;
  losses in a row never stop it. The account's own limits
  (the policy's ``account_limits``, set at START): a stop at 60 % below its best.
- **A learning run (S138) stops for good 30 % below its best since START** (S139a, Directive v3's
  demo breaker): two locks, each enough alone. Its own step (``below_best``, ``breaker``) measures
  as the risk policy's R08 does and stops it (``LOSS_LIMIT``, audited and told); its demo
  account's own stop in the risk policy is 30 % too (``own_limits``).
- **Speed (S87):** the order is sent in the same step, within a second of the decision, or not
  at all; only while that terminal's fast lane is up.
- **No AI second opinion:** the rule is tested as it was measured.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.audit.service import Actor
from cosmic.audit.service import record as record_audit
from cosmic.core.config import Settings
from cosmic.core.errors import ConflictError
from cosmic.core.ids import uuid7
from cosmic.core.money import ZERO
from cosmic.db.engine import Database
from cosmic.db.schema_execution import trade_intents, trading_mandates
from cosmic.db.schema_gold import gold_hfm_decisions
from cosmic.db.schema_trading import bridge_fast
from cosmic.gold import (
    controls,
    daily,
    edge,
    hfm_demo,
    hfm_selftest,
    learning,
    probability,
    sim,
    trend_buy,
)
from cosmic.gold.home import HFM_GOLD, Home
from cosmic.gold.home import of as of_account
from cosmic.identity.service import Principal
from cosmic.market import data as md
from cosmic.market import hfm_candles
from cosmic.notify.categories import about_a_trade
from cosmic.notify.outbox import notify_owners
from cosmic.trading import adaptive_risk, context_builder, flags, mandates, news
from cosmic.trading.accounts import Account, get_account
from cosmic.trading.brokers.mt5_bridge import (
    BRIDGE,
    BRIDGE_2,
    BY_ADAPTER,
    FAST_VERSION,
    bridge_version,
)
from cosmic.trading.policy import (
    AccountLimits,
    RiskPolicyParams,
    active_policy,
    change_policy,
)
from cosmic.trading.proposals import Candidate

RULE = mandates.GOLD_TREND_BUY
M15_CANDLES, H1_CANDLES = 500, 800  # what the lab's engine check used: identical signals
# The entry's limit beyond the price, counted in the loss. 0.30 (S110; 0.10 before): the 1-minute
# robot's 0.10 left three sells unfilled in a falling market (2026-11-18), and on a stop of 10 to
# 25 USD an ounce 0.30 is about 1 to 3 % of the risk.
SLIPPAGE = Decimal("0.30")
LABEL = "Robot A"
# The owner's command of 2026-12-21: option a), the 4-hour trend and the 15-minute trigger, no
# 1-hour filter, "so it trades more often" (lab Run 16 trial 50: about 1.2 trades a day against
# 0.8, no edge). Its risk, its stop and target held by Exness, its daily loss limit and the news
# guard are unchanged. The owner's Manual Trading helper keeps both trends (``manual.insight``).
H1_FILTER = False
TRENDS = "the 4-hour and 1-hour" if H1_FILTER else "the 4-hour"
EVIDENCE = trend_buy.EVIDENCE if H1_FILTER else trend_buy.EVIDENCE_4H
STEPS = 1  # HFM's smallest trade, never more (the owner's "at 1 oz")
CENT = Decimal("0.01")
# What START grants (the owner's choice of 2026-11-20): 100 USD of the demo, at most 30 of it a
# trade, a day stops after one trade's worth lost, the robot stops for good after losing 60 in
# all, and the account's own stop 60 % below its best.
AMOUNT = Decimal(100)
RISK_PCT = mandates.GOLD_TREND_MAX_RISK  # 30 % of the amount: at most 30 USD a trade
DAILY_LOSS = Decimal(30)
TOTAL_LOSS = Decimal(60)
DRAWDOWN_PCT = Decimal(60)
OPEN_RISK_PCT = Decimal(75)  # one trade of up to 30 USD while the account is down to its stop
# S138, the owner's decision of 2026-12-06: Robot A's demo at 10,000 USD for learning, its
# results counted in R. A run of at least LEARNING_FROM sizes itself (AdaptiveRisk, ENFORCE)
# within Directive v3's demo limits: at most 5 % a trade (its ceiling), a day stops after 6 %
# lost (v3's day breaker) and the run for good after 30 % (v3's demo breaker). Its 100 USD run of
# 2026-11-20 keeps its terms and its 1 ounce (SHADOW) until the owner starts the new one.
LEARNING_FROM = Decimal(1000)
LEARNING_RISK_PCT = mandates.MAX_RISK  # 5 %
LEARNING_DAY_PCT = Decimal(6)
LEARNING_TOTAL_PCT = Decimal(30)
# Its demo's own size limits on a learning run (R05 to R07): at 10,000 USD its own size is about 4
# to 20 ounces, 17,000 to 85,000 USD of gold, where the policy allows 5,000 an order.
# 100,000 USD of gold an order, held and in all; S151b: by its own number since the demo cap rose
# to 500,000 for Robot D, so Robot A never grows by it.
LEARNING_NOTIONAL = Decimal(100_000)
LEARNING_LEVERAGE = Decimal(50)  # 100,000 of gold on 10,000 is 10 x: Exness's demo allows 2,000


# Robot A's home on an HFM demo before S125: HFM's gold at terminal 1's price, through terminal 2.
HFM_HOME = Home("HFM", HFM_GOLD, "XAUUSD", BRIDGE, BRIDGE_2, "hfm_mt5_bridge", "demo 2")


def home_of(account: Account) -> Home:
    """Robot A's home on this account (``gold.home``): its own Exness demo since S125."""
    return of_account(account)


async def reading_now(
    conn: AsyncConnection, now: datetime, *, sell: bool = False, h1_filter: bool = H1_FILTER
) -> trend_buy.Reading:
    """The rule on the gold candles now; its SELL mirror too only when asked (Robot A, S106);
    Robot A's own filter unless ``h1_filter`` says otherwise (``H1_FILTER``)."""
    return trend_buy.read(
        await hfm_candles.candles(conn, "15m", M15_CANDLES),
        await hfm_candles.candles(conn, "1h", H1_CANDLES),
        now,
        sell=sell,
        h1_filter=h1_filter,
    )


async def test_mandates(conn: AsyncConnection, now: datetime) -> list[mandates.Mandate]:
    return [m for m in await mandates.active_mandates(conn, now) if m.strategy_key == RULE]


async def decide(db: Database, now: datetime) -> list[str]:
    """For each active mandate of Robot A on its demo, once per new 15-minute candle."""
    out: list[str] = []
    async with db.connect() as conn:
        found = await test_mandates(conn, now)
    for m in found:
        async with db.transaction() as conn:
            await controls.decision_locks(conn, m.id)
            out.append(await _decide_one(conn, m, now))
    return [x for x in out if x]


def is_learning(m: mandates.Mandate) -> bool:
    """A learning run (S138): at least ``LEARNING_FROM`` of its demo's money."""
    return (m.capital or ZERO) >= LEARNING_FROM


@dataclass(frozen=True)
class BelowBest:
    """Its demo's equity now and its best since its run's START (S139a)."""

    equity: Decimal
    best: Decimal

    @property
    def pct(self) -> Decimal:
        """How far below its best, in % (R08's own formula)."""
        return (self.best - self.equity) / self.best * 100 if self.best > ZERO else ZERO


async def below_best(
    conn: AsyncConnection, account: Account, m: mandates.Mandate, now: datetime
) -> BelowBest | None:
    """Its demo's equity against its best since this run's START, measured as the risk policy's
    R08 measures it: the account's equity at the mark now, against its highest equity snapshot
    since START (and since its money last restarted), and never below the money it started with
    (Qodo's S139a review: before its first snapshot, a loss is still a loss). None when its
    equity is unknown (what it holds has no fresh price, or a trade is being booked)."""
    state = await context_builder.account_state(conn, account, now)
    if state.equity is None:
        return None
    hwm, _ = await context_builder.loss_history(conn, account.id, since=m.granted_at)
    best = max(hwm if hwm is not None else state.equity, state.equity, m.capital or ZERO)
    return BelowBest(state.equity, best)


def breaker(b: BelowBest) -> str | None:
    """Why a learning run stops for good now (Directive v3's demo breaker, S139a: 30 % below its
    best since START), or None."""
    if b.pct < LEARNING_TOTAL_PCT:
        return None
    return (
        f"its demo's equity {b.equity:,.2f} is {b.pct:.2f} % below its best since START "
        f"({b.best:,.2f}): a learning run stops for good {LEARNING_TOTAL_PCT} % below its best; "
        "an open trade keeps the stop-loss and target its broker holds; it does not start "
        "again by itself"
    )


def terms_for(
    alias: str, gold: str = hfm_demo.GOLD, money: Decimal = AMOUNT
) -> mandates.MandateTerms:
    """What START grants on Robot A's demo account (the owner's choice of 2026-11-20), in the
    gold of that demo's own broker (S125); of at least ``LEARNING_FROM``, a learning run (S138)."""
    if money >= LEARNING_FROM:

        def share(pct: Decimal) -> Decimal:
            return (money * pct / 100).quantize(CENT, ROUND_DOWN)

        return mandates.terms_from_money(
            account_alias=alias,
            money=money,
            care="NORMAL",
            mode="AUTO",
            instruments=(gold,),
            strategy_key=RULE,
            timeframe=mandates.HOURLY,
            days=mandates.UNTIL_STOPPED_DAYS,
            risk_pct=LEARNING_RISK_PCT,
            open_positions=1,
            daily_loss=share(LEARNING_DAY_PCT),
            total_loss=share(LEARNING_TOTAL_PCT),
        )
    return mandates.terms_from_money(
        account_alias=alias,
        money=AMOUNT,
        care="NORMAL",
        mode="AUTO",
        instruments=(gold,),
        strategy_key=RULE,
        timeframe=mandates.HOURLY,
        days=mandates.UNTIL_STOPPED_DAYS,
        risk_pct=RISK_PCT,
        open_positions=1,
        daily_loss=DAILY_LOSS,
        total_loss=TOTAL_LOSS,
    )


def account_limits(
    alias: str, *, learning: bool = False, since: datetime | None = None
) -> AccountLimits:
    """Its demo account's own limits in the risk policy: new trades stop 60 % below its best
    (30 % on a learning run, S139a: the run's own stop, the second lock), one trade of up to 75 %
    of its equity at risk; on a learning run (S138) also its own size limits, and its best
    counted from ``since``, its START (S139a, Qodo's review: as the run's own stop counts it)."""
    return AccountLimits(
        account=alias,
        max_drawdown_pct=LEARNING_TOTAL_PCT if learning else DRAWDOWN_PCT,
        max_open_risk_pct=OPEN_RISK_PCT,
        **(
            {
                "max_order_notional": LEARNING_NOTIONAL,
                "max_position_notional": LEARNING_NOTIONAL,
                "max_gross_exposure": LEARNING_NOTIONAL,
                "margin_leverage": LEARNING_LEVERAGE,
                "drawdown_from": since,
            }
            if learning
            else {}
        ),
    )


async def account_stop(
    conn: AsyncConnection, account: Account, since: datetime
) -> tuple[Decimal, bool]:
    """How far below its best its demo account stops new trades now (R08, as the checks apply
    the risk policy to it), and whether that is not yet its learning run's stop (``stop_due``)."""
    _, policy = await active_policy(conn)
    pct = policy.for_account(account.alias, account.kind).max_drawdown_pct
    return pct, stop_due(policy, account, since)


def stop_due(policy: RiskPolicyParams, account: Account, since: datetime) -> bool:
    """Whether its demo account's own stop is not yet its learning run's (S139a): 30 % below its
    best, counted from its START."""
    own = policy.own_limits_of(account.alias, account.kind)
    return own is None or own.max_drawdown_pct > LEARNING_TOTAL_PCT or own.drawdown_from != since


async def stop_at_learning_pct(
    conn: AsyncConnection,
    *,
    principal: Principal,
    account: Account,
    since: datetime,
    now: datetime,
    settings: Settings,
) -> bool:
    """The second lock for a learning run started before S139a, with the owner's code: its demo
    account's stop at 30 % below its best, its best counted from the run's START (``since``),
    as the run's own stop counts it. Only those values change, and the stop only down (Qodo's
    S139a review: the button never loosens another limit, and never pins one the account takes
    from the policy: without its own limits, which its START always sets, it refuses). True
    when the policy changed."""
    version, policy = await active_policy(conn)
    # The run as it stands once the policy is read (Qodo's third review): a START in between
    # replaced both, and its run's boundary is never overwritten with the earlier run's.
    running = await conn.scalar(
        select(trading_mandates.c.granted_at).where(
            trading_mandates.c.account_id == account.id,
            trading_mandates.c.status == "ACTIVE",
            trading_mandates.c.strategy_key == mandates.GOLD_TREND_BUY,
        )
    )
    if running != since:
        raise ConflictError("Robot A's run changed after this page was read: reload it")
    current = policy.own_limits_of(account.alias, account.kind)
    if current is None:
        raise ConflictError(
            "its demo account has no limits of its own in the risk policy: its START sets them"
        )
    if not stop_due(policy, account, since):
        return False
    own = current.model_copy(
        update={
            "max_drawdown_pct": min(current.max_drawdown_pct, LEARNING_TOTAL_PCT),
            "drawdown_from": since,
        }
    )
    params = policy.model_dump()
    params["account_limits"] = [
        x.model_dump() for x in policy.account_limits if x.account != account.alias
    ] + [own.model_dump()]
    await change_policy(
        conn,
        principal=principal,
        new_params=params,
        reason=(
            f"Robot A's learning run on its own demo ({account.alias}): its account's own stop at "
            f"{LEARNING_TOTAL_PCT} % below its best since the run's START "
            f"({since:%Y-%m-%d %H:%M} UTC), as the run's own stop (two locks, the owner's "
            "approval of 2026-12-06); every other limit as it was; with the owner's code"
        )[:500],
        now=now,
        settings=settings,
        expected_version=version,
    )
    return True


async def own_limits(
    conn: AsyncConnection,
    *,
    principal: Principal,
    alias: str,
    now: datetime,
    settings: Settings,
    learning: bool = False,
) -> bool:
    """That demo account's own limits in the risk policy (``account_limits``), with the owner's
    code. True when the policy changed."""
    version, policy = await active_policy(conn)
    own = account_limits(alias, learning=learning, since=now if learning else None)
    if own in policy.account_limits:
        return False
    params = policy.model_dump()
    params["account_limits"] = [
        x.model_dump() for x in policy.account_limits if x.account != alias
    ] + [own.model_dump()]
    await change_policy(
        conn,
        principal=principal,
        new_params=params,
        reason=(
            (
                f"Robot A's learning run on its own demo ({alias}), the owner's decision of "
                f"2026-12-06 (its demo at 10,000 USD, its own size from its measured edge): for "
                f"that demo account alone, an order, a position and all its gold of up to "
                f"{LEARNING_NOTIONAL:,} USD, on margin at up to {LEARNING_LEVERAGE} x its equity; "
                f"new trades stop {own.max_drawdown_pct} % below its best since this START, as "
                "its run does (S139a); every other account keeps its own limits; with the "
                "owner's code"
            )
            if learning
            else (
                f"Robot A on its own demo ({alias}), the owner's choice of 2026-11-20 (real "
                f"demo orders at 1 oz): for that demo account alone, new trades stop "
                f"{DRAWDOWN_PCT} % below its best, and one trade of up to {OPEN_RISK_PCT} % of "
                "its equity may be at risk; every other account keeps the policy's own limits; "
                "with the owner's code"
            )
        )[:500],
        now=now,
        settings=settings,
        expected_version=version,
    )
    return True


async def start(
    conn: AsyncConnection,
    *,
    account: Account,
    now: datetime,
    settings: Settings,
    principal: Principal | None = None,
    owner: uuid.UUID | None = None,
    actor: Actor | None = None,
    money: Decimal = AMOUNT,
) -> uuid.UUID:
    """START Robot A on its HFM demo account: its mandate (with the owner's code now, or from
    their approval in advance: ``owner`` and ``actor``), its rules beside it, and its simulation
    stopped (the owner: "real way, not simulation"). Robot B's account is never touched."""
    from cosmic.gold import trend_sim  # it reads this module: imported once both are loaded

    running = await conn.scalar(
        select(trading_mandates.c.id).where(
            trading_mandates.c.account_id == account.id,
            trading_mandates.c.status == "ACTIVE",
        )
    )
    terms = terms_for(account.alias, home_of(account).gold, money)
    if principal is not None:
        granted = await mandates.grant(
            conn,
            principal=principal,
            terms=terms,
            now=now,
            settings=settings,
            replace=running is not None,
        )
        by = principal.actor
    else:
        assert owner is not None and actor is not None
        granted = await mandates.grant_approved_in_advance(
            conn,
            owner=owner,
            actor=actor,
            terms=terms,
            now=now,
            settings=settings,
            replace=running is not None,
        )
        by = actor
    await controls.create(
        conn,
        controls.Controls(
            granted, pause_after_losses=sim.PAUSE_AFTER_LOSSES, take_profit_r=Decimal(2)
        ),
        now=now,
        actor=by,
    )
    for sim_id in await sim.running_accounts(conn, trend_sim.RULE):
        await trend_sim.off(conn, sim_id, now)
        await record_audit(
            conn,
            action="gold_sim.test_robot_moved_to_demo",
            actor=by,
            occurred_at=now,
            entity_type="gold_sim_account",
            entity_id=sim_id,
            payload={"demo_account": account.alias, "mandate": str(granted)},
        )
    return granted


def ounce_step(
    report: dict[str, Any], symbol: str = hfm_candles.SYMBOL, term: str = "volume_step"
) -> Decimal | None:
    """The account's smallest step in ounces, from its own terminal's report: the volume step
    times the contract size (``volume_min``: its smallest trade, S141). None when the report
    does not say."""
    spec = (report.get("symbols") or {}).get(symbol) or {}
    try:
        step = Decimal(str(spec[term])) * Decimal(str(spec["contract_size"]))
    except (KeyError, ArithmeticError, ValueError):
        return None
    return step if step > 0 else None


async def lane_problem(
    conn: AsyncConnection, account: Account, now: datetime, *, terminal: str = "terminal 2"
) -> str | None:
    """Why an order could not leave for this account's terminal within a second now: its
    bridge before version 8, or its fast lane silent or slow (the 1-minute robot's rule, S87,
    for the terminal this robot trades on). ``terminal``: its name in the words (Robots C and D
    ask about their own, S151e)."""
    bridge = BY_ADAPTER.get(account.broker_adapter or "")
    if bridge is None:
        return "this account has no the broker terminal"
    version = bridge_version(await hfm_selftest._report(conn, account.id))
    if version < FAST_VERSION:
        return f"the bridge of {terminal} is version {version}; the fast path needs {FAST_VERSION}"
    row = (
        await conn.execute(
            select(bridge_fast.c.received_at, bridge_fast.c.info).where(
                bridge_fast.c.bridge == bridge.name
            )
        )
    ).first()
    if row is None:
        return f"the fast path of {terminal} has not connected yet"
    age = now - row.received_at
    if age > hfm_demo.FAST_UP:
        return f"the fast path of {terminal} was last heard {age.total_seconds():.1f} s ago"
    rtt = (row.info or {}).get("rtt_ms")
    if isinstance(rtt, int) and rtt > hfm_demo.FAST_RTT_MS:
        return f"the way to {terminal} is slow (a round trip of {rtt} ms)"
    return None


async def _opened_at(conn: AsyncConnection, intent_id: Any) -> datetime | None:
    return await conn.scalar(
        select(trade_intents.c.created_at).where(trade_intents.c.id == intent_id)
    )


async def _tell(
    conn: AsyncConnection, key: str, message: str, now: datetime, *, setup: bool = False
) -> None:
    """``setup``: it only tells of a setup the robot's own rule did not take (T8,
    ``categories``): never a refusal."""
    payload = about_a_trade(message) if setup else {"text": message}
    await notify_owners(conn, kind="gold_sim", payload=payload, now=now, dedup_key=key)


async def latch(conn: AsyncConnection, m: mandates.Mandate, breach: str, now: datetime) -> None:
    """A learning run's stop for good: its entries not yet sent withdrawn, then its status
    (audited, told). In that order, the one a send takes its locks in (the authority state
    shared, the entry, its approval, then the audit chain), so a stop and a send never
    deadlock, which would undo the stop with it (Qodo's third review of S139a)."""
    await controls.withdraw_entries(conn, m, breach, now)
    ctl = await controls.get(conn, m.id)
    if ctl is not None and ctl.status != controls.LOSS_LIMIT:
        await controls.set_status(
            conn, m.id, controls.LOSS_LIMIT, breach, now=now, actor=controls.ACTOR
        )


async def _decide_one(conn: AsyncConnection, m: mandates.Mandate, now: datetime) -> str:
    # trend_sim reads this module (its demo check): imported here, once both are loaded.
    from cosmic.gold import trend_sim

    current = await mandates.get_mandate(conn, m.id)
    if not current.active(now):
        return ""
    reading = await reading_now(conn, now, sell=True)
    if reading.bar is None:
        return ""
    done = await conn.scalar(
        select(gold_hfm_decisions.c.id).where(
            gold_hfm_decisions.c.mandate_id == m.id, gold_hfm_decisions.c.bar == reading.bar
        )
    )
    if done is not None:
        return ""
    account = await get_account(conn, account_id=m.account_id)
    home = home_of(account)
    # S139a (Qodo's P1 on S138, the owner's approval of 2026-12-06): a learning run stops for good
    # 30 % below its best since START, also above the money it started with. The first lock; the
    # second is its demo account's own stop in the risk policy. Judged on each new candle before
    # anything else, a fresh price, the venue's status and its price step included (Qodo's second
    # review: those only build an order, and a stop is latched whenever its equity is known); its
    # entries not yet sent withdrawn; a 24-hour exit still runs.
    breach: str | None = None
    unknown = False
    if is_learning(m):
        below = await below_best(conn, account, m, now)
        unknown = below is None
        breach = breaker(below) if below is not None else None
        if breach is not None:
            await latch(conn, m, breach, now)
    price = await sim.price_now(conn, now, bridge=home.prices, symbol=home.symbol)
    if price is None:
        return ""  # decided at the first fresh price (the daily break, the weekend)
    inst = await md.instrument_by_key(conn, home.gold)
    if not await daily._checks_can_see(conn, inst.id, inst.venue_key, now):
        return ""
    reasons = [f"{LABEL} ({trend_buy.VERSION} and {trend_buy.SELL_VERSION}): {reading.why}"]
    action, ounces, intent_id = "WAIT", None, None
    distance: Decimal | None = None

    async def record() -> str:
        if action == "WAIT":
            news.beside(reasons, now)  # S141d: in a news window, whatever else it waits for
        await conn.execute(
            gold_hfm_decisions.insert().values(
                id=uuid7(),
                mandate_id=m.id,
                bar=reading.bar,
                at=now,
                decision=reading.decision,
                action=action,
                reasons=reasons,
                bid=price.bid,
                ask=price.ask,
                ounces=ounces,
                stop_distance=distance,
                intent_id=intent_id,
            )
        )
        return f"{m.id}:{action}"

    if inst.tick_size is None:
        reasons.append(f"WAIT — {home.broker}'s gold has no price step stored yet")
        return await record()
    longs = await hfm_demo._held_entries(conn, account, inst.id, {str(m.id)}, "BUY")
    shorts = await hfm_demo._held_entries(conn, account, inst.id, {str(m.id)}, "SELL")
    held = longs + shorts
    in_flight = await hfm_demo._in_flight(conn, account, inst.id)
    # Out after 24 hours: what is still open then is closed at the market (the rule's exit).
    for entries, long in ((longs, True), (shorts, False)):
        old = []
        for entry, qty in entries:
            opened = await _opened_at(conn, entry)
            if opened is not None and now - opened >= trend_buy.HOLD:
                old.append((entry, qty))
        if old and not in_flight:
            qty = sum((q for _, q in old), ZERO)
            candidate = _exit(
                account,
                inst.tick_size,
                price.bid if long else price.ask,
                qty,
                [e for e, _ in old],
                "24 hours",
                long=long,
                home=home,
            )
            intent_id, refused = await hfm_demo._propose(conn, m, candidate, now)
            action = "EXIT" if refused is None else "REFUSED"
            reasons.append(
                f"closing the {'buy' if long else 'sell'} of {qty.normalize():f} ounce after 24 "
                "hours, as the rule says" + (f" (refused: {refused})" if refused else "")
            )
            return await record()
    if unknown:
        reasons.append(
            "WAIT — its demo's equity is unknown now (what it holds has no fresh price, or a trade "
            "is being booked), so how far it is below its best is unknown"
        )
        return await record()
    if breach is not None:
        reasons.append(f"WAIT — stopped for good: {breach}")
        return await record()
    # The owner's rules (daily loss, three losses in a row), as for the other robots.
    ctl = await controls.get(conn, m.id)
    res: controls.Results | None = None
    learn = learning.on(account)  # S124: a demo trades every signal, stopped for the day at most
    if ctl is not None:
        res = await controls.results(conn, m, ctl, now, held, price.bid, price.ask)
        verdict = controls.judge(m, ctl, res, learning=learn)
        if verdict is not None:
            await controls.set_status(
                conn, m.id, verdict[0], verdict[1], now=now, actor=controls.ACTOR
            )
            ctl = await controls.get(conn, m.id)
            assert ctl is not None
        if ctl.status in controls.SHUT or ctl.status == controls.PAUSED:
            reasons.append(f"WAIT — {ctl.status.replace('_', ' ').lower()}: {ctl.status_reason}")
            return await record()
    # the day's stop: a demo in learning mode, and the robots' own day on any account
    if ctl is not None and res is not None and (learn or controls.robots_day(m)):
        stopped_today = controls.day_stop(m, ctl, res)
        if stopped_today is not None:
            # S141: what v3's governor would do instead, before the stop (the headline, last)
            beside = controls.governor_beside_stop(m, ctl, res, *controls.limits_of(inst))
            if beside is not None:
                reasons.append(beside)
            reasons.append(stopped_today)
            return await record()
    # S141d: the owner's news guard, on every decision in a window, a signal or not (its card says
    # so); a signal it holds back keeps its side in the record (``decision``)
    held_back = news.wait_reason(now)
    if held_back is not None:
        reasons.append(held_back)
        return await record()
    side = reading.decision
    if side not in trend_sim.SIDES:
        return await record()
    if held:
        reasons.append("WAIT — Robot A holds one trade at a time, and one is open")
        return await record()
    if in_flight:
        reasons.append("WAIT — a trade of this gold is already on its way")
        return await record()
    _, policy = await active_policy(conn)
    if side == trend_buy.SELL and not policy.shorts_allowed(inst.venue_key, inst.asset_class):
        reasons.append(hfm_demo.NO_SHORTS)
        return await record()
    problem = await lane_problem(conn, account, now)
    if problem is not None:
        reasons.append(f"WAIT — an order could not leave within a second: {problem}")
        return await record()
    assert reading.atr is not None
    found = trend_buy.levels(reading.atr, price.bid, price.ask, inst.tick_size, SLIPPAGE, side)
    if isinstance(found, str):
        reasons.append(f"WAIT — {found}")
        return await record()
    distance = found.distance
    report = await hfm_selftest._report(conn, account.id)
    step = ounce_step(report, home.symbol)
    if step is None:
        reasons.append("WAIT — terminal 2 has not reported its gold's volume step yet")
        return await record()
    fee = 2 * found.limit * policy.fee_bps_for(inst.venue_key) / 10_000  # both ways, an ounce
    qty = step * STEPS
    # S137 (Directive v3 §3): its own size from its measured edge. S138: used on a learning run
    # (the owner's decision of 2026-12-06); its 100 USD run keeps 1 ounce and records it beside
    # (SHADOW): at 100 USD its smallest trade is over every ceiling.
    sizing_mode = flags.adaptive_risk(m.strategy_key)
    if sizing_mode is flags.Mode.ENFORCE and not is_learning(m):
        sizing_mode = flags.Mode.SHADOW
    chosen: adaptive_risk.RiskChoice | None = None
    if sizing_mode is not flags.Mode.OFF:
        equity = await hfm_demo.balance_base(conn, account, now)
        # its edge is its own demo record in R (the owner's rule of 2026-12-06): the probe size
        # until 100 of its trades have a lower bound above 0, or a reviewed Run 10 result
        measured = await edge.robot_a(conn, now)
        chosen = adaptive_risk.choose(
            kind=adaptive_risk.kind_of(account.kind),
            equity=equity if equity is not None else (m.capital or ZERO),
            entry=found.limit,
            stop=found.stop,
            take_profit=found.take_profit,
            cost_per_unit=fee + SLIPPAGE,
            step=step,
            minimum=step,
            open_risk=ZERO,  # it opens only with nothing of its own open (one at a time)
            edge=measured.stats,
            outcomes=measured.outcomes or None,
            min_trades=edge.ROBOT_A_MIN_TRADES,
        )
        if sizing_mode is flags.Mode.ENFORCE:
            if chosen.refused:
                reasons.append(f"WAIT — its own size: {chosen.reason}")
                return await record()
            # never more than its mandate's loss a trade or its demo's size limit allow (an
            # order those would refuse is not sent): below one step, the check below says so
            per_unit = found.distance + SLIPPAGE + fee
            qty = max(
                step,
                min(
                    chosen.quantity,
                    adaptive_risk.steps(m.max_loss_per_trade, per_unit, step),
                    adaptive_risk.steps(LEARNING_NOTIONAL, found.limit, step),
                ),
            )
        else:
            reasons.append(
                f"SHADOW — its own size would be {chosen.quantity.normalize():f} oz: "
                f"{chosen.reason}"
            )
    risk = (qty * (found.distance + SLIPPAGE + fee)).quantize(CENT, ROUND_CEILING)
    rec = trend_sim.SIDES[side]
    now_r = rec.regime(found.distance)
    band_ = trend_sim.band(now_r.p_win, now_r.expected_r)
    ev = (now_r.expected_r * risk).quantize(CENT)
    weighed = (
        f"{side} {qty.normalize():f} oz: in {now_r.name} markets like this one ({now_r.where}) "
        f"its {side} side won {now_r.p_win * 100:.1f} % and made {now_r.expected_r:+} R a trade "
        f"({now_r.trades} trades), {ev:+,.2f} USD expected on {risk:,.2f} at risk; stop "
        f"{found.stop}, target {found.take_profit}, 1:2"
    )
    stamp = f"{reading.bar:%Y-%m-%d %H:%M}"
    if risk > m.max_loss_per_trade:
        why = (
            f"{home.broker}'s smallest gold trade ({qty.normalize():f} ounce) would lose about "
            f"{risk:,.2f} "
            f"at the stop, more than the {m.max_loss_per_trade:,.2f} a trade you allow: gold is "
            "too volatile for it now"
        )
        reasons.append(f"WAIT — {why}")
        await _tell(
            conn,
            f"gold-test:{m.id}:too-big:{stamp}",
            f"{home.word.upper()} ({LABEL}): a {side} was not taken. {why}.",
            now,
        )
        return await record()
    if band_ == probability.REJECT and not learn:
        reasons.append(f"WAIT — REJECTED, below your 30 %: {weighed}")
        await _tell(
            conn,
            f"gold-test:{m.id}:rejected:{stamp}",
            f"{home.word.upper()} ({LABEL}): a {side} signal REJECTED, below your 30 %: {weighed}.",
            now,
            setup=True,
        )
        return await record()
    if now_r.expected_r <= 0 and not learn:
        reasons.append(
            f"WAIT — not taken: {weighed}. Your rule opens a trade by itself only with a "
            "positive expected value"
        )
        await _tell(
            conn,
            f"gold-test:{m.id}:not-taken:{stamp}",
            f"{home.word.upper()} ({LABEL}): a {side} signal NOT TAKEN: {weighed}. In such "
            "markets its "
            "record made no money, and your rule opens a trade by itself only with a positive "
            "expected value.",
            now,
            setup=True,
        )
        return await record()
    if res is not None:
        ceiling = controls.day_room(m, res, risk)
        if ceiling is not None:
            reasons.append(ceiling)
            return await record()
    candidate = _entry(
        account, price.bid, price.ask, found, qty, risk, reading, side, weighed, home=home
    )
    # S141: what Directive v3 §4's governor would make of it, in SHADOW (the trade is unchanged)
    smallest = ounce_step(report, home.symbol, "volume_min") or controls.limits_of(inst)[1]
    gov_line, gov_record = controls.governor_beside_entry(m, res, qty, step, smallest)
    extra = {
        "rule": RULE,
        "model": trend_buy.VERSION if side == trend_buy.BUY else trend_buy.SELL_VERSION,
        "test": True,
        "regime": now_r.name,
        "p_win": str(now_r.p_win),
        "expected_r": str(now_r.expected_r),
        "decided_at": now.isoformat(),
        "send_within_ms": int(hfm_demo.SEND_WITHIN.total_seconds() * 1000),
        "learning": learn,
        # S137: its own size (Directive v3 §3), in shadow
        "adaptive_risk": hfm_demo._chosen(sizing_mode, chosen),
        # S141: the governor (Directive v3 §4) in shadow
        "governor": gov_record,
    }
    # The checks judge the trade by the price it was decided on (S87).
    await hfm_candles.record_quote(
        conn, now, price.bid, price.ask, price.at, instrument=home.gold, source=home.source
    )
    intent_id, refused = await hfm_demo._propose(conn, m, candidate, now, extra, approve=True)
    action = "PROPOSED" if refused is None else "REFUSED"
    ounces = qty
    sent = f"sent to {home.broker}'s demo 2" + (
        " by learning mode (your choice of 2026-11-28: every signal on the demo, by itself)"
        if learn
        else ""
    )
    if gov_line is not None:  # before the decision's own line, which stays last
        reasons.append(gov_line)
    reasons.append(f"{weighed}: " + (sent if refused is None else f"refused: {refused}"))
    if refused is not None:
        await _tell(
            conn,
            f"gold-test:{m.id}:refused:{stamp}",
            f"{home.word.upper()} ({LABEL}): a {side} signal was refused before it was sent: "
            f"{refused}.",
            now,
        )
    return await record()


def _evidence(
    reading: trend_buy.Reading, bid: Decimal, ask: Decimal, home: Home = HFM_HOME
) -> list[dict[str, Any]]:
    rsi = (
        f"{reading.rsi_before:.1f} → {reading.rsi:.1f}"
        if reading.rsi is not None and reading.rsi_before is not None
        else "—"
    )
    return [
        {
            "kind": "QUOTE",
            "ref": f"quote:{home.gold}",
            "summary": f"{home.broker} bid {bid} / ask {ask}",
        },
        {
            "kind": "INDICATOR",
            "ref": f"{trend_buy.VERSION}:{reading.bar:%Y-%m-%d %H:%M}" if reading.bar else RULE,
            "summary": (
                f"4-hour trend {reading.h4}, 1-hour trend {reading.h1}, 15-minute RSI {rsi}: "
                f"{reading.why}. {EVIDENCE}"
            )[:500],
            "source_ts": reading.bar,
        },
    ]


def _entry(
    account: Account,
    bid: Decimal,
    ask: Decimal,
    lv: trend_buy.Levels,
    qty: Decimal,
    risk: Decimal,
    reading: trend_buy.Reading,
    side: str = trend_buy.BUY,
    weighed: str = "",
    *,
    home: Home = HFM_HOME,
    label: str = LABEL,
) -> Candidate:
    """A buy (or a sell, a short) at the limit or better, now or never; its stop-loss and
    take-profit with it, held by the demo's broker."""
    buy = side == trend_buy.BUY
    trend = "uptrend" if buy else "downtrend"
    b = home.broker
    return Candidate.model_validate(
        {
            "account_alias": account.alias,
            "instrument_key": home.gold,
            "side": side,
            "effect": "OPEN",
            "quantity": qty,
            "limit_price": lv.limit,
            "price_band_low": lv.stop if buy else lv.limit,
            "price_band_high": lv.limit if buy else lv.stop,
            "max_slippage_bps": Decimal(15),
            "time_in_force": "IOC",
            "horizon": "hours (at most 24)",
            "thesis": (
                f"{label}, {home.word} (virtual money): a forward test of the gold lab's best "
                f"candidate. {reading.why}. Stop-loss {lv.stop} (2 × the 15-minute ATR "
                f"{'below the ask' if buy else 'above the bid'}) and take-profit {lv.take_profit} "
                f"(twice as far), both held by {b}; closed after 24 hours at the latest. "
                f"{weighed}. Not a proven edge: {EVIDENCE}."
            )[:4000],
            "plain_summary": (
                f"{home.word} ({label}): {'buy' if buy else 'sell'} {qty.normalize():f} ounce of "
                f"gold in {TRENDS} {trend}. Stop {lv.stop}, target {lv.take_profit}, "
                f"at most {risk:,.2f} to lose. A forward test, not a proven edge."
            )[:600],
            "evidence": _evidence(reading, bid, ask, home),
            "counterarguments": [
                "In the lab the target came first only about 31 to 37 times in 100.",
                "The rule did not beat random timing; its BUY side lost in 2026.",
            ],
            "red_team": (
                f"A{'n up' if buy else ' down'}trend can end at any moment; gold can gap past the "
                f"stop on news, and {b} then closes at the next price."
            ),
            "scenarios": [
                {"name": "Target", "description": f"Gold reaches {lv.take_profit}: {b} closes."},
                {"name": "Stop", "description": f"Gold reaches {lv.stop}: {b} closes."},
                {"name": "Time", "description": "Neither in 24 hours: the robot closes it."},
            ],
            "invalidation": [
                f"{b}'s bid at or below {lv.stop}" if buy else f"{b}'s ask at or above {lv.stop}"
            ],
            "entry_conditions": (
                f"Limit buy at or below {lv.limit} (the ask + {SLIPPAGE}), now or never"
                if buy
                else f"Limit sell at or above {lv.limit} (the bid − {SLIPPAGE}), now or never"
            ),
            "management_plan": {
                "stop_loss": {"stop_price": lv.stop, "limit_price": lv.stop},
                "take_profit_price": lv.take_profit,
            },
        }
    )


def _exit(
    account: Account,
    tick: Decimal,
    price: Decimal,
    qty: Decimal,
    closes: Sequence[Any],
    why: str,
    *,
    long: bool = True,
    home: Home = HFM_HOME,
    label: str = LABEL,
) -> Candidate:
    """The time exit: for a buy a sell at the bid − 0.1 % at least, for a sell (a short) a buy
    at the ask + 0.1 % at most; now or never; the stop stays on until the broker has closed
    it."""
    b = home.broker
    limit = (
        hfm_demo._tick(price * (1 - hfm_demo.MARKUP), tick)
        if long
        else hfm_demo._tick(price * (1 + hfm_demo.MARKUP), tick, ROUND_CEILING)
    )
    what = "buy" if long else "sell"
    return Candidate.model_validate(
        {
            "account_alias": account.alias,
            "instrument_key": home.gold,
            "side": "SELL" if long else "BUY",
            "effect": "CLOSE",
            "quantity": qty,
            "limit_price": limit,
            "price_band_low": hfm_demo._tick(price * (1 - hfm_demo.BAND), tick),
            "price_band_high": hfm_demo._tick(price * (1 + hfm_demo.BAND), tick, ROUND_CEILING),
            "max_slippage_bps": Decimal(15),
            "time_in_force": "IOC",
            "horizon": "now",
            "thesis": f"{label}, {home.word}: the {what} has been open {why}, the longest the "
            f"rule holds it, so it is closed. Its stop stays on until {b} has closed it.",
            "plain_summary": f"{home.word} ({label}): {'sell' if long else 'buy back'} "
            f"{qty.normalize():f} ounce of gold after {why}.",
            "evidence": [
                {
                    "kind": "QUOTE",
                    "ref": f"quote:{home.gold}",
                    "summary": f"{b} {'bid' if long else 'ask'} {price}",
                }
            ],
            "counterarguments": ["The trade might still have reached its target later."],
            "red_team": "Closing on time can close just before a move to the target.",
            "scenarios": [{"name": "Close", "description": f"Closed at {b}'s price."}],
            "invalidation": ["Not applicable to an exit"],
            "entry_conditions": (
                f"Limit sell at or above {limit} (the bid − 0.1 %), now or never"
                if long
                else f"Limit buy at or below {limit} (the ask + 0.1 %), now or never"
            ),
            "closes": list(closes),
        }
    )
