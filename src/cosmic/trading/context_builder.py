"""Build an immutable RiskContext from the database (read inside the caller's transaction)."""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import ColumnElement, and_, desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.errors import ConflictError
from cosmic.core.labels import DataLabel
from cosmic.core.money import ZERO
from cosmic.db.schema import incidents
from cosmic.db.schema_execution import (
    fills,
    post_trade_reviews,
    trade_intents,
    trading_mandates,
)
from cosmic.db.schema_execution import orders as orders_t
from cosmic.db.schema_market import instruments
from cosmic.db.schema_trading import equity_snapshots, ledger_entries, ledger_txns, positions
from cosmic.market import data as md
from cosmic.trading import ledger, live
from cosmic.trading.accounts import Account
from cosmic.trading.brokers.base import VenueQuote
from cosmic.trading.modes import SIMULATED_ACCOUNT_KINDS, Mode
from cosmic.trading.orders import TERMINAL, OrderRow, OrderStatus, count_unknown, list_orders
from cosmic.trading.policy import RiskPolicyParams, active_policy
from cosmic.trading.risk.context import (
    AccountState,
    AuthorizationState,
    InstrumentState,
    LiveActivationState,
    MarketState,
    OpenOrderState,
    OrderRequest,
    PositionState,
    RiskContext,
    Stage,
)

NON_TERMINAL = frozenset(OrderStatus) - TERMINAL
MARK_MAX_AGE_SECONDS = 300
LIVE_QUOTE_MAX_ROUND_TRIP = timedelta(seconds=2)  # ADR-034: the venue answered quickly
# The rule whose first START on a demo begins that demo's count of losing trades in a row again
# (``counted``): Robot B's Gold's Clock (``mandates.GOLD_CLOCK``, which imports this module).
FRESH_COUNT_RULE = "gold_clock"


def venue_market(base: MarketState, quote: VenueQuote | None) -> MarketState:
    """A real-money check reads only the venue's own book, fetched as it runs (ADR-034). It is
    LIVE when the venue answered within 2 s; without it the price is UNAVAILABLE, so R09 and R10
    refuse. Stored public quotes stay DELAYED and never count for real money."""
    if quote is None:
        return replace(
            base, bid=None, ask=None, last=None, quote_ts=None, quote_label=DataLabel.UNAVAILABLE
        )
    quick = timedelta(0) <= quote.round_trip <= LIVE_QUOTE_MAX_ROUND_TRIP
    label = DataLabel.LIVE if quick else DataLabel.STALE
    return replace(
        base,
        bid=quote.bid,
        ask=quote.ask,
        last=None,
        quote_ts=quote.received_at,
        quote_label=label,
    )


async def mark_price(conn: AsyncConnection, instrument_id: object, now: datetime) -> Decimal | None:
    """Fresh mid price for valuation, or None (unknown must not be treated as zero)."""
    q = await md.latest_quote(conn, instrument_id, now)  # type: ignore[arg-type]
    if q.label is not DataLabel.DELAYED or q.mid is None:
        return None
    if q.age_seconds is None or q.age_seconds > MARK_MAX_AGE_SECONDS:
        return None
    return q.mid


async def _entry_stops(
    conn: AsyncConnection, intent_ids: list[uuid.UUID]
) -> dict[uuid.UUID, Decimal]:
    """The approved stop-limit of each intent that has one (resting entries' open risk)."""
    if not intent_ids:
        return {}
    out: dict[uuid.UUID, Decimal] = {}
    for r in await conn.execute(
        select(trade_intents.c.id, trade_intents.c.management_plan).where(
            trade_intents.c.id.in_(intent_ids)
        )
    ):
        stop = (r.management_plan or {}).get("stop_loss")
        if stop and stop.get("limit_price") is not None:
            out[r.id] = Decimal(str(stop["limit_price"]))
    return out


# A valuation taken while an accepted balance was being booked may still hold the old money.
RESTART_SETTLE = timedelta(minutes=1)


async def money_restarted_at(
    conn: AsyncConnection, account_id: uuid.UUID, before: datetime | None = None
) -> datetime | None:
    """When the money the system manages on this account was last set anew from outside its
    trades: the owner accepting a venue balance that moved it (S99; 2026-11-17, the HFM demo
    from 19,957.44 to 100). None when never (as it stood at ``before``)."""
    q = (
        select(func.max(ledger_txns.c.created_at))
        .join(ledger_entries, ledger_entries.c.txn_id == ledger_txns.c.id)
        .where(
            ledger_txns.c.account_id == account_id,
            ledger_txns.c.ref_type == ledger.BALANCE_ACCEPTED,
            ledger_entries.c.book == "CASH",
        )
    )
    if before is not None:
        q = q.where(ledger_txns.c.created_at <= before)
    restarted: datetime | None = await conn.scalar(q)
    return restarted


def fresh_count(account: Account) -> bool:
    """Whether this account's losing trades in a row count from Gold's Clock's first START on it
    (``counted``): Robot B's own demo, once its 1-minute rule is closed. Never a real account, and
    no other robot's: what Robots A, C and D ask the database is word for word as it was."""
    from cosmic.trading import mandates  # it builds on this module

    return account.kind == "SANDBOX" and (
        mandates.own_rule(account.broker_adapter) == FRESH_COUNT_RULE
    )


def counted(
    account_id: uuid.UUID, before: datetime | None = None, *, fresh: bool = False
) -> ColumnElement[bool]:
    """Which of an account's trades count in its losing trades in a row (R08, and the words of its
    lock, ``gold.loss_lock``): all of them, of any rule; and with ``fresh`` (``fresh_count``), once
    Gold's Clock has started there, only the trades entered from its FIRST start on (GC-1; the
    owner, 2027-01-01: "lock count starts fresh with the new run").

    Its first start, never a later one: OFF and a new START do not open a locked account.
    ``before``: as it stood then."""
    its_own = trade_intents.c.account_id == account_id
    if not fresh:
        return its_own
    start = select(func.min(trading_mandates.c.granted_at)).where(
        trading_mandates.c.account_id == account_id,
        trading_mandates.c.strategy_key == FRESH_COUNT_RULE,
    )
    if before is not None:
        start = start.where(trading_mandates.c.granted_at <= before)
    first = start.scalar_subquery()
    return and_(its_own, or_(first.is_(None), trade_intents.c.created_at >= first))


async def counts_afresh(conn: AsyncConnection, account_id: uuid.UUID, rule: str) -> bool:
    """Whether a START of ``rule`` on this account now would begin its count of losing trades in a
    row again (``counted``): only Gold's Clock's, and only its first."""
    if rule != FRESH_COUNT_RULE:
        return False
    m = trading_mandates.c
    q = select(m.id).where(m.account_id == account_id, m.strategy_key == rule).limit(1)
    return await conn.scalar(q) is None


async def loss_history(
    conn: AsyncConnection,
    account_id: uuid.UUID,
    before: datetime | None = None,
    *,
    since: datetime | None = None,
    fresh: bool = False,
) -> tuple[Decimal | None, int]:
    """R08's history of an account: its equity's highest snapshot and its losing trades in a
    row, as they stood at ``before`` (now when None). The replay of a mandate's own days starts
    from them, so it applies R08 as the checks did (S39). ``since``: the highest snapshot also
    counts from then only (S139a: Robot A's learning run, its best since its START).

    The highest snapshot counts from the money's latest restart (``money_restarted_at``, S100):
    the old money's best is no drawdown of the new money. Without it a demo set from 20,000 to
    100 read as 99.5 % below its best and refused every trade. The losing streak is the
    trades' own and carries on (``counted``: which trades; ``fresh``: ``fresh_count``)."""
    hwm_q = select(func.max(equity_snapshots.c.equity)).where(
        equity_snapshots.c.account_id == account_id
    )
    restarted = await money_restarted_at(conn, account_id, before)
    if restarted is not None:
        hwm_q = hwm_q.where(equity_snapshots.c.taken_at > restarted + RESTART_SETTLE)
    if since is not None:
        hwm_q = hwm_q.where(equity_snapshots.c.taken_at >= since)
    reviews_q = (
        select(post_trade_reviews.c.realized_pnl)
        .join(trade_intents, trade_intents.c.id == post_trade_reviews.c.intent_id)
        .where(counted(account_id, before, fresh=fresh))
        .order_by(desc(post_trade_reviews.c.created_at))
        .limit(50)
    )
    if before is not None:
        hwm_q = hwm_q.where(equity_snapshots.c.taken_at <= before)
        reviews_q = reviews_q.where(post_trade_reviews.c.created_at < before)
    hwm = await conn.scalar(hwm_q)
    streak = 0
    for r in await conn.execute(reviews_q):
        if r.realized_pnl is not None and r.realized_pnl < 0:
            streak += 1
        else:
            break
    return (None if hwm is None else Decimal(hwm)), streak


async def drawdown_from(conn: AsyncConnection, account: Account) -> datetime | None:
    """From when R08 counts this account's best, when the risk policy's own limits for it say
    (S139a, Qodo's review: Robot A's learning run, from its START). None without them, or
    without a sound active policy (its best then counts from its money's last restart, the
    stricter; the checks themselves fail closed without a policy)."""
    try:
        _, policy = await active_policy(conn)
    except ConflictError:
        return None
    return policy.drawdown_from(account.alias, account.kind)


BOOK_READS = 5  # how often an account's books are read again when they changed meanwhile
BOOK_PAUSE = 0.02  # seconds before each new try: a burst of fills is booked one by one


@dataclass(frozen=True)
class Books:
    """What an account's books hold at one moment, with the prices of what it holds. All of it is
    None when the account kept changing while it was read: nothing it decides is known then."""

    cash: Decimal | None
    positions: list[Any] | None  # the positions row, with the instrument's key and lot size
    orders: list[OrderRow] | None  # still open
    realized_today: Decimal | None
    marks: dict[uuid.UUID, Decimal | None]


UNSETTLED = Books(None, None, None, None, {})


Stamp = tuple[int, int, int]


def _moves(account_id: uuid.UUID) -> tuple[Any, Any, Any]:
    """What every change to an account's books moves: how many entries its ledger holds (a fill
    adds some), how many orders it has, and the sum of their versions (a fill, a cancellation, an
    expiry or any new status raises one)."""
    its_orders = orders_t.c.account_id == account_id
    return (
        select(func.count())
        .select_from(ledger_entries)
        .where(ledger_entries.c.account_id == account_id)
        .scalar_subquery(),
        select(func.count()).select_from(orders_t).where(its_orders).scalar_subquery(),
        select(func.coalesce(func.sum(orders_t.c.status_version), 0))
        .where(its_orders)
        .scalar_subquery(),
    )


async def _stamp(conn: AsyncConnection, account_id: uuid.UUID) -> Stamp:
    """``_moves`` now, in one statement (so of one moment)."""
    row = (await conn.execute(select(*_moves(account_id)))).one()
    return int(row[0]), int(row[1]), int(row[2])


async def _opening(
    conn: AsyncConnection, account: Account, day_start: datetime
) -> tuple[Stamp, Decimal, Decimal]:
    """The stamp, the cash and the day's realized result, in one statement: a robot's order must
    leave within a second of its decision, so every statement saved counts (S87)."""
    cash = (
        select(func.coalesce(func.sum(ledger_entries.c.amount), 0))
        .where(
            ledger_entries.c.account_id == account.id,
            ledger_entries.c.book == "CASH",
            ledger_entries.c.asset == account.base_currency,
        )
        .scalar_subquery()
    )
    realized = (
        select(func.coalesce(func.sum(fills.c.realized_pnl), 0))
        .select_from(fills.join(orders_t, orders_t.c.id == fills.c.order_id))
        .where(orders_t.c.account_id == account.id, fills.c.filled_at >= day_start)
        .scalar_subquery()
    )
    row = (await conn.execute(select(*_moves(account.id), cash, realized))).one()
    return (int(row[0]), int(row[1]), int(row[2])), Decimal(row[3]), Decimal(row[4])


async def books_now(conn: AsyncConnection, account: Account, now: datetime) -> Books:
    """The account's cash, positions with their prices, open orders and result of the day, as of
    one moment (S141b, Qodo's reviews of PR #10). Each query sees what is committed when it runs:
    a fill booked between the cash and the positions would show its ounces beside the cash from
    before they were paid for, an equity too high by the whole trade; a stop cancelled between
    the orders and the prices would still count as a protection; an exit filled between the
    positions and the orders would leave more to close than is held. The stamp tells: all of it
    is read again when anything moved. When the account keeps changing, all of it is unknown, and
    no check that needs any of it passes, an exit's included: it is tried again."""
    day_start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    for attempt in range(BOOK_READS):
        if attempt:
            await asyncio.sleep(BOOK_PAUSE)
        stamp, cash, realized = await _opening(conn, account, day_start)
        held = list(
            await conn.execute(
                select(positions, instruments.c.canonical_key, instruments.c.lot_size)
                .join(instruments, instruments.c.id == positions.c.instrument_id)
                .where(
                    positions.c.account_id == account.id, positions.c.quantity != 0
                )  # shorts too
            )
        )
        resting = await list_orders(conn, account_id=account.id, statuses=NON_TERMINAL)
        marks = {p.instrument_id: await mark_price(conn, p.instrument_id, now) for p in held}
        if await _stamp(conn, account.id) == stamp:
            return Books(cash, held, resting, realized, marks)
    return UNSETTLED


async def account_state(
    conn: AsyncConnection,
    account: Account,
    now: datetime,
    *,
    instrument_id: object | None = None,
    side: str | None = None,
    policy: RiskPolicyParams | None = None,
) -> AccountState:
    """The account now. ``policy``: the risk policy a check judges it by, so R08's history window
    comes from the very policy its threshold does (S139a, Qodo's third review); without it, the
    active one."""
    books = await books_now(conn, account, now)
    cash, open_rows = books.cash, books.orders or []
    pos_states: list[PositionState] = []
    equity: Decimal | None = cash
    unrealized: Decimal | None = None if books.positions is None else ZERO
    for p in books.positions or ():
        mark = books.marks.get(p.instrument_id)
        pos_states.append(PositionState(p.canonical_key, p.quantity, mark, p.lot_size))
        if mark is None:
            equity = None
            unrealized = None
        else:
            if equity is not None:
                equity += p.quantity * mark
            if unrealized is not None and p.avg_cost is not None:
                unrealized += p.quantity * (mark - p.avg_cost)
    keys = {
        r.id: r.canonical_key
        for r in await conn.execute(select(instruments.c.id, instruments.c.canonical_key))
    }
    entry_stops = await _entry_stops(
        conn, [o.intent_id for o in open_rows if o.purpose == "ENTRY" and o.intent_id]
    )
    open_states = tuple(
        OpenOrderState(
            keys[o.instrument_id],
            o.side,
            o.remaining,
            o.limit_price,
            o.reduce_only,
            o.purpose,
            str(o.intent_id),
            entry_stops.get(o.intent_id) if o.purpose == "ENTRY" else None,
        )
        for o in open_rows
    )
    since = (
        policy.drawdown_from(account.alias, account.kind)
        if policy is not None
        else await drawdown_from(conn, account)
    )
    hwm, streak = await loss_history(conn, account.id, since=since, fresh=fresh_count(account))
    high_water = None if equity is None else max(hwm if hwm is not None else equity, equity)
    pending = 0
    if instrument_id is not None and side is not None:
        pending = int(
            await conn.scalar(
                select(func.count())
                .select_from(trade_intents)
                .where(
                    trade_intents.c.account_id == account.id,
                    trade_intents.c.instrument_id == instrument_id,
                    trade_intents.c.side == side,
                    trade_intents.c.status.in_(
                        ["PROPOSED", "APPROVED", "EXECUTING", "REQUIRES_REAPPROVAL"]
                    ),
                )
            )
            or 0
        )
    return AccountState(
        account_id=str(account.id),
        alias=account.alias,
        kind=account.kind,
        status=account.status,
        venue_key=account.venue_key,
        reconciliation_status=account.reconciliation_status,
        last_reconciled_at=account.last_reconciled_at,
        cash_available=cash,
        positions=None if books.positions is None else tuple(pos_states),
        open_orders=None if books.orders is None else open_states,
        unknown_orders=await count_unknown(conn, account.id),
        equity=equity,
        high_water_mark=high_water,
        realized_pnl_today=books.realized_today,
        unrealized_pnl=unrealized,
        loss_streak=streak,
        active_intents_same_instrument_side=pending,
    )


async def market_state(
    conn: AsyncConnection, inst: md.InstrumentView, now: datetime
) -> MarketState:
    q = await md.latest_quote(conn, inst.id, now)
    dev = await md.cross_source_deviation(conn, inst.pair_key, now, venue_key=inst.venue_key)
    venue_status, venue_label = await md.latest_venue_status(conn, inst.venue_key, now)
    return MarketState(
        bid=q.bid,
        ask=q.ask,
        last=q.last,
        quote_ts=q.source_ts,
        quote_label=q.label,
        deviation_bps=dev.bps,
        deviation_label=dev.label,
        venue_status=venue_status,
        venue_status_label=venue_label,
        deviation_usual_gap_bps=dev.usual_gap_bps,
    )


def instrument_state(inst: md.InstrumentView) -> InstrumentState:
    return InstrumentState(
        canonical_key=inst.canonical_key,
        venue_key=inst.venue_key,
        quote_currency=inst.quote,
        status=inst.status,
        tradable=inst.tradable,
        tick_size=inst.tick_size,
        lot_size=inst.lot_size,
        min_qty=inst.min_qty,
        max_qty=inst.max_qty,
        min_notional=inst.min_notional,
        asset_class=inst.asset_class,
    )


# Accounting alarms that name the one account they are about (S120, the owner's choice of
# 2026-11-26): its books against its own venue. Each stops that account's trades only.
ACCOUNT_KEYS = (
    "accounting.reconciliation_failed:",  # + alias
    "accounting.venue_unreachable:",  # + alias, then the cause (":money", ...)
    "accounting.foreign_fee:",  # + account id, then the asset
)


def incident_account(dedup_key: str) -> str | None:
    """The account (alias or id) an accounting alarm is about, or None when it names none."""
    for prefix in ACCOUNT_KEYS:
        if dedup_key.startswith(prefix):
            return dedup_key[len(prefix) :].split(":", 1)[0] or None
    return None


async def critical_categories(
    conn: AsyncConnection, account: Account | None = None
) -> frozenset[str]:
    """The categories of the open critical incidents (R15). With ``account``: an accounting
    alarm about another single account is left out, so it stops that account only (S120, the
    owner's choice); security alarms, and accounting alarms that name no single account, count
    for every account, as before (fail closed). Without: every one (the readiness panel)."""
    rows = await conn.execute(
        select(incidents.c.category, incidents.c.dedup_key).where(
            incidents.c.status != "RESOLVED", incidents.c.severity == "CRITICAL"
        )
    )
    out: set[str] = set()
    for r in rows:
        about = incident_account(r.dedup_key) if r.category == "ACCOUNTING" else None
        if (
            account is not None
            and about is not None
            and about
            not in (
                account.alias,
                str(account.id),
            )
        ):
            continue
        out.add(r.category)
    return frozenset(out)


async def build_context(
    conn: AsyncConnection,
    *,
    account: Account,
    inst: md.InstrumentView,
    request: OrderRequest,
    stage: Stage,
    mode: Mode,
    policy_version: int,
    policy: RiskPolicyParams,
    now: datetime,
    authorization: AuthorizationState | None = None,
    venue_quote: VenueQuote | None = None,
) -> RiskContext:
    """``venue_quote`` is the venue's own book read for this check: a LIVE account's only price
    (``venue_market``); simulated accounts use the stored quotes."""
    live_activation = None
    market = await market_state(conn, inst, now)
    if account.kind not in SIMULATED_ACCOUNT_KINDS:
        market = venue_market(market, venue_quote)
        active = await live.active_activation(conn, account.id, now)
        if active is not None:
            live_activation = LiveActivationState(
                active.cap, active.expires_at, await live.contract_passed(conn)
            )
    return RiskContext(
        now=now,
        stage=stage,
        mode=mode,
        request=request,
        account=await account_state(
            conn, account, now, instrument_id=inst.id, side=request.side, policy=policy
        ),
        instrument=instrument_state(inst),
        market=market,
        policy_version=policy_version,
        critical_incident_categories=await critical_categories(conn, account),
        authorization=authorization,
        live_activation=live_activation,
    )


def within(seconds: int) -> timedelta:
    return timedelta(seconds=seconds)
