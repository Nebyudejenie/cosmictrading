"""My Gold Auto-Trader, as data (S62, S63): the account, its money, the reading of gold now, its
open and closed trades, its recent decisions, its honest status, and everything the system
calculates from the owner's amount. SIMULATED throughout."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.errors import ConflictError, NotFoundError
from cosmic.core.logs import get_logger
from cosmic.core.money import ZERO
from cosmic.db.schema_execution import trade_intents
from cosmic.db.schema_gold import gold_hfm_decisions, gold_sim_accounts, gold_sim_decisions
from cosmic.db.schema_trading import accounts, bridge_state
from cosmic.gold import (
    analysis,
    controls,
    daily,
    golds_clock_view,
    hfm_costs,
    hfm_demo,
    hfm_selftest,
    learning,
    loss_lock,
    probability,
    robot_setup,
    sim,
    trend_buy,
    trend_cd,
    trend_cd_start,
    trend_sim,
    trend_test,
)
from cosmic.gold.home import of as home_of
from cosmic.market import data as md
from cosmic.trading import flags, mandates, venue_balance
from cosmic.trading.accounts import get_account
from cosmic.trading.brokers.mt5_bridge import ADAPTER_2, BRIDGE_2
from cosmic.trading.policy import active_policy

log = get_logger(__name__)

# Statuses, in the owner's words (the directive of 2026-11-04).
READY, RUNNING, WAITING = "READY", "RUNNING", "WAITING"
ATTENTION, PAUSED, STOPPED = "NEEDS ATTENTION", "PAUSED", "STOPPED"
DECIDES_EVERY = timedelta(minutes=3)  # longer without a decision, with the market open: say so
HFM_SMALLEST = Decimal(1)  # ounces: HFM's smallest gold trade, 0.01 lot of 100 ounces
CENT = Decimal("0.01")


@dataclass(frozen=True)
class Calc:
    """What the system works out from the owner's amount and settings, at HFM's price now."""

    risk_per_trade: Decimal
    daily_loss: Decimal
    at_risk_at_once: Decimal
    stop_distance: Decimal | None  # an ounce, from the hourly volatility now
    size: sim.Size | None  # a trade now, or why it waits
    target_distance: Decimal | None
    spread: Decimal | None
    swap_buy: Decimal | None  # an ounce a night
    swap_sell: Decimal | None
    hfm_risk: Decimal | None  # HFM's smallest trade (1 ounce) at the stop
    hfm_from: Decimal | None  # the amount from which HFM's smallest trade fits the risk


def calculate(
    s: sim.Settings, st: sim.State, reading: analysis.Reading, price: sim.Price | None
) -> Calc:
    stop = reading.stop_distance
    # HFM's 1 ounce by the 1-minute rule (S85): its fixed stop and slippage allowance
    hfm_unit: Decimal | None = probability.MODEL.risk
    sized = None
    if stop is not None and price is not None:  # as the robot sizes it, costs included (S77)
        sized = sim.size(s, st, stop, price.ask, price.leverage, sim.costs(price.spread))
    return Calc(
        risk_per_trade=(s.amount * s.risk_pct / 100).quantize(CENT, ROUND_DOWN),
        daily_loss=s.daily_loss,
        at_risk_at_once=(s.amount * s.max_open_risk_pct / 100).quantize(CENT, ROUND_DOWN),
        stop_distance=stop,
        size=sized,
        target_distance=(sized.per_ounce if sized is not None else stop) * s.take_profit_r
        if stop is not None and s.take_profit_r is not None
        else None,
        spread=price.spread if price else None,
        swap_buy=sim.swap_per_ounce(price.swap_terms, "BUY", price.bid) if price else None,
        swap_sell=sim.swap_per_ounce(price.swap_terms, "SELL", price.ask) if price else None,
        hfm_risk=(HFM_SMALLEST * hfm_unit).quantize(CENT) if hfm_unit is not None else None,
        hfm_from=(HFM_SMALLEST * hfm_unit * 100 / s.risk_pct).quantize(CENT, ROUND_CEILING)
        if hfm_unit is not None
        else None,
    )


async def start_view(
    conn: AsyncConnection, reading: analysis.Reading, price: sim.Price | None
) -> tuple[analysis.Reading, sim.Price | None]:
    """What START sizes HFM's smallest trade with: the reading and price now, or, while the
    market is closed (the weekend), HFM's last price and the last hourly stop distance. Too
    small an amount is then refused with the reason on a Saturday as on a weekday (S72: a
    START with 100 went through while gold was closed). An estimate only: nothing trades on it."""
    if price is not None and reading.stop_distance is not None:
        return reading, price
    return (
        replace(reading, stop_distance=analysis.last_stop(reading)),
        price or await sim.last_price(conn),
    )


@dataclass(frozen=True)
class HfmPreview:
    """A trade now on the HFM demo, by HFM's rules (whole ounces, the fee both ways)."""

    ounces: Decimal
    why: str | None
    entry: Decimal | None = None
    stop: Decimal | None = None
    target: Decimal | None = None
    fee_bps: Decimal | None = None
    fee_source: str = ""
    costs: hfm_costs.HfmCosts | None = None


async def hfm_preview(
    conn: AsyncConnection, s: sim.Settings, reading: analysis.Reading, price: sim.Price | None
) -> HfmPreview:
    costs = await hfm_costs.measure(conn)
    _, policy = await active_policy(conn)
    fee, source = hfm_costs.fee_bps(policy, costs)
    if price is None:
        return HfmPreview(ZERO, "no current price", fee_bps=fee, fee_source=source, costs=costs)
    inst = await md.instrument_by_key(conn, hfm_demo.GOLD)
    tick = inst.tick_size or CENT
    # The 1-minute rule's one shape (S85): entered within 0.10 of the price, the stop-loss 1.90
    # and the take-profit 4.00 an ounce from it. Sized whatever the spread is now, so an amount
    # too small for HFM's 1 ounce is said at START.
    model = probability.MODEL
    entry = hfm_demo._tick(price.ask + model.slippage, tick, ROUND_CEILING)
    stop = hfm_demo._tick(price.ask - model.stop, tick)
    max_loss = (s.amount * s.risk_pct / 100).quantize(CENT, ROUND_DOWN)
    qty, why = hfm_demo.size(
        max_loss,
        s.risk_pct,
        s.amount,
        entry,
        stop,
        fee,
        inst.lot_size or Decimal(1),
    )
    target = hfm_demo._tick(price.ask + model.target, tick)
    return HfmPreview(qty, why, entry, stop, target, fee, source, costs)


@dataclass
class HfmTrader:
    """My Gold Auto-Trader in HFM Demo mode: its mandate, its recent decisions, and its status."""

    mandate: Any
    decisions: list[Any]
    held: int
    waiting: Any | None  # a proposal of its own waiting for the owner's approval
    status: tuple[str, str]
    selftest: Any | None = None  # the latest self-test run (S67)
    rules: controls.Controls | None = None  # the owner's rules and goals (S79)
    outcome: controls.Results | None = None


async def hfm_trader(conn: AsyncConnection, now: datetime, feed: str) -> HfmTrader | None:
    found = await hfm_demo.gold_mandates(conn, now)
    if not found:
        return None
    m = found[0]
    decisions = list(
        await conn.execute(
            select(gold_hfm_decisions)
            .where(gold_hfm_decisions.c.mandate_id == m.id)
            .order_by(desc(gold_hfm_decisions.c.bar))
            .limit(30)
        )
    )
    account = await get_account(conn, account_id=m.account_id)
    inst = await md.instrument_by_key(conn, hfm_demo.GOLD)
    held_entries = await hfm_demo._held_entries(conn, account, inst.id, {str(m.id)})
    held = len(held_entries)
    ctl = await controls.get(conn, m.id)
    res = None
    if ctl is not None:
        last = await sim.last_price(conn)
        res = await controls.results(
            conn,
            m,
            ctl,
            now,
            held_entries,
            last.bid if last else ZERO,
            last.ask if last else ZERO,
        )
    waiting = (
        await conn.execute(
            select(trade_intents.c.id, trade_intents.c.trade_code)
            .where(
                trade_intents.c.account_id == account.id,
                trade_intents.c.status == "PROPOSED",
                trade_intents.c.details["mandate_id"].astext == str(m.id),
            )
            .limit(1)
        )
    ).first()
    no_price = sim.FEED_WORDS.get(feed)
    last = decisions[0].at if decisions else None
    since = m.granted_at if last is None else max(last, m.granted_at)
    if waiting is not None:
        status = (ATTENTION, f"{waiting.trade_code} waits for your approval in Approvals")
    elif feed in (sim.BRIDGE_SILENT, sim.NOT_DEMO, sim.NO_PRICE):
        status = (ATTENTION, f"{no_price}: no new trade; the broker holds the stops of open ones")
    elif feed == sim.FEED_OK and now - since > DECIDES_EVERY:
        status = (ATTENTION, "no decision for over 3 minutes while the broker's market is open")
    elif held:
        status = (
            RUNNING,
            f"{held} trade(s) open at the broker, each with its stop-loss held by the broker",
        )
    elif feed == sim.MARKET_CLOSED:
        status = (WAITING, "the gold market is closed; it decides again when it reopens")
    else:
        why = decisions[0].reasons[-1] if decisions and decisions[0].reasons else ""
        status = (WAITING, f"waiting for an opportunity{': ' + why if why else ''}")
    run = await hfm_selftest.latest(conn)
    if run is not None and run.finished_at is None:
        trade = {"BUY": run.buy_intent, "SELL": run.sell_intent}.get(run.phase)
        status = (
            (
                WAITING,
                "the self-test waits for the gold market to open, then runs by itself: one "
                "buy, then one short, each closed by itself; nothing more to press",
            )
            if feed == sim.MARKET_CLOSED and run.phase in ("BUY", "SELL") and trade is None
            else (
                RUNNING,
                "the self-test is running: one buy, then one short, each closed by itself",
            )
        )
    if ctl is not None and ctl.status != controls.RUNNING:
        status = (
            ATTENTION if ctl.status == controls.LOSS_LIMIT else WAITING,
            f"{ctl.status.replace('_', ' ').lower()}: {ctl.status_reason}; it trades again only "
            "when you resume it",
        )
    return HfmTrader(m, decisions, held, waiting, status, run, ctl, res)


DAILY_AMOUNT = Decimal(2000)  # the owner's choice of 2026-11-10, offered at START
BRIDGE_FRESH = timedelta(seconds=60)


@dataclass
class DailyTrader:
    """The daily gold robot on the second HFM demo account (S75): its account, mandate, the
    rule's levels now, what 1 ounce would risk, its decisions and its status."""

    account: Any | None  # the second HFM demo account, once open
    mandate: Any | None
    reading: daily.DailyReading
    decisions: list[Any]
    held: int
    status: tuple[str, str]
    one_ounce: Decimal | None  # the loss of 1 ounce at the stop now, fees included
    suggested_risk: Decimal | None  # the smallest whole % of DAILY_AMOUNT that carries it


async def daily_trader(conn: AsyncConnection, now: datetime) -> DailyTrader:
    reading = await daily.reading_now(conn, now)
    acct = (
        await conn.execute(
            select(accounts.c.id).where(
                accounts.c.broker_adapter == ADAPTER_2,
                accounts.c.kind == "SANDBOX",
                accounts.c.status == "ACTIVE",
            )
        )
    ).first()
    account = None if acct is None else await get_account(conn, account_id=acct.id)
    found = await daily.daily_mandates(conn, now)
    m = found[0] if found else None
    decisions: list[Any] = []
    held = 0
    if m is not None and account is not None:
        decisions = list(
            await conn.execute(
                select(gold_hfm_decisions)
                .where(gold_hfm_decisions.c.mandate_id == m.id)
                .order_by(desc(gold_hfm_decisions.c.bar))
                .limit(20)
            )
        )
        inst = await md.instrument_by_key(conn, hfm_demo.GOLD)
        held = len(await hfm_demo._held_entries(conn, account, inst.id, {str(m.id)}))
    one_ounce = suggested = None
    if reading.stop_distance is not None and reading.close is not None:
        try:
            _, policy = await active_policy(conn)
        except ConflictError:  # no readable risk policy: the card still shows, without its cost
            pass
        else:
            fee = 2 * reading.close * policy.fee_bps_for("HFM") / 10_000
            one_ounce = (reading.stop_distance + fee).quantize(CENT, ROUND_CEILING)
            suggested = min(
                max((one_ounce * 100 / DAILY_AMOUNT).to_integral_value(ROUND_CEILING), Decimal(1)),
                mandates.GOLD_DAILY_MAX_RISK,
            )
    seen = await conn.scalar(
        select(bridge_state.c.received_at).where(bridge_state.c.bridge == BRIDGE_2)
    )
    if account is None:
        status = (
            WAITING,
            "the second demo account is not open yet: it opens once its MT5 on the Windows "
            "computer is signed in and its check has passed",
        )
    elif m is None:
        status = (READY, "the second demo account is open; START it below with your code")
    elif seen is None or now - seen > BRIDGE_FRESH:
        status = (
            ATTENTION,
            "the second bridge is not reporting: no new trade; the broker holds the stop of an "
            "open one",
        )
    elif held:
        status = (RUNNING, f"{held} trade open at the broker, its stop-loss held by the broker")
    else:
        status = (
            WAITING,
            "waiting for a day to close beyond its 55-day high or low; it decides once a day, "
            "when gold reopens after its daily close (around 01:00–02:00 at night in "
            "Addis Ababa)",
        )
    return DailyTrader(account, m, reading, decisions, held, status, one_ounce, suggested)


@dataclass
class TestTrader:
    """Robot A on the second HFM demo account (S98, the TEST robot; S110 real orders at 1 oz):
    its account, mandate, the rule's reading now (both sides), the account's smallest step and
    what it would risk now, its decisions and its status."""

    account: Any | None
    mandate: Any | None
    reading: trend_buy.Reading
    decisions: list[Any]
    held: int
    status: tuple[str, str]
    step: Decimal | None  # the account's smallest gold trade, in ounces (from its own terminal)
    risk_now: Decimal | None = None  # that trade's loss at the rule's stop now, its allowance in
    setup: robot_setup.Setup | None = None  # its demo's setup by itself (S111)
    learning: learning.Card | None = None  # S124: its learning card on the demo
    broker: str = "HFM"  # S125: its own demo's broker
    # S138: its demo's balance at the broker and the part the system manages; ``offer``: START
    # may begin a learning run on all of it (the owner's decision of 2026-12-06)
    money: Decimal | None = None
    managed: Decimal | None = None
    offer: bool = False
    # S139a: on a learning run, its demo account's own stop in the risk policy (% below its
    # best) and whether it still waits for the owner's code to become the run's own 30 %
    account_stop: Decimal | None = None
    limits_due: bool = False

    @property
    def learning_run(self) -> bool:
        return self.mandate is not None and trend_test.is_learning(self.mandate)

    @property
    def stop_pct(self) -> Decimal:
        """A learning run stops for good this far below its best since START (S139a)."""
        return trend_test.LEARNING_TOTAL_PCT

    @property
    def day_limit(self) -> Decimal:
        """The most a day may lose, its rule's own (the owner, 2026-12-14): said at its START."""
        return mandates.RULE_DAILY_LOSS_LIMIT[mandates.GOLD_TREND_BUY]


async def test_trader(conn: AsyncConnection, now: datetime) -> TestTrader:
    """Robot A on its own demo (S125: its Exness demo on terminal 2, ``robot_setup.robot_a``)."""
    spec = robot_setup.robot_a()
    reading = await trend_test.reading_now(conn, now, sell=True)
    acct_id = await robot_setup.own_account(conn, spec)
    account = None if acct_id is None else await get_account(conn, account_id=acct_id)
    found = await robot_setup.running(conn, now, spec)
    m = found[0] if found else None
    decisions: list[Any] = []
    held = 0
    step = None
    home = home_of(account) if account is not None else None
    if account is not None and home is not None:
        step = trend_test.ounce_step(await hfm_selftest._report(conn, account.id), home.symbol)
    risk_now = None
    if step is not None and reading.atr is not None:
        risk_now = (
            step * (trend_buy.STOP_ATR * Decimal(str(reading.atr)) + trend_test.SLIPPAGE)
        ).quantize(CENT, ROUND_CEILING)
    if m is not None and account is not None and home is not None:
        decisions = list(
            await conn.execute(
                select(gold_hfm_decisions)
                .where(gold_hfm_decisions.c.mandate_id == m.id)
                .order_by(desc(gold_hfm_decisions.c.bar))
                .limit(20)
            )
        )
        inst = await md.instrument_by_key(conn, home.gold)
        held = len(await hfm_demo._held_entries(conn, account, inst.id, {str(m.id)}))
    seen = await conn.scalar(
        select(bridge_state.c.received_at).where(bridge_state.c.bridge == spec.bridge)
    )
    setup = await robot_setup.status(conn, now, spec)
    money = managed = None
    if account is not None:
        money = await venue_balance.broker_balance(conn, account)
        managed, _ = await venue_balance.amounts(conn, account)
    offer = (
        money is not None
        and money >= trend_test.LEARNING_FROM
        and (m is None or not trend_test.is_learning(m))
        and not held
    )
    account_stop, limits_due = None, False
    if account is not None and m is not None and trend_test.is_learning(m):
        try:
            account_stop, limits_due = await trend_test.account_stop(conn, account, m.granted_at)
        except ConflictError:  # the risk policy unreadable: the card still shows (Qodo's third)
            account_stop, limits_due = None, False
    ctl = await controls.get(conn, m.id) if m is not None else None
    locked = await loss_lock.of(conn, account.id) if account is not None else None
    b = spec.broker
    if account is None:
        status = (WAITING, f"Robot A's own {b} demo sets itself up: {setup.text}")
    elif m is None:
        status = (READY, f"Robot A's own {b} demo is open; START Robot A below with your code")
        if locked is not None:
            status = (STOPPED, f"Robot A's own {b} demo is open, but {locked.words}")
    elif locked is not None or (ctl is not None and ctl.status == controls.LOSS_LIMIT):
        # S139a, Qodo's review; and its account's lock after losing trades in a row (R08)
        # the 24-hour exit's own test of its terminal's price (Qodo's third review): it waits
        # as soon as the exit would, not a minute later
        silent = bool(held) and (
            home is None
            or await sim.price_now(conn, now, bridge=home.prices, symbol=home.symbol) is None
        )
        why = (
            f"stopped for good: {ctl.status_reason}"
            if ctl is not None and ctl.status == controls.LOSS_LIMIT
            else locked.words
            if locked is not None
            else ""
        )
        status = (
            ATTENTION if silent else STOPPED,
            why
            + (f" ({held} trade open, its stop-loss and target held by {b})" if held else "")
            + (
                f"; {spec.terminal}'s bridge is not reporting: its 24-hour exit waits for it"
                if silent
                else ""
            ),
        )
    elif seen is None or now - seen > BRIDGE_FRESH:
        status = (
            ATTENTION,
            f"{spec.terminal}'s bridge is not reporting: no new trade; {b} holds the stop of an "
            "open one",
        )
    elif held:
        status = (RUNNING, f"{held} trade open at {b}, its stop-loss and target held by {b}")
    else:
        status = (
            WAITING,
            (
                "waiting for the 4-hour and 1-hour trends to agree and the 15-minute momentum to "
                "turn with them"
                if trend_test.H1_FILTER
                else "waiting for the 15-minute momentum to turn with the 4-hour trend (option a, "
                "since 21 Dec: no 1-hour filter)"
            )
            + ", BUY or SELL; it decides once every 15 minutes",
        )
    return TestTrader(
        account,
        m,
        reading,
        decisions,
        held,
        status,
        step,
        risk_now,
        setup,
        await learning.card(conn, m) if m is not None and account is not None else None,
        spec.broker,
        money,
        managed,
        offer,
        account_stop,
        limits_due,
    )


@dataclass
class RobotBSetup:
    """Robot B's own Exness demo setting itself up (S125), until it runs there; since S134 also
    the run going there (its terms, to offer 10 % of the balance a trade) and whether its account
    is open (to START it now with the owner's code)."""

    setup: robot_setup.Setup
    running: bool
    mandate: mandates.Mandate | None = None
    account_open: bool = False
    rules: controls.Controls | None = None  # S141a: its controls while it runs (PAUSE, RESUME)
    today: str | None = None  # why it opens nothing more today, RUNNING (``controls.day_stop``)
    locked: str | None = None  # its account's lock after losing trades in a row (R08), in words
    # S141e (the review of S141k, START-1): its smallest trade at the last price, and its money
    # once its account is open, so its START says what that trade needs
    smallest: hfm_demo.Smallest | None = None
    money: Decimal | None = None

    @property
    def stands_still(self) -> bool:
        """Its money is known and under what its smallest trade needs: a START would grant a run
        that opens nothing until its money grows."""
        needs = self.smallest.needs if self.smallest is not None else None
        return needs is not None and self.money is not None and self.money < needs

    @property
    def stage(self) -> str:
        """Its status on its card: RUNNING only while its controls say so. Before S141a the card
        said RUNNING whenever its run was active, a paused Robot B too (2026-12-10)."""
        if self.stopped is not None:
            return self.stopped.status.replace("_", " ")
        if self.running and self.locked is not None:
            return STOPPED
        return self.setup.stage

    @property
    def text(self) -> str:
        r, locked = self.stopped, self.locked
        if r is None and locked is not None:
            return locked if self.running else f"{self.setup.text}; but {locked}"
        if r is None:
            return self.today or self.setup.text
        since = f"since {r.status_at:%d %b %H:%M} UTC: " if r.status_at is not None else ""
        # Never "its stop is held": it pauses itself when Exness does not hold a trade's stop
        # (``hfm_demo._unprotected``), and its reason says so.
        then = (
            "it closes the trades it still has, and opens no new one until you resume it"
            if r.status in controls.SHUT
            else "it opens no new trade until you resume it; a trade still open is left open"
        )
        also = "" if locked is None else f". Its RESUME would open nothing: {locked}"
        return f"{since}{r.status_reason}. Robot B is not trading: {then}{also}"

    @property
    def stopped(self) -> controls.Controls | None:
        """Its controls while its run is active but it is not RUNNING (paused, or shut)."""
        r = self.rules
        return r if self.running and r is not None and r.status != controls.RUNNING else None

    @property
    def of_balance(self) -> bool:
        """The run going risks its share of the balance at each trade (S134: 10 %)."""
        return self.mandate is not None and hfm_demo.of_balance(self.mandate)

    @property
    def ten_percent(self) -> Decimal:
        return hfm_demo.ROBOT_B_RISK_PCT

    @property
    def amount(self) -> Decimal:
        return hfm_demo.ROBOT_B_AMOUNT

    @property
    def total_pct(self) -> Decimal:
        return hfm_demo.ROBOT_B_TOTAL_PCT

    @property
    def day_limit(self) -> Decimal:
        """The most a day may lose, its rule's own (the owner, 2026-12-14): said at its START."""
        return mandates.RULE_DAILY_LOSS_LIMIT[mandates.GOLD_M1]


async def _stopped_today(
    conn: AsyncConnection, m: mandates.Mandate, rules: controls.Controls, now: datetime
) -> str | None:
    """Why a RUNNING robot in learning mode opens nothing more today, in the morning report's
    words, or None (S141a): from its own closed trades, so no price is needed."""
    account = await get_account(conn, account_id=m.account_id)
    if rules.status != controls.RUNNING or not learning.on(account):
        return None
    why = controls.day_stop(m, rules, await controls.results(conn, m, rules, now, [], ZERO, ZERO))
    return None if why is None else why.removeprefix("WAIT — ")


async def robot_b_setup(conn: AsyncConnection, now: datetime) -> RobotBSetup | None:
    """Its 1-minute rule's card. None while the market data is HFM's (Robot B then runs on its HFM
    demo as before), and since GC-3, when that rule is closed: its card is Gold's Clock's
    (``share_traders``)."""
    specs = [
        s for s in robot_setup.robots() if s.key == robot_setup.ROBOT_B.key and s.profile is None
    ]
    if not specs:
        return None
    spec = specs[0]
    running = await robot_setup.running(conn, now, spec)
    m = running[0] if running else None
    rules = await controls.get(conn, m.id) if m is not None else None
    own = await robot_setup.own_account(conn, spec)
    lock = await loss_lock.of(conn, own) if own is not None else None
    small, money = await _smallest(conn, spec, own, now)
    return RobotBSetup(
        await robot_setup.status(conn, now, spec),
        bool(running),
        m,
        own is not None,
        rules,
        await _stopped_today(conn, m, rules, now) if m is not None and rules is not None else None,
        None if lock is None else lock.words,
        small,
        money,
    )


async def _smallest(
    conn: AsyncConnection, spec: robot_setup.Spec, account_id: Any, now: datetime
) -> tuple[hfm_demo.Smallest | None, Decimal | None]:
    """Robot B's smallest trade at the last price while its own size decides (S137), and its
    money once its account is open (what START grants it of, at most 100 USD). Nothing when the
    risk policy is unreadable: the page still shows (S141k)."""
    if flags.adaptive_risk(spec.rule) is not flags.Mode.ENFORCE:
        return None, None
    account = await get_account(conn, account_id=account_id) if account_id is not None else None
    try:
        inst = await md.instrument_by_key(conn, spec.gold)
        small = await hfm_demo.smallest(conn, account.kind if account else "SANDBOX", inst, now)
    except (ConflictError, NotFoundError):
        return None, None
    money = await hfm_demo.balance_base(conn, account, now) if account is not None else None
    if money is not None:
        money = min(money, hfm_demo.ROBOT_B_AMOUNT).quantize(Decimal("0.01"), ROUND_DOWN)
    return small, money


@dataclass
class ShareTrader:
    """Robot C or Robot D on its own Exness demo (S151e, ADR-061), and since GC-3 Robot B with
    Gold's Clock (ADR-065), sized and stopped by shares of its balance (``trend_cd.standing``):
    never by Robot A's terms or its run's stored amounts."""

    spec: robot_setup.Spec
    status: tuple[str, str]
    account: Any | None = None
    mandate: mandates.Mandate | None = None
    setup: robot_setup.Setup | None = None
    standing: trend_cd.Standing | None = None  # while it has a run
    rules: controls.Controls | None = None
    held: int = 0
    decisions: list[Any] = field(default_factory=list)
    learning: learning.Card | None = None
    money: Decimal | None = None  # its demo's balance at Exness, from a fresh report only
    apart: Decimal = ZERO  # put in since its START, which its run does not trade
    refused: str | None = None  # why START would be refused now (asked only when ``can_start``)
    readable: bool = True  # False: its figures failed to load; PAUSE and OFF still show
    rule: str | None = None  # Gold's Clock in the owner's words, at today's hours
    outlook: golds_clock_view.Outlook | None = None  # Gold's Clock: its next BUY

    @property
    def profile(self) -> trend_cd.RobotProfile:
        return trend_cd.profile_of(self.spec.rule)

    @property
    def key(self) -> str:
        """Its letter in its routes and its card's anchor."""
        return self.spec.name[-1].lower()

    @property
    def others(self) -> str:
        """The robots its START leaves alone: "Robots A, B and D"."""
        rest = sorted(s.name[-1] for s in robot_setup.robots() if s.name != self.spec.name)
        return f"Robots {', '.join(rest[:-1])} and {rest[-1]}"

    @property
    def experiment(self) -> str:
        """Gold's Clock's label; "" for a robot without one."""
        return golds_clock_view.tag_of(self.spec.rule)

    @property
    def in_the_lab(self) -> str:
        """What the lab found of Gold's Clock."""
        return golds_clock_view.IN_THE_LAB

    @property
    def stopped_for_good(self) -> bool:
        return self.rules is not None and self.rules.status in controls.SHUT

    @property
    def can_start(self) -> bool:
        """Its account is open and no run is going (one that stopped for good is replaced)."""
        return self.account is not None and (self.mandate is None or self.stopped_for_good)

    @property
    def can_pause(self) -> bool:
        return not self.readable or (
            self.rules is not None and self.rules.status == controls.RUNNING
        )

    @property
    def can_resume(self) -> bool:
        """Paused, and its account is not locked (R08's lock stays: RESUME would trade nothing)."""
        locked = self.standing is not None and self.standing.locked is not None
        return self.rules is not None and self.rules.status == controls.PAUSED and not locked

    @property
    def can_stop(self) -> bool:
        return not self.readable or self.mandate is not None

    @property
    def first_risk(self) -> Decimal | None:
        """The most its first trade would risk, of its demo's money now."""
        if self.money is None:
            return None
        return min(self.profile.loss_cap, trend_cd._share(self.money, self.profile.risk_pct))


def _share_status(
    spec: robot_setup.Spec,
    setup: robot_setup.Setup,
    account: Any | None,
    m: mandates.Mandate | None,
    ctl: controls.Controls | None,
    st: trend_cd.Standing | None,
    held: int,
    silent: bool,
    refused: str | None,
    now: datetime,
) -> tuple[str, str]:
    """A share robot's one status and what it means: what stops it for longest first."""
    assert spec.profile is not None
    p = spec.profile
    if account is None:
        return WAITING, f"{spec.name}'s own Exness demo sets itself up: {setup.text}"
    if m is None or st is None:
        return READY, (
            f"{spec.name}'s own Exness demo is open; "
            + ("START it below with your code" if refused is None else "START is refused now")
        )
    if ctl is None:
        return ATTENTION, "its controls are missing: it opens nothing"
    holds = f"{held} trade open at Exness, its stop-loss and target held by Exness"
    no_exit = (
        f"; {spec.terminal}'s bridge is not reporting: its {p.way_out} waits for it"
        if held and silent
        else ""
    )
    if ctl.status in controls.SHUT or st.breach is not None:
        why = ctl.status_reason if ctl.status in controls.SHUT else st.breach
        return (
            ATTENTION if no_exit else STOPPED,
            f"stopped for good: {why}" + (f" ({holds})" if held else "") + no_exit,
        )
    if st.locked is not None:  # before a pause: RESUME would not open it
        return (
            ATTENTION if no_exit else STOPPED,
            st.locked.removeprefix("WAIT — ") + (f" ({holds})" if held else "") + no_exit,
        )
    if ctl.status != controls.RUNNING:
        since = f" since {ctl.status_at:%d %b %H:%M} UTC" if ctl.status_at is not None else ""
        return (
            ATTENTION if no_exit else PAUSED,
            f"paused{since}: {ctl.status_reason}; it opens no new trade until you resume it"
            + (f" ({holds})" if held else "")
            + (no_exit or (f"; its {p.way_out} still runs" if held else "")),
        )
    if silent:
        return ATTENTION, (
            f"{spec.terminal}'s bridge is not reporting: no new trade; Exness holds the stop of an "
            "open one"
        )
    if st.stopped_today is not None:
        return WAITING, st.stopped_today.removeprefix("WAIT — ") + (f" ({holds})" if held else "")
    if held:
        return RUNNING, holds
    if st.equity is None:
        return ATTENTION, "its demo's equity is not known now: it opens nothing until it is"
    if st.day_full is not None:
        return WAITING, st.day_full
    if p.clock:
        return WAITING, golds_clock_view.waits_words(now)
    return WAITING, (
        "waiting for the 15-minute momentum to turn with the 4-hour trend, BUY or SELL (Robot A's "
        "rule); it decides once every 15 minutes, after Robot A"
    )


async def share_trader(conn: AsyncConnection, now: datetime, spec: robot_setup.Spec) -> ShareTrader:
    """A share robot's card: Robot C's, Robot D's, or Robot B's with Gold's Clock."""
    p = trend_cd.profile_of(spec.rule)
    acct_id = await robot_setup.own_account(conn, spec)
    account = None if acct_id is None else await get_account(conn, account_id=acct_id)
    found = await robot_setup.running(conn, now, spec)
    m = found[0] if found else None
    x = ShareTrader(spec, (WAITING, ""), account, m, await robot_setup.status(conn, now, spec))
    assert x.setup is not None
    if account is not None:
        x.money = await venue_balance.broker_balance(conn, account, now)
    if account is not None and m is not None:
        x.rules = await controls.get(conn, m.id)
        x.standing = await trend_cd.standing(conn, p, account, m, now)
        _, x.apart = await venue_balance.amounts(conn, account)
        inst = await md.instrument_by_key(conn, home_of(account).gold)
        x.held = len(await hfm_demo._held_entries(conn, account, inst.id, {str(m.id)}))
        x.learning = await learning.card(conn, m)
        x.decisions = list(
            await conn.execute(
                select(gold_hfm_decisions)
                .where(gold_hfm_decisions.c.mandate_id == m.id)
                .order_by(desc(gold_hfm_decisions.c.bar))
                .limit(20)
            )
        )
    if x.can_start:
        x.refused = await trend_cd_start.refusal(conn, now, spec)
    seen = await conn.scalar(
        select(bridge_state.c.received_at).where(bridge_state.c.bridge == spec.bridge)
    )
    silent = seen is None or now - seen > BRIDGE_FRESH
    x.status = _share_status(
        spec, x.setup, account, m, x.rules, x.standing, x.held, silent, x.refused, now
    )
    if p.clock:
        x.rule = golds_clock_view.rule_words(now)
        if account is not None:
            x.outlook = await golds_clock_view.outlook(conn, account, x.standing, now)
    return x


async def share_traders(conn: AsyncConnection, now: datetime) -> list[ShareTrader]:
    """The share robots, each read inside its own savepoint: a fault in one never takes down the
    page that holds the other robots' PAUSE and OFF."""
    out = []
    for spec in robot_setup.robots():
        if spec.profile is None:
            continue
        try:
            async with conn.begin_nested():
                out.append(await share_trader(conn, now, spec))
        except Exception as exc:
            log.warning("gold_share_card_failed", robot=spec.name, error=type(exc).__name__)
            out.append(
                ShareTrader(
                    spec,
                    (ATTENTION, "its figures could not be read now, so they are UNKNOWN"),
                    readable=False,
                )
            )
    return out


@dataclass
class Board:
    reading: analysis.Reading
    price: sim.Price | None
    feed: str = sim.FEED_OK
    now: datetime | None = None
    account: Any | None = None
    settings: sim.Settings | None = None
    state: sim.State | None = None
    open: list[sim.Position] = field(default_factory=list)
    closed: list[sim.Position] = field(default_factory=list)
    decisions: list[Any] = field(default_factory=list)
    earlier: list[Any] = field(default_factory=list)  # earlier simulated accounts, kept
    pending: Any | None = None  # a trade it asked about, waiting for the owner's answer
    calc: Calc | None = None
    hfm: HfmTrader | None = None  # HFM Demo mode, when it runs (S64)
    daily: DailyTrader | None = None  # the daily robot on the second HFM demo (S75)
    test: TestTrader | None = None  # the TEST robot on the second HFM demo (S98)
    robot_b: RobotBSetup | None = None  # S125: Robot B's own Exness demo, setting itself up
    share: list[ShareTrader] = field(default_factory=list)  # Gold's Clock, Robots C and D
    test_sim: trend_sim.Panel | None = None  # Robot A, the TEST robot, simulated (S102)
    # R08: an account takes no new trade after this many losses in a row; None when the risk
    # policy is unreadable (every risk check then fails closed, and the page still shows)
    loss_lock: int | None = None

    @property
    def running(self) -> bool:
        return self.account is not None and self.account.status == "RUNNING"

    @property
    def active(self) -> bool:
        return self.account is not None and self.account.status in sim.ACTIVE

    @property
    def status(self) -> tuple[str, str]:
        """One status and what it means, from the evidence only."""
        no_price = sim.FEED_WORDS.get(self.feed)
        if not self.active:
            if self.feed in (sim.BRIDGE_SILENT, sim.NOT_DEMO, sim.NO_PRICE):
                return ATTENTION, f"{no_price}: nothing can start trading until it does"
            if self.account is not None:
                return STOPPED, (
                    f"stopped {self.account.status_changed_at:%d %b %H:%M} UTC "
                    f"({self.account.status_reason}); its records are kept below"
                )
            closed = "; the market is closed now, it trades when it reopens" if no_price else ""
            return READY, f"choose your amount and press START{closed}"
        if self.pending is not None:
            return ATTENTION, "a trade waits for your answer (below)"
        if self.feed in (sim.BRIDGE_SILENT, sim.NOT_DEMO, sim.NO_PRICE):
            return ATTENTION, (
                f"{no_price}: no new trade opens; open trades are checked at the broker's next "
                "price"
            )
        if not self.running:
            return PAUSED, (
                "Automation is OFF: no new trade opens; open trades keep their stop-loss and "
                "take-profit, watched every second"
            )
        account = self.account
        assert account is not None
        last = self.decisions[0].at if self.decisions else None
        since = account.status_changed_at if last is None else max(last, account.status_changed_at)
        quiet = self.now is not None and self.now - since > DECIDES_EVERY
        if self.feed == sim.FEED_OK and quiet:
            return ATTENTION, (
                "no decision for over 3 minutes while the broker's market is open: the background "
                "worker may have stopped"
            )
        if self.open:
            n = len(self.open)
            return RUNNING, (
                f"{n} trade{'s' if n > 1 else ''} open; stop-loss and take-profit checked every "
                "second at the broker's price"
            )
        if self.feed == sim.MARKET_CLOSED:
            return WAITING, "the gold market is closed; it decides again when it reopens"
        why = self.decisions[0].reasons[-1] if self.decisions and self.decisions[0].reasons else ""
        return WAITING, f"waiting for an opportunity{': ' + why if why else ''}"

    @property
    def wins(self) -> int:
        return sum(1 for p in self.closed if (p.result or ZERO) > 0)

    @property
    def win_rate(self) -> Decimal | None:
        if not self.closed:
            return None
        return (Decimal(self.wins) / len(self.closed) * 100).quantize(Decimal("0.1"))

    @property
    def total(self) -> Decimal | None:
        """Equity less the starting balance: everything it has made or lost."""
        if self.state is None or self.account is None:
            return None
        start: Decimal = self.account.starting_balance
        return self.state.equity - start

    def floating(self, p: sim.Position) -> Decimal | None:
        return p.floating(self.price.bid, self.price.ask) if self.price else None

    def now_price(self, p: sim.Position) -> Decimal | None:
        if self.price is None:
            return None
        return self.price.bid if p.side == "BUY" else self.price.ask


async def build(conn: AsyncConnection, now: datetime, amount: Decimal | None = None) -> Board:
    """``amount``: the owner's amount for a new start, for the calculations before it starts."""
    reading = await sim.reading_now(conn, now)
    price, why = await sim.feed(conn, now)
    board = Board(reading, price, why, now)
    board.hfm = await hfm_trader(conn, now, why)
    board.daily = await daily_trader(conn, now)
    board.test = await test_trader(conn, now)
    board.robot_b = await robot_b_setup(conn, now)
    board.share = await share_traders(conn, now)
    board.test_sim = await trend_sim.panel(conn, now)
    try:
        board.loss_lock = (await active_policy(conn))[1].max_loss_streak
    except ConflictError:  # no readable risk policy: the page still shows, without it
        board.loss_lock = None
    rows = list(
        await conn.execute(
            select(gold_sim_accounts)
            .where(gold_sim_accounts.c.rule == sim.GOLD_SIM)  # Robot A's has its own block
            .order_by(desc(gold_sim_accounts.c.created_at))
        )
    )
    if not rows or amount is not None:
        start = amount if amount is not None and amount > 0 else Decimal(50)
        board.calc = calculate(sim.defaults(start), sim.fresh_state(start), reading, price)
        if not rows:
            return board
    account = next((r for r in rows if r.status in sim.ACTIVE), rows[0])
    board.account = account
    board.earlier = [r for r in rows if r.id != account.id]
    board.settings = await sim.settings_of(conn, account.id)
    board.state = await sim.state(conn, account.id, price, now)
    board.open = await sim.positions(conn, account.id)
    board.closed = await sim.positions(conn, account.id, status=sim.CLOSED, limit=200)
    board.decisions = list(
        await conn.execute(
            select(gold_sim_decisions)
            .where(gold_sim_decisions.c.account_id == account.id)
            .order_by(desc(gold_sim_decisions.c.bar))
            .limit(30)
        )
    )
    board.pending = await sim.pending_ask(conn, account.id, now)
    if board.calc is None and board.settings is not None and board.active:
        board.calc = calculate(board.settings, board.state, reading, price)
    elif board.calc is None:
        board.calc = calculate(
            sim.defaults(Decimal(50)), sim.fresh_state(Decimal(50)), reading, price
        )
    return board
