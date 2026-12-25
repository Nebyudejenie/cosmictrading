"""My Gold Auto-Trader in HFM Demo mode (S64, ADR-037 addendum): the same reading of HFM's
candles as the simulation, sent to the owner's HFM demo account through the existing order path.
No new engine and no new authority: a proposal is made under the owner's mandate (rule
``gold_reading``), the mandate approves it (Automatic) or the owner is asked in the portal (Ask
me first), the risk checks run before it is sent, the bridge sends it with its stop-loss, and the
reconciliation compares the books with HFM's.

- **BUY** when the reading says BUY: HFM's whole ounces (0.01 lot = 1 ounce), sized so the loss at
  the stop, with the risk policy's fee assumption counted twice, stays within the mandate's loss a
  trade. When even 1 ounce would lose more, it waits and says from which amount HFM's smallest
  trade fits at that risk (the owner, 2026-11-04: never a raised amount or risk).
- **SELL** (S66): a genuine short, sold at HFM's bid with its stop-loss above and its
  take-profit below, when the risk policy allows shorts on HFM (the owner's "buy and sell") and
  the bridge is version 5; otherwise it waits and says why.
- **The rule's exit:** a long is closed when the hourly trend turns down, a short when it turns
  up, with the stop-loss still on until HFM has closed it (S63).
- Once per 1-minute candle and mandate (``gold_hfm_decisions``), so a restart never proposes
  twice. Virtual money only: the mandate is granted only on the HFM demo account.

**The 1-minute rule (S85, rule ``gold_m1``; the owner's directive of 2026-11-11)** runs in the
same engine and replaces the reading above for robots started since:
- at each 1-minute candle the model's probability that a buy, and that a short, reaches its
  take-profit before its stop-loss (``gold.probability``, stored by ``gold.predictions``); no
  reliable estimate is NO TRADE;
- a setup (the 5- and 15-minute trends agree, the 1-minute momentum turns with them) is decided
  by the owner's rules: 50 % or more opens under the mandate (Automatic); below that it opens
  only under an approval the owner gave in advance for that one trade; below 30 % such a trade
  is a PRACTICE trade, said so everywhere; on a demo in learning mode (S124, ``gold.learning``,
  the owner's choice of 2026-11-28) every setup opens by itself, a LEARNING trade, and the AI's
  second opinion is a note on it, never a stop (S133, the owner's choice of 2026-12-04);
- one fixed shape: stop-loss 1.90 and take-profit 4.00 an ounce from the price, entered now
  within 0.10 or not at all; whole ounces within the mandate's loss a trade, or none; Robot B
  at 10 % (S134, the owner's choice of 2026-12-04, "take 10 % of the balance for each trade"):
  within 10 % of its balance at that trade (less after a loss), never more than the mandate's;
- the stop-loss and the take-profit both travel in the entry order and HFM holds them (bridge
  7); with an older bridge it opens nothing. No rule exit: HFM's stop or target closes it, or
  the robot's shutdown. A position whose protection HFM does not hold pauses the robot."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal
from typing import Any

from sqlalchemy import bindparam, select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.audit.service import Actor
from cosmic.core import exness_only
from cosmic.core.config import Settings
from cosmic.core.errors import ConflictError, NotFoundError
from cosmic.core.ids import uuid7
from cosmic.core.money import ZERO
from cosmic.db.engine import Database
from cosmic.db.schema_execution import trade_intents, trading_mandates
from cosmic.db.schema_gold import gold_hfm_decisions, gold_hfm_selftests
from cosmic.db.schema_trading import accounts, bridge_fast, bridge_state
from cosmic.gold import (
    analysis,
    controls,
    edge,
    learning,
    predictions,
    probability,
    second_opinion,
    sim,
)
from cosmic.gold.home import Home
from cosmic.gold.home import of as home_of
from cosmic.identity.service import Principal
from cosmic.market import data as md
from cosmic.market import hfm_candles
from cosmic.notify.outbox import notify_owners
from cosmic.ops.incidents import is_open
from cosmic.trading import adaptive_risk, flags, mandates, news
from cosmic.trading.accounts import Account, get_account
from cosmic.trading.brokers import mt5_bridge
from cosmic.trading.brokers.mt5_bridge import (
    ATTACHED_TP_VERSION,
    BY_ADAPTER,
    FAST_VERSION,
    SHORTS_VERSION,
    bridge_version,
)
from cosmic.trading.context_builder import books_now
from cosmic.trading.policy import (
    AccountLimits,
    active_policy,
    change_policy,
)
from cosmic.trading.proposals import Candidate, available_by_intent, create_candidate

ACTOR = Actor.worker("gold_trader")
GOLD = "CFD:XAU/USD@HFM"
# An HFM demo's home (before S125): HFM's gold at terminal 1's price, through terminal 1.
HFM_HOME = Home("HFM", GOLD, "XAUUSD", "hfm-demo", "hfm-demo", "hfm_mt5_bridge", "demo")
MARKUP = Decimal("0.001")  # a buy is a marketable limit at the ask + 0.1 %, immediate or cancel
BAND = Decimal("0.005")
TTL = timedelta(minutes=5)  # an asked trade lapses, as in the simulation
WAITING_EXIT = ("PROPOSED", "REQUIRES_REAPPROVAL", "APPROVED", "EXECUTING")
NO_SHORTS = "WAIT — selling (a short) is off: you chose buying only"
OLD_BRIDGE = (
    "WAIT — the bridge on the Windows computer must be version 5 to sell (open a short); it "
    "is version {version}"
)
NO_TP_BRIDGE = (
    "NO TRADE — the bridge on the Windows computer must be version {need} so that the broker holds "
    "the take-profit with the stop-loss; it is version {version}"
)
# The owner's rule (2026-11-12, S87): a 1-minute trade's order leaves for HFM within one second
# of its prediction, or not at all. The robot opens nothing while that cannot be kept: the
# bridge's fast lane must be up (heard within FAST_UP) and its round trip short (FAST_RTT_MS).
SEND_WITHIN = timedelta(seconds=1)
FAST_UP = timedelta(milliseconds=1500)
FAST_RTT_MS = 400
TOO_SLOW = (
    "NO TRADE — an order could not leave for the broker within one second of its prediction "
    "now: {why}"
)
# The incidents that mean HFM does not hold a position's protection (trading.execution).
UNPROTECTED = ("trading.protection_degraded:", "trading.take_profit_not_held:")


def _ounces(qty: Decimal) -> str:
    return "ounce" if qty == 1 else "ounces"


def _tick(value: Decimal, tick: Decimal, rounding: str = ROUND_DOWN) -> Decimal:
    return (value / tick).to_integral_value(rounding) * tick


def size(
    max_loss: Decimal,
    risk_pct: Decimal | None,
    money: Decimal | None,
    entry: Decimal,
    stop: Decimal,
    fee_bps: Decimal,
    lot: Decimal,
) -> tuple[Decimal, str | None]:
    """Whole lots of HFM's gold whose loss at the stop (with the fee both ways, as the risk check
    counts it) stays within ``max_loss``; or none, and why, in the owner's words. A buy's stop
    is below the entry, a short's above: the distance is the same arithmetic."""
    per_unit = abs(entry - stop) + 2 * entry * fee_bps / 10_000
    if per_unit <= 0 or max_loss <= 0:
        return ZERO, "no stop distance or no money to risk"
    qty = (max_loss / per_unit / lot).to_integral_value(ROUND_DOWN) * lot
    if qty >= lot:
        return qty, None
    smallest = (lot * per_unit).quantize(Decimal("0.01"), ROUND_CEILING)
    fits = (
        f" At {risk_pct.normalize():f} %, the broker's demo trades this from an amount of "
        f"{(smallest * 100 / risk_pct).quantize(Decimal('0.01'), ROUND_CEILING):,.2f}."
        if risk_pct
        else ""
    )
    of = f" ({risk_pct.normalize():f} % of {money:,.2f})" if risk_pct and money else ""
    return ZERO, (
        "WAIT — Your selected trading amount is too small for this opportunity at your chosen "
        f"risk level: The broker's smallest gold trade ({lot.normalize():f} ounce = 0.01 lot) "
        "would lose "
        f"about {smallest:,.2f} at its stop, more than the {max_loss:,.2f} you allow{of}.{fits}"
    )


# Robot B's START on its own demo (S125, ADR-046). Since S134 (the owner's choice of 2026-12-04,
# "take 10 % of the balance for each trade", after the 2 USD a trade of their 100 USD rules of
# 2026-11-10): 10 % of its balance at each trade, of at most 100 USD (never more than 10 USD a
# trade); no new trade after its rule's own day's loss (30 USD, the owner's decision of
# 2026-12-14); a stop for good after 60 % of its money lost; two trades open at most.
ROBOT_B_AMOUNT = Decimal(100)
ROBOT_B_RISK_PCT = Decimal(10)
ROBOT_B_TOTAL_PCT = Decimal(60)
ROBOT_B_OPEN = 2
# Its demo's own limits in the risk policy (S134), set with the owner's code when they start it
# or approve its START when ready: new trades stop 60 % below its best (as the owner's other
# demos); two trades of 10 % may be at risk at once; an order of up to 5 ounces (10 USD at its
# 2.00 stop) at up to 5,000 an ounce, two at once, held on margin at up to 500 x its equity
# (Exness gives its demo 1:2000). Its loss stays bounded by its stops held by Exness; a jump
# past a stop costs that much more than at 1 ounce.
ROBOT_B_DRAWDOWN_PCT = Decimal(
    60
)  # S151b: the cap as it was, by its own number (the cap is 80 now)
ROBOT_B_OPEN_RISK_PCT = Decimal(20)
ROBOT_B_ORDER = Decimal(25_000)
ROBOT_B_HELD = Decimal(50_000)
ROBOT_B_LEVERAGE = Decimal(500)
NO_LIMITS = (
    "Robot B's demo does not have its own limits for trades of 10 % in the risk policy: START "
    "it with your code on the gold page"
)


def _chosen(mode: flags.Mode, c: adaptive_risk.RiskChoice | None) -> dict[str, Any] | None:
    """The robot's own size as recorded with its trade (S137)."""
    if c is None:
        return None
    return {
        "mode": mode.value,
        "branch": c.branch.value,
        "quantity": f"{c.quantity.normalize():f}",
        "risk_cash": str(c.risk_cash),
        "risk_pct": str(c.risk_pct),
        "target_pct": str(c.target_pct),
        "p_used": None if c.p_used is None else str(c.p_used),
        "kelly": None if c.kelly is None else str(c.kelly),
        "reason": c.reason,
    }


def robot_b_terms(
    alias: str, gold: str = GOLD, money: Decimal = ROBOT_B_AMOUNT
) -> mandates.MandateTerms:
    """What START grants Robot B on its own demo account, of ``money`` (at most 100 USD)."""
    total = (money * ROBOT_B_TOTAL_PCT / 100).quantize(Decimal("0.01"), ROUND_DOWN)
    return mandates.terms_from_money(
        account_alias=alias,
        money=money,
        care="NORMAL",
        mode="AUTO",
        instruments=(gold,),
        strategy_key=mandates.GOLD_M1,
        timeframe=mandates.HOURLY,  # the 1-minute rule's mandate keeps the "1h" label
        days=mandates.UNTIL_STOPPED_DAYS,
        risk_pct=ROBOT_B_RISK_PCT,
        open_positions=ROBOT_B_OPEN,
        total_loss=total,
        # its own daily loss limit, on demo and on real alike (the owner, 2026-12-14); below 50
        # USD its stop for good comes first, and a term above that was refused: no START (S141k)
        daily_loss=min(mandates.RULE_DAILY_LOSS_LIMIT[mandates.GOLD_M1], total),
    )


def robot_b_limits(alias: str) -> AccountLimits:
    """Robot B's demo's own limits in the risk policy (S134)."""
    return AccountLimits(
        account=alias,
        max_drawdown_pct=ROBOT_B_DRAWDOWN_PCT,
        max_open_risk_pct=ROBOT_B_OPEN_RISK_PCT,
        max_order_notional=ROBOT_B_ORDER,
        max_position_notional=ROBOT_B_HELD,
        max_gross_exposure=ROBOT_B_HELD,
        margin_leverage=ROBOT_B_LEVERAGE,
    )


async def own_limits(
    conn: AsyncConnection, *, principal: Principal, alias: str, now: datetime, settings: Settings
) -> bool:
    """Robot B's demo's own limits into the risk policy, with the owner's code (S134); every
    other account keeps its own. True when the policy changed."""
    version, policy = await active_policy(conn)
    own = robot_b_limits(alias)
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
            f"Robot B on its own demo ({alias}) at 10 % of its balance a trade, the owner's "
            f"choice of 2026-12-04: for that demo account alone, an order of up to "
            f"{ROBOT_B_ORDER:,} and {ROBOT_B_HELD:,} held, on margin at up to {ROBOT_B_LEVERAGE} x "
            f"its equity; {ROBOT_B_OPEN_RISK_PCT} % of its equity at risk at once; new trades "
            f"stop {ROBOT_B_DRAWDOWN_PCT} % below its best; every other account keeps its own "
            "limits; with the owner's code"
        )[:500],
        now=now,
        settings=settings,
        expected_version=version,
    )
    return True


def of_balance(m: mandates.Mandate) -> bool:
    """Robot B above the usual 5 % (S134: 10 %): each trade risks that share of its balance at
    that trade, never more than the mandate's loss a trade."""
    return (
        m.strategy_key == mandates.GOLD_M1
        and m.risk_pct is not None
        and m.risk_pct > mandates.MAX_RISK
    )


def trade_budget(m: mandates.Mandate, base: Decimal | None) -> Decimal:
    """The most a trade may lose at its stop: the mandate's loss a trade; for Robot B above 5 %
    (S134: 10 %) never more than that share of ``base``, its balance at that trade."""
    if not of_balance(m) or base is None:
        return m.max_loss_per_trade
    assert m.risk_pct is not None
    share = (base * m.risk_pct / 100).quantize(Decimal("0.01"), ROUND_DOWN)
    return min(m.max_loss_per_trade, max(share, ZERO))


async def balance_base(conn: AsyncConnection, account: Account, now: datetime) -> Decimal | None:
    """What a trade's share is taken of (S134): the account's balance in its books, or its
    equity when that is lower (a trade open at a loss), so that an open loss shrinks the next
    trade too. None while an open trade has no fresh price, or while fills are being booked: the
    cash and the trades are of one moment (S141b)."""
    books = await books_now(conn, account, now)
    if books.cash is None or books.positions is None:
        return None
    balance: Decimal = books.cash
    equity: Decimal = books.cash
    for p in books.positions:
        mark = books.marks.get(p.instrument_id)
        if mark is None or p.avg_cost is None:
            return None
        balance += p.quantity * p.avg_cost  # what the books paid (a short: received) for it
        equity += p.quantity * mark
    return min(balance, equity)


def _needs(loss: Decimal, kind: adaptive_risk.Kind) -> Decimal | None:
    """The least money on which a robot's own size rule allows a trade that loses ``loss`` at its
    stop, to the cent above; None when the rule allows no such trade."""
    most = adaptive_risk.constants(kind).probe_max
    return (loss / most).quantize(Decimal("0.01"), ROUND_CEILING) if most > 0 else None


def too_small(
    chosen: adaptive_risk.RiskChoice, money: Decimal, kind: adaptive_risk.Kind, loss: Decimal
) -> str | None:
    """S141e: a robot's own size refused even the broker's smallest trade, which loses ``loss`` at
    its stop: what its money lacks, in the owner's words. None for any other answer."""
    most = adaptive_risk.constants(kind).probe_max
    needs = _needs(loss, kind)
    if chosen.branch is not adaptive_risk.Branch.REJ_SIZE_BELOW_MIN or needs is None or money <= 0:
        return None
    return (
        f"it has {money:.2f} USD and needs {needs:.2f}: its smallest trade would lose {loss:.2f} "
        f"USD at its stop, more than the {(most * 100).normalize():f} % of its money that its own "
        "size rule allows. It opens nothing until then"
    )


@dataclass(frozen=True)
class Smallest:
    """S141e: Robot B's smallest trade at the last price, shaped and costed as its decision
    (``_decide_m1``) would: what it loses at its stop, and the money its own size rule needs."""

    found: probability.Levels
    fee: Decimal  # its costs an ounce, both ways
    kind: adaptive_risk.Kind
    step: Decimal
    minimum: Decimal  # the broker's smallest trade, in ounces

    @property
    def loss(self) -> Decimal:
        return self.minimum * (abs(self.found.limit - self.found.stop) + self.fee)

    @property
    def needs(self) -> Decimal | None:
        return _needs(self.loss, self.kind)

    @property
    def most_pct(self) -> Decimal:
        """The most of its money its own size rule lets that trade lose, in %."""
        return adaptive_risk.constants(self.kind).probe_max * 100


async def smallest(
    conn: AsyncConnection, account_kind: str, inst: md.InstrumentView, now: datetime
) -> Smallest | None:
    """Robot B's smallest trade on an account of ``account_kind`` at the last price; None while
    no price is known, or its spread is wider than its rule trades at."""
    quote = await md.latest_quote(conn, inst.id, now)
    if quote.bid is None or inst.tick_size is None:
        return None
    model = probability.MODEL
    # its trade's shape at the last price, at the spread it was measured with
    found = probability.levels(
        model, analysis.BUY, quote.bid, quote.bid + model.spread, inst.tick_size
    )
    if isinstance(found, str):
        return None
    _, policy = await active_policy(conn)
    fee = (2 * found.limit * policy.fee_bps_for(inst.venue_key) / 10_000).quantize(
        Decimal("0.01"), ROUND_CEILING
    )
    step = inst.lot_size or Decimal(1)
    return Smallest(found, fee, adaptive_risk.kind_of(account_kind), step, inst.min_qty or step)


# The review: an unreadable risk policy failed the card, the morning report and System health.
# Its decision reads the same, so it opens nothing either (``_decide_m1`` fails closed).
UNREADABLE = "its risk policy or gold's terms cannot be read, and its decisions need them"


async def stands_still(
    conn: AsyncConnection, m: mandates.Mandate, account: Account, now: datetime
) -> str | None:
    """S141e: why Robot B can open nothing until its money grows, or None. Found on 2026-12-19: at
    65.29 USD its own size refused every setup from 2026-12-18 12:25 UTC on, and no line said so.
    With nothing open its money cannot change by itself. Only reads, by the same rule as its
    decision (``_decide_m1``); None too while a trade is open or on its way, or when its balance or
    a price is not known."""
    if m.strategy_key != mandates.GOLD_M1:
        return None
    if flags.adaptive_risk(m.strategy_key) is not flags.Mode.ENFORCE:
        return None
    try:
        inst = await md.instrument_by_key(conn, home_of(account).gold)
    except NotFoundError:
        return UNREADABLE
    if await _in_flight(conn, account, inst.id):
        return None
    if await _held_entries(conn, account, inst.id, {str(m.id)}):
        return None
    money = await balance_base(conn, account, now)
    if money is None:
        return None
    try:
        small = await smallest(conn, account.kind, inst, now)
    except (ConflictError, NotFoundError):
        return UNREADABLE
    if small is None:
        return None
    found = small.found
    chosen = adaptive_risk.choose(
        kind=small.kind,
        equity=money,
        entry=found.limit,
        stop=found.stop,
        take_profit=found.take_profit,
        cost_per_unit=small.fee,
        step=small.step,
        minimum=small.minimum,
        open_risk=ZERO,
        edge=await edge.robot_b(conn, now, probability.MODEL),
    )
    return too_small(chosen, money, small.kind, small.loss)


async def start_robot_b(
    conn: AsyncConnection,
    *,
    account: Account,
    now: datetime,
    settings: Settings,
    principal: Principal | None = None,
    owner: uuid.UUID | None = None,
    actor: Actor | None = None,
) -> uuid.UUID:
    """START Robot B on its own demo account (S125): its mandate (with the owner's code now, or
    from their approval in advance: ``owner`` and ``actor``) and its rules beside it (its rule's
    own day, 30 USD; a 1:2 target). Since S134: 10 % of its balance a trade, its demo's own
    limits in the risk policy. Robot A's account is never touched."""
    running = await conn.scalar(
        select(trading_mandates.c.id).where(
            trading_mandates.c.account_id == account.id,
            trading_mandates.c.status == "ACTIVE",
        )
    )
    # S134: its demo's own limits for trades of 10 %, with the owner's code now, or already set
    # when they approved its START in advance (with their code then).
    if principal is not None:
        await own_limits(conn, principal=principal, alias=account.alias, now=now, settings=settings)
    elif robot_b_limits(account.alias) not in (await active_policy(conn))[1].account_limits:
        raise ConflictError(NO_LIMITS)
    # Of its balance now, at most 100 USD: the grant refuses more money than the account holds.
    base = await balance_base(conn, account, now)
    money = ROBOT_B_AMOUNT
    if base is not None:
        money = min(money, base.quantize(Decimal("0.01"), ROUND_DOWN))
    if money <= 0:
        raise ConflictError(f"{account.alias} holds no money for Robot B to trade")
    terms = robot_b_terms(account.alias, home_of(account).gold, money)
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
    return granted


async def gold_mandates(
    conn: AsyncConnection, now: datetime, *, dormant_too: bool = False
) -> list[mandates.Mandate]:
    """The active runs of the demo robots' rules. S139: a run on an HFM account only while HFM's
    code is on (``exness_only.HFM``): dormant, it neither decides, self-tests, nor shows.
    ``dormant_too`` (S139b, Qodo's last S139 review): those runs too, for what only takes risk
    away (OFF), so a dormant run can still be ended."""
    found = [
        m
        for m in await mandates.active_mandates(conn, now)
        if m.strategy_key in mandates.GOLD_HFM_RULES
    ]
    if not found or dormant_too or exness_only.hfm():
        return found
    adapters = {
        r.id: r.broker_adapter
        for r in await conn.execute(
            select(accounts.c.id, accounts.c.broker_adapter).where(
                accounts.c.id.in_({m.account_id for m in found})
            )
        )
    }
    return [m for m in found if served(adapters.get(m.account_id))]


def served(adapter: str | None) -> bool:
    """Whether a demo robot's account is served now: an HFM demo's only while HFM is on."""
    bridge = BY_ADAPTER.get(adapter or "")
    return bridge is None or mt5_bridge.shown(bridge.name)


def _held_statement(*, by_side: bool) -> Any:
    """``_held_entries``'s one statement. Built once, below: building it for every call took
    8 ms of Python on production, four times as long as the database needs for it (S141f)."""
    holding = available_by_intent(holding=True)
    q = (
        select(trade_intents.c.id, trade_intents.c.details, holding.c.available)
        .join(holding, holding.c.intent_id == trade_intents.c.id)
        .where(
            trade_intents.c.account_id == bindparam("account"),
            trade_intents.c.instrument_id == bindparam("instrument"),
            trade_intents.c.effect.in_(["OPEN", "INCREASE"]),
            trade_intents.c.status.in_(["EXECUTING", "EXECUTED"]),
        )
        .order_by(trade_intents.c.created_at)
    )
    return q.where(trade_intents.c.side == bindparam("held_side")) if by_side else q


_HELD = _held_statement(by_side=False)
_HELD_ON_A_SIDE = _held_statement(by_side=True)


async def _held_entries(
    conn: AsyncConnection,
    account: Account,
    instrument_id: uuid.UUID,
    mandate_ids: set[str],
    side: str | None = None,
) -> list[tuple[uuid.UUID, Decimal]]:
    """This rule's filled entries that still hold gold, oldest first: buys (``side`` BUY),
    shorts (SELL), or both (None). One statement, however many trades the rule ever made
    (S141f: one ``entry_available`` per entry cost Robot B 10 ms more on every candle for each
    trade it had filled, 225 ms at 23 trades on 2026-12-15)."""
    q = _HELD
    values: dict[str, Any] = {"account": account.id, "instrument": instrument_id}
    if side is not None:
        q, values = _HELD_ON_A_SIDE, {**values, "held_side": side}
    out = []
    for r in await conn.execute(q, values):
        if str((r.details or {}).get("mandate_id")) not in mandate_ids:
            continue
        held = Decimal(r.available)
        if held > 0:
            out.append((r.id, held))
    return out


async def _in_flight(conn: AsyncConnection, account: Account, instrument_id: uuid.UUID) -> bool:
    """A buy or a sell of this gold on its way (proposed, approved or executing)."""
    return (
        await conn.scalar(
            select(trade_intents.c.id)
            .where(
                trade_intents.c.account_id == account.id,
                trade_intents.c.instrument_id == instrument_id,
                trade_intents.c.status.in_(WAITING_EXIT),
            )
            .limit(1)
        )
    ) is not None


async def decide(db: Database, now: datetime) -> list[str]:
    """Once per new 1-minute candle, for each active gold-reading mandate."""
    out: list[str] = []
    async with db.connect() as conn:
        found = await gold_mandates(conn, now)
    for m in found:
        async with db.transaction() as conn:
            await controls.decision_locks(conn, m.id)
            out.append(await _decide_one(conn, m, now))
    return [x for x in out if x]


async def _decide_one(conn: AsyncConnection, m: mandates.Mandate, now: datetime) -> str:
    current = await mandates.get_mandate(conn, m.id)
    if not current.active(now):
        return ""
    m1_rule = m.strategy_key == mandates.GOLD_M1
    if m1_rule:
        # The 1-minute rule (S85) decides by its own estimate, which reads its own candles;
        # here only the candle decided on is needed (S87: every statement saved is time
        # between the prediction and its order). The hourly reading is loaded for it only
        # where a trade closed at a goal needs it as evidence.
        reading = analysis.Reading(
            now,
            {},
            analysis.WAIT,
            [],
            probability.MODEL.risk,
            await hfm_candles.newest_complete(conn, "1m"),
        )
    else:
        reading = await sim.reading_now(conn, now)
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
    home = home_of(account)  # S125: its own broker's gold and terminal (Robot B: Exness, T1)
    price = await sim.price_now(conn, now, bridge=home.prices, symbol=home.symbol)
    reasons = list(reading.reasons)
    action, ounces, intent_id = "WAIT", None, None
    decision, stop_distance = reading.decision, reading.stop_distance
    testing = await conn.scalar(  # the owner's self-test runs alone (S67)
        select(gold_hfm_selftests.c.id).where(
            gold_hfm_selftests.c.mandate_id == m.id, gold_hfm_selftests.c.finished_at.is_(None)
        )
    )
    inst = await md.instrument_by_key(conn, home.gold)

    async def record() -> str:
        if action == "WAIT":
            news.beside(reasons, now)  # S141d: in a news window, whatever else it waits for
        await conn.execute(
            gold_hfm_decisions.insert().values(
                id=uuid7(),
                mandate_id=m.id,
                bar=reading.bar,
                at=now,
                decision=decision,
                action=action,
                reasons=reasons,
                bid=price.bid if price else None,
                ask=price.ask if price else None,
                ounces=ounces,
                stop_distance=stop_distance,
                intent_id=intent_id,
            )
        )
        return f"{m.id}:{action}"

    if price is None or inst.tick_size is None:
        reasons.append(f"WAIT — no current {home.broker} price")
        return await record()
    if testing is not None:
        reasons.append("WAIT — the demo self-test is running; trading starts after it")
        return await record()
    longs = await _held_entries(conn, account, inst.id, {str(m.id)}, "BUY")
    shorts = await _held_entries(conn, account, inst.id, {str(m.id)}, "SELL")
    held = longs + shorts
    in_flight = await _in_flight(conn, account, inst.id)
    # The rule's exit: the hourly trend has turned against the position (down under a long, up
    # over a short); the stop-loss stays on until HFM has closed it.
    trend = analysis.UNKNOWN if m1_rule else reading.frames["1h"].trend
    against = longs if trend == analysis.DOWN else shorts if trend == analysis.UP else []
    if m1_rule:  # no rule exit: HFM's stop-loss or take-profit closes a 1-minute trade
        against = []
        broken = await _unprotected(conn, held)
        running = await controls.get(conn, m.id)
        if broken is not None and running is not None and running.status == controls.RUNNING:
            await controls.set_status(
                conn, m.id, controls.PAUSED, broken, now=now, actor=controls.ACTOR
            )
    if against and not in_flight:
        qty = sum((h for _, h in against), ZERO)
        long = against is longs
        candidate = _exit(
            account,
            inst.tick_size,
            price.bid if long else price.ask,
            qty,
            [e for e, _ in against],
            reading,
            long=long,
            home=home,
        )
        intent_id, why = await _propose(conn, m, candidate, now)
        action = "EXIT" if why is None else "REFUSED"
        reasons.append(
            f"closing the {'buy' if long else 'short'} of {qty.normalize():f} ounce: the hourly "
            f"trend turned {trend.lower()}" + (f" (refused: {why})" if why else "")
        )
        return await record()
    # The owner's rules and goals (S79): a robot started since has controls; one without trades
    # as before.
    ctl = await controls.get(conn, m.id)
    res: controls.Results | None = None
    learn = learning.on(account)  # S124: a demo trades every setup, stopped for the day at most
    if ctl is not None:
        res = await controls.results(conn, m, ctl, now, held, price.bid, price.ask)
        verdict = controls.judge(m, ctl, res, learning=learn)
        if verdict is not None:
            if verdict[0] in controls.SHUT:
                # Its entries first, then the stop's audit record, as ``trend_test.latch``: a send
                # of one of them locks in that order too, so the two never deadlock (S141b)
                await controls.withdraw_entries(conn, m, verdict[1], now)
            await controls.set_status(
                conn, m.id, verdict[0], verdict[1], now=now, actor=controls.ACTOR
            )
            ctl = await controls.get(conn, m.id)
            assert ctl is not None
        if ctl.status in controls.SHUT:
            await controls.withdraw_entries(conn, m, ctl.status_reason, now)
            side = longs or shorts
            if side and not in_flight:
                qty = sum((h for _, h in side), ZERO)
                long = side is longs
                candidate = _exit(
                    account,
                    inst.tick_size,
                    price.bid if long else price.ask,
                    qty,
                    [e for e, _ in side],
                    await sim.reading_now(conn, now) if m1_rule else reading,
                    long=long,
                    why=ctl.status_reason,
                    home=home,
                )
                intent_id, refused = await _propose(conn, m, candidate, now)
                action = "EXIT" if refused is None else "REFUSED"
                reasons.append(
                    f"closing the {'buy' if long else 'short'} of {qty.normalize():f} ounce at "
                    f"market: {ctl.status_reason}" + (f" (refused: {refused})" if refused else "")
                )
                return await record()
            if not held and not in_flight:
                await controls.record_final(conn, m, res.session, now)
            reasons.append(
                f"WAIT — {ctl.status.replace('_', ' ').lower()}: {ctl.status_reason}; it trades "
                "again only when you resume it"
            )
            return await record()
        if ctl.status == controls.PAUSED:
            reasons.append(f"WAIT — paused: {ctl.status_reason}")
            return await record()
        # the day's stop: a demo in learning mode, and the robots' own day on any account
        stopped_today = controls.day_stop(m, ctl, res) if learn or controls.robots_day(m) else None
        if stopped_today is not None:
            # S141: what v3's governor would do instead, before the stop (the headline, last)
            beside = controls.governor_beside_stop(m, ctl, res, *controls.limits_of(inst))
            if beside is not None:
                reasons.append(beside)
            reasons.append(stopped_today)
            return await record()
    if m1_rule:
        decision, action, ounces, intent_id = await _decide_m1(
            conn, m, account, inst, price, now, longs, shorts, in_flight, res, reasons, home
        )
        return await record()
    if reading.decision == analysis.WAIT:
        return await record()
    _, policy = await active_policy(conn)
    short = reading.decision == analysis.SELL
    if short:
        version = await _bridge_version(conn)
        if not policy.shorts_allowed(inst.venue_key, inst.asset_class):
            reasons.append(NO_SHORTS)
            return await record()
        if version < SHORTS_VERSION:
            reasons.append(OLD_BRIDGE.format(version=version))
            return await record()
    if in_flight:
        reasons.append("WAIT — a trade of this gold is already on its way")
        return await record()
    stopped = await second_opinion.veto(conn, reading.decision, now)  # it may only stop (S68)
    if stopped is not None:
        reasons.append(stopped)
        return await record()
    if len(held) >= m.max_open_positions:
        reasons.append(
            f"WAIT — {len(held)} trade(s) open: the most at once is {m.max_open_positions}"
        )
        return await record()
    assert reading.stop_distance is not None
    tick = inst.tick_size
    if short:  # sold at the bid or better; the stop above, the target below
        entry = _tick(price.bid * (1 - MARKUP), tick)
        stop = _tick(price.bid + reading.stop_distance, tick, ROUND_CEILING)
    else:
        entry = _tick(price.ask * (1 + MARKUP), tick, ROUND_CEILING)
        stop = _tick(price.ask - reading.stop_distance, tick)
    lot = inst.lot_size or Decimal(1)
    qty, why = size(
        m.max_loss_per_trade,
        m.risk_pct,
        m.capital,
        entry,
        stop,
        policy.fee_bps_for(inst.venue_key),
        lot,
    )
    if why is not None:
        reasons.append(why)
        await notify_owners(  # once a day, not every minute
            conn,
            kind="gold_sim",
            payload={"text": f"DEMO: a {reading.decision} opportunity was not taken. {why}"},
            now=now,
            dedup_key=f"gold-hfm:{m.id}:too-small:{now:%Y-%m-%d}",
        )
        return await record()
    if ctl is not None and res is not None:
        # The owner's rules (S79): the whole risk of the trade counts its slippage allowance
        # (the limit margin) and the fee both ways; the day ceiling holds; the target is the
        # owner's multiple of that whole risk (2: risk 2 USD for 4).
        per_unit = abs(entry - stop) + 2 * entry * policy.fee_bps_for(inst.venue_key) / 10_000
        ceiling = controls.day_room(m, res, (qty * per_unit).quantize(Decimal("0.01")))
        if ceiling is not None:
            reasons.append(ceiling)
            return await record()
        reach = ctl.take_profit_r * per_unit
        take_profit = (
            _tick(price.bid - reach, tick, ROUND_CEILING)
            if short
            else _tick(price.ask + reach, tick)
        )
    else:
        take_profit = (
            _tick(price.bid - 2 * reading.stop_distance, tick, ROUND_CEILING)
            if short
            else _tick(price.ask + 2 * reading.stop_distance, tick)
        )
    candidate = _entry(
        account, tick, price.bid, price.ask, entry, stop, take_profit, qty, reading, short=short
    )
    ounces = qty
    intent_id, refused = await _propose(conn, m, candidate, now)
    action = "PROPOSED" if refused is None else "REFUSED"
    reasons.append(
        f"{'SELL (short)' if short else 'BUY'} {qty.normalize():f} ounce at "
        f"{'least' if short else 'most'} {entry}, stop-loss {stop}, take-profit {take_profit}: "
        + (
            "approved under your mandate and sent to the broker's demo"
            if refused is None and m.mode == "AUTO"
            else "asked: approve it in the portal (Approvals)"
            if refused is None
            else f"refused: {refused}"
        )
    )
    return await record()


async def _propose(
    conn: AsyncConnection,
    m: mandates.Mandate,
    candidate: Candidate,
    now: datetime,
    extra: dict[str, Any] | None = None,
    *,
    timeframe: mandates.Timeframe = mandates.HOURLY,
    approve: bool | None = None,
) -> tuple[uuid.UUID | None, str | None]:
    """The proposal through every risk check, then the mandate approves it (Automatic) or the
    owner is asked (Ask me first). ``extra``: recorded on the intent (the self-test's marker).
    ``timeframe``: the rule's bars (the daily robot's are daily, S75). ``approve``: the 1-minute
    rule's own decision (S85): True when the trade is automatic by the owner's rules or the
    owner approved it in advance; the mandate's limits are checked all the same."""
    result = await create_candidate(
        conn,
        candidate=candidate,
        actor=ACTOR,
        now=now,
        mandate_id=m.id,
        timeframe=timeframe,
        ttl=TTL,
        extra_details=extra,
    )
    if result.status != "PROPOSED":
        return result.intent_id, "; ".join(result.problems)[:300] or result.status
    asks = m.mode == "ASK" if approve is None else not approve
    decide = mandates.ask if asks else mandates.approve
    approved, reason = await decide(conn, intent_id=result.intent_id, mandate=m, now=now)
    return result.intent_id, None if approved else reason


async def _unprotected(conn: AsyncConnection, held: list[tuple[uuid.UUID, Decimal]]) -> str | None:
    """Why this robot must stop opening trades: HFM does not hold the stop-loss or the
    take-profit of one of its open trades (an open incident of the execution's protection
    step, which reads HFM's own position record). None when every one is protected."""
    for intent_id, _ in held:
        for prefix in UNPROTECTED:
            if await is_open(conn, f"{prefix}{intent_id}"):
                code = await conn.scalar(
                    select(trade_intents.c.trade_code).where(trade_intents.c.id == intent_id)
                )
                what = "stop-loss" if "degraded" in prefix else "take-profit"
                return (
                    f"The broker does not hold the {what} of {code}: no new trade until you have "
                    "looked at it and resumed the robot"
                )
    return None


async def _decide_m1(
    conn: AsyncConnection,
    m: mandates.Mandate,
    account: Account,
    inst: Any,
    price: sim.Price,
    now: datetime,
    longs: list[tuple[uuid.UUID, Decimal]],
    shorts: list[tuple[uuid.UUID, Decimal]],
    in_flight: bool,
    res: controls.Results | None,
    reasons: list[str],
    home: Home | None = None,
) -> tuple[str, str, Decimal | None, uuid.UUID | None]:
    """The 1-minute rule at this candle: (decision, action, ounces, intent). Every reason is
    appended to ``reasons``, in the owner's words. ``longs``, ``shorts``: its open trades.
    ``home``: its demo's broker and terminal (S125: Robot B's own Exness demo on terminal 1)."""
    home = home or HFM_HOME
    held = longs + shorts
    model = probability.MODEL
    pred = await predictions.ensure(conn, now, model)
    if pred.p_buy is None or pred.p_sell is None:
        reasons.append(f"NO TRADE — no reliable estimate: {pred.why}")
        return analysis.WAIT, "WAIT", None, None
    reasons.append(
        "Probability that the take-profit comes before the stop-loss: "
        f"BUY {pred.p_buy:.1%}, SELL {pred.p_sell:.1%} (model {model.version}; break-even "
        f"{model.break_even:.1%}; M15 {pred.features.get('m15')}, M5 {pred.features.get('m5')})"
    )
    # S141d: the owner's news guard, on every decision in a window, a setup or not (its card says
    # so); a setup it holds back keeps its side in the record (``decision``)
    held_back = news.wait_reason(now)
    if held_back is not None:
        reasons.append(held_back)
        return (pred.setup if pred.setup != probability.WAIT else analysis.WAIT), "WAIT", None, None
    if pred.setup == probability.WAIT:
        reasons.append(
            "WAIT — no 1-minute setup on this candle: the 5- and 15-minute trends must agree "
            "and the 1-minute momentum turn with them"
        )
        return analysis.WAIT, "WAIT", None, None
    side = pred.setup
    p = pred.of(side)
    assert p is not None
    short = side == analysis.SELL

    def no(why: str) -> tuple[str, str, Decimal | None, uuid.UUID | None]:
        reasons.append(why)
        return side, "WAIT", None, None

    _, policy = await active_policy(conn)
    if short and not policy.shorts_allowed(inst.venue_key, inst.asset_class):
        return no(NO_SHORTS)
    version = await _bridge_version(conn, home.own)
    if version < ATTACHED_TP_VERSION:
        return no(NO_TP_BRIDGE.format(need=ATTACHED_TP_VERSION, version=version))
    slow = await fast_path_problem(conn, now, version, home.own)
    if slow is not None:  # before any approval is used: the owner's approval keeps waiting
        return no(TOO_SLOW.format(why=slow))
    if in_flight:
        return no("WAIT — a trade of this gold is already on its way")
    if len(held) >= m.max_open_positions:
        return no(f"WAIT — {len(held)} trade(s) open: the most at once is {m.max_open_positions}")
    if longs if short else shorts:  # the risk check (R12) would refuse it: said plainly (S141b)
        return no(
            f"WAIT — a {analysis.BUY if short else analysis.SELL} is open: it holds one direction "
            "at a time"
        )
    learn = learning.on(account)
    opinion = await second_opinion.fresh(conn, now)
    if learn:  # S133: on the demo in learning mode the AI's view is a note, never a stop
        noted = second_opinion.note(opinion, side)
        if noted is not None:
            reasons.append(noted)
    else:
        stopped = second_opinion.stop(opinion, side)  # it may only stop a trade (S68)
        if stopped is not None:
            return no(stopped)
    found = probability.levels(model, side, price.bid, price.ask, inst.tick_size)
    if isinstance(found, str):
        return no(f"NO TRADE — {found}")
    fee_bps = policy.fee_bps_for(inst.venue_key)
    fee = (2 * found.limit * fee_bps / 10_000).quantize(Decimal("0.01"), ROUND_CEILING)
    if fee > model.max_fee:
        return no(
            f"NO TRADE — the commission counted for the broker ({fee:.2f} an ounce, both ways) is "
            "more "
            "than the estimate was measured with"
        )
    base = m.capital
    if of_balance(m):  # S134: its share of the balance at this trade, never more
        base = await balance_base(conn, account, now)
        if base is None:
            return no(
                "WAIT — its balance is not known now: an open trade has no fresh price, or a "
                "trade is being booked"
            )
    budget = trade_budget(m, base)
    qty, why = size(
        budget,
        m.risk_pct,
        base,
        found.limit,
        found.stop,
        fee_bps,
        inst.lot_size or Decimal(1),
    )
    if why is not None:
        await notify_owners(  # once a day, not every minute
            conn,
            kind="gold_sim",
            payload={"text": f"DEMO: a {side} setup was not taken. {why}"},
            now=now,
            dedup_key=f"gold-hfm:{m.id}:too-small:{now:%Y-%m-%d}",
        )
        return no(why)
    # S137 (Directive v3 §3): the robot sizes itself from its measured edge, inside the
    # mandate's amount above (never more); SHADOW only records what it would have traded.
    sizing_mode = flags.adaptive_risk(m.strategy_key)
    chosen: adaptive_risk.RiskChoice | None = None
    if sizing_mode is not flags.Mode.OFF:
        equity = base if of_balance(m) else await balance_base(conn, account, now)
        unit = abs(found.limit - found.stop) + fee
        chosen = adaptive_risk.choose(
            kind=adaptive_risk.kind_of(account.kind),
            equity=equity if equity is not None else (m.capital or ZERO),
            entry=found.limit,
            stop=found.stop,
            take_profit=found.take_profit,
            cost_per_unit=fee,
            step=inst.lot_size or Decimal(1),
            minimum=inst.min_qty or inst.lot_size or Decimal(1),
            open_risk=sum((q for _, q in held), ZERO) * unit,  # its trades share one shape
            edge=await edge.robot_b(conn, now, model),
        )
        if sizing_mode is flags.Mode.ENFORCE:
            if chosen.refused:
                if not held:  # S141e: nothing open can change its money: the owner is told
                    kind = adaptive_risk.kind_of(account.kind)
                    smallest = (inst.min_qty or inst.lot_size or Decimal(1)) * unit
                    still = too_small(chosen, equity or ZERO, kind, smallest)
                    if still is not None:
                        await notify_owners(  # once a day, not every setup
                            conn,
                            kind="gold_sim",
                            payload={
                                "text": f"⚠️ {controls.robot_name(m.strategy_key)} stands still: "
                                f"{still}."
                            },
                            now=now,
                            dedup_key=f"gold-hfm:{m.id}:own-size:{now:%Y-%m-%d}",
                        )
                return no(f"WAIT — the robot's own size: {chosen.reason}")
            qty = min(qty, chosen.quantity)
        else:
            reasons.append(
                f"SHADOW — its own size would be {chosen.quantity.normalize():f} "
                f"{_ounces(chosen.quantity)}: {chosen.reason}"
            )
    eco = probability.economics(model, qty, fee, p)
    if res is not None:
        ceiling = controls.day_room(m, res, eco.max_loss)
        if ceiling is not None:
            return no(ceiling)
    # The owner's decision rules (2026-11-11): 50 % or more opens by itself; anything below
    # opens only under their own approval, given in advance for this one trade. On a demo in
    # learning mode (S124, the owner's choice of 2026-11-28) every setup opens by itself.
    band = probability.band(p)
    ticket = None
    if not learn and not (band == probability.AUTO and m.mode == "AUTO"):
        ticket = await predictions.waiting(conn, m.id, now)
        if ticket is None and band == probability.REJECT:
            return no(
                f"REJECTED — {side} at {p:.1%} is below your 30 % threshold: not opened. A "
                "practice trade opens only after you approve the next one on the dashboard"
            )
        if ticket is None:
            await notify_owners(  # at most once an hour
                conn,
                kind="gold_sim",
                payload={
                    "text": f"DEMO: a {side} setup at {p:.1%} needed your approval and none "
                    "was waiting. Approve the next trade on the dashboard to take the next one."
                },
                now=now,
                dedup_key=f"gold-hfm:{m.id}:ask:{now:%Y-%m-%d-%H}",
            )
            return no(
                f"ASK — {side} at {p:.1%} needs your approval, and none is waiting: approve the "
                "next trade on the dashboard to take the next one"
            )
    practice = band == probability.REJECT and not learn
    candidate = _m1_entry(
        account, price, found, qty, eco, pred, model, practice=practice, learning=learn, home=home
    )
    # S141: what Directive v3 §4's governor would make of it, in SHADOW (the trade is unchanged)
    gov_line, gov_record = controls.governor_beside_entry(m, res, qty, *controls.limits_of(inst))
    extra = {
        "rule": mandates.GOLD_M1,
        "model": model.version,
        "probability": str(p),
        "band": band,
        "practice": practice,
        "learning": learn,
        "expected": str(eco.expected),
        "ticket": str(ticket.id) if ticket is not None else None,
        # S133: what the AI said when the trade opened (None: no fresh opinion), so its notes
        # can be compared with the trades' outcomes
        "ai_opinion": opinion.recommendation if opinion is not None else None,
        "ai_model": opinion.model_id if opinion is not None else None,
        # S134: the most this trade may lose, and the balance its share was taken of
        "risk_budget": str(budget),
        "balance_base": str(base) if of_balance(m) else None,
        # S137: the robot's own size (Directive v3 §3), enforced or in shadow
        "adaptive_risk": _chosen(sizing_mode, chosen),
        # S141: the governor (Directive v3 §4) in shadow
        "governor": gov_record,
        # S87: the order leaves within a second of this prediction, or not at all
        "decided_at": now.isoformat(),
        "send_within_ms": int(SEND_WITHIN.total_seconds() * 1000),
    }
    # The checks read HFM's price from the stored quotes, which the reports keep every 15 s;
    # this trade was decided on the price the bridge sent last. That price is stored as HFM's
    # quote now, so the checks judge the trade by the price it was decided on. (Production,
    # 2026-11-12 13:04 UTC: the owner's approved practice sell was refused, "R10: mid 3936.20
    # outside approved band 3935.57–3936.17", by a stored price 0.36 from the decision's.)
    await hfm_candles.record_quote(
        conn, now, price.bid, price.ask, price.at, instrument=home.gold, source=home.source
    )
    intent_id, refused = await _propose(conn, m, candidate, now, extra, approve=True)
    if ticket is not None:
        how = predictions.USED if refused is None else predictions.REFUSED
        await predictions.end(conn, ticket.id, how, now, intent_id)
    if chosen is not None and sizing_mode is flags.Mode.ENFORCE:
        reasons.append(f"SIZE — {qty.normalize():f} {_ounces(qty)}, its own size: {chosen.reason}")
    elif of_balance(m):
        assert m.risk_pct is not None and base is not None
        reasons.append(
            f"SIZE — {m.risk_pct.normalize():f} % of its balance {base:,.2f} is {budget:,.2f} at "
            f"most at the stop: {qty.normalize():f} {_ounces(qty)}"
        )
    if gov_line is not None:  # before the decision's own line, which stays last
        reasons.append(gov_line)
    reasons.append(
        f"{'LEARNING ' if learn else 'PRACTICE ' if practice else ''}"
        f"{'SELL (short)' if short else 'BUY'} "
        f"{qty.normalize():f} {_ounces(qty)} at {'least' if short else 'most'} {found.limit}, "
        f"stop-loss "
        f"{found.stop}, take-profit {found.take_profit}, both held by {home.broker}; probability "
        f"{p:.1%} "
        f"that the take-profit comes first ({1 - p:.1%} the stop-loss); at most {eco.max_loss} "
        f"to lose, {eco.net_at_target} to win (risk to reward 1:{eco.reward_to_risk.normalize():f}"
        f"); such a trade's average result {eco.expected:+.2f}: "
        + (
            f"refused: {refused}"
            if refused is not None
            else f"sent to {home.broker}'s demo by learning mode (your choice of 2026-11-28: "
            "every setup on the demo, by itself)"
            if learn
            else "sent to the broker's demo under the approval you gave in advance"
            if ticket is not None
            else "opened by your rule (50 % or more)"
        )
    )
    return side, "PROPOSED" if refused is None else "REFUSED", qty, intent_id


def _m1_entry(
    account: Account,
    price: sim.Price,
    lv: probability.Levels,
    qty: Decimal,
    eco: probability.Economics,
    pred: probability.Prediction,
    model: probability.Model,
    *,
    practice: bool,
    learning: bool = False,
    home: Home | None = None,
) -> Candidate:
    """The 1-minute rule's entry: now within 0.10 of the price or not at all, its stop-loss and
    take-profit held by the demo's broker with the position."""
    home = home or HFM_HOME
    b = home.broker
    short = lv.side == analysis.SELL
    verb = "sell (open a short of)" if short else "buy"
    odds = (
        f"probability {eco.probability:.1%} that the take-profit comes first, "
        f"{1 - eco.probability:.1%} the stop-loss"
    )
    label = (
        f"LEARNING trade on the demo, every setup by itself ({odds}): "
        if learning
        else f"PRACTICE trade, below your 30 % threshold ({odds}): "
        if practice
        else f"{odds[0].upper()}{odds[1:]}: "
    )
    numbers = (
        f"at most {eco.max_loss} to lose (spread and slippage included), {eco.net_at_target} "
        f"to win; the average result of such a trade is {eco.expected:+.2f}"
    )
    return Candidate.model_validate(
        {
            "account_alias": account.alias,
            "instrument_key": home.gold,
            "side": lv.side,
            "effect": "OPEN",
            "quantity": qty,
            "limit_price": lv.limit,
            "price_band_low": lv.band_low,
            "price_band_high": lv.band_high,
            "max_slippage_bps": Decimal(1),
            "time_in_force": "IOC",  # never left resting at HFM
            "horizon": "minutes",
            "thesis": (
                f"My Gold Auto-Trader, Demo (virtual money), the 1-minute rule. {label}the "
                f"15- and 5-minute trends are {pred.features.get('m15')} and "
                f"{pred.features.get('m5')} and the 1-minute momentum turned with them. Model "
                f"{model.version}, measured on the broker's own candles: {model.evidence}. "
                "Stop-loss "
                f"{lv.stop} and take-profit {lv.take_profit}, both held by {b}; {numbers}."
            )[:4000],
            "plain_summary": (
                f"{home.word}: {verb} {qty.normalize():f} {_ounces(qty)} of gold. {label}stop-loss "
                f"{lv.stop}, take-profit {lv.take_profit}; {numbers}."
            )[:600],
            "evidence": [
                {
                    "kind": "QUOTE",
                    "ref": f"quote:{GOLD}",
                    "summary": f"{b} bid {price.bid} / ask {price.ask}",
                    "source_ts": price.at,
                },
                {
                    "kind": "NOTE",
                    "ref": f"model:{model.version}",
                    "summary": f"probability {eco.probability:.1%}; break-even "
                    f"{model.break_even:.1%}; {model.evidence}"[:500],
                },
            ],
            "counterarguments": [
                f"At {eco.probability:.1%} the take-profit comes first less often than the "
                f"{model.break_even:.1%} a 1:2 trade needs: on average such a trade loses.",
                f"{b}'s spread is part of this trade's whole risk (the broker's, about a sixth).",
            ],
            "red_team": (
                "A 1-minute trade is decided by noise as much as by trend; gold can jump past "
                f"the stop on news or at the weekend opening, and {b} then closes at the next "
                "price, which loses more than planned."
            ),
            "scenarios": [
                {
                    "name": "Target",
                    "description": f"Gold reaches {lv.take_profit}: {b} closes it there.",
                },
                {"name": "Stop", "description": f"Gold reaches {lv.stop}: {b} closes it there."},
            ],
            "invalidation": [
                f"{b}'s {'ask at or above' if short else 'bid at or below'} {lv.stop}"
            ],
            "entry_conditions": (
                f"Limit sell at or above {lv.limit} (the bid − {model.slippage}), now or never"
                if short
                else f"Limit buy at or below {lv.limit} (the ask + {model.slippage}), now or never"
            ),
            "management_plan": {
                "stop_loss": {"stop_price": lv.stop, "limit_price": lv.stop},
                "take_profit_price": lv.take_profit,
            },
        }
    )


def _evidence(reading: analysis.Reading, bid: Decimal, ask: Decimal) -> list[dict[str, Any]]:
    h1, m1 = reading.frames["1h"], reading.frames["1m"]
    return [
        {"kind": "QUOTE", "ref": f"quote:{GOLD}", "summary": f"The broker bid {bid} / ask {ask}"},
        {
            "kind": "INDICATOR",
            "ref": f"gold_reading:{reading.bar:%Y-%m-%dT%H:%M}" if reading.bar else "gold_reading",
            "summary": (
                f"H1 trend {h1.trend}, ATR(14) {h1.atr:.2f}; M1 RSI(14) {m1.rsi:.1f}"
                if h1.atr is not None and m1.rsi is not None
                else f"H1 trend {h1.trend}"
            )[:500],
            "source_ts": reading.bar,
        },
    ]


def _entry(
    account: Account,
    tick: Decimal,
    bid: Decimal,
    ask: Decimal,
    entry: Decimal,
    stop: Decimal,
    take_profit: Decimal,
    qty: Decimal,
    reading: analysis.Reading,
    *,
    short: bool = False,
) -> Candidate:
    """A buy at the ask + 0.1 % at most, or (S66) a short at the bid − 0.1 % at least; either
    immediate or cancel, its stop-loss held by HFM with the position."""
    why = "; ".join(reading.reasons)
    verb = "sell (open a short of)" if short else "buy"
    return Candidate.model_validate(
        {
            "account_alias": account.alias,
            "instrument_key": GOLD,
            "side": "SELL" if short else "BUY",
            "effect": "OPEN",
            "quantity": qty,
            "limit_price": entry,
            "price_band_low": entry if short else _tick(bid * (1 - BAND), tick),
            "price_band_high": _tick(ask * (1 + BAND), tick, ROUND_CEILING) if short else entry,
            "max_slippage_bps": Decimal(15),
            "time_in_force": "IOC",  # never left resting at HFM
            "horizon": "minutes to days",
            "thesis": (
                f"My Gold Auto-Trader, Demo mode (virtual money). The gold reading of the broker's "
                f"own candles says {reading.decision}: {why}. Stop-loss {stop} (1.5 × the hourly "
                f"ATR {'above the bid' if short else 'below the ask'}), held by the broker with "
                "the "
                f"position; take-profit {take_profit} (twice the stop distance). A forward test, "
                "not a proven edge."
            )[:4000],
            "plain_summary": (
                f"demo: {verb} {qty.normalize():f} ounce of gold because {why}. Stop-loss "
                f"{stop}, take-profit {take_profit}. Forward test, not a proven edge."
            )[:600],
            "evidence": _evidence(reading, bid, ask),
            "counterarguments": [
                "A 1-minute turn can fail at once; the hourly trend can end without warning.",
                "The rules were chosen, not fitted or proven on history.",
            ],
            "red_team": (
                f"Momentum entries {'sell after a fall' if short else 'buy after a rise'}; gold "
                "can gap past the stop at the weekend opening or on news, and the broker then "
                "closes at "
                "the next price."
            ),
            "scenarios": [
                {
                    "name": "Target",
                    "description": f"Gold {'falls' if short else 'rises'} to {take_profit}: "
                    "closed there.",
                },
                {
                    "name": "Stop",
                    "description": f"Gold {'rises' if short else 'falls'} to {stop}: the broker "
                    "closes it there.",
                },
                {
                    "name": "Turn",
                    "description": f"The hourly trend turns {'up' if short else 'down'}: the "
                    "rule closes it.",
                },
            ],
            "invalidation": [
                f"The broker's {'ask at or above' if short else 'bid at or below'} {stop}",
                f"The hourly trend turns {'up' if short else 'down'}",
            ],
            "entry_conditions": (
                f"Limit sell at or above {entry} (the bid − 0.1 %), now or never"
                if short
                else f"Limit buy at or below {entry} (the ask + 0.1 %), now or never"
            ),
            "management_plan": {
                "stop_loss": {"stop_price": stop, "limit_price": stop},
                "take_profit_price": take_profit,
            },
        }
    )


def _exit(
    account: Account,
    tick: Decimal,
    price: Decimal,
    qty: Decimal,
    closes: list[uuid.UUID],
    reading: analysis.Reading,
    *,
    long: bool = True,
    why: str | None = None,
    home: Home | None = None,
) -> Candidate:
    """The rule's exit: a sell at the bid − 0.1 % at least for a long, a buy at the ask + 0.1 %
    at most for a short (S66); immediate or cancel, the stop on until HFM has closed it.
    ``why``: a robot control's shutdown (S79) instead of the hourly trend's turn."""
    limit = (
        _tick(price * (1 - MARKUP), tick)
        if long
        else _tick(price * (1 + MARKUP), tick, ROUND_CEILING)
    )
    turned = "down" if long else "up"
    return Candidate.model_validate(
        {
            "account_alias": account.alias,
            "instrument_key": (home or HFM_HOME).gold,
            "side": "SELL" if long else "BUY",
            "effect": "CLOSE",
            "quantity": qty,
            "limit_price": limit,
            "price_band_low": _tick(price * (1 - BAND), tick),
            "price_band_high": _tick(price * (1 + BAND), tick, ROUND_CEILING),
            "max_slippage_bps": Decimal(15),
            "time_in_force": "IOC",
            "horizon": "now",
            "thesis": (
                f"My Gold Auto-Trader, Demo mode: {why}, so the robot closes the "
                f"{'buy' if long else 'short'} it opened, at market. Its stop-loss stays on until "
                "The broker has closed the position."
                if why
                else f"My Gold Auto-Trader, Demo mode: the hourly trend of gold turned "
                f"{turned}, so the rule closes the {'buy' if long else 'short'} it opened. Its "
                "stop-loss stays on until the broker has closed the position."
            ),
            "plain_summary": (
                f"demo: {'sell' if long else 'buy back'} {qty.normalize():f} ounce of gold: "
                + (why if why else f"the hourly trend turned {turned}")
                + "."
            ),
            "evidence": _evidence(reading, price, price),
            "counterarguments": [
                f"The move may reverse soon after the {'sale' if long else 'purchase'}."
            ],
            "red_team": (
                f"Exiting on a trend turn can close near a short-term {'low' if long else 'high'}."
            ),
            "scenarios": [
                {
                    "name": "Close",
                    "description": "Closed at the broker's price, the stop removed with it.",
                }
            ],
            "invalidation": ["Not applicable to an exit"],
            "entry_conditions": (
                f"Limit sell at or above {limit} (the bid − 0.1 %), now or never"
                if long
                else f"Limit buy at or below {limit} (the ask + 0.1 %), now or never"
            ),
            "closes": closes,
        }
    )


async def fast_path_problem(
    conn: AsyncConnection, now: datetime, version: int, bridge: str = sim.BRIDGE
) -> str | None:
    """Why an order could not leave for HFM within a second now (S87), in the owner's words;
    None when the fast path is up: bridge 8, its fast lane heard from within ``FAST_UP``, and
    the round trip it measures no longer than ``FAST_RTT_MS``."""
    if version < FAST_VERSION:
        return (
            f"the bridge on the Windows computer must be version {FAST_VERSION} (the fast "
            f"path); it is version {version}"
        )
    row = (
        await conn.execute(
            select(bridge_fast.c.received_at, bridge_fast.c.info).where(
                bridge_fast.c.bridge == bridge
            )
        )
    ).first()
    if row is None:
        return "the bridge's fast path has not connected yet"
    age = now - row.received_at
    if age > FAST_UP:
        return f"the bridge's fast path was last heard {age.total_seconds():.1f} s ago"
    rtt = (row.info or {}).get("rtt_ms")
    if isinstance(rtt, int) and rtt > FAST_RTT_MS:
        return f"the way to the bridge is slow (a round trip of {rtt} ms)"
    return None


async def _bridge_version(conn: AsyncConnection, bridge: str = sim.BRIDGE) -> int:
    snap = await conn.scalar(select(bridge_state.c.snapshot).where(bridge_state.c.bridge == bridge))
    return bridge_version(snap or {})
