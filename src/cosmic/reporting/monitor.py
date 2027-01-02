"""The Trade Monitor, part 1 (TM-1, ADR-064; the owner's plan of 2026-12-13, asked again on
2026-12-25): each open trade of the robots, minute by minute: the price, its result now in R, USD
and pips, how far its stop and its target are, its best and worst moment so far, the broker's price
gap, the news, the chance that its target comes before its stop, and why it is as big as it is.

It only reads, and no order depends on it.

- **Only the robots' own trades,** each on its own demo: never one the owner opened by hand, and
  never the real account.
- **R** is of what filled: what the trade loses when the stop it planned is hit, as the robots'
  other messages have it (``learning.result_in_r``).
- **Best and worst** are of Exness's stored prices since it opened (the whole 1-minute candles and
  the 15-second quotes), as the trade autopsy reads them (``autopsy_facts.ranges``).
- **The chance** is the rule's own measured record (``gold.odds``). Where that says nothing of a
  trade it is "not calibrated", with the reason: never a guess.
- **Results are before any fee or swap.** What is not known says so."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import Text, desc, func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.logs import get_logger
from cosmic.core.money import ZERO
from cosmic.db.schema_execution import approval_packets, fills, orders, trade_intents
from cosmic.db.schema_gold import gold_hfm_decisions
from cosmic.gold import (
    golds_clock,
    golds_clock_view,
    odds,
    robot_setup,
    sim,
    trend_buy,
    trend_cd,
    trend_test,
)
from cosmic.market import data as md
from cosmic.reporting import autopsy_facts, morning, size
from cosmic.reporting.autopsy import HOLES, in_r, lasted, ounces, signed, usd, utc
from cosmic.reporting.robot_panel import OpenTrade, open_trades
from cosmic.trading import mandates, news
from cosmic.trading.accounts import Account, get_account

log = get_logger(__name__)
CANDLE = timedelta(minutes=15)  # what the rule of Robots A, C and D decides on
PIP = Decimal("0.01")  # of gold's price, in USD: said beside every figure in pips
ON_ITS_WAY = timedelta(minutes=3)  # a candle this new may not be stored yet: it is not missing
UNSAID = "not known now"


@dataclass(frozen=True)
class Watched:
    """One open trade of a robot, now."""

    robot: str  # "Robot A"
    rule: str
    broker: str
    entry_id: uuid.UUID
    code: str
    now: datetime
    trade: OpenTrade
    opened: datetime
    plan: Mapping[str, Any]  # its stop and target as it planned them
    price: sim.Price | None  # the one its robot decides at
    signal: datetime | None = None  # when its signal's candle closed (Robots A, C and D)
    spread_then: Decimal | None = None  # at its decision
    low: Decimal | None = None  # the lowest and highest price it could have closed at so far
    high: Decimal | None = None
    holes: bool = False  # prices missing for a part of its life
    why: str = ""  # why its rule said so
    details: Mapping[str, Any] = field(default_factory=dict)  # recorded with its decision
    risk_pct: Decimal | None = None  # its planned loss, in % of its money then
    guard: tuple[str, bool] | None = None  # its stop and target at the broker; is it a warning
    below: Decimal | None = None  # its demo's money below its best since START, in %

    @property
    def buy(self) -> bool:
        return self.trade.side == "BUY"

    @property
    def tag(self) -> str:
        """Beside its heading: its rule's label in short; "" for a rule without one."""
        return golds_clock_view.tag_of(self.rule)

    @property
    def label(self) -> str:
        """What its rule is called wherever it is shown; "" for a rule without a label."""
        return golds_clock_view.label_of(self.rule)

    @property
    def planned_stop(self) -> Decimal | None:
        return autopsy_facts.levels(self.plan)[0]

    @property
    def out(self) -> Decimal | None:
        """What it would close at now: a BUY at the bid, a SELL at the ask."""
        if self.price is None:
            return None
        return self.price.bid if self.buy else self.price.ask

    def made(self, at: Decimal | None) -> Decimal | None:
        """An ounce's result if it closed at this price."""
        if at is None or self.trade.entry is None:
            return None
        return at - self.trade.entry if self.buy else self.trade.entry - at

    @property
    def one_r(self) -> Decimal | None:
        """What an ounce loses at the stop it planned: 1 R."""
        lost = self.made(self.planned_stop)
        return None if lost is None or lost >= ZERO else -lost

    def r(self, an_ounce: Decimal | None) -> Decimal | None:
        one = self.one_r
        return None if an_ounce is None or one is None else an_ounce / one

    @property
    def now_r(self) -> Decimal | None:
        return self.r(self.made(self.out))

    @property
    def pips(self) -> Decimal | None:
        moved = self.made(self.out)
        return None if moved is None else moved / PIP

    @property
    def best(self) -> Decimal | None:
        """An ounce's result at its best moment so far, 0 or above."""
        return self._end(self.high if self.buy else self.low, max)

    @property
    def worst(self) -> Decimal | None:
        return self._end(self.low if self.buy else self.high, min)

    def _end(self, seen: Decimal | None, pick: Callable[..., Decimal]) -> Decimal | None:
        known = [x for x in (self.made(seen), self.made(self.out)) if x is not None]
        return pick(ZERO, *known) if known else None

    @property
    def to_stop(self) -> Decimal | None:
        """How far its price is from its stop, in USD of gold's price; 0 or below: at it."""
        return self._away(self.trade.stop, -1)

    @property
    def to_target(self) -> Decimal | None:
        return self._away(self.trade.take_profit, 1)

    def _away(self, level: Decimal | None, sign: int) -> Decimal | None:
        out = self.out
        if out is None or level is None:
            return None
        return (level - out if self.buy else out - level) * sign

    @property
    def open_for(self) -> timedelta:
        return self.now - self.opened

    @property
    def chance(self) -> odds.Odds | str:
        """What became of its rule's past trades that stood here, or why that is not known."""
        if self.rule == mandates.GOLD_CLOCK:
            return f"{golds_clock.NO_EVIDENCE}, and no record of its trades once they are open"
        if self.rule not in odds.RULES:
            return "its rule has a record for a new trade only, not for one already open"
        if self.trade.stop is None or self.trade.stop != self.planned_stop:
            return "its stop is not the one its rule set"
        if self.guard is not None and self.guard[1]:
            return f"{self.broker} does not confirm its stop and its target now"
        r, left = self.now_r, self.to_target
        if r is None:
            return "there is no fresh price"
        if self.to_stop is not None and self.to_stop <= ZERO:
            return "the price is at its stop"
        if left is not None and left <= ZERO:
            return "the price is at its target"
        if self.open_for >= trend_buy.HOLD:
            return "its 24 hours are over: its robot closes it"
        # filled a little better than decided, its target can be just past 2 R
        at = min(max(r, odds.STOP_AT), odds.TARGET_AT - odds.QUARTER)
        return odds.read(at, self.open_for) or "nothing was measured there"

    @property
    def group(self) -> str:
        """What its messages are told once for: its signal, which Robots A, C and D share, or
        itself."""
        if self.rule not in odds.RULES or self.signal is None:
            return str(self.entry_id)
        return f"{self.signal:%Y-%m-%dT%H:%M}:{self.trade.side}"


async def _money(
    conn: AsyncConnection, now: datetime, spec: robot_setup.Spec, account: Account
) -> Decimal | None:
    """How far its demo's money is below its best since its run's START, in %, as its own stop for
    good measures it; None when its run has ended or its equity is not known now."""
    running = await robot_setup.running(conn, now, spec)
    if not running:
        return None
    if spec.profile is not None:
        below = (await trend_cd.standing(conn, spec.profile, account, running[0], now)).below
    else:
        below = await trend_test.below_best(conn, account, running[0], now)
    return None if below is None else below.pct


async def of(
    conn: AsyncConnection,
    now: datetime,
    spec: robot_setup.Spec,
    held: Sequence[morning.Held],
    price: sim.Price | None,
    guards: Mapping[uuid.UUID, tuple[str, bool]] | None = None,
) -> list[Watched]:
    """One robot's open trades, from its entries that still hold gold."""
    if not held:
        return []
    ids = [h.intent_id for h in held]
    d, o, a = gold_hfm_decisions.c, orders.c, approval_packets.c
    # joined once: an order's trade has no index (S141f), so never asked for each trade
    filled = (
        select(o.intent_id, func.min(fills.c.filled_at).label("opened"))
        .join(fills, fills.c.order_id == o.id)
        .where(o.intent_id.in_(ids), o.purpose == "ENTRY")
        .group_by(o.intent_id)
        .subquery("filled")
    )
    approved = (
        select(a.intent_id, a.packet["risk"].label("risk"))
        .ext(distinct_on(a.intent_id))
        .where(a.intent_id.in_(ids))
        .order_by(a.intent_id, desc(a.version))
        .subquery("approved")
    )
    i = trade_intents.c
    rows = {
        r.id: r
        for r in await conn.execute(
            select(
                i.id,
                i.trade_code,
                i.thesis,
                i.management_plan,
                i.details,
                d.bar,
                d.bid,
                d.ask,
                d.reasons,
                filled.c.opened,
                approved.c.risk,
            )
            .outerjoin(
                gold_hfm_decisions,
                (d.intent_id == i.id) & (d.mandate_id.cast(Text) == i.details["mandate_id"].astext),
            )
            .outerjoin(filled, filled.c.intent_id == i.id)
            .outerjoin(approved, approved.c.intent_id == i.id)
            .where(i.id.in_(ids))
        )
    }
    bid, ask = (ZERO, ZERO) if price is None else (price.bid, price.ask)
    trades = await open_trades(conn, [(h.intent_id, h.quantity) for h in held], bid, ask)
    insts = {i: await md.instrument_by_id(conn, i) for i in {h.instrument_id for h in held}}
    parts = [
        autopsy_facts.Part(
            insts[h.instrument_id],
            h.side,
            autopsy_facts.spread_of(rows[h.intent_id]),
            rows[h.intent_id].opened or now,
            now,
        )
        for h in held
    ]
    out = []
    for h, t, p, went in zip(
        held, trades, parts, await autopsy_facts.ranges(conn, parts), strict=True
    ):
        r = rows[h.intent_id]
        whole = autopsy_facts.open_minutes(p.start, max(p.start, now - ON_ITS_WAY))
        out.append(
            Watched(
                robot=spec.name,
                rule=spec.rule,
                broker=spec.broker,
                entry_id=h.intent_id,
                code=r.trade_code,
                now=now,
                trade=t,
                opened=p.start,
                plan=r.management_plan or {},
                price=price,
                signal=None if r.bar is None or spec.rule not in odds.RULES else r.bar + CANDLE,
                spread_then=p.spread,
                low=went.low,
                high=went.high,
                holes=Decimal(went.minutes) < whole * autopsy_facts.WHOLE,
                why=autopsy_facts.why(spec.rule, r if r.bar is not None else None, r),
                details=r.details or {},
                risk_pct=size.number((r.risk or {}).get("estimated_max_loss_pct_of_equity")),
                guard=(guards or {}).get(h.intent_id),
            )
        )
    return out


async def _robot(
    conn: AsyncConnection,
    now: datetime,
    spec: robot_setup.Spec,
    money: bool,
    clock: Callable[[datetime], str],
) -> list[Watched]:
    account_id = await robot_setup.own_account(conn, spec)
    held = [] if account_id is None else await morning.holding(conn, account_id, spec.rule)
    if account_id is None or not held:
        return []
    account = await get_account(conn, account_id=account_id)
    price = await morning.price_of(conn, spec, account, now)
    term, home = await morning.terminal(conn, account), morning.home_for(spec, account)
    guards = {
        h.intent_id: await morning.guarded(conn, now, spec, home, term, h, clock) for h in held
    }
    found = await of(conn, now, spec, held, price, guards)
    if not money:
        return found
    below = await _money(conn, now, spec, account)
    return [replace(w, below=below) for w in found]


async def read(
    conn: AsyncConnection,
    now: datetime,
    *,
    money: bool = True,
    clock: Callable[[datetime], str] = utc,
) -> tuple[list[Watched], list[str]]:
    """Every open trade of the robots, and the robots that could not be read (one never hides the
    others). ``money``: how each demo's money stands too, for the page."""
    found: list[Watched] = []
    unread = []
    for spec in robot_setup.robots():
        try:
            async with conn.begin_nested():
                found += await _robot(conn, now, spec, money, clock)
        except Exception as exc:
            log.warning("trade_monitor_failed", robot=spec.name, error=type(exc).__name__)
            unread.append(spec.name)
    return found, unread


def of_r(w: Watched, an_ounce: Decimal | None) -> str:
    """ "+120.40 USD, +0.86 R"."""
    if an_ounce is None:
        return UNSAID
    r = w.r(an_ounce)
    return f"{signed(an_ounce * w.trade.ounces)} USD" + ("" if r is None else f", {in_r(r)}")


def result(w: Watched) -> str:
    made = w.made(w.out)
    if made is None or w.pips is None:
        return f"{UNSAID}: no fresh price"
    return f"{of_r(w, made)}, {w.pips:+,.0f} pips"


def level(w: Watched, at: Decimal | None, away: Decimal | None) -> str:
    if at is None:
        return "NOT ON RECORD"
    gone = "" if away is None else f": {away:,.2f} USD of price away"
    if away is not None and away <= ZERO:
        gone = ": the price is there now"
    return f"{at:,.2f}{gone}; if hit, {of_r(w, w.made(at))}"


def chance(w: Watched) -> str:
    found = w.chance
    if isinstance(found, str):
        return f"not calibrated: {found}"
    return (
        f"target first {found.target} %, stop first {found.stop} %, closed by the 24-hour limit "
        f"{found.time} % (what became of {found.trades:,} past trades of its rule that stood here)"
    )


def so_far(w: Watched) -> str:
    said = f"best {of_r(w, w.best)}; worst {of_r(w, w.worst)}"
    return said + (f"; {HOLES}" if w.holes else "")


def gap(w: Watched) -> str:
    if w.price is None:
        return UNSAID
    then = "" if w.spread_then is None else f" ({w.spread_then:,.2f} when it decided)"
    return f"{w.price.spread:,.2f} USD{then}"


def ends(w: Watched, clock: Callable[[datetime], str]) -> str:
    """When its rule closes it whatever its result (Robots A, C and D: after 24 hours; Gold's
    Clock: at 02:00 New York; Robot B's old rule has no such limit)."""
    if w.rule == mandates.GOLD_CLOCK:
        return f"; its robot closes it at {clock(golds_clock.close_time(w.opened))} at the latest"
    if w.rule not in odds.RULES:
        return ""
    at = w.opened + trend_buy.HOLD
    opens = autopsy_facts.reopens(at)
    if opens is None:
        return f"; its robot closes it at {clock(at)} at the latest"
    return (
        "; its 24 hours end while gold is closed, so its robot closes it when gold opens again, "
        f"about {clock(opens)}"
    )


def told(w: Watched, clock: Callable[[datetime], str]) -> list[tuple[str, str]]:
    """The trade's card, line by line."""
    entry = UNSAID if w.trade.entry is None else f"{w.trade.entry:,.2f}"
    out = "no fresh price now" if w.out is None else f"now {w.out:,.2f}"
    risk = None if w.one_r is None else w.one_r * w.trade.ounces
    share = "" if w.risk_pct is None else f", {w.risk_pct:.2f} % of its money as planned"
    sized = [size.lots(w.trade.ounces)]
    if risk is not None:
        sized.append(f"{usd(risk)} to lose at its stop (1 R{share})")
    lines = [
        *([("Its rule", w.label)] if w.label else []),
        ("Entry and price now", f"{entry}, {out}"),
        ("Its stop", level(w, w.trade.stop, w.to_stop)),
        ("Its target", level(w, w.trade.take_profit, w.to_target)),
        ("So far", so_far(w)),
        ("Chance now", chance(w)),
        ("Price gap (spread) now", gap(w)),
        (
            "Open since",
            f"{clock(w.opened)}, {lasted(w.open_for)}{ends(w, clock)}",
        ),
        ("Why it opened", w.why),
        ("Its size", "; ".join(sized)),
        (
            "Why this size",
            size.why(w.details, w.trade.ounces) or "its robot recorded no reason",
        ),
        ("Chance when it opened", size.chance(w.details) or "none on record"),
        (
            "Volatility when it opened",
            size.volatility(w.rule in odds.RULES, w.one_r, w.details) or UNSAID,
        ),
        (
            "Its demo's money",
            UNSAID
            if w.below is None
            else f"{w.below:.1f} % below its best since START; each trade's size is taken from the "
            "money it has then",
        ),
    ]
    if w.guard is not None:
        at = [name for name, _ in lines].index("So far")
        lines.insert(at, ("At the broker", ("WARNING: " if w.guard[1] else "") + w.guard[0]))
    return lines


def held_words(w: Watched) -> str:
    """ "Robot A's SELL 3 oz"."""
    return f"{w.robot}'s {w.trade.side} {ounces(w.trade.ounces)}"


def news_line(now: datetime, clock: Callable[[datetime], str]) -> str:
    """The news window now, or the next one."""
    r = news.window_at(now)
    if r is not None:
        return (
            f"News window now: {r.what}, until {clock(r.end)}. No new trade opens; an open one "
            "keeps its stop and its target."
        )
    if not news.known(now):
        return "The news calendar has ended: next year's dates are needed."
    r = news.next_window(now)
    if r is None:
        return "No news window is known ahead."
    minutes = (r.end - r.start) // timedelta(minutes=1)
    return f"Next news window: {r.what}, from {clock(r.start)}, for {minutes} minutes."
