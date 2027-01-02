"""The robots' closed trades as the records have them, for their cards (``autopsy``; TA-1, ADR-063).

It only reads: the robot's decision, the checks' runs, the orders, their events and fills, Exness's
stored prices and the system's own alarms. Never from ``cosmic.trading`` or a robot's step.

- **A robot** is its rule on its own demo's adapter (``ROBOTS``): both must match, so Robot C's
  trades are never Robot A's. The self-test's trades and the owner's own are no robot's.
- **The result** is of the trade's own fills (``fills.own_result``): a review written before S141b
  can hold a part of another trade's (two open at once), or a SELL's entry price as its exit.
- **R** is the planned loss of its newest approval packet, fixed before the order left.
- **How far it went** each way is of its broker's stored prices while it was open: the whole
  1-minute candles, the 15-second quotes (they cover the minutes it opened and closed in) and its
  own exit prices, with what was closed before counted as closed. The candles are the bid's; a
  SELL closes at the ask, so its candles carry the spread of its decision."""

from __future__ import annotations

import re
import uuid
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    DateTime,
    Integer,
    Uuid,
    and_,
    case,
    column,
    desc,
    func,
    literal,
    or_,
    select,
    text,
    true,
    values,
)
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.money import ZERO
from cosmic.db.schema import incidents
from cosmic.db.schema_execution import (
    approval_packets,
    fills,
    order_events,
    orders,
    post_trade_reviews,
    trade_intents,
    trading_mandates,
)
from cosmic.db.schema_gold import gold_hfm_decisions
from cosmic.db.schema_market import bars, quotes, sources
from cosmic.db.schema_trading import (
    accounts,
    bridge_commands,
    broker_connections,
    ledger_entries,
    ledger_txns,
    risk_check_runs,
    risk_policies,
)
from cosmic.gold import golds_clock, golds_clock_view, odds, trend_cd
from cosmic.market import data as md
from cosmic.market import gold_holidays
from cosmic.ops.offsite import closed_until
from cosmic.reporting.autopsy import (
    BY_HAND,
    GUARD,
    PORTAL,
    ROBOT,
    STOP,
    TARGET,
    Day,
    Exit,
    Facts,
)
from cosmic.reporting.gold_training import SOURCES, session_of
from cosmic.reporting.size import line as size_line
from cosmic.trading import mandates
from cosmic.trading.brokers.mt5_bridge import BY_ADAPTER
from cosmic.trading.execution.protection import GAP_CREATED_BY
from cosmic.trading.fills import own_result
from cosmic.trading.hand_close import MARK

MINUTE, HOUR = timedelta(minutes=1), timedelta(hours=1)
AT_TARGET = "closed_at_take_profit"  # an exit's first event: the broker's own deal at the target
BY_RULE = "exit_intent_id"  # an exit somebody decided here: the robot, the owner or the gap guard
REQUOTED = "10004"  # MT5's answer to an order at a price that has moved
# The robots' own day began with S141b's release (the owner's decisions of 2026-12-14): a trade
# closed before it is not judged by it.
OWN_DAY_FROM = datetime(2026, 12, 15, 6, 21, tzinfo=UTC)
# A trade's prices are taken as whole when this share of the minutes gold was open has a candle.
WHOLE = Decimal("0.9")
TRENDS_B = re.compile(r"15- and 5-minute trends are (\w+) and (\w+)")
TRENDS_A = re.compile(r"^(4-hour trend .+?): ")


@dataclass(frozen=True)
class Robot:
    key: str  # as robot_starts has it
    name: str
    rule: str
    adapters: frozenset[str]  # its own demos', the ones before the move to Exness included
    before: frozenset[str] = frozenset()  # the rules it had before this one, on the same demos

    @property
    def rules(self) -> frozenset[str]:
        return self.before | {self.rule}


ROBOTS = (
    Robot("ROBOT_A", "Robot A", mandates.GOLD_TREND_BUY, mandates.ROBOT_A_ADAPTERS),
    Robot(  # GC-3: Gold's Clock since January 2027; its card says which rule a trade is of
        "ROBOT_B",
        "Robot B",
        mandates.GOLD_CLOCK,
        frozenset(mandates.ROBOT_B_GOLD),
        frozenset({mandates.GOLD_M1}),
    ),
    *(
        Robot(f"ROBOT_{r.label[-1]}", r.label, rule, frozenset({r.adapter}))
        for rule, r in mandates.ROBOTS_CD.items()
    ),
)


def robot_of(rule: str | None, adapter: str | None) -> Robot | None:
    return next((r for r in ROBOTS if rule in r.rules and adapter in r.adapters), None)


def _d(value: Any) -> Decimal | None:
    return None if value in (None, "") else Decimal(str(value))


def _requoted(event: Any) -> bool:
    """Whether the broker asked for a new price on this order: it refused the whole of it, or the
    rest of a close of which a part was done (``venue_comment``)."""
    said = event.detail or {}
    answer = said.get("reason") if event.to_status == "REJECTED" else said.get("venue_comment")
    return str(answer or "").startswith(REQUOTED)


def _closed_trades(robots: Collection[Robot]) -> Any:
    """The robots' closed trades: each was reviewed when it closed. A self-test's trade carries
    its run's mandate too, and is left out."""
    return (
        select(
            trade_intents,
            post_trade_reviews.c.realized_pnl,
            trading_mandates.c.strategy_key,
            trading_mandates.c.max_loss_per_trade,
            accounts.c.alias,
            accounts.c.broker_adapter,
        )
        .select_from(post_trade_reviews)
        .join(trade_intents, trade_intents.c.id == post_trade_reviews.c.intent_id)
        .join(accounts, accounts.c.id == trade_intents.c.account_id)
        .join(
            trading_mandates,
            trading_mandates.c.id
            == trade_intents.c.details["mandate_id"].astext.cast(trading_mandates.c.id.type),
        )
        .where(
            or_(
                *(
                    and_(
                        trading_mandates.c.strategy_key.in_(sorted(r.rules)),
                        accounts.c.broker_adapter.in_(sorted(r.adapters)),
                    )
                    for r in robots
                )
            ),
            trade_intents.c.effect == "OPEN",
            ~trade_intents.c.details.has_key("self_test"),
            post_trade_reviews.c.realized_pnl.is_not(None),
        )
    )


@dataclass(frozen=True)
class _Records:
    """What a list of trades is read from, each kind in one query."""

    risk: Mapping[uuid.UUID, Any]  # intent -> its newest packet's risk
    decisions: Mapping[uuid.UUID, Any]  # intent (an exit's too) -> the robot's decision
    orders: Mapping[uuid.UUID, list[Any]]  # intent -> its orders
    events: Mapping[uuid.UUID, list[Any]]  # order -> its events, in order
    fills: Mapping[uuid.UUID, list[Any]]  # order -> its fills, as they were applied
    runs: Mapping[uuid.UUID, list[Any]]  # intent -> its risk runs, in order
    bands: Mapping[int, Decimal | None]  # policy version -> R10's limit in bps
    exits: Mapping[uuid.UUID, Any]  # an exit's intent
    sent: Mapping[str, Any]  # entry's client order id -> what its bridge was sent


async def _grouped(conn: AsyncConnection, query: Any, key: str) -> dict[Any, list[Any]]:
    out: dict[Any, list[Any]] = defaultdict(list)
    for r in await conn.execute(query):
        out[getattr(r, key)].append(r)
    return out


def _check(code: str, path: str) -> Any:
    """One figure of a check's detail, from a run's stored results."""
    return func.jsonb_path_query_first(
        risk_check_runs.c.results,
        literal(f'$[*] ? (@.code == "{code}").detail.{path}').op("::")(text("jsonpath")),
    )


async def _records(conn: AsyncConnection, trades: Sequence[Any]) -> _Records:
    ids = [t.id for t in trades]
    of_intents = await _grouped(
        conn,
        select(orders)
        .where(orders.c.intent_id.in_(ids))
        .order_by(orders.c.created_at, orders.c.id),
        "intent_id",
    )
    all_orders = [o for found in of_intents.values() for o in found]
    order_ids = [o.id for o in all_orders]
    events = await _grouped(
        conn,
        select(order_events)
        .where(
            order_events.c.order_id.in_(order_ids),
            or_(
                order_events.c.from_status.is_(None),
                order_events.c.to_status.in_(("ACKNOWLEDGED", "REJECTED")),
            ),
        )
        .order_by(order_events.c.order_id, order_events.c.seq),
        "order_id",
    )
    decided = {
        uuid.UUID(str(e.detail[BY_RULE]))
        for found in events.values()
        for e in found[:1]
        if BY_RULE in (e.detail or {})
    }
    runs = await _grouped(
        conn,
        select(
            risk_check_runs.c.intent_id,
            risk_check_runs.c.stage,
            risk_check_runs.c.policy_version,
            risk_check_runs.c.created_at,
            risk_check_runs.c.context["market"].label("market"),
            _check("R09", "age_s").label("age"),
        )
        .where(risk_check_runs.c.intent_id.in_(ids))
        .order_by(risk_check_runs.c.created_at, risk_check_runs.c.id),
        "intent_id",
    )
    versions = {r.policy_version for found in runs.values() for r in found}
    entries = [o for o in all_orders if o.purpose == "ENTRY"]
    coid = bridge_commands.c.payload["client_order_id"].astext
    sent = []
    if entries:
        sent = list(
            await conn.execute(
                select(
                    coid.label("coid"),
                    bridge_commands.c.payload["attached_sl"].astext.label("stop"),
                    bridge_commands.c.payload["attached_tp"].astext.label("target"),
                ).where(
                    bridge_commands.c.kind == "SUBMIT",
                    bridge_commands.c.created_at >= min(o.created_at for o in entries),
                    bridge_commands.c.created_at <= max(o.created_at for o in entries) + MINUTE,
                    coid.in_([o.client_order_id for o in entries]),
                )
            )
        )
    return _Records(
        risk={
            r.intent_id: r.risk or {}
            for r in await conn.execute(
                select(
                    approval_packets.c.intent_id, approval_packets.c.packet["risk"].label("risk")
                )
                .ext(distinct_on(approval_packets.c.intent_id))
                .where(approval_packets.c.intent_id.in_(ids))
                .order_by(approval_packets.c.intent_id, desc(approval_packets.c.version))
            )
        },
        decisions={
            r.intent_id: r
            for r in await conn.execute(
                select(gold_hfm_decisions).where(
                    gold_hfm_decisions.c.intent_id.in_([*ids, *decided])
                )
            )
        },
        orders=of_intents,
        events=events,
        fills=await _grouped(
            conn,
            select(fills, orders.c.side, orders.c.purpose, orders.c.intent_id)
            .join(orders, orders.c.id == fills.c.order_id)
            .where(fills.c.order_id.in_(order_ids))
            .order_by(fills.c.id),
            "order_id",
        ),
        runs=runs,
        bands={
            r.version: _d(r.band)
            for r in await conn.execute(
                select(
                    risk_policies.c.version,
                    risk_policies.c.params["max_cross_source_deviation_bps"].astext.label("band"),
                ).where(risk_policies.c.version.in_(versions))
            )
        },
        exits={
            r.id: r
            for r in await conn.execute(
                select(
                    trade_intents.c.id,
                    trade_intents.c.plain_summary,
                    trade_intents.c.created_by,
                    trade_intents.c.created_by_kind,
                ).where(trade_intents.c.id.in_(decided))
            )
        },
        sent={r.coid: r for r in sent},
    )


def _own_words(summary: str) -> str:
    """The robot's own reason from its exit's summary: "... of gold: <why>.", "... of gold after
    24 hours." or (Gold's Clock) "... of gold, <why>."."""
    said = re.split(r" of gold[:,]? ", summary, maxsplit=1)[-1]
    return said.rstrip(". ")


def _exit(o: Any, rec: _Records, side: str, plan: Mapping[str, Any]) -> Exit:
    """One closing order: what closed the trade, and the price it was decided at."""
    of = rec.fills[o.id]
    size = sum((f.quantity for f in of), ZERO)
    price = sum((f.quantity * f.price for f in of), ZERO) / size
    at = max(f.filled_at for f in of)
    events = rec.events.get(o.id) or []
    first = (events[0].detail or {}) if events else {}
    stop, target = levels(plan)

    def made(how: str, why: str, due: Decimal | None = None) -> Exit:
        return Exit(at, how, size, price, why, due)

    if o.purpose == "STOP_LOSS":
        return made(STOP, "its stop was hit", stop)
    if o.purpose == "TAKE_PROFIT" or AT_TARGET in first:
        return made(TARGET, "its target was hit", target)
    if MARK in first:
        return made(BY_HAND, "you closed it by hand in MT5")
    by = rec.exits.get(uuid.UUID(str(first[BY_RULE]))) if BY_RULE in first else None
    if by is None:
        return made(ROBOT, "closed by the system; why is not on record")
    if by.created_by_kind == "USER":
        return made(PORTAL, "you closed it from the portal")
    if by.created_by == GAP_CREATED_BY:
        return made(GUARD, "the price had jumped past its stop, so it was closed at once")
    decision = rec.decisions.get(by.id)
    due = None if decision is None else decision.bid if side == "BUY" else decision.ask
    return made(ROBOT, f"the robot closed it: {_own_words(by.plain_summary)}", due)


def levels(plan: Mapping[str, Any]) -> tuple[Decimal | None, Decimal | None]:
    return _d((plan.get("stop_loss") or {}).get("stop_price")), _d(plan.get("take_profit_price"))


def reopens(at: datetime) -> datetime | None:
    """When gold opens again, if it is closed then: for a holiday (SH-1), the weekend or its daily
    break."""
    holiday = gold_holidays.at(at)
    return closed_until(at) if holiday is None else holiday.end


def open_minutes(a: datetime, b: datetime) -> int:
    """The whole clock minutes from ``a`` to ``b`` that gold trades in: never its daily break, the
    weekend or a holiday."""
    t = a.replace(second=0, microsecond=0)
    if t < a:
        t += MINUTE
    n = 0
    while t + MINUTE <= b:
        again = reopens(t)
        if again is not None:
            t = again
            continue
        hour_ends = t.replace(minute=0) + HOUR
        n += (min(hour_ends, b) - t) // MINUTE
        t = hour_ends
    return n


@dataclass(frozen=True)
class Part:
    """A part of a trade's life: from its opening, or from an exit, to its next exit."""

    inst: Any
    side: str
    spread: Decimal | None  # at its decision
    start: datetime
    end: datetime


@dataclass(frozen=True)
class Range:
    """The lowest and highest price a trade could have closed at in one part of its life, and how
    many whole minutes of it have a candle."""

    low: Decimal | None = None
    high: Decimal | None = None
    minutes: int = 0


async def ranges(conn: AsyncConnection, parts: Sequence[Part]) -> list[Range]:
    """Each part's, all in one question, however many trades there are."""
    if not parts:
        return []
    keys = {p.inst.id: SOURCES.get(p.inst.canonical_key) for p in parts}
    known = {
        r.key: r.id
        for r in await conn.execute(
            select(sources.c.key, sources.c.id).where(sources.c.key.in_(set(keys.values())))
        )
    }
    at = DateTime(timezone=True)
    asked = values(
        column("n", Integer),
        column("instrument_id", Uuid),
        column("source_id", Uuid),
        column("a", at),
        column("last", at),
        column("b", at),
        name="asked",
    ).data(
        [
            (n, p.inst.id, known.get(keys[p.inst.id]), p.start, p.end - MINUTE, p.end)
            for n, p in enumerate(parts)
        ]
    )
    candle = (
        select(
            func.min(bars.c.low).label("low"),
            func.max(bars.c.high).label("high"),
            func.count().label("minutes"),
        )
        .where(
            bars.c.instrument_id == asked.c.instrument_id,
            bars.c.source_id == asked.c.source_id,
            bars.c.timeframe == "1m",
            bars.c.open_time >= asked.c.a,
            bars.c.open_time <= asked.c.last,
        )
        .lateral("candle")
    )
    quote = (
        select(
            func.min(quotes.c.bid).label("bid_low"),
            func.max(quotes.c.bid).label("bid_high"),
            func.min(quotes.c.ask).label("ask_low"),
            func.max(quotes.c.ask).label("ask_high"),
        )
        .where(
            quotes.c.instrument_id == asked.c.instrument_id,
            quotes.c.source_id == asked.c.source_id,
            quotes.c.source_ts >= asked.c.a,
            quotes.c.source_ts <= asked.c.b,
        )
        .lateral("quote")
    )
    rows = await conn.execute(
        select(asked.c.n, candle, quote).select_from(asked.join(candle, true()).join(quote, true()))
    )
    out = [Range()] * len(parts)
    for r in rows:
        p = parts[r.n]
        if p.side == "BUY":
            seen = [(r.bid_low, r.bid_high), (r.low, r.high)]
        else:
            seen = [(r.ask_low, r.ask_high)]
            if p.spread is not None and r.low is not None:  # the candles are the bid's
                seen.append((r.low + p.spread, r.high + p.spread))
        whole = [x for x in seen if x[0] is not None]
        if whole:
            out[r.n] = Range(min(x for x, _ in whole), max(x for _, x in whole), int(r.minutes))
    return out


@dataclass(frozen=True)
class _Went:
    worst: Decimal | None
    best: Decimal | None
    holes: bool


def _went(
    side: str,
    entry: Decimal,
    filled: Decimal,
    opened: datetime,
    exits: Sequence[tuple[Exit, Range]],
) -> _Went:
    """The trade's worst and best moment in USD, before costs: what was still open at that
    moment's price, with what had been closed before it."""
    sign = 1 if side == "BUY" else -1
    held, taken, start = filled, ZERO, opened
    worst = best = None
    seen, minutes = 0, 0
    for x, of in exits:
        seen += of.minutes
        minutes += open_minutes(start, x.at)
        if of.low is not None and of.high is not None:
            moments = [taken + sign * (p - entry) * held for p in (of.low, of.high, x.price)]
            worst = min([*moments, ZERO if worst is None else worst])
            best = max([*moments, ZERO if best is None else best])
        taken += sign * (x.price - entry) * x.ounces
        held -= x.ounces
        start = x.at
    return _Went(worst, best, Decimal(seen) < minutes * WHOLE)


async def _stalls(
    conn: AsyncConnection, trades: Sequence[tuple[str, datetime, datetime]]
) -> list[tuple[str, ...]]:
    """For each trade (its adapter, when it opened and closed): the system's own alarms, open
    while it was, that its terminal's prices had stopped coming. Only its own terminal: when
    another one is off, the market data comes from the next (``mt5_bridge.MARKET_BRIDGES``)."""
    if not trades:
        return []
    bridges = {a: BY_ADAPTER[a].name for a, _, _ in trades if a in BY_ADAPTER}
    slots = {
        r.id: r.slot
        for r in await conn.execute(
            select(broker_connections.c.id, broker_connections.c.slot).where(
                broker_connections.c.slot.in_(set(bridges.values()))
            )
        )
    }
    keys = {f"broker.connection:{key}": slot for key, slot in slots.items()}
    for name in bridges.values():
        keys[f"data.bridge_offline:{name}"] = keys[f"data.fast_lane_silent:{name}"] = name
    rows = list(
        await conn.execute(
            select(
                incidents.c.dedup_key,
                incidents.c.title,
                incidents.c.opened_at,
                incidents.c.resolved_at,
            )
            .where(
                incidents.c.dedup_key.in_(keys),
                incidents.c.opened_at <= max(b for _, _, b in trades),
                or_(
                    incidents.c.resolved_at.is_(None),
                    incidents.c.resolved_at >= min(a for _, a, _ in trades),
                ),
                # a terminal whose Algo Trading is off still sends its prices
                or_(
                    ~incidents.c.dedup_key.like("broker.connection:%"),
                    incidents.c.title.like("%: DOWN%"),
                ),
            )
            .order_by(incidents.c.opened_at)
        )
    )
    out = []
    for adapter, a, b in trades:
        own = bridges.get(adapter)
        out.append(
            tuple(
                f"its terminal's prices stopped on {r.opened_at:%d %b %H:%M} UTC"
                for r in rows
                if keys[r.dedup_key] == own
                and r.opened_at <= b
                and (r.resolved_at is None or r.resolved_at >= a)
            )[:1]
        )
    return out


async def _day_starts(
    conn: AsyncConnection, asked: Mapping[uuid.UUID, tuple[uuid.UUID, datetime, datetime]]
) -> dict[uuid.UUID, Decimal]:
    """For each trade (its demo, its day's start, when it closed), all in one question: its demo's
    balance when that day began, as R08 had it when the trade closed
    (``AccountState.day_start_balance``): the money given to it until then (its START's, on its
    first day) and its results closed before that day. A trade open then counts for nothing: the
    books hold a CFD as paid in full, so their cash alone would be far off."""
    if not asked:
        return {}
    at = DateTime(timezone=True)
    t = values(
        column("trade", Uuid),
        column("account_id", Uuid),
        column("day", at),
        column("closed", at),
        name="t",
    ).data([(trade, *of) for trade, of in asked.items()])
    given = (
        select(func.coalesce(func.sum(ledger_entries.c.amount), 0))
        .join(ledger_txns, ledger_txns.c.id == ledger_entries.c.txn_id)
        .where(
            ledger_entries.c.account_id == t.c.account_id,
            ledger_entries.c.book == "CASH",
            ledger_txns.c.kind != "FILL",
            ledger_txns.c.created_at <= t.c.closed,
        )
        .scalar_subquery()
    )
    made = (
        select(func.coalesce(func.sum(fills.c.realized_pnl), 0))
        .join(orders, orders.c.id == fills.c.order_id)
        .where(orders.c.account_id == t.c.account_id, fills.c.filled_at < t.c.day)
        .scalar_subquery()
    )
    rows = await conn.execute(select(t.c.trade, given.label("given"), made.label("made")))
    return {r.trade: Decimal(r.given) + Decimal(r.made) for r in rows}


async def _days(
    conn: AsyncConnection, trades: Sequence[tuple[Any, datetime]]
) -> dict[uuid.UUID, Day]:
    """Each trade's robot's own day (UTC) once it had closed: the results of its run's trades
    closed that day, up to and with this one, by their own fills, and its daily limit then."""
    if not trades:
        return {}
    first = min(mandates.day_start(at) for _, at in trades)
    entry = orders.c.purpose == "ENTRY"
    value = fills.c.quantity * fills.c.price
    paid = case((orders.c.side == "SELL", value), else_=-value) - fills.c.fee
    closed_at = func.max(fills.c.filled_at).filter(~entry)
    rows = await conn.execute(
        select(
            trade_intents.c.id,
            trade_intents.c.details["mandate_id"].astext.label("run"),
            func.sum(paid).label("net"),
            closed_at.label("at"),
        )
        .join(orders, orders.c.id == fills.c.order_id)
        .join(trade_intents, trade_intents.c.id == orders.c.intent_id)
        .join(post_trade_reviews, post_trade_reviews.c.intent_id == trade_intents.c.id)
        .where(trade_intents.c.account_id.in_({t.account_id for t, _ in trades}))
        .group_by(trade_intents.c.id)
        .having(closed_at >= first)
    )
    by_run: dict[str, list[tuple[datetime, Decimal]]] = defaultdict(list)
    for r in rows:
        if r.run is not None:
            by_run[r.run].append((r.at, Decimal(r.net)))
    judged = [(t, at) for t, at in trades if at >= OWN_DAY_FROM]
    began = await _day_starts(
        conn,
        {
            t.id: (t.account_id, mandates.day_start(at), at)
            for t, at in judged
            if t.strategy_key in mandates.RULE_DAILY_LOSS_PCT
        },
    )
    out: dict[uuid.UUID, Day] = {}
    for t, at in judged:
        day = mandates.day_start(at)
        if t.id in began:
            limit = trend_cd.day_limit(trend_cd.profile_of(t.strategy_key), began[t.id])
        else:
            limit = mandates.RULE_DAILY_LOSS_LIMIT.get(t.strategy_key)
        if limit is None:
            continue
        run = by_run[str(t.details["mandate_id"])]
        out[t.id] = Day(sum((net for x, net in run if day <= x <= at), ZERO), limit)
    return out


def why(rule: str, decision: Any | None, t: Any) -> str:
    """Why this rule said so, in its own words: for Gold's Clock the hour alone; for Robot B's old
    rule what it wrote of the trade (its decision's first line is its model's odds); for the others
    the decision's first line, without its label."""
    if rule == mandates.GOLD_CLOCK:
        return (
            f"{golds_clock.NAME} buys at 11:00 New York on every day gold trades, whatever the "
            f"price did ({golds_clock.NO_EVIDENCE})"
        )
    trends = TRENDS_B.search(t.thesis or "")
    if trends:
        return (
            f"the 15- and 5-minute trends were {trends[1]} and {trends[2]}, and the 1-minute "
            "momentum had just turned with them"
        )
    said = str((decision.reasons or [""])[0]) if decision is not None else ""
    said = said.split("): ", 1)[-1] if said else str(t.thesis)
    return said[:300]


def _trends(t: Any) -> str | None:
    """The trends its rule read, as it recorded them (text only)."""
    found = TRENDS_B.search(t.thesis or "")
    if found:
        return f"15-minute trend {found[1]}, 5-minute trend {found[2]}"
    for e in (t.details or {}).get("evidence") or []:
        found = TRENDS_A.match(str(e.get("summary") or ""))
        if found:
            return found[1]
    return None


def _risk_limit(t: Any) -> Decimal | None:
    """The most its robot could plan to lose on it: its share of the balance then (Robots B, C
    and D), else its run's amount a trade."""
    details = t.details or {}
    share = details.get("risk_budget") or (details.get("share_size") or {}).get("budget")
    return _d(share) or _d(t.max_loss_per_trade)


def spread_of(decision: Any | None) -> Decimal | None:
    if decision is None or decision.bid is None or decision.ask is None:
        return None
    return _d(decision.ask - decision.bid)


async def _read(conn: AsyncConnection, trades: Sequence[Any]) -> list[Facts]:
    """These trades' facts, in as many questions for a hundred trades as for one."""
    if not trades:
        return []
    rec = await _records(conn, trades)
    insts = {i: await md.instrument_by_id(conn, i) for i in {t.instrument_id for t in trades}}
    found = []
    for t in trades:
        inst = insts[t.instrument_id]
        filled = {o.id: rec.fills.get(o.id) or [] for o in rec.orders.get(t.id) or []}
        entry = next((o for o in rec.orders.get(t.id) or [] if o.purpose == "ENTRY"), None)
        opened = [] if entry is None else filled[entry.id]
        closing = [o for o in rec.orders.get(t.id) or [] if o.purpose != "ENTRY" and filled[o.id]]
        if entry is None or not opened or not closing:
            continue  # reviewed with nothing filled: no trade
        plan = t.management_plan or {}
        exits = tuple(sorted((_exit(o, rec, t.side, plan) for o in closing), key=lambda x: x.at))
        found.append((t, inst, entry, opened, min(f.filled_at for f in opened), exits, filled))
    days = await _days(conn, [(t, exits[-1].at) for t, *_, exits, _ in found])
    stalls = await _stalls(
        conn, [(t.broker_adapter, at, exits[-1].at) for t, _, _, _, at, exits, _ in found]
    )
    went_to = iter(
        await ranges(
            conn,
            [
                Part(inst, t.side, spread_of(rec.decisions.get(t.id)), start, x.at)
                for t, inst, _, _, at, exits, _ in found
                for start, x in zip([at, *(x.at for x in exits)], exits, strict=False)
            ],
        )
    )
    out = []
    for (t, inst, entry, opened, at, exits, filled), stalled in zip(found, stalls, strict=True):
        robot = robot_of(t.strategy_key, t.broker_adapter)
        assert robot is not None  # the query took only the robots'
        stop, target = levels(t.management_plan or {})
        decision = rec.decisions.get(t.id)
        bid = None if decision is None else decision.bid
        ask = None if decision is None else decision.ask
        size = sum((f.quantity for f in opened), ZERO)
        price = sum((f.quantity * f.price for f in opened), ZERO) / size
        of_trade = sorted((f for found in filled.values() for f in found), key=lambda f: f.id)
        own = own_result(of_trade, base=inst.base, quote=inst.quote)
        went = _went(t.side, price, size, at, [(x, next(went_to)) for x in exits])
        runs = rec.runs.get(t.id) or []
        proposed = next((r for r in runs if r.stage == "PRE_APPROVAL"), None)
        sent_run = next(
            (
                r
                for r in reversed(runs)
                if r.stage == "PRE_SUBMISSION"
                and (entry.submitted_at is None or r.created_at <= entry.submitted_at)
            ),
            proposed,
        )
        events = [e for o in rec.orders.get(t.id) or [] for e in rec.events.get(o.id) or []]
        ms = next(
            (
                e.detail["speed_total_ms"]
                for e in rec.events.get(entry.id) or []
                if (e.detail or {}).get("speed_total_ms") is not None
            ),
            None,
        )
        protected = next(
            (o for o in rec.orders.get(t.id) or [] if o.purpose == "STOP_LOSS" and o.stop_price),
            None,
        )
        command = rec.sent.get(entry.client_order_id)
        risk = rec.risk.get(t.id) or {}
        out.append(
            Facts(
                intent_id=t.id,
                code=t.trade_code,
                robot=robot.name,
                account=t.alias,
                side=t.side,
                ounces=t.quantity,
                limit=t.limit_price,
                stop=stop,
                target=target,
                risk=_d(risk.get("estimated_max_loss")),
                risk_pct=_d(risk.get("estimated_max_loss_pct_of_equity")),
                why=why(t.strategy_key, decision, t),
                risk_limit=_risk_limit(t),
                filled=size,
                filled_side=entry.side,
                entry=price,
                opened=at,
                exits=exits,
                net=Decimal(str(t.realized_pnl)) if own is None else own,
                costs=sum((f.fee for f in of_trade if f.fee_currency == inst.quote), ZERO),
                bid=bid,
                ask=ask,
                session=session_of(at),
                trends=_trends(t),
                price_age=None if proposed is None else _d(proposed.age),
                gap=None if sent_run is None else _d((sent_run.market or {}).get("deviation_bps")),
                gap_limit=None if sent_run is None else rec.bands.get(sent_run.policy_version),
                sent_stop=_d(command.stop)
                if command is not None and command.stop is not None
                else None
                if protected is None
                else protected.stop_price,
                sent_target=None if command is None else _d(command.target),
                sent_ms=None if ms is None else int(ms),
                requotes=sum(_requoted(e) for e in events),
                worst=went.worst,
                best=went.best,
                holes=went.holes,
                stalls=stalled,
                day=days.get(t.id),
                rule=golds_clock_view.which(t.strategy_key),
                sized=size_line(
                    t.details or {},
                    t.quantity,
                    t.strategy_key in odds.RULES,
                    None if stop is None else t.limit_price - stop,
                ),
            )
        )
    return out


async def closed(
    conn: AsyncConnection,
    robots: Collection[Robot] = ROBOTS,
    *,
    limit: int,
    offset: int = 0,
) -> tuple[list[Facts], bool]:
    """These robots' closed trades, the newest first, and whether there are older ones."""
    rows = list(
        await conn.execute(
            _closed_trades(robots)
            .order_by(desc(post_trade_reviews.c.created_at), desc(post_trade_reviews.c.id))
            .limit(limit + 1)
            .offset(offset)
        )
    )
    return await _read(conn, rows[:limit]), len(rows) > limit


async def between(
    conn: AsyncConnection, robots: Collection[Robot], since: datetime, until: datetime
) -> list[Facts]:
    """These robots' trades that closed from ``since`` to ``until``, in the order they closed;
    dated by the last fill that closed each, as the bot's /week and the morning report date them."""
    # read once and joined: an order's trade has no index (S141f), so never asked for each trade
    ended = (
        select(orders.c.intent_id, func.max(fills.c.filled_at).label("at"))
        .join(fills, fills.c.order_id == orders.c.id)
        .where(orders.c.purpose != "ENTRY", fills.c.filled_at >= since)
        .group_by(orders.c.intent_id)
        .having(func.max(fills.c.filled_at) < until)
        .subquery("ended")
    )
    rows = await conn.execute(
        _closed_trades(robots)
        .join(ended, ended.c.intent_id == trade_intents.c.id)
        .order_by(ended.c.at, trade_intents.c.id)
    )
    return await _read(conn, list(rows))


async def one(conn: AsyncConnection, trade_code: str) -> Facts | None:
    """One closed trade by its code, when it is a robot's."""
    rows = await conn.execute(
        _closed_trades(ROBOTS).where(trade_intents.c.trade_code == trade_code)
    )
    found = await _read(conn, list(rows))
    return found[0] if found else None
