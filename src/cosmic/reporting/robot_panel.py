"""The robot cockpit on the home page (S82, the P0 demo directive's admin dashboard): for each
running HFM demo robot, in one place:
- the account type (DEMO, unmistakably), the broker and MT5 connection, balance and equity;
- the robot's status;
- today's and the session's net result, the profit goal's progress and the daily loss limit's;
- its open trades, their stop-loss and take-profit, the floating result and the total money they
  can still lose at their stops;
- today's trades, the win rate and profit factor;
- the AI's connection, model and last inference;
- with START DEMO, PAUSE, RESUME and EMERGENCY STOP beside it;
- since S85 (the owner's "one clear screen"): the market's direction and the model's measured
  probability, the robot's last decision, the approval waiting for its next trade and what
  such a trade can lose and win, the day's remaining risk budget, and predicted against
  happened over every scored prediction.

Read-only: every figure comes from the records the robots, the bridge and the AI keep."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.money import ZERO
from cosmic.db.schema_ai import ai_model_approvals
from cosmic.db.schema_execution import order_events, orders, trade_intents
from cosmic.db.schema_gold import ai_gold_opinions, gold_hfm_decisions
from cosmic.db.schema_market import instruments
from cosmic.db.schema_trading import accounts, bridge_fast, bridge_state
from cosmic.gold import (
    controls,
    hfm_demo,
    learning,
    loss_lock,
    predictions,
    probability,
    robot_setup,
    sim,
)
from cosmic.gold.home import of as home_of
from cosmic.market import data as md
from cosmic.market import hfm_candles
from cosmic.reporting import gold_training
from cosmic.trading import mandates, news, venue_balance
from cosmic.trading.accounts import get_account
from cosmic.trading.brokers.mt5_bridge import BY_ADAPTER, bridge_version
from cosmic.trading.context_builder import loss_history
from cosmic.trading.policy import HUNDRED_AMOUNT, RiskPolicyParams, active_policy, hundred_limits

FRESH = timedelta(seconds=60)
AI_FRESH = timedelta(minutes=15)
ACCURACY_DAYS = timedelta(days=30)  # predicted against happened: over this long


@dataclass(frozen=True)
class OpenTrade:
    side: str
    ounces: Decimal
    entry: Decimal | None
    stop: Decimal | None
    take_profit: Decimal | None
    floating: Decimal | None
    at_risk: Decimal | None  # what it can still lose at its stop (≥ 0)


@dataclass
class Robot:
    mandate: mandates.Mandate
    account_alias: str
    demo: bool
    broker_ok: bool
    mt5_ok: bool
    balance: Decimal | None
    equity: Decimal | None
    rules: controls.Controls | None
    outcome: controls.Results | None
    open: list[OpenTrade] = field(default_factory=list)
    trades_today: int = 0
    ticket: Any | None = None  # the owner's approval waiting for its next trade (S85)
    last_decision: Any | None = None
    learning: learning.Card | None = None  # S124: a demo in learning mode, its card
    still: str | None = None  # S141e: its money is too small for its smallest trade
    locked: str | None = None  # its account's lock after losing trades in a row (R08), in words

    @property
    def own_day(self) -> bool:
        """The robots' own day (the owner's decisions of 2026-12-14): no daily cap, the daily
        loss limit its only daily stop, losses in a row never a stop."""
        return self.mandate.own_day

    broker: str = "Exness"  # S139: its own broker's name, as the owner reads it

    @property
    def m1(self) -> bool:
        """The 1-minute rule (S85): its trades open by the probability rules or an approval."""
        return self.mandate.strategy_key == mandates.GOLD_M1

    @property
    def budget(self) -> Decimal:
        """What today may still lose before the day's limit."""
        lost = max(-self.outcome.today, ZERO) if self.outcome is not None else ZERO
        return max(self.mandate.day_limit - lost, ZERO)

    @property
    def status(self) -> str:
        return self.rules.status if self.rules is not None else "RUNNING"

    @property
    def name(self) -> str:
        """The robot as the owner knows it, "Robot B (Exness demo 1)" (S141a: the cockpit named
        only its account, and the owner could not find Robot B's PAUSE, 2026-12-10)."""
        return controls.robot_name(self.mandate.strategy_key)

    @property
    def short_name(self) -> str:
        """The robot's name on a button: Robot B."""
        return self.name.split(" (", 1)[0]

    @property
    def card(self) -> str:
        """The anchor of its own card on My Gold Auto-Trader, by its account (Qodo's review of
        PR #9), where its RESUME is."""
        return robot_setup.card_of(self.account_alias)

    @property
    def at_risk(self) -> Decimal:
        return sum((t.at_risk or ZERO for t in self.open), ZERO)

    @property
    def goal(self) -> tuple[str, Decimal, Decimal] | None:
        """The nearest configured goal: (which, target, value now)."""
        c, r = self.rules, self.outcome
        if c is None or r is None:
            return None
        extra = r.floating if c.measure == controls.WITH_FLOATING else ZERO
        for label, target, value in (
            ("daily", c.daily_target, r.today),
            ("session", c.session_target, r.session),
            ("long-term", c.long_target, r.total),
        ):
            if target is not None:
                return label, target, value + extra
        return None

    @property
    def loss_used(self) -> Decimal:
        """How much of today's loss limit is used, in %."""
        if self.outcome is None or not self.mandate.day_limit:
            return ZERO
        lost = max(-self.outcome.today, ZERO)
        return (lost / self.mandate.day_limit * 100).quantize(Decimal("0.1"))


@dataclass(frozen=True)
class Speed:
    """The owner's rule (2026-11-12, S87): an order leaves for HFM within a second of its
    prediction, or not at all. What the path is like now, and what the last order measured."""

    limit_ms: int
    problem: str | None  # why an order could not leave within the second now; None: it can
    round_trip_ms: int | None  # the server to the bridge and back, as the bridge measures it
    direct: bool = False  # on the direct home-network link (S91), not the internet path
    last_ms: int | None = None  # the last order: from its prediction until MT5 was asked
    last_answer_ms: int | None = None  # and how long HFM then took to answer
    last_at: datetime | None = None


async def _speed(conn: AsyncConnection, now: datetime, bridge: str = sim.BRIDGE) -> Speed:
    """``bridge``: the 1-minute robot's own terminal (S125: Robot B's Exness demo, terminal 1)."""
    snap = await conn.scalar(select(bridge_state.c.snapshot).where(bridge_state.c.bridge == bridge))
    problem = await hfm_demo.fast_path_problem(conn, now, bridge_version(snap or {}), bridge)
    info = await conn.scalar(select(bridge_fast.c.info).where(bridge_fast.c.bridge == bridge))
    rtt = (info or {}).get("rtt_ms")
    direct = (info or {}).get("path") == "direct"
    last = (
        await conn.execute(
            select(order_events.c.detail, order_events.c.occurred_at)
            .join(orders, orders.c.id == order_events.c.order_id)
            .join(accounts, accounts.c.id == orders.c.account_id)
            .where(
                orders.c.purpose == "ENTRY",
                order_events.c.detail.has_key("speed_total_ms"),
                # this cockpit is not Robots C's and D's (S151e): their orders have their cards
                accounts.c.broker_adapter.notin_(list(mandates.ROBOT_CD_BY_ADAPTER)),
            )
            .order_by(desc(order_events.c.occurred_at))
            .limit(1)
        )
    ).first()
    limit = int(hfm_demo.SEND_WITHIN.total_seconds() * 1000)
    if last is None:
        return Speed(limit, problem, rtt if isinstance(rtt, int) else None, direct)
    answer = last.detail.get("speed_hfm_answer_ms")
    return Speed(
        limit,
        problem,
        rtt if isinstance(rtt, int) else None,
        direct,
        int(last.detail["speed_total_ms"]),
        int(answer) if answer is not None else None,
        last.occurred_at,
    )


async def _gaps(conn: AsyncConnection) -> list[venue_balance.Gap]:
    """HFM demo accounts whose latest check failed on their money alone (S99)."""
    out = []
    for row in await conn.execute(
        select(accounts.c.id).where(
            accounts.c.broker_adapter.in_(sorted(BY_ADAPTER)),
            accounts.c.kind == "SANDBOX",
            accounts.c.status == "ACTIVE",
        )
    ):
        found = await venue_balance.gap(conn, await get_account(conn, account_id=row.id))
        if found is not None:
            out.append(found)
    return out


@dataclass(frozen=True)
class Side:
    """One direction of the next 1-minute trade, as the model measures it now (S97: the owner,
    2026-11-17, "I need the prediction for buy and sell"): its probability that the take-profit
    comes first, what the owner's rules make of it, its prices at HFM from the prediction's
    price, and what one ounce wins or loses on average at that probability."""

    side: str  # BUY or SELL
    chance: Decimal  # that its take-profit comes before its stop-loss
    rule: str  # AUTO, ASK or REJECT (the owner's bands)
    economics: probability.Economics
    levels: probability.Levels | None  # None: no price stored with the prediction, or no tick
    with_trend: bool  # the 5- and 15-minute trends both point this way


async def _sides(conn: AsyncConnection, pred: Any) -> list[Side]:
    """BUY and SELL of the newest prediction; none without an estimate."""
    if pred is None or pred.p_buy is None or pred.p_sell is None:
        return []
    tick = await conn.scalar(
        select(instruments.c.tick_size).where(instruments.c.canonical_key == hfm_candles.INSTRUMENT)
    )
    trends = ((pred.features or {}).get("m15"), (pred.features or {}).get("m5"))
    out = []
    for side, p, trend in (
        (probability.BUY, pred.p_buy, ("UP", "UP")),
        (probability.SELL, pred.p_sell, ("DOWN", "DOWN")),
    ):
        found = (
            probability.levels(probability.MODEL, side, pred.bid, pred.ask, tick)
            if pred.bid is not None and pred.ask is not None and tick
            else None
        )
        out.append(
            Side(
                side,
                p,
                probability.band(p),
                probability.economics(probability.MODEL, Decimal(1), ZERO, p),
                found if isinstance(found, probability.Levels) else None,
                trends == trend,
            )
        )
    return out


@dataclass(frozen=True)
class Limits:
    """R08's account-wide limits where they stop the owner's 100 USD robot before the owner's own
    rules (S100), and what the owner chose instead."""

    alias: str
    amount: Decimal  # the robot's money
    drawdown_pct: Decimal  # the policy's now
    loss_streak: int
    losses_in_row: int  # the account's losing trades in a row now
    raise_to: dict[str, Decimal | int]

    @property
    def drawdown_amount(self) -> Decimal:
        return self.amount * self.drawdown_pct / 100


async def _limits(
    conn: AsyncConnection, robots: list[Robot], policy: RiskPolicyParams
) -> Limits | None:
    raise_to = hundred_limits(policy)
    small = [
        (r, r.mandate.capital)
        for r in robots
        if r.mandate.capital is not None and r.mandate.capital <= HUNDRED_AMOUNT
    ]
    if not raise_to or not small:
        return None
    r, amount = small[0]
    _, streak = await loss_history(conn, r.mandate.account_id)
    return Limits(
        r.account_alias,
        amount,
        policy.max_drawdown_pct,
        policy.max_loss_streak,
        streak,
        raise_to,
    )


@dataclass
class Panel:
    robots: list[Robot]
    win_rate: Decimal | None
    profit_factor: Decimal | None
    closed: int
    ai_model: str | None
    ai_last: Any | None
    ai_fresh: bool
    # The 1-minute model (S85): its latest prediction, what one ounce can lose and win at the
    # better direction's probability, and predicted against happened so far.
    model: probability.Model = field(default_factory=lambda: probability.MODEL)
    prediction: Any | None = None
    direction: str | None = None  # UP or DOWN when the 5- and 15-minute trends agree
    best: tuple[str, Decimal] | None = None  # the trade in that direction, and its probability
    economics: probability.Economics | None = None
    sides: list[Side] = field(default_factory=list)  # BUY and SELL now (S97)
    accuracy: predictions.Accuracy | None = None
    ask_at: Decimal = probability.ASK_AT
    auto_at: Decimal = probability.AUTO_AT
    speed: Speed | None = None  # S87: the order path's speed (the 1-minute rule's own rule)
    # S99: HFM demo accounts whose balance HFM changed outside the system, for the owner to accept
    gaps: list[venue_balance.Gap] = field(default_factory=list)
    # GC-3: of those, by alias, the robot whose START takes the whole balance over (its name, its
    # card's anchor): accepting it first would only cost the owner a second code
    started_by: dict[str, tuple[str, str]] = field(default_factory=dict)
    margin: Decimal | None = None  # the leverage HFM's gold may be held at on a demo account
    limits: Limits | None = None  # S100: R08's limits that stop the 100 USD robot first
    loss_lock: int = 0  # R08: an account takes no new trade after this many losses in a row
    # S129: the closed demo trades of each account apart (a robot's HFM demo and its Exness demo)
    by_account: dict[str, dict[str, Any]] = field(default_factory=dict)
    # S141d: the owner's news guard: the window it is in now, or the next one
    news_now: str | None = None
    news_next: str | None = None
    news_rule: str = news.RULE
    # S151e: the robots with a run that this cockpit does not show (their name, their card's
    # anchor): Robots A, C and D, and since GC-3 Robot B with Gold's Clock. Its tiles are the
    # 1-minute rule's; it only points to their cards
    others: list[tuple[str, str]] = field(default_factory=list)

    @property
    def one_minute(self) -> bool:
        """Whether Robot B's 1-minute rule can still trade (GC-3): closed, its model says nothing
        of any robot, and only its record stays."""
        return mandates.GOLD_M1 not in mandates.ENDED_RULES


async def open_trades(
    conn: AsyncConnection, held: list[tuple[uuid.UUID, Decimal]], bid: Decimal, ask: Decimal
) -> list[OpenTrade]:
    out = []
    for intent_id, qty in held:
        entry = (
            await conn.execute(
                select(orders.c.avg_fill_price, orders.c.side).where(
                    orders.c.intent_id == intent_id, orders.c.purpose == "ENTRY"
                )
            )
        ).first()
        stop = await conn.scalar(
            select(orders.c.stop_price)
            .where(
                orders.c.intent_id == intent_id,
                orders.c.purpose == "STOP_LOSS",
                orders.c.status.in_(["ACKNOWLEDGED", "SUBMITTED", "PARTIALLY_FILLED"]),
            )
            .order_by(desc(orders.c.created_at))
            .limit(1)
        )
        plan = await conn.scalar(
            select(trade_intents.c.management_plan).where(trade_intents.c.id == intent_id)
        )
        target = (plan or {}).get("take_profit_price")
        side = entry.side if entry is not None else "BUY"
        fill = entry.avg_fill_price if entry is not None else None
        floating = at_risk = None
        if fill is not None and bid and ask:
            floating = (bid - fill) * qty if side == "BUY" else (fill - ask) * qty
        if fill is not None and stop is not None:
            at_risk = max((fill - stop) * qty if side == "BUY" else (stop - fill) * qty, ZERO)
        out.append(
            OpenTrade(
                side,
                qty,
                fill,
                stop,
                None if target is None else Decimal(str(target)),
                floating,
                at_risk,
            )
        )
    return out


async def _started_by(
    conn: AsyncConnection, now: datetime, gaps: list[venue_balance.Gap]
) -> dict[str, tuple[str, str]]:
    """The robots of the demos in ``gaps`` whose next step is their START, which manages all its
    money: no run of theirs is going there, or it was stopped for good."""
    changed, out = {g.alias for g in gaps}, {}
    for spec in robot_setup.robots():
        if spec.profile is None or spec.alias not in changed:
            continue
        rules = [await controls.get(conn, m.id) for m in await robot_setup.running(conn, now, spec)]
        if all(r is not None and r.status == controls.LOSS_LIMIT for r in rules):
            out[spec.alias] = (spec.name, robot_setup.card_of(spec.alias))
    return out


async def _others(conn: AsyncConnection, now: datetime) -> list[tuple[str, str]]:
    return [
        (spec.name, robot_setup.card_of(spec.alias) if spec.profile is not None else "test-h")
        for spec in robot_setup.robots()
        if spec.rule not in mandates.GOLD_HFM_RULES and await robot_setup.running(conn, now, spec)
    ]


async def build(conn: AsyncConnection, now: datetime) -> Panel:
    robots = []
    last = await sim.last_price(conn)
    speed_bridge = sim.BRIDGE
    for m in await hfm_demo.gold_mandates(conn, now):
        account = await get_account(conn, account_id=m.account_id)
        home = home_of(account)  # S125: its own broker's gold, at its own terminal's price
        inst = await md.instrument_by_key(conn, home.gold)
        own = await sim.price_now(conn, now, bridge=home.prices, symbol=home.symbol) or last
        bid, ask = (own.bid, own.ask) if own is not None else (ZERO, ZERO)
        if m.strategy_key == mandates.GOLD_M1:
            speed_bridge = home.own
        bridge = BY_ADAPTER.get(account.broker_adapter or "")
        row = (
            (
                await conn.execute(
                    select(bridge_state.c.received_at, bridge_state.c.snapshot).where(
                        bridge_state.c.bridge == bridge.name
                    )
                )
            ).first()
            if bridge is not None
            else None
        )
        snap = (row.snapshot or {}) if row is not None else {}
        acct = snap.get("account") or {}
        terminal = snap.get("terminal") or {}
        held = await hfm_demo._held_entries(conn, account, inst.id, {str(m.id)})
        ctl = await controls.get(conn, m.id)
        res = await controls.results(conn, m, ctl, now, held, bid, ask) if ctl else None
        trades_today = await conn.scalar(
            select(func.count())
            .select_from(trade_intents)
            .where(
                trade_intents.c.account_id == account.id,
                trade_intents.c.effect.in_(["OPEN", "INCREASE"]),
                trade_intents.c.status.in_(["EXECUTING", "EXECUTED"]),
                trade_intents.c.created_at >= mandates.day_start(now),
                trade_intents.c.details["mandate_id"].astext == str(m.id),
            )
        )
        lock = await loss_lock.of(conn, account.id)
        robots.append(
            Robot(
                mandate=m,
                account_alias=account.alias,
                broker=home.broker,
                demo=acct.get("trade_mode") == "DEMO" and account.kind == "SANDBOX",
                broker_ok=row is not None and now - row.received_at <= FRESH,
                mt5_ok=bool(terminal.get("connected")) and bool(terminal.get("trade_allowed")),
                balance=Decimal(str(acct["balance"])) if acct.get("balance") is not None else None,
                equity=Decimal(str(acct["equity"])) if acct.get("equity") is not None else None,
                rules=ctl,
                outcome=res,
                open=await open_trades(conn, held, bid, ask),
                trades_today=int(trades_today or 0),
                ticket=await predictions.waiting(conn, m.id, now, expire=False),
                learning=await learning.card(conn, m) if learning.on(account) else None,
                still=await hfm_demo.stands_still(conn, m, account, now),
                locked=None if lock is None else lock.words,
                last_decision=(
                    await conn.execute(
                        select(gold_hfm_decisions)
                        .where(gold_hfm_decisions.c.mandate_id == m.id)
                        .order_by(desc(gold_hfm_decisions.c.bar))
                        .limit(1)
                    )
                ).first(),
            )
        )
    report = gold_training.report(await gold_training.trades(conn), [])
    model = await conn.scalar(
        select(ai_model_approvals.c.model_id)
        .where(ai_model_approvals.c.revoked_at.is_(None))
        .order_by(desc(ai_model_approvals.c.approved_at))
        .limit(1)
    )
    ai_last = (
        await conn.execute(select(ai_gold_opinions).order_by(desc(ai_gold_opinions.c.at)).limit(1))
    ).first()
    pred = await predictions.latest(conn)
    best, direction = None, None
    if pred is not None and pred.p_buy is not None and pred.p_sell is not None:
        trends = ((pred.features or {}).get("m15"), (pred.features or {}).get("m5"))
        if trends == ("UP", "UP"):
            direction, best = "UP", (probability.BUY, pred.p_buy)
        elif trends == ("DOWN", "DOWN"):
            direction, best = "DOWN", (probability.SELL, pred.p_sell)
        else:  # no agreed trend: the direction the model rates higher, which is no setup
            direction = "NO CLEAR TREND"
            best = (
                (probability.BUY, pred.p_buy)
                if pred.p_buy >= pred.p_sell
                else (probability.SELL, pred.p_sell)
            )
    _, policy = await active_policy(conn)
    in_window = news.window_at(now)
    upcoming = news.next_window(now)
    gaps = await _gaps(conn)
    return Panel(
        robots,
        report.win_rate,
        report.profit_factor,
        report.count,
        model,
        ai_last,
        ai_last is not None and now - ai_last.at <= AI_FRESH,
        prediction=pred,
        direction=direction,
        best=best,
        economics=probability.economics(probability.MODEL, Decimal(1), ZERO, best[1])
        if best is not None
        else None,
        sides=await _sides(conn, pred),
        accuracy=await predictions.accuracy(conn, since=now - ACCURACY_DAYS),
        speed=await _speed(conn, now, speed_bridge),
        gaps=gaps,
        started_by=await _started_by(conn, now, gaps),
        margin=policy.margin_for("EXNESS", "CFD", "SANDBOX"),  # S139: the robots' broker
        limits=await _limits(conn, robots, policy),
        loss_lock=policy.max_loss_streak,
        by_account=report.by_account,
        news_now=in_window.words if in_window is not None else news.wait_reason(now),
        news_next=upcoming.words if upcoming is not None else None,
        others=await _others(conn, now),
    )
