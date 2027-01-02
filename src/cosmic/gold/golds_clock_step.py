"""Gold's Clock's own step (GC-2, ADR-065): Robot B's one BUY a day and its way out, on its own demo
on terminal 1. The rule is ``golds_clock``'s; its size, its day and its stop for good are
``trend_cd``'s, as Robots C's and D's are.

- **When.** The robots' loop asks ``moment`` every second; the database is asked only at a look
  (``golds_clock.LOOKS``): four in the first minute after 11:00 New York, for its BUY; four in the
  minute of 02:00, then one a minute, for its close.
- **Its close comes first,** whatever stops new trades (a pause, its day, its stop for good, the
  news), and is tried at each look until nothing is open. ``LATE`` after its first try it is an
  alarm (``alarm_if_late``).
- **One BUY a day.** What may come right within its minute (no fresh price, a fast path silent for
  a moment, an order on its way) is asked again every second; an order that did not fill is tried
  anew at the next look, at a fresh price. What no second changes ends the day at once. After that
  minute nothing is bought.
- **Every day is written down,** one row a look (``gold_hfm_decisions``): its BUY, or why there was
  none, and the owner is told when there was none.
- **Only its own order** is sent, by its caller, as an ``intent_id`` this returns."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.clock import ADDIS, Clock
from cosmic.core.ids import uuid7
from cosmic.core.money import ZERO
from cosmic.db.engine import Database
from cosmic.db.schema_execution import trade_intents
from cosmic.db.schema_gold import gold_hfm_decisions
from cosmic.gold import controls, daily, hfm_demo, hfm_selftest, sim, trend_cd, trend_test
from cosmic.gold import golds_clock as rule
from cosmic.gold.home import Home
from cosmic.gold.home import of as home_of
from cosmic.market import data as md
from cosmic.market import gold_holidays, hfm_candles
from cosmic.notify.alerts import Alert
from cosmic.ops.incidents import Category, is_open, raise_incident
from cosmic.trading import mandates, news
from cosmic.trading.accounts import Account, get_account
from cosmic.trading.modes import account_ref
from cosmic.trading.policy import active_policy
from cosmic.trading.proposals import Candidate

P = trend_cd.ROBOT_B_CLOCK
SEND_MS = int(hfm_demo.SEND_WITHIN.total_seconds() * 1000)
BUY, WAIT = "BUY", "WAIT"
# The close that does not go through: an incident of this name and the trade's id. It ends with the
# trade, as the alarms of its stop do (``execution.protection``).
LATE_ALARM = "gold.close_late:"
ANEW = "not sent in its moment: decided again at a fresh price"
EVIDENCE = (
    "In the lab (2004 to August 2026, 5,767 trades) this rule made +0.011 R a trade and failed 3 "
    "of its 8 tests, among them beating a random time of the day: no evidence of an edge."
)


@dataclass(frozen=True)
class Moment:
    """What this second may be for. Every second of one look gives the same moment."""

    close: datetime | None  # the look at which a trade past its time is closed
    buy: datetime | None  # the look at which it may buy
    settle: date | None  # the day whose BUY is past: what became of it is written down


def moment(now: datetime) -> Moment | None:
    """Pure: no database is asked outside its looks."""
    close, buy = rule.close_look(now), rule.buy_look(now)
    if close is None and buy is None:
        return None
    return Moment(close, buy, None if close is None else rule.day_to_settle(now))


@dataclass(frozen=True)
class Stepped:
    """What a step did."""

    over: bool  # nothing more to do at this look; else it is asked again in the next second
    action: str | None = None  # the row it wrote: WAIT, PROPOSED, REFUSED or EXIT
    intent_id: uuid.UUID | None = None
    closing: bool = False  # a trade is past its time

    @property
    def sends(self) -> bool:
        return self.intent_id is not None and self.action in ("PROPOSED", "EXIT")


OVER, AGAIN = Stepped(True), Stepped(False)


@dataclass(frozen=True)
class Own:
    """Its own demo, and its gold there."""

    account: Account
    home: Home
    inst: md.InstrumentView


@dataclass(frozen=True)
class Held:
    entry: uuid.UUID
    ounces: Decimal
    bought: datetime


def your_time(at: datetime) -> str:
    """ "Mon 04 Jan 19:00 your time (16:00 UTC)"."""
    return f"{at.astimezone(ADDIS):%a %d %b %H:%M} your time ({at:%H:%M} UTC)"


async def running(conn: AsyncConnection, now: datetime) -> mandates.Mandate | None:
    """Its run, or None."""
    found = await mandates.active_mandates(conn, now)
    return next((m for m in found if m.strategy_key == P.key), None)


async def own_demo(conn: AsyncConnection, m: mandates.Mandate) -> Own | None:
    """None for a run on any other account, which its grant refuses: nothing is traded there."""
    account = await get_account(conn, account_id=m.account_id)
    if account.kind != "SANDBOX" or (account.broker_adapter, account.alias) != (P.adapter, P.alias):
        return None
    home = home_of(account)
    return Own(account, home, await md.instrument_by_key(conn, home.gold))


async def past_its_time(
    conn: AsyncConnection, m: mandates.Mandate, own: Own, now: datetime
) -> list[Held]:
    """What it still holds that the rule closes now."""
    ids = {str(m.id)}
    out = []
    for entry, ounces in await hfm_demo._held_entries(conn, own.account, own.inst.id, ids, BUY):
        bought = await trend_test._opened_at(conn, entry)
        if bought is not None and rule.must_close(bought, now):
            out.append(Held(entry, ounces, bought))
    return out


async def too_small(
    conn: AsyncConnection, inst: md.InstrumentView, balance: Decimal, now: datetime
) -> str | None:
    """For its START: why its demo's balance is too small for its smallest trade at today's stop, or
    None (also while that stop is not known: each day decides with its own)."""
    average = rule.average_day(await hfm_candles.candles(conn, "1h", rule.HOURS), now)
    if isinstance(average, str):
        return None
    smallest = max(controls.limits_of(inst))
    loses = smallest * (average.distance + trend_test.SLIPPAGE)
    share = balance * P.risk_pct / 100
    if loses <= share:
        return None
    return (
        f"set {P.label}'s demo balance to {P.amount:,.0f} USD first: its smallest trade "
        f"({smallest.normalize():f} ounce) loses {loses:,.2f} USD at its stop now, more than "
        f"{P.risk_pct} % of its demo's {balance:,.2f} ({share:,.2f})"
    )


async def rows_since(conn: AsyncConnection, m: mandates.Mandate, since: datetime) -> list[Any]:
    d = gold_hfm_decisions.c
    q = select(gold_hfm_decisions).where(d.mandate_id == m.id, d.bar >= since).order_by(d.bar)
    return list(await conn.execute(q))


async def step(db: Database, clock: Clock, at: Moment, notes: dict[str, Any]) -> Stepped:
    """One step at this look. ``notes``: its caller's, kept between its seconds (why no order could
    be made yet); lost with a restart, and then only the words are poorer."""
    now = clock.now()
    average: rule.AverageDay | str = ""
    async with db.connect() as conn:
        m = await running(conn, now)
        if m is None:
            return OVER
        own = await own_demo(conn, m)
        closing = (
            at.close is not None
            and own is not None
            and bool(await past_its_time(conn, m, own, now))
        )
        day = rule.trading_date(now)
        begun = m.granted_at <= rule.buy_time(day)  # a START after 11:00 waits for the next day
        if not closing:
            if at.buy is not None and begun:
                ready = await _may_buy(conn, m, at.buy, now)
                if ready is not None:
                    return ready
                average = rule.average_day(await hfm_candles.candles(conn, "1h", rule.HOURS), now)
            elif at.settle is None or not begun or notes.get("settled") == (m.id, at.settle):
                return OVER
    now = clock.now()  # an order's second starts here, with every slow read behind it
    async with db.transaction() as conn:
        await controls.decision_locks(conn, m.id)
        m = await mandates.get_mandate(conn, m.id)
        if not m.active(now):
            return OVER
        if closing:
            assert at.close is not None and own is not None
            return await _close(conn, m, own, at.close, now)
        if at.buy is not None:
            return await _buy(conn, m, own, average, at.buy, now, notes)
        assert at.settle is not None
        return await _settle(conn, m, own, at.settle, now, notes)


async def _write(
    conn: AsyncConnection,
    m: mandates.Mandate,
    bar: datetime,
    now: datetime,
    decision: str,
    action: str,
    reasons: list[str],
    *,
    price: sim.Price | None = None,
    ounces: Decimal | None = None,
    distance: Decimal | None = None,
    intent_id: uuid.UUID | None = None,
) -> None:
    await conn.execute(
        gold_hfm_decisions.insert().values(
            id=uuid7(),
            mandate_id=m.id,
            bar=bar,
            at=now,
            decision=decision,
            action=action,
            reasons=reasons,
            bid=None if price is None else price.bid,
            ask=None if price is None else price.ask,
            ounces=ounces,
            stop_distance=distance,
            intent_id=intent_id,
        )
    )


async def _close(
    conn: AsyncConnection, m: mandates.Mandate, own: Own, look: datetime, now: datetime
) -> Stepped:
    """Out at 02:00 New York, whatever stops new trades. What did not go through is tried at the
    next look, at a fresh price; its stop and target stay at the broker until it is closed."""
    tried = Stepped(True, closing=True)
    past = await past_its_time(conn, m, own, now)
    if not past:
        return OVER
    since = min(rule.late_since(x.bought, now) for x in past)
    rows = await rows_since(conn, m, since)
    if any(r.bar == look for r in rows):
        return tried
    price = await sim.price_now(conn, now, bridge=own.home.own, symbol=own.home.symbol)
    if price is None:
        # Said once, and only while gold trades: closed, there is nothing to say or to do.
        if not rows and await sim.price_now(conn, now) is not None:
            why = f"WAIT — its time is out, and {P.terminal} shows no fresh gold price to close at"
            await _write(conn, m, look, now, WAIT, WAIT, [why])
        return tried
    if own.inst.tick_size is None:
        return tried
    # its earlier close that was never sent; one that is with the broker is waited for
    await controls.withdraw_entries(conn, m, ANEW, now, effects=("REDUCE", "CLOSE"))
    if await hfm_demo._in_flight(conn, own.account, own.inst.id):
        return tried
    ounces = sum((x.ounces for x in past), ZERO)
    candidate = _exit(own, price, ounces, [x.entry for x in past])
    intent_id, refused = await hfm_demo._propose(conn, m, candidate, now)
    unit = hfm_demo._ounces(ounces)
    why = f"closing the buy of {ounces.normalize():f} {unit} at 02:00 New York, as the rule says"
    await _write(
        conn,
        m,
        look,
        now,
        WAIT,
        "EXIT" if refused is None else "REFUSED",
        [why + (f" (refused: {refused})" if refused else "")],
        price=price,
        intent_id=intent_id,
    )
    return Stepped(True, "EXIT" if refused is None else "REFUSED", intent_id, closing=True)


async def _may_buy(
    conn: AsyncConnection, m: mandates.Mandate, look: datetime, now: datetime
) -> Stepped | None:
    """None: a try is due at this look. Asked before the hours of its average day are read, and
    again under its locks."""
    rows = await rows_since(conn, m, rule.buy_time(rule.trading_date(now)))
    if any(r.action == WAIT or r.bar == look for r in rows):
        return OVER  # the day is over, or this look is
    made = (await mandates.usage(conn, m, now)).trades_today
    if made and await _on_its_way(conn, m):
        return AGAIN  # until its outcome is known
    return OVER if made else None


async def _on_its_way(conn: AsyncConnection, m: mandates.Mandate) -> bool:
    i = trade_intents.c
    return (
        await conn.scalar(
            select(i.id)
            .where(
                i.account_id == m.account_id,
                i.status.in_(hfm_demo.WAITING_EXIT),
                i.details["mandate_id"].astext == str(m.id),
            )
            .limit(1)
        )
    ) is not None


async def _buy(
    conn: AsyncConnection,
    m: mandates.Mandate,
    own: Own | None,
    average: rule.AverageDay | str,
    look: datetime,
    now: datetime,
    notes: dict[str, Any],
) -> Stepped:
    """Its BUY of the day at this look, or why there is none."""
    if rule.buy_look(now) is None:
        return OVER  # its minute ended while this was read
    ready = await _may_buy(conn, m, look, now)
    if ready is not None:
        return ready
    day = rule.trading_date(now)
    price: sim.Price | None = None
    distance: Decimal | None = None

    def again(why: str) -> Stepped:
        """It may come right within the minute: asked again in the next second; the last of these
        is the day's reason when none of its seconds could (``_settle``)."""
        notes["why"] = (m.id, day, why)
        return AGAIN

    async def none_today(why: str, *, tell: bool = True) -> Stepped:
        reasons = [f"WAIT — {why}"]
        await _write(conn, m, look, now, BUY, WAIT, reasons, price=price, distance=distance)
        if tell:
            await _no_buy(conn, m, day, why, now)
        return Stepped(True, WAIT)

    if own is None:
        return await none_today(f"this is not {P.label}'s own demo: it trades nothing")
    account, home, inst = own.account, own.home, own.inst
    # Its stop for good first, whatever else is missing, as Robots C's and D's.
    _, policy = await active_policy(conn)
    st = await trend_cd.standing(conn, P, account, m, now, policy=policy)
    if st.breach is not None:
        await trend_test.latch(conn, m, st.breach, now)
        return await none_today(f"stopped for good: {st.breach}", tell=False)
    ctl = await controls.get(conn, m.id)
    if ctl is None:
        return await none_today("its controls are missing: it opens nothing")
    if ctl.status in controls.SHUT or ctl.status == controls.PAUSED:
        why = f"{ctl.status.replace('_', ' ').lower()}: {ctl.status_reason}"
        return await none_today(why, tell=False)
    if st.locked is not None:
        words = st.locked.removeprefix("WAIT — ")
        await trend_test._tell(  # once a run: the lock does not end by itself
            conn, f"gold-clock:{m.id}:locked", f"{home.word} ({P.label}): {words}.", now
        )
        return await none_today(words, tell=False)
    price = await sim.price_now(conn, now, bridge=home.own, symbol=home.symbol)
    if price is None:
        return again(f"{P.terminal} shows no fresh gold price of its own")
    if not await daily._checks_can_see(conn, inst.id, inst.venue_key, now):
        return again("the stored gold price the risk checks read is not fresh")
    if st.equity is None:
        return again("its demo's equity is unknown (a trade is being booked)")
    if st.stopped_today is not None:
        return await none_today(st.stopped_today.removeprefix("WAIT — "))
    held_back = news.wait_reason(now)  # the owner's news guard
    if held_back is not None:
        return await none_today(held_back.removeprefix("WAIT — "))
    if await hfm_demo._held_entries(conn, account, inst.id, {str(m.id)}):
        return await none_today(f"{P.label} holds one trade at a time, and one is still open")
    await controls.withdraw_entries(conn, m, ANEW, now)
    if await hfm_demo._in_flight(conn, account, inst.id):
        return again("a trade of this gold is already on its way")
    problem = await trend_test.lane_problem(conn, account, now, terminal=P.terminal)
    if problem is not None:
        return again(f"an order could not leave within a second: {problem}")
    if isinstance(average, str):
        return await none_today(average)
    if inst.tick_size is None:
        return await none_today(f"{home.broker}'s gold has no price step stored yet")
    found = rule.levels(average.distance, price.bid, price.ask, inst.tick_size, trend_test.SLIPPAGE)
    if isinstance(found, str):
        return await none_today(found)
    distance = found.distance
    report = await hfm_selftest._report(conn, account.id)
    step = trend_test.ounce_step(report, home.symbol)
    minimum = trend_test.ounce_step(report, home.symbol, "volume_min")
    if step is None or minimum is None:
        return again(f"{P.terminal} has not reported its gold's volume step yet")
    # the larger of its own terminal's and the shared gold's, whose multiples the checks ask for
    shared_step, shared_min = controls.limits_of(inst)
    step, minimum = max(step, shared_step), max(minimum, shared_min)
    fee = 2 * found.limit * policy.fee_bps_for(inst.venue_key) / 10_000  # both ways, an ounce
    balance = st.balance
    caps = [x for x in (m.money_cap, balance) if x is not None]
    sized = trend_cd.size(
        P,
        max_loss=m.max_loss_per_trade,
        base=balance,
        limit=found.limit,
        per_unit=found.per_ounce + fee,
        step=step,
        minimum=minimum,
        money_cap=min(caps) if caps else None,  # never more gold than its own balance can pay
    )
    if isinstance(sized, str):
        return await none_today(sized.removeprefix("WAIT — "))
    no_room = trend_cd.day_room(P, st.day_start, st.equity, sized.risk)
    if no_room is not None:
        return await none_today(no_room.removeprefix("WAIT — "))
    out = rule.close_time(now)
    unit = hfm_demo._ounces(sized.ounces)
    weighed = (
        f"BUY {sized.ounces.normalize():f} {unit} at 11:00 New York, its one trade of the day: "
        f"stop {found.stop}, one average day ({distance:,.2f} USD) below the bid, target "
        f"{found.take_profit}, twice as far; at most {sized.risk:,.2f} USD to lose; out at 02:00 "
        f"New York ({out:%a %H:%M} UTC) at the latest"
    )
    candidate = _entry(own, price, found, average, sized, out)
    extra = {
        "rule": P.key,
        "model": rule.VERSION,
        "test": True,
        "experiment": rule.NO_EVIDENCE,
        "decided_at": now.isoformat(),
        "send_within_ms": SEND_MS,
        "learning": True,  # a demo: its closed trades are told with its card
        "out_at": out.isoformat(),
        "average_day": {
            "usd": str(distance.quantize(Decimal("0.001"))),
            "ends": average.date.isoformat(),
            "days": average.days,
        },
        "share_size": {
            "balance": str(balance),
            "risk_pct": str(P.risk_pct),
            "budget": str(sized.budget),
            "risk": str(sized.risk),
            "step": str(step),
        },
    }
    # The checks judge the trade by the price it is decided on: terminal 1's, the market data's
    # own first terminal.
    await hfm_candles.record_quote(
        conn, now, price.bid, price.ask, price.at, instrument=home.gold, source=home.source
    )
    intent_id, refused = await hfm_demo._propose(conn, m, candidate, now, extra, approve=True)
    action = "PROPOSED" if refused is None else "REFUSED"
    await _write(
        conn,
        m,
        look,
        now,
        BUY,
        action,
        [f"{weighed}: " + (f"sent to {home.word}" if refused is None else f"refused: {refused}")],
        price=price,
        ounces=sized.ounces,
        distance=distance,
        intent_id=intent_id,
    )
    return Stepped(True, action, intent_id)


async def _settle(
    conn: AsyncConnection,
    m: mandates.Mandate,
    own: Own | None,
    day: date,
    now: datetime,
    notes: dict[str, Any],
) -> Stepped:
    """After its minute: a day without a trade gets its row and its reason, once."""
    start = rule.buy_time(day)
    rows = await rows_since(conn, m, start)
    tries = [r for r in rows if r.decision == BUY and r.action != WAIT]
    if any(r.action == WAIT for r in rows) or (await mandates.usage(conn, m, now)).trades_today:
        if not await _on_its_way(conn, m):
            notes["settled"] = (m.id, day)
        return OVER
    shut = gold_holidays.at(start)
    known = notes.get("why")
    decision = BUY
    if tries:
        last = tries[-1]
        said = await conn.scalar(
            select(trade_intents.c.status_reason).where(trade_intents.c.id == last.intent_id)
        )
        n = "its one try" if len(tries) == 1 else f"none of its {len(tries)} tries"
        why = (
            f"{n} in the first minute after 11:00 New York "
            f"{'did not fill' if len(tries) == 1 else 'filled'}: {said or last.reasons[-1]}"
        )
    elif shut is not None:
        decision, why = WAIT, f"gold was closed at 11:00 New York ({shut.name})"
    elif known is not None and known[:2] == (m.id, day):
        why = f"in the whole first minute after 11:00 New York {known[2]}"
    else:
        why = (
            "the program did not look in the first minute after 11:00 New York (it was stopped, or "
            "busy)"
        )
    await _write(conn, m, start, now, decision, WAIT, [f"WAIT — {why}"])
    if shut is None or tries:
        await _no_buy(conn, m, day, why, now)
    notes["settled"] = (m.id, day)
    return Stepped(True, WAIT)


async def _no_buy(
    conn: AsyncConnection, m: mandates.Mandate, day: date, why: str, now: datetime
) -> None:
    """The owner is told of a day without its BUY, once, with when it tries again."""
    coming = rule.next_buy(rule.buy_time(day) + timedelta(minutes=1))
    await trend_test._tell(
        conn,
        f"gold-clock:{m.id}:{day}",
        f"{P.label.upper()} ({rule.NAME}, demo): no BUY today. {why[:1].upper()}{why[1:]}. Its "
        f"next one is due {your_time(coming)}.",
        now,
    )


async def alarm_if_late(conn: AsyncConnection, now: datetime) -> int:
    """An alarm, once a trade, for one still open ``LATE`` after its first try to close it: counted
    from that try, so gold that opens again after a day closed is no alarm. Apart from the close
    itself: nothing here can undo a close."""
    m = await running(conn, now)
    own = None if m is None else await own_demo(conn, m)
    if m is None or own is None:
        return 0
    raised = 0
    for held in await past_its_time(conn, m, own, now):
        key = f"{LATE_ALARM}{held.entry}"
        since = rule.late_since(held.bought, now)
        rows = await rows_since(conn, m, since)
        if not rows or now - rows[0].at < rule.LATE or await is_open(conn, key):
            continue
        code = await conn.scalar(
            select(trade_intents.c.trade_code).where(trade_intents.c.id == held.entry)
        )
        open_ = [(held.entry, held.ounces)]
        unprotected = await hfm_demo._unprotected(conn, open_)
        unit = hfm_demo._ounces(held.ounces)
        await raise_incident(
            conn,
            dedup_key=key,
            category=Category.TRADING,
            alert=Alert(
                title=f"{code}: {P.label}'s trade is still open past its time",
                severity="CRITICAL",
                what_happened=(
                    f"{rule.NAME} closes its trade at 02:00 New York, {your_time(since)}. Tried "
                    f"since {rows[0].at:%H:%M} UTC, the close has not gone through."
                ),
                verified=(
                    f"The books still hold {held.ounces.normalize():f} {unit} of it. "
                    + (unprotected or "No alarm says that its stop-loss or its target is missing")
                    + "."
                ),
                uncertain=f"Why it does not close. The last try: {rows[-1].reasons[-1]}.",
                risk_now=(
                    "The trade runs on past its rule. Its stop-loss at Exness limits what it can "
                    "lose, as long as Exness holds it."
                ),
                action_taken="The close is tried again every minute, at a fresh price.",
                owner_action=(
                    f"If it stays open, close it yourself in MT5 on {P.terminal} (right-click the "
                    "trade, Close Position): the books follow by themselves."
                ),
                account=account_ref(
                    own.account.alias, own.account.kind, own.account.broker_adapter
                ),
            ),
            now=now,
            context={"trade_code": code},
        )
        raised += 1
    return raised


def _entry(
    own: Own,
    price: sim.Price,
    found: rule.Levels,
    average: rule.AverageDay,
    sized: trend_cd.Size,
    out: datetime,
) -> Candidate:
    """A buy at its limit or better, now or never; its stop-loss and its target with it, both held
    by the demo's broker."""
    home = own.home
    b, label = home.broker, f"{P.label} ({rule.NAME})"
    ounces = f"{sized.ounces.normalize():f} {hfm_demo._ounces(sized.ounces)}"
    until = f"02:00 New York ({out:%a %d %b %H:%M} UTC)"
    return Candidate.model_validate(
        {
            "account_alias": own.account.alias,
            "instrument_key": home.gold,
            "side": BUY,
            "effect": "OPEN",
            "quantity": sized.ounces,
            "limit_price": found.limit,
            "price_band_low": found.stop,
            "price_band_high": found.limit,
            "max_slippage_bps": Decimal(15),
            "time_in_force": "IOC",
            "horizon": f"until {out:%a %d %b %H:%M} UTC at the latest",
            "thesis": (
                f"{label}, {home.word} (virtual money), {rule.NO_EVIDENCE}. The rule buys at 11:00 "
                "New York on every day gold trades and is out at 02:00 on the next one. Stop-loss "
                f"{found.stop} (one average day, {found.distance:,.2f} USD, below the bid: the "
                f"average range of gold's trading days to {average.date:%d %b}) and target "
                f"{found.take_profit} (twice as far), both held by {b}; closed at {until} at the "
                f"latest. {EVIDENCE}"
            )[:4000],
            "plain_summary": (
                f"{home.word} ({label}): buy {ounces} of gold at 11:00 New York. Stop "
                f"{found.stop}, target {found.take_profit}, at most {sized.risk:,.2f} to lose, "
                f"closed at {until} at the latest. {rule.NO_EVIDENCE}."
            )[:600],
            "evidence": [
                {
                    "kind": "QUOTE",
                    "ref": f"quote:{home.gold}",
                    "summary": f"{b} bid {price.bid} / ask {price.ask}",
                },
                {
                    "kind": "INDICATOR",
                    "ref": f"{rule.VERSION}:{average.date}",
                    "summary": (
                        f"Average range of a trading day {found.distance:,.2f} USD, from "
                        f"{average.days} days to {average.date:%d %b %Y}. {EVIDENCE}"
                    )[:500],
                },
            ],
            "counterarguments": [
                "The lab found no evidence that this hour is better than a random one.",
                "Gold rose over the years tested, which lifts any rule that only buys.",
            ],
            "red_team": (
                f"Gold can fall all night, and over a weekend it can open below the stop: {b} then "
                "closes at the first price there is."
            ),
            "scenarios": [
                {"name": "Time", "description": f"Out at {until}: the robot closes it."},
                {"name": "Stop", "description": f"Gold reaches {found.stop}: {b} closes."},
                {"name": "Target", "description": f"Gold reaches {found.take_profit}: {b} closes."},
            ],
            "invalidation": [f"{b}'s bid at or below {found.stop}"],
            "entry_conditions": (
                f"Limit buy at or below {found.limit} (the ask + {trend_test.SLIPPAGE}), now or "
                "never, in the first minute after 11:00 New York"
            ),
            "management_plan": {
                "stop_loss": {"stop_price": found.stop, "limit_price": found.stop},
                "take_profit_price": found.take_profit,
            },
        }
    )


def _exit(own: Own, price: sim.Price, ounces: Decimal, closes: Sequence[uuid.UUID]) -> Candidate:
    """Its close at 02:00 New York: a sell at the bid - 0.1 % at least, now or never; the stop and
    the target stay on until the broker has closed it."""
    home, tick = own.home, own.inst.tick_size
    assert tick is not None
    limit = hfm_demo._tick(price.bid * (1 - hfm_demo.MARKUP), tick)
    b, label = home.broker, f"{P.label} ({rule.NAME})"
    what = f"{ounces.normalize():f} {hfm_demo._ounces(ounces)}"
    return Candidate.model_validate(
        {
            "account_alias": own.account.alias,
            "instrument_key": home.gold,
            "side": "SELL",
            "effect": "CLOSE",
            "quantity": ounces,
            "limit_price": limit,
            "price_band_low": hfm_demo._tick(price.bid * (1 - hfm_demo.BAND), tick),
            "price_band_high": hfm_demo._tick(price.bid * (1 + hfm_demo.BAND), tick, ROUND_CEILING),
            "max_slippage_bps": Decimal(15),
            "time_in_force": "IOC",
            "horizon": "now",
            "thesis": (
                f"{label}, {home.word}: its time is out, 02:00 New York on the next day gold "
                f"trades, so it is closed, whatever its result. Its stop stays on until {b} has "
                "closed it."
            ),
            "plain_summary": f"{home.word} ({label}): sell {what} of gold, its time is out (02:00 "
            "New York).",
            "evidence": [
                {
                    "kind": "QUOTE",
                    "ref": f"quote:{home.gold}",
                    "summary": f"{b} bid {price.bid}",
                }
            ],
            "counterarguments": ["The trade might still have reached its target later."],
            "red_team": "Closing on time can close just before a move to the target.",
            "scenarios": [{"name": "Close", "description": f"Closed at {b}'s price."}],
            "invalidation": ["Not applicable to an exit"],
            "entry_conditions": f"Limit sell at or above {limit} (the bid - 0.1 %), now or never",
            "closes": list(closes),
        }
    )
