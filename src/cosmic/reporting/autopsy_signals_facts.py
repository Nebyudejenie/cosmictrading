"""The robots' signals that became no trade, as the records have them (``autopsy_signals``; TA-2,
ADR-063). It only reads; never from ``cosmic.trading`` or a robot's step.

- **A signal** is a decision of a robot (its rule on its own demo, as in ``autopsy_facts``) that
  says BUY or SELL and led to no filled entry. Robot B's old 1-minute rule wrote some decisions
  before it had read its rule (paused, stopped for today, no price): their side is its forecast's
  setup on that candle, which is stored whether it ran or not.
- **Gold's Clock has one signal a day,** whatever its looks in that minute wrote: its last try, or
  the one row that says why there was none.
- **Not decided yet** (its order may still fill) is not a signal here until it is.
- **Its stop and target** are its proposal's. Of one stopped before that they are worked out by the
  rule's own arithmetic: from the stop distance its robot had set, else from the candles it had
  then (Robots A, C and D: the 15-minute ones; Gold's Clock: its hours), else (Robot B's old rule)
  from the price then.
- **What the price did after** comes from its broker's stored 1-minute candles, from the minute it
  was decided in: the first that touched its stop or its target, both in one candle counted as the
  stop, at most 24 hours (Gold's Clock: until its time out, 02:00 New York). The candles are the
  bid's: a BUY closes at it, a SELL at the ask, so with the spread of its decision. Where candles
  are missing before that, it is not known."""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, case, desc, exists, func, or_, select, tuple_
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.db.schema_execution import (
    fills,
    order_events,
    orders,
    trade_intents,
    trading_mandates,
)
from cosmic.db.schema_gold import gold_hfm_decisions, gold_predictions
from cosmic.db.schema_market import bars, instruments, sources
from cosmic.db.schema_trading import accounts, risk_check_runs
from cosmic.gold import golds_clock, golds_clock_view, probability, trend_buy, trend_test
from cosmic.gold.home import EXNESS_GOLD, HFM_GOLD
from cosmic.market import hfm_candles
from cosmic.reporting.autopsy_facts import (
    MINUTE,
    ROBOTS,
    WHOLE,
    Robot,
    levels,
    open_minutes,
    robot_of,
    why,
)
from cosmic.reporting.autopsy_signals import (
    AFTER_STOP,
    ENDS,
    HELD,
    HOLD,
    MISSED,
    NO_DATA,
    OPEN,
    REFUSED,
    SILENT,
    STOPPED,
    TARGET,
    TIME,
    After,
    Plan,
    Signal,
    Stop,
    line,
    proposal,
)
from cosmic.reporting.gold_training import SOURCES, session_of
from cosmic.trading import mandates
from cosmic.trading.brokers.mt5_bridge import BY_ADAPTER

SIDES = ("BUY", "SELL")
B, CLOCK = mandates.GOLD_M1, mandates.GOLD_CLOCK
TIME_OUT = "02:00 New York"  # Gold's Clock's
QUARTER = timedelta(minutes=15)
CANDLE = {B: ("1m", MINUTE)}  # what a rule decides on; the others: every 15 minutes
NO_CANDLE = frozenset({CLOCK})  # by the hour: it writes down each day without a trade itself
BATCH = 300  # decisions read at a time
SOON = timedelta(seconds=20)  # a decision this early in its minute: that minute's candle counts
LAG = timedelta(minutes=2)  # the newest candles may not be stored yet

_line = gold_hfm_decisions.c.reasons[-1].astext  # its own line: the last its robot wrote
_side = case(
    (gold_hfm_decisions.c.decision.in_(SIDES), gold_hfm_decisions.c.decision),
    else_=gold_predictions.c.setup,
)


def _signals(robots: Collection[Robot]) -> Any:
    """The robots' decisions with a side that no fill followed, and what became of each."""
    d, i, o, m = gold_hfm_decisions.c, trade_intents.c, orders.c, trading_mandates.c
    e = order_events.c
    later = gold_hfm_decisions.alias("later")
    of_the_day = or_(  # Gold's Clock: the last of its minute's rows speaks for the day
        m.strategy_key != CLOCK,
        ~exists().where(
            later.c.mandate_id == d.mandate_id,
            later.c.decision.in_(SIDES),
            later.c.bar > d.bar,
            later.c.bar < d.bar + MINUTE,
        ),
    )
    filled = exists().where(fills.c.order_id == o.id)
    answer = (  # its refusal, or its broker's words on an order it did not fill
        select(func.coalesce(e.detail["reason"].astext, e.detail["venue_comment"].astext))
        .where(
            e.order_id == o.id, or_(e.to_status == "REJECTED", e.detail.has_key("venue_comment"))
        )
        .order_by(desc(e.seq))
        .limit(1)
        .scalar_subquery()
    )
    speed = (
        select(e.detail["speed_total_ms"].astext)
        .where(e.order_id == o.id, e.detail.has_key("speed_total_ms"))
        .order_by(e.seq)
        .limit(1)
        .scalar_subquery()
    )
    return (
        select(
            d.id,
            d.at,
            d.bar,
            d.bid,
            d.ask,
            d.ounces,
            d.stop_distance,
            d.reasons,
            _line.label("line"),
            _side.label("side"),
            m.id.label("run"),
            m.strategy_key,
            accounts.c.alias,
            accounts.c.broker_adapter,
            gold_predictions.c.bid.label("then_bid"),
            gold_predictions.c.ask.label("then_ask"),
            gold_predictions.c.features,
            i.id.label("intent_id"),
            i.effect,
            i.status,
            i.status_reason,
            i.trade_code,
            i.quantity,
            i.limit_price,
            i.management_plan,
            i.thesis,
            i.details,
            answer.label("answer"),
            speed.label("speed"),
        )
        .select_from(gold_hfm_decisions)
        .join(trading_mandates, m.id == d.mandate_id)
        .join(accounts, accounts.c.id == m.account_id)
        .outerjoin(trade_intents, i.id == d.intent_id)
        .outerjoin(orders, and_(o.intent_id == i.id, o.purpose == "ENTRY"))
        .outerjoin(
            gold_predictions,
            and_(
                m.strategy_key == B,
                gold_predictions.c.bar == d.bar,
                gold_predictions.c.model == probability.MODEL.version,
            ),
        )
        .where(
            or_(
                *(
                    and_(
                        m.strategy_key.in_(sorted(r.rules)),
                        accounts.c.broker_adapter.in_(sorted(r.adapters)),
                    )
                    for r in robots
                )
            ),
            _side.in_(SIDES),
            of_the_day,
            or_(
                d.intent_id.is_(None),
                i.effect != "OPEN",  # on this candle it closed what it held
                and_(i.status.not_in(mandates.IN_FLIGHT), ~filled),
            ),
        )
    )


async def _at_send(conn: AsyncConnection, intents: Collection[uuid.UUID]) -> dict[uuid.UUID, str]:
    """What the checks just before sending refused a proposal for: its newest failed run's checks,
    as a proposal's own refusal is written."""
    if not intents:
        return {}
    runs = await conn.execute(
        select(risk_check_runs.c.intent_id, risk_check_runs.c.results)
        .ext(distinct_on(risk_check_runs.c.intent_id))
        .where(
            risk_check_runs.c.intent_id.in_(intents),
            risk_check_runs.c.stage == "PRE_SUBMISSION",
            risk_check_runs.c.decision == "FAIL",
        )
        .order_by(risk_check_runs.c.intent_id, desc(risk_check_runs.c.created_at))
    )
    out = {}
    for r in runs:
        failed = [x for x in r.results or [] if x.get("status") != "PASS"]
        said = "; ".join(f"{x.get('code')}: {x.get('message')}" for x in failed)
        if said:
            out[r.intent_id] = said
    return out


async def _first_ends(conn: AsyncConnection, runs: Collection[uuid.UUID]) -> set[uuid.UUID]:
    """Of each run that stopped for good, the first signal that met it."""
    if not runs:
        return set()
    q = _signals(ROBOTS).subquery()
    return set(
        (
            await conn.execute(
                select(q.c.id)
                .ext(distinct_on(q.c.run))
                .where(
                    q.c.run.in_(runs),
                    q.c.intent_id.is_(None),
                    q.c.line.op("~")("^WAIT — (stopped for good|loss limit|target reached): "),
                )
                .order_by(q.c.run, q.c.at, q.c.id)
            )
        ).scalars()
    )


def _stop(r: Any, at_send: Mapping[uuid.UUID, str]) -> Stop:
    if r.intent_id is None:
        return line(r.line or "")
    if r.effect != "OPEN":
        return Stop(None, HELD)
    return proposal(
        r.status, r.status_reason or "", at_send=at_send.get(r.intent_id), answer=r.answer
    )


async def _sorted(conn: AsyncConnection, rows: Sequence[Any]) -> list[tuple[Any, Stop]]:
    """Each decision with what stopped it. Only the first that meets a stop for good keeps its
    card; the later ones are counted."""
    at_send = await _at_send(
        conn, {r.intent_id for r in rows if r.intent_id and r.status != "NON_EXECUTABLE"}
    )
    found = [(r, _stop(r, at_send)) for r in rows]
    first = await _first_ends(
        conn, {r.run for r, stop in found if stop.what in ENDS and r.intent_id is None}
    )
    return [
        (r, Stop(None, AFTER_STOP, stop.why))
        if stop.what in ENDS and r.intent_id is None and r.id not in first
        else (r, stop)
        for r, stop in found
    ]


class _Gold:
    """The brokers' gold in this database: its stored candles and its price step."""

    def __init__(self) -> None:
        self._known: dict[str, Any] = {}

    async def of(self, conn: AsyncConnection, adapter: str) -> Any | None:
        bridge = BY_ADAPTER.get(adapter)
        key = EXNESS_GOLD if bridge is not None and bridge.venue == "EXNESS" else HFM_GOLD
        if key not in self._known:
            self._known[key] = (
                await conn.execute(
                    select(
                        instruments.c.id,
                        instruments.c.tick_size,
                        select(sources.c.id)
                        .where(sources.c.key == SOURCES[key])
                        .scalar_subquery()
                        .label("source"),
                    ).where(instruments.c.canonical_key == key)
                )
            ).first()
        return self._known[key]


def _candles(gold: Any, timeframe: str) -> Any:
    return (
        bars.c.instrument_id == gold.id,
        bars.c.source_id == gold.source,
        bars.c.timeframe == timeframe,
    )


async def _last(
    conn: AsyncConnection, gold: Any, timeframe: str, until: datetime, n: int
) -> list[hfm_candles.Candle]:
    """The last complete candles that had opened by then, oldest first."""
    rows = await conn.execute(
        select(
            bars.c.open_time,
            bars.c.open,
            bars.c.high,
            bars.c.low,
            bars.c.close,
            bars.c.volume,
            bars.c.is_complete,
        )
        .where(*_candles(gold, timeframe), bars.c.is_complete, bars.c.open_time <= until)
        .order_by(desc(bars.c.open_time))
        .limit(n)
    )
    return [hfm_candles.Candle(*r) for r in reversed(list(rows))]


async def _atr(conn: AsyncConnection, gold: Any, bar: datetime) -> float | None:
    """The 15-minute ATR as the rule of Robots A, C and D had it at that candle: from as many
    candles as its step reads."""
    candles = await _last(conn, gold, "15m", bar, trend_test.M15_CANDLES)
    if not candles or candles[-1].open_time != bar:
        return None
    read = trend_buy._fifteen(candles)
    return None if read is None else read[0]


async def _average_day(conn: AsyncConnection, gold: Any, at: datetime) -> Decimal | None:
    """One average day as Gold's Clock had it then, from as many hours as its step reads."""
    hours = await _last(conn, gold, "1h", at, golds_clock.HOURS)
    found = golds_clock.average_day(hours, at)
    return None if isinstance(found, str) else found.distance


async def _plan(conn: AsyncConnection, gold: Any | None, r: Any) -> Plan | None:
    """The trade it would have been, or None when nothing says."""
    if r.intent_id is not None:
        stop, target = levels(r.management_plan or {})
        if r.limit_price is None or stop is None or target is None:
            return None
        return Plan(r.limit_price, stop, target, True)
    bid, ask = _price(r)
    if gold is None or gold.tick_size is None or bid is None or ask is None:
        return None
    found: Any
    if r.strategy_key == B:
        found = probability.levels(probability.MODEL, r.side, bid, ask, gold.tick_size)
    elif r.strategy_key == CLOCK:
        day = r.stop_distance or await _average_day(conn, gold, r.at)
        if day is None:
            return None
        found = golds_clock.levels(day, bid, ask, gold.tick_size, trend_test.SLIPPAGE)
    else:
        atr = (
            float(r.stop_distance / trend_buy.STOP_ATR)
            if r.stop_distance
            else await _atr(conn, gold, r.bar)
        )
        if atr is None:
            return None
        found = trend_buy.levels(atr, bid, ask, gold.tick_size, trend_test.SLIPPAGE, r.side)
    if isinstance(found, str):  # its own filter would have said no: no trade to follow
        return None
    set_by_it = r.strategy_key != B and r.stop_distance is not None  # B's is its model's, always
    return Plan(found.limit, found.stop, found.take_profit, set_by_it)


def _price(r: Any) -> tuple[Decimal | None, Decimal | None]:
    """The price then: its decision's, else (Robot B's old rule) its forecast's on that candle."""
    if r.bid is not None and r.ask is not None:
        return r.bid, r.ask
    return r.then_bid, r.then_ask


async def after(
    conn: AsyncConnection,
    gold: Any,
    *,
    side: str,
    plan: Plan,
    spread: Decimal,
    at: datetime,
    now: datetime,
    until: datetime | None = None,
) -> After:
    """Which came first after ``at``: its target or its stop. ``until``: when its rule closes a
    trade; None: after ``HOLD``."""
    start = at.replace(second=0, microsecond=0)
    if at - start > SOON:
        start += MINUTE
    end = at + HOLD if until is None else until
    if side == "BUY":
        hit_stop, hit_target = bars.c.low <= plan.stop, bars.c.high >= plan.target
    else:  # it closes at the ask
        hit_stop = bars.c.high + spread >= plan.stop
        hit_target = bars.c.low + spread <= plan.target
    of = (*_candles(gold, "1m"), bars.c.open_time >= start, bars.c.open_time < end)
    touched = (
        await conn.execute(
            select(
                func.min(bars.c.open_time).filter(hit_stop).label("stop"),
                func.min(bars.c.open_time).filter(hit_target).label("target"),
            ).where(*of)
        )
    ).one()
    came = min((t for t in (touched.stop, touched.target) if t is not None), default=None)
    over = end if came is None else came
    due = max(start, min(end, now - LAG)) if came is None else came
    last = (
        await conn.execute(
            select(bars.c.close, func.count().over().label("minutes"))
            .where(*of, bars.c.open_time < over)
            .order_by(desc(bars.c.open_time))
            .limit(1)
        )
    ).first()
    if (0 if last is None else last.minutes) < open_minutes(start, due) * WHOLE:
        return After(NO_DATA)
    if came is not None:
        if came == touched.stop:  # both in one candle count as the stop
            return After(STOPPED, came + MINUTE, plan.stop)
        return After(TARGET, came + MINUTE, plan.target)
    if now < end:
        return After(OPEN)
    if last is None:  # gold was closed for all of it
        return After(NO_DATA)
    return After(TIME, end, last.close if side == "BUY" else last.close + spread)


def _why(r: Any) -> str:
    """Why its rule said trade, in its own words."""
    if r.intent_id is not None or r.strategy_key == CLOCK:
        return why(r.strategy_key, r, r)
    if r.strategy_key == B:
        f = r.features or {}
        return (
            f"the 15- and 5-minute trends were {f.get('m15')} and {f.get('m5')}, and the 1-minute "
            "momentum had just turned with them"
        )
    return str((r.reasons or [""])[0]).split("): ", 1)[-1][:300]


async def _read(
    conn: AsyncConnection, found: Iterable[tuple[Any, Stop]], now: datetime
) -> list[Signal]:
    out, brokers = [], _Gold()
    for r, stop in found:
        robot = robot_of(r.strategy_key, r.broker_adapter)
        assert robot is not None  # the query took only the robots'
        gold = await brokers.of(conn, r.broker_adapter)
        bid, ask = _price(r)
        plan = await _plan(conn, gold, r)
        out_at = golds_clock.close_time(r.at) if r.strategy_key == CLOCK else None
        then = None
        if plan is not None and gold is not None and bid is not None and ask is not None:
            then = await after(
                conn, gold, side=r.side, plan=plan, spread=ask - bid, at=r.at, now=now, until=out_at
            )
        out.append(
            Signal(
                id=r.id,
                robot=robot.name,
                account=r.alias,
                at=r.at,
                side=r.side,
                stop=stop,
                why=_why(r),
                bid=bid,
                ask=ask,
                session=session_of(r.at),
                plan=plan,
                ounces=r.quantity if r.intent_id is not None else r.ounces,
                sent_ms=None if r.speed is None else int(r.speed),
                code=r.trade_code,
                intent_id=r.intent_id,
                after=then,
                rule=golds_clock_view.which(r.strategy_key),
                time_out=TIME_OUT if out_at is not None else "",
            )
        )
    return out


async def cards(
    conn: AsyncConnection,
    robots: Collection[Robot] = ROBOTS,
    *,
    now: datetime,
    kind: str | None = None,
    limit: int,
    offset: int = 0,
) -> tuple[list[Signal], bool]:
    """These robots' refused and missed signals (``kind``: only one of the two), the newest first,
    and whether there are older ones."""
    d = gold_hfm_decisions.c
    q = _signals(robots).order_by(desc(d.at), desc(d.id)).limit(BATCH)
    found: list[tuple[Any, Stop]] = []
    last: Any = None
    while len(found) <= offset + limit:
        rows = list(
            await conn.execute(
                q if last is None else q.where(tuple_(d.at, d.id) < tuple_(last.at, last.id))
            )
        )
        found += [
            (r, stop)
            for r, stop in await _sorted(conn, rows)
            if stop.kind is not None and kind in (None, stop.kind)
        ]
        if len(rows) < BATCH:
            break
        last = rows[-1]
    page = found[offset : offset + limit]
    return await _read(conn, page, now), len(found) > offset + limit


async def _silent(
    conn: AsyncConnection, robots: Collection[Robot], since: datetime, until: datetime
) -> dict[str, int]:
    """For each robot, the candles of its rule that closed from ``since`` to ``until`` while it had
    a run, and that it wrote no decision on (its terminal, or this system, was not there)."""
    out: dict[str, int] = defaultdict(int)
    m, d = trading_mandates.c, gold_hfm_decisions.c
    for robot, rule in ((r, key) for r in robots for key in sorted(r.rules - NO_CANDLE)):
        timeframe, long = CANDLE.get(rule, ("15m", QUARTER))
        source = hfm_candles.FEED
        inst = select(instruments.c.id).where(instruments.c.canonical_key == source.instrument)
        of = select(sources.c.id).where(sources.c.key == source.source)
        out[robot.name] += int(
            await conn.scalar(
                select(func.count())
                .select_from(trading_mandates)
                .join(accounts, accounts.c.id == m.account_id)
                .join(
                    bars,
                    and_(
                        bars.c.instrument_id == inst.scalar_subquery(),
                        bars.c.source_id == of.scalar_subquery(),
                        bars.c.timeframe == timeframe,
                        bars.c.is_complete,
                        bars.c.open_time >= since - long,
                        bars.c.open_time < until - long,
                        bars.c.open_time > m.granted_at - long,
                        or_(m.ended_at.is_(None), bars.c.open_time < m.ended_at - long),
                    ),
                )
                .where(
                    m.strategy_key == rule,
                    accounts.c.broker_adapter.in_(sorted(robot.adapters)),
                    ~exists().where(d.mandate_id == m.id, d.bar == bars.c.open_time),
                )
            )
            or 0
        )
    return out


@dataclass(frozen=True)
class Tally:
    """A robot's signals and candles of a period that made no trade, by what stopped them. Only
    the refused and the missed have a card."""

    refused: Counter[str] = field(default_factory=Counter)
    missed: Counter[str] = field(default_factory=Counter)
    others: Counter[str] = field(default_factory=Counter)


async def tally(
    conn: AsyncConnection, robots: Collection[Robot], since: datetime, until: datetime
) -> dict[str, Tally]:
    """Each robot's from ``since`` to ``until``; a robot with none is not in it."""
    d = gold_hfm_decisions.c
    rows = list(await conn.execute(_signals(robots).where(d.at >= since, d.at < until)))
    out: dict[str, Tally] = defaultdict(Tally)
    for r, stop in await _sorted(conn, rows):
        robot = robot_of(r.strategy_key, r.broker_adapter)
        assert robot is not None
        of = out[robot.name]
        {REFUSED: of.refused, MISSED: of.missed}.get(stop.kind or "", of.others)[stop.what] += 1
    for name, n in (await _silent(conn, robots, since, until)).items():
        if n:
            out[name].others[SILENT] = n
    return dict(out)
