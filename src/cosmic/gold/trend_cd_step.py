"""Robots C's and D's own step (S151e, ADR-061): once per 15-minute candle, after Robot A's, the
same rule on the same candles and at the same Exness price, sized by each one's own share.

It is a step of its own beside ``trend_test``'s, not that one with a profile: Robot A's lines stay
as they are, and C and D need few of its branches (no edge, no governor, no profit goals; their day
and their stop for good are shares of their balance, ``trend_cd``). What both do in the same way
(the reading, the levels, the order's text, the 24-hour exit, the fast path) is ``trend_test``'s and
``trend_buy``'s own code. A change to Robot A's rule must be made here too:
``tests/trading/test_robots_c_d_step.py`` holds the three to the same side, price and stop.

- **The price** is terminal 2's, as Robot A's (the market's own when that terminal is silent). What
  C's or D's own terminal shows is written beside the trade, never into the shared quotes every
  robot's checks read (S151a). Their bridge never fills past the limit, so a price that differs is
  an order not filled, not a worse one.
- **Independent of Robot A:** its pause, its day, its stop and its OFF are never asked about here.
- **Only its own order** is sent, by its caller, as an ``intent_id`` this returns."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.ids import uuid7
from cosmic.core.money import ZERO
from cosmic.db.engine import Database
from cosmic.db.schema_gold import gold_hfm_decisions
from cosmic.gold import (
    controls,
    daily,
    hfm_demo,
    hfm_selftest,
    sim,
    trend_buy,
    trend_cd,
    trend_sim,
    trend_test,
)
from cosmic.gold.home import Home
from cosmic.gold.home import of as home_of_account
from cosmic.market import data as md
from cosmic.market import hfm_candles
from cosmic.trading import mandates, news
from cosmic.trading.accounts import Account, get_account
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_2
from cosmic.trading.policy import active_policy

CENT = Decimal("0.01")
CANDLE = timedelta(minutes=15)
SEND_MS = int(hfm_demo.SEND_WITHIN.total_seconds() * 1000)


def home_of(account: Account) -> Home:
    """Its own demo and terminal, at Robot A's price (terminal 2's)."""
    return replace(home_of_account(account), prices=BRIDGE_EXNESS_2)


async def price_of(conn: AsyncConnection, home: Home, now: datetime) -> sim.Price | None:
    """The price it decides at: terminal 2's, else the market data's own; None without one."""
    own = await sim.price_now(conn, now, bridge=home.prices, symbol=home.symbol)
    return own if own is not None else await sim.price_now(conn, now)


@dataclass(frozen=True)
class Due:
    """A candle Robot C or D has not decided on yet."""

    p: trend_cd.RobotProfile
    mandate: mandates.Mandate
    bar: datetime
    after_a: bool  # Robot A runs and has not decided on it yet: it goes first


@dataclass(frozen=True)
class Decided:
    mandate_id: uuid.UUID
    action: str  # WAIT, PROPOSED, REFUSED or EXIT
    intent_id: uuid.UUID | None

    @property
    def sends(self) -> bool:
        return self.intent_id is not None and self.action in ("PROPOSED", "EXIT")


async def due(db: Database, now: datetime) -> list[Due]:
    """What C and D (in that order) have still to decide on. Read only, and cheap: asked every
    second, it reads no candle page; with neither running it is one statement."""
    async with db.connect() as conn:
        running = await mandates.active_mandates(conn, now)
        mine = [
            (p, m)
            for p in (trend_cd.ROBOT_C, trend_cd.ROBOT_D)
            for m in running
            if m.strategy_key == p.key
        ]
        if not mine:
            return []
        bar = await hfm_candles.newest_complete(conn, "15m")
        if bar is None:
            return []
        first = {m.id for m in running if m.strategy_key == mandates.GOLD_TREND_BUY}
        done = set(
            (
                await conn.execute(
                    select(gold_hfm_decisions.c.mandate_id).where(
                        gold_hfm_decisions.c.bar == bar,
                        gold_hfm_decisions.c.mandate_id.in_([*first, *(m.id for _, m in mine)]),
                    )
                )
            ).scalars()
        )
    after_a = bool(first - done)
    return [Due(p, m, bar, after_a) for p, m in mine if m.id not in done]


async def decide(db: Database, d: Due, now: datetime) -> Decided | None:
    """Its decision on that candle, in one transaction, recorded once; None when there is none to
    record (already decided, no fresh price, a newer candle)."""
    async with db.transaction() as conn:
        await controls.decision_locks(conn, d.mandate.id)
        return await _decide_one(conn, d, now)


async def _decide_one(conn: AsyncConnection, d: Due, now: datetime) -> Decided | None:
    p = d.p
    m = await mandates.get_mandate(conn, d.mandate.id)
    if not m.active(now):
        return None
    done = await conn.scalar(
        select(gold_hfm_decisions.c.id).where(
            gold_hfm_decisions.c.mandate_id == m.id, gold_hfm_decisions.c.bar == d.bar
        )
    )
    if done is not None:
        return None
    reasons: list[str] = []
    side = "WAIT"  # what the rule says; before it is read, nothing
    price: sim.Price | None = None
    ounces: Decimal | None = None
    distance: Decimal | None = None

    async def record(action: str = "WAIT", intent_id: uuid.UUID | None = None) -> Decided:
        if action == "WAIT":
            news.beside(reasons, now)  # in a news window, whatever else it waits for
        await conn.execute(
            gold_hfm_decisions.insert().values(
                id=uuid7(),
                mandate_id=m.id,
                bar=d.bar,
                at=now,
                decision=side,
                action=action,
                reasons=reasons,
                bid=None if price is None else price.bid,
                ask=None if price is None else price.ask,
                ounces=ounces,
                stop_distance=distance,
                intent_id=intent_id,
            )
        )
        return Decided(m.id, action, intent_id)

    if d.bar + CANDLE <= m.granted_at:
        reasons.append("WAIT — this candle closed before its START: it decides from the next one")
        return await record()
    account = await get_account(conn, account_id=m.account_id)
    if account.kind != "SANDBOX" or (account.broker_adapter, account.alias) != (p.adapter, p.alias):
        reasons.append(f"WAIT — this is not {p.label}'s own demo: it trades nothing")
        return await record()
    home = home_of(account)
    # Its stop for good first, whatever else is missing (a price, the venue's status), as Robot
    # A's: latched whenever its equity is known, its entries not yet sent withdrawn.
    _, policy = await active_policy(conn)
    st = await trend_cd.standing(conn, p, account, m, now, policy=policy)
    if st.breach is not None:
        await trend_test.latch(conn, m, st.breach, now)
    price = await price_of(conn, home, now)
    if price is None:
        return None  # decided at the first fresh price (the daily break, the weekend)
    inst = await md.instrument_by_key(conn, home.gold)
    if not await daily._checks_can_see(conn, inst.id, inst.venue_key, now):
        return None
    reading = await trend_test.reading_now(conn, now, sell=True)
    if reading.bar != d.bar:
        return None  # a newer candle: the next look decides on it
    side = reading.decision
    reasons.append(f"{p.label} ({trend_buy.VERSION} and {trend_buy.SELL_VERSION}): {reading.why}")
    if inst.tick_size is None:
        reasons.append(f"WAIT — {home.broker}'s gold has no price step stored yet")
        return await record()
    longs = await hfm_demo._held_entries(conn, account, inst.id, {str(m.id)}, "BUY")
    shorts = await hfm_demo._held_entries(conn, account, inst.id, {str(m.id)}, "SELL")
    in_flight = await hfm_demo._in_flight(conn, account, inst.id)
    # Out after 24 hours, whatever stops new trades: the rule's exit, as Robot A's.
    for entries, long in ((longs, True), (shorts, False)):
        old = []
        for entry, qty in entries:
            opened = await trend_test._opened_at(conn, entry)
            if opened is not None and now - opened >= trend_buy.HOLD:
                old.append((entry, qty))
        if old and not in_flight:
            total = sum((q for _, q in old), ZERO)
            closing = trend_test._exit(
                account,
                inst.tick_size,
                price.bid if long else price.ask,
                total,
                [e for e, _ in old],
                "24 hours",
                long=long,
                home=home,
                label=p.label,
            )
            intent_id, refused = await hfm_demo._propose(conn, m, closing, now)
            reasons.append(
                f"closing the {'buy' if long else 'sell'} of {total.normalize():f} ounce after 24 "
                "hours, as the rule says" + (f" (refused: {refused})" if refused else "")
            )
            return await record("EXIT" if refused is None else "REFUSED", intent_id)
    if st.equity is None:
        reasons.append(
            "WAIT — its demo's equity is unknown now (what it holds has no fresh price, or a trade "
            "is being booked), so how far it is below its best is unknown"
        )
        return await record()
    if st.breach is not None:
        reasons.append(f"WAIT — stopped for good: {st.breach}")
        return await record()
    ctl = await controls.get(conn, m.id)
    if ctl is None:
        reasons.append("WAIT — its controls are missing: it opens nothing")
        return await record()
    if ctl.status in controls.SHUT or ctl.status == controls.PAUSED:
        reasons.append(f"WAIT — {ctl.status.replace('_', ' ').lower()}: {ctl.status_reason}")
        return await record()
    if st.locked is not None:
        reasons.append(st.locked)
        words = st.locked.removeprefix("WAIT — ")
        await trend_test._tell(  # once a run: the lock does not end by itself
            conn, f"gold-cd:{m.id}:locked", f"{home.word} ({p.label}): {words}.", now
        )
        return await record()
    if st.stopped_today is not None:
        reasons.append(st.stopped_today)
        return await record()
    held_back = news.wait_reason(now)  # the owner's news guard: its side stays in the record
    if held_back is not None:
        reasons.append(held_back)
        return await record()
    if side not in trend_sim.SIDES:
        return await record()
    if longs or shorts:
        reasons.append(f"WAIT — {p.label} holds one trade at a time, and one is open")
        return await record()
    if in_flight:
        reasons.append("WAIT — a trade of this gold is already on its way")
        return await record()
    if side == trend_buy.SELL and not policy.shorts_allowed(inst.venue_key, inst.asset_class):
        reasons.append(hfm_demo.NO_SHORTS)
        return await record()
    problem = await trend_test.lane_problem(conn, account, now, terminal=p.terminal)
    if problem is not None:
        reasons.append(f"WAIT — an order could not leave within a second: {problem}")
        return await record()
    own = await sim.price_now(conn, now, bridge=home.own, symbol=home.symbol)
    if own is None:
        reasons.append(f"WAIT — {p.terminal} has no fresh gold price of its own")
        return await record()
    assert reading.atr is not None
    found = trend_buy.levels(
        reading.atr, price.bid, price.ask, inst.tick_size, trend_test.SLIPPAGE, side
    )
    if isinstance(found, str):
        reasons.append(f"WAIT — {found}")
        return await record()
    distance = found.distance
    report = await hfm_selftest._report(conn, account.id)
    step = trend_test.ounce_step(report, home.symbol)
    minimum = trend_test.ounce_step(report, home.symbol, "volume_min")
    if step is None or minimum is None:
        reasons.append(f"WAIT — {p.terminal} has not reported its gold's volume step yet")
        return await record()
    # the larger of its own terminal's and the shared gold's, whose multiples the checks ask for
    shared_step, shared_min = controls.limits_of(inst)
    step, minimum = max(step, shared_step), max(minimum, shared_min)
    fee = 2 * found.limit * policy.fee_bps_for(inst.venue_key) / 10_000  # both ways, an ounce
    sized = trend_cd.size(
        p,
        max_loss=m.max_loss_per_trade,
        base=st.balance,
        limit=found.limit,
        per_unit=found.distance + trend_test.SLIPPAGE + fee,
        step=step,
        minimum=minimum,
        money_cap=m.money_cap,
    )
    if isinstance(sized, str):
        reasons.append(sized)
        return await record()
    no_room = trend_cd.day_room(p, st.day_start, st.equity, sized.risk)
    if no_room is not None:
        reasons.append(no_room)
        return await record()
    regime = trend_sim.SIDES[side].regime(found.distance)
    ev = (regime.expected_r * sized.risk).quantize(CENT)
    weighed = (
        f"{side} {sized.ounces.normalize():f} oz: in {regime.name} markets like this one "
        f"({regime.where}) its {side} side won {regime.p_win * 100:.1f} % and made "
        f"{regime.expected_r:+} R a trade ({regime.trades} trades), {ev:+,.2f} USD expected on "
        f"{sized.risk:,.2f} at risk; stop {found.stop}, target {found.take_profit}, 1:2"
    )
    candidate = trend_test._entry(
        account,
        price.bid,
        price.ask,
        found,
        sized.ounces,
        sized.risk,
        reading,
        side,
        weighed,
        home=home,
        label=p.label,
    )
    extra = {
        "rule": p.key,
        "model": trend_buy.VERSION if side == trend_buy.BUY else trend_buy.SELL_VERSION,
        "test": True,
        "regime": regime.name,
        "p_win": str(regime.p_win),
        "expected_r": str(regime.expected_r),
        "decided_at": now.isoformat(),
        "send_within_ms": SEND_MS,
        "learning": True,  # a demo, every signal: its closed trades are told with its card
        "share_size": {
            "balance": str(st.balance),
            "risk_pct": str(p.risk_pct),
            "budget": str(sized.budget),
            "risk": str(sized.risk),
            "step": str(step),
        },
        "own_price": {"bridge": home.own, "bid": str(own.bid), "ask": str(own.ask)},
    }
    # The checks judge the trade by the price it was decided on: the shared one, never its own
    # terminal's (S151a).
    await hfm_candles.record_quote(
        conn, now, price.bid, price.ask, price.at, instrument=home.gold, source=home.source
    )
    intent_id, refused = await hfm_demo._propose(conn, m, candidate, now, extra, approve=True)
    ounces = sized.ounces
    if refused is None:
        reasons.append(f"{weighed}: sent to {home.word}")
        return await record("PROPOSED", intent_id)
    reasons.append(f"{weighed}: refused: {refused}")
    await trend_test._tell(
        conn,
        f"gold-cd:{m.id}:refused:{d.bar:%Y-%m-%d %H:%M}",
        f"{home.word.upper()} ({p.label}): a {side} signal was refused before it was sent: "
        f"{refused}.",
        now,
    )
    return await record("REFUSED", intent_id)
