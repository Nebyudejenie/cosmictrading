"""The 100 USD real account, simulated: each robot's Exness demo trades on a SIMULATED Exness
Standard Cent book of 100 USD (the owner's decision of 2026-12-06, Option A).

Exness has no Standard Cent demo, and the owner's real account will start with 100 USD. So each
robot's filled trades on its own Exness demo are replayed here, in time order, as a 100 USD Cent
account would have to take them:

- **Its size:** the most a real account may risk (Directive v3 Addendum A): 1 % of the book's
  balance for its first 100 trades (half the real ceiling), 2 % after; times the governor's
  multiplier (``trading.governor``, the real breakers: 6 % a day, 15 % from the best); never
  more than the real heat (3 % open at once) allows. Whole 0.01-ounce steps, never rounded up:
  a trade the budget cannot buy is refused, as on a real account.
- **Its result:** the demo trade's own result an ounce (Exness's fills, spread and swap
  included), times the book's ounces.
- **A real account today:** beside each trade, what AdaptiveRisk's real rules say now with the
  robot's edge as measured now (``gold.edge``). An unproven edge is never traded on a real
  account; the book shows the sizing and the limits a switch would run under, not a promise
  that it would trade.

Robot B's two rules have a book each (GC-3, ADR-065), never one together: Gold's Clock's from its
first trade, and its old 1-minute rule's, kept as it is on the page.

Kept apart from every other account: computed from the demo's records each time it is shown,
never stored, never an account, an order or a balance anywhere else; no limit, report or robot
reads it. Assumed until a real Cent account is read (Option B): the smallest trade and the step
(0.01 ounce), and a spread equal to the Standard demo's."""

from __future__ import annotations

import heapq
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import Text, and_, func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.db.schema_execution import (
    fills,
    orders,
    post_trade_reviews,
    trade_intents,
    trading_mandates,
)
from cosmic.db.schema_trading import accounts
from cosmic.gold import edge, golds_clock
from cosmic.trading import adaptive_risk, governor, mandates
from cosmic.trading.adaptive_risk import EdgeStats, Kind, KindConstants
from cosmic.trading.brokers.mt5_bridge import ADAPTER_EXNESS_1, ADAPTER_EXNESS_2

ZERO = Decimal(0)
HUNDRED = Decimal(100)
START = Decimal(100)  # USD (10,000 US cents on the Cent account)
STEP = Decimal("0.01")  # ounces: 0.01 cent lot = 0.0001 standard lot (ASSUMED until read)
MINIMUM = STEP
SPREAD = Decimal("0.14")  # Exness's gold spread on the robots' demos, every session (2026-12-06)
FIRST = 100  # Addendum A: the first 100 real trades risk half the real ceiling
REAL = adaptive_risk.constants(Kind.REAL)
FIRST_RATE = REAL.ceiling / 2
FIRST_LIMITS = KindConstants(FIRST_RATE, ZERO, ZERO, REAL.heat)
_CASH = Decimal("0.0001")  # 0.01 US cent, the Cent account's smallest amount


@dataclass(frozen=True)
class Robot:
    key: str  # its mandate's strategy
    name: str
    adapter: str  # its own Exness demo
    min_trades: int = adaptive_risk.MIN_TRADES  # the measured trades its edge needs to count

    @property
    def ended(self) -> bool:
        """The owner closed its rule: its book never changes again."""
        return self.key in mandates.ENDED_RULES

    @property
    def title(self) -> str:
        """Its name where its book is shown."""
        if self.key == mandates.GOLD_CLOCK:
            return f"{self.name} ({golds_clock.NAME}, {golds_clock.NO_EVIDENCE})"
        return f"{self.name}'s old 1-minute rule (closed)" if self.ended else self.name


ROBOTS = (
    Robot("gold_trend_buy", "Robot A", ADAPTER_EXNESS_2, edge.ROBOT_A_MIN_TRADES),
    Robot("gold_m1", "Robot B", ADAPTER_EXNESS_1),
    Robot("gold_clock", "Robot B", ADAPTER_EXNESS_1),
)


def replayed() -> tuple[Robot, ...]:
    """The robots with a book now: Gold's Clock's from the day Robot B's old rule is closed; that
    one's last."""
    a, old, clock = ROBOTS
    return (a, clock, old) if old.ended else (a, old)


@dataclass(frozen=True)
class DemoTrade:
    """One filled trade on the robot's Exness demo."""

    code: str
    side: str  # BUY or SELL
    opened_at: datetime
    entry: Decimal  # its average fill
    stop: Decimal
    take_profit: Decimal
    ounces: Decimal  # filled on the demo
    closed_at: datetime | None = None
    net: Decimal | None = None  # its result on the demo, after costs (None: still open)


@dataclass(frozen=True)
class Row:
    trade: DemoTrade
    per_ounce: Decimal  # lost an ounce at the stop, the spread included
    ounces: Decimal  # the book's size; 0 when refused
    risk: Decimal  # USD at the stop
    risk_pct: Decimal  # of the book's balance then
    refused: str | None
    real_takes: bool
    real_today: str
    net: Decimal | None = None  # the book's result (None: refused or open)
    balance: Decimal | None = None  # the book's balance after it closed


@dataclass(frozen=True)
class Book:
    """One robot's SIMULATED 100 USD Cent book."""

    robot: Robot
    start: Decimal
    balance: Decimal
    peak: Decimal
    worst_drawdown: Decimal  # the deepest fall from its best, a fraction
    rows: tuple[Row, ...]
    now: str  # the governor's state for a new trade, in words
    halted: str | None = None  # why the governor takes no new trade now (S140: said each morning)

    @property
    def taken(self) -> list[Row]:
        return [r for r in self.rows if r.refused is None]

    @property
    def closed(self) -> list[Row]:
        return [r for r in self.taken if r.net is not None]

    @property
    def open(self) -> list[Row]:
        return [r for r in self.taken if r.net is None]

    @property
    def refused(self) -> list[Row]:
        return [r for r in self.rows if r.refused is not None]

    @property
    def wins(self) -> int:
        return sum(1 for r in self.closed if r.net is not None and r.net > 0)

    @property
    def losses(self) -> int:
        return sum(1 for r in self.closed if r.net is not None and r.net < 0)

    @property
    def real_takes(self) -> int:
        return sum(1 for r in self.rows if r.real_takes)

    @property
    def change_pct(self) -> Decimal:
        return ((self.balance - self.start) / self.start * HUNDRED).quantize(Decimal("0.01"))

    @property
    def smallest_pct(self) -> Decimal | None:
        """The median trade's smallest size (0.01 ounce) as a share of 100 USD, in %: the READY
        line "the typical trade fits the real ceiling on the 100 USD real account"."""
        if not self.rows:
            return None
        xs = sorted(MINIMUM * r.per_ounce for r in self.rows)
        mid = xs[len(xs) // 2]
        return (mid / self.start * HUNDRED).quantize(Decimal("0.01"))


def _pct(x: Decimal) -> str:
    return f"{(x * HUNDRED).quantize(Decimal('0.01')).normalize():f} %"


def _cash(x: Decimal) -> Decimal:
    return x.quantize(_CASH, ROUND_HALF_UP)


EdgeOf = Callable[[DemoTrade], EdgeStats | None]


def run(
    robot: Robot, trades: Iterable[DemoTrade], edge_of: EdgeOf, now: datetime | None = None
) -> Book:
    """Replay the demo's trades on a fresh 100 USD book, in the order they opened and closed;
    its state for a new trade as it stands ``now`` (S139b: a day's halt ends with its day)."""
    s = governor.start(Kind.REAL, START)
    worst = ZERO
    rows: list[Row] = []
    at: dict[int, int] = {}  # a taken trade's row index, by its replay number
    pending: list[tuple[datetime, int, Decimal]] = []  # (closed at, replay number, net an ounce)
    held = ZERO  # what the book's open trades lose at their stops

    def close_until(t: datetime | None) -> None:
        nonlocal s, worst, held
        while pending and (t is None or pending[0][0] <= t):
            when, n, per = heapq.heappop(pending)
            r = rows[at[n]]
            net = _cash(per * r.ounces)
            s = governor.closed(governor.on_day(s, when.date()), net)
            worst = max(worst, s.drawdown)
            held -= r.risk
            rows[at[n]] = Row(
                r.trade,
                r.per_ounce,
                r.ounces,
                r.risk,
                r.risk_pct,
                None,
                r.real_takes,
                r.real_today,
                net,
                s.equity,
            )

    real_taken = 0  # the trades the real rules beside the book would have taken
    for n, t in enumerate(sorted(trades, key=lambda x: x.opened_at)):
        close_until(t.opened_at)
        s = governor.on_day(s, t.opened_at.date())
        per = abs(t.entry - t.stop) + SPREAD
        v = governor.verdict(s)
        first = len(at) < FIRST
        # S139b (Qodo's review of S137+S138): the real rules as the book stands, the governor
        # and the first 100 trades' cap included, and only while that cap applies
        real = adaptive_risk.choose(
            kind=Kind.REAL,
            equity=s.equity,
            entry=t.entry,
            stop=t.stop,
            take_profit=t.take_profit,
            cost_per_unit=SPREAD,
            step=STEP,
            minimum=MINIMUM,
            open_risk=held,
            edge=edge_of(t),
            governor=v.multiplier,
            # its own first 100 (Qodo's review of PR #4): the trades a real account would have
            # taken, not those the book's maximum-risk replay admitted
            lower=FIRST_LIMITS if real_taken < FIRST else None,
            min_trades=robot.min_trades,
        )
        real_takes = v.halted is None and not real.refused
        real_taken += real_takes
        real_today = (
            f"a real account would not take it today: {v.halted}"
            if v.halted is not None
            else f"a real account would not take it today: {real.reason}"
            if real.refused
            else f"a real account would take it today: {real.quantity.normalize():f} oz "
            f"({real.reason})"
        )
        rate = (FIRST_RATE if first else REAL.ceiling) * v.multiplier
        room = s.equity * REAL.heat - held
        ounces = adaptive_risk.steps(min(s.equity * rate, room), per, STEP)
        refused = v.halted
        if refused is None and ounces < MINIMUM:
            refused = (
                f"its open trades already risk {_pct(held / s.equity)} of the real heat "
                f"{_pct(REAL.heat)}: no room for its smallest trade (0.01 oz)"
                if room < s.equity * rate
                else f"the smallest trade (0.01 oz) would risk "
                f"{_pct(MINIMUM * per / s.equity)}, over its {_pct(rate)}"
            )
        if refused is not None:
            rows.append(Row(t, per, ZERO, ZERO, ZERO, refused, real_takes, real_today))
            continue
        risk = _cash(ounces * per)
        rows.append(
            Row(
                t,
                per,
                ounces,
                risk,
                (risk / s.equity * HUNDRED).quantize(Decimal("0.01")),
                None,
                real_takes,
                real_today,
            )
        )
        at[n] = len(rows) - 1
        held += risk
        if t.closed_at is not None and t.net is not None and t.ounces > 0:
            heapq.heappush(pending, (t.closed_at, n, t.net / t.ounces))
    close_until(None)
    if now is not None:
        s = governor.on_day(s, now.date())
    v = governor.verdict(s)
    return Book(
        robot,
        START,
        s.equity,
        s.peak,
        worst,
        tuple(rows),
        v.halted
        or f"next trade: {_pct(FIRST_RATE if len(at) < FIRST else REAL.ceiling)} x "
        f"{v.multiplier.normalize():f} ({v.why})",
        v.halted,
    )


def _dec(x: Any) -> Decimal | None:
    return None if x is None else Decimal(str(x))


async def demo_trades(conn: AsyncConnection, robot: Robot) -> list[DemoTrade]:
    """The robot's filled trades on its own Exness demo (HFM's are never mixed in)."""
    first = (
        select(func.min(fills.c.filled_at)).where(fills.c.order_id == orders.c.id).scalar_subquery()
    )
    # S139b (Qodo's review of S137+S138): closed when its exit filled, not when its review was
    # written (a review written later kept its risk held and its result back)
    exits = orders.alias("exits")
    closed = (
        select(func.max(fills.c.filled_at))
        .select_from(fills.join(exits, exits.c.id == fills.c.order_id))
        .where(exits.c.intent_id == trade_intents.c.id, exits.c.purpose != "ENTRY")
        .scalar_subquery()
    )
    rows = await conn.execute(
        select(
            trade_intents.c.id,
            trade_intents.c.trade_code,
            trade_intents.c.side,
            trade_intents.c.management_plan,
            orders.c.filled_qty,
            orders.c.avg_fill_price,
            first.label("opened_at"),
            post_trade_reviews.c.realized_pnl,
            func.coalesce(closed, post_trade_reviews.c.created_at).label("closed_at"),
        )
        .select_from(trade_intents)
        .join(accounts, accounts.c.id == trade_intents.c.account_id)
        .join(
            trading_mandates,
            trading_mandates.c.id.cast(Text) == trade_intents.c.details["mandate_id"].astext,
        )
        .join(
            orders,
            and_(orders.c.intent_id == trade_intents.c.id, orders.c.purpose == "ENTRY"),
        )
        .outerjoin(post_trade_reviews, post_trade_reviews.c.intent_id == trade_intents.c.id)
        .where(
            accounts.c.broker_adapter == robot.adapter,
            trading_mandates.c.strategy_key == robot.key,
            trade_intents.c.effect.in_(("OPEN", "INCREASE")),
            orders.c.filled_qty > 0,
        )
    )
    out = []
    for r in rows:
        plan = r.management_plan or {}
        stop = _dec((plan.get("stop_loss") or {}).get("stop_price"))
        target = _dec(plan.get("take_profit_price"))
        entry = _dec(r.avg_fill_price)
        if stop is None or target is None or entry is None or r.opened_at is None:
            continue  # nothing to size it by
        out.append(
            DemoTrade(
                r.trade_code or str(r.id)[:8],
                r.side,
                r.opened_at,
                entry,
                stop,
                target,
                Decimal(str(r.filled_qty)),
                r.closed_at if r.realized_pnl is not None else None,
                _dec(r.realized_pnl),
            )
        )
    return sorted(out, key=lambda t: t.opened_at)


async def books(conn: AsyncConnection, now: datetime) -> list[Book]:
    """The robots' SIMULATED 100 USD Cent books, Robot A's first."""
    b_edge = await edge.robot_b(conn, now)
    a_edge = (await edge.robot_a(conn, now)).stats
    edges: dict[str, EdgeOf] = {
        "gold_m1": lambda _t: b_edge,
        "gold_trend_buy": lambda _t: a_edge,
        "gold_clock": lambda _t: None,  # an experiment: the lab found no evidence of an edge
    }
    return [run(r, await demo_trades(conn, r), edges[r.key], now) for r in replayed()]


def line(b: Book) -> str:
    """One line for Telegram and the page."""
    if not b.rows:
        return (
            f"{b.robot.title}: 100.00 USD, no demo trade to replay yet (SIMULATED 100 USD Cent "
            "book)"
        )
    parts = [
        f"{b.robot.title}: {b.balance.quantize(Decimal('0.01'))} USD "
        f"({'+' if b.change_pct >= 0 else ''}{b.change_pct.normalize():f} %) after "
        f"{len(b.closed)} closed trade(s)"
    ]
    if b.open:
        parts.append(f"{len(b.open)} open")
    if b.refused:
        parts.append(f"{len(b.refused)} refused")
    parts.append(f"a real account would take {b.real_takes} of {len(b.rows)} today")
    return "; ".join(parts) + " (SIMULATED 100 USD Cent book)"


def living(bs: Sequence[Book]) -> list[Book]:
    """Those that can still change: what a message says each day."""
    return [b for b in bs if not b.robot.ended]


def summary(bs: Sequence[Book]) -> list[str]:
    return [line(b) for b in living(bs)]
