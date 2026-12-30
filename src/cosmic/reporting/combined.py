"""Robots A, C and D together (the owner, 2026-12-25: "a combined exposure view for Robots A, C
and D (when they hold the same signal at once), for the dashboard and /status").

They trade one rule. When it says BUY, all three may buy on the same 15-minute candle, each on its
own demo and at its own size, so one move of gold decides all three trades and what they can lose at
their stops adds up. ``read`` says what they hold at once, from the figures each robot's own card
shows (``robot_panel.open_trades``); None while fewer than two of them hold gold.

- **Only these three:** Robot B trades a rule of its own, and the owner's hand trades are theirs.
- **The same signal:** their entries were decided on the same candle. Trades of different signals
  held at once are shown too, and said so: a fall costs every BUY that is open.
- **Nothing half-known is added up:** a stop, a price or a target that is not on record leaves its
  total unknown, never smaller than it is.
- **Each demo has its own virtual money:** one robot's loss never touches another's account.

Read-only. Results are before any fee or swap."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Collection, Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import Text, select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.money import ZERO
from cosmic.db.schema_execution import trade_intents
from cosmic.db.schema_gold import gold_hfm_decisions
from cosmic.gold import robot_setup, sim
from cosmic.reporting import morning
from cosmic.reporting.robot_panel import OpenTrade, open_trades
from cosmic.trading import mandates
from cosmic.trading.accounts import get_account

RULES = (mandates.GOLD_TREND_BUY, *mandates.ROBOTS_CD)  # Robots A, C and D
CANDLE = timedelta(minutes=15)  # what their rule decides on


@dataclass(frozen=True)
class Holder:
    """A robot that holds gold, as its own screen or card read it."""

    robot: str  # "Robot A"
    trades: Sequence[tuple[uuid.UUID, OpenTrade]]  # each with its entry
    price: sim.Price | None  # the one it decides at
    balance: Decimal | None  # its demo's, as its broker reports it


@dataclass(frozen=True)
class Part:
    """One open trade of one of them."""

    robot: str
    trade: OpenTrade
    signal: datetime | None  # when its signal's candle closed; None: not on record
    price: Decimal | None  # what it would close at now
    balance: Decimal | None

    def _closed_at(self, price: Decimal | None) -> Decimal | None:
        entry = self.trade.entry
        if price is None or entry is None:
            return None
        return (price - entry if self.trade.side == "BUY" else entry - price) * self.trade.ounces

    @property
    def at_stop(self) -> Decimal | None:
        """Its result if its stop is hit."""
        return self._closed_at(self.trade.stop)

    @property
    def at_target(self) -> Decimal | None:
        return self._closed_at(self.trade.take_profit)

    @property
    def share(self) -> Decimal | None:
        """What its stop costs, in percent of its own demo's balance."""
        if self.at_stop is None or not self.balance:
            return None
        return self.at_stop / self.balance * 100


def _total(values: Iterable[Decimal | None]) -> Decimal | None:
    """Their sum; None when one of them is not known."""
    found = list(values)
    known = [v for v in found if v is not None]
    return sum(known, ZERO) if len(known) == len(found) else None


@dataclass(frozen=True)
class Together:
    """What two or three of them hold at once."""

    parts: tuple[Part, ...]
    unread: tuple[str, ...] = ()  # those of them that could not be read now: not counted here

    @property
    def names(self) -> str:
        """ "Robots A, C and D"."""
        letters = list(dict.fromkeys(p.robot[-1] for p in self.parts))
        return f"Robots {', '.join(letters[:-1])} and {letters[-1]}"

    @property
    def same(self) -> bool:
        """Every one of them the same signal: the same candle, the same side."""
        first = self.parts[0]
        return first.signal is not None and all(
            (p.signal, p.trade.side) == (first.signal, first.trade.side) for p in self.parts
        )

    @property
    def sides(self) -> dict[str, Decimal]:
        """Their ounces, by side."""
        out: dict[str, Decimal] = {}
        for p in self.parts:
            out[p.trade.side] = out.get(p.trade.side, ZERO) + p.trade.ounces
        return out

    @property
    def worth(self) -> Decimal | None:
        """The gold itself at the price now."""
        return _total(None if p.price is None else p.price * p.trade.ounces for p in self.parts)

    @property
    def now(self) -> Decimal | None:
        return _total(p.trade.floating for p in self.parts)

    @property
    def at_stop(self) -> Decimal | None:
        """Their result if every stop is hit."""
        return _total(p.at_stop for p in self.parts)

    @property
    def at_target(self) -> Decimal | None:
        return _total(p.at_target for p in self.parts)


def told(t: Together, clock: Callable[[datetime], str]) -> str:
    """What they hold at once, in one sentence; ``clock`` writes a signal's time."""

    def of(p: Part) -> str:
        return f"{p.trade.side} of " + ("a time not on record" if not p.signal else clock(p.signal))

    if t.same:
        return f"{t.names} hold the same signal, the {of(t.parts[0])}"
    each = ", ".join(f"{p.robot[-1]} the {of(p)}" for p in t.parts)
    return f"{t.names} hold gold at once, from different signals ({each})"


def utc(at: datetime) -> str:
    return f"{at:%d %b %H:%M} UTC"


async def _signals(
    conn: AsyncConnection, entries: Collection[uuid.UUID]
) -> dict[uuid.UUID, datetime]:
    """When each entry's signal candle closed, by its robot's own record of that candle."""
    d = gold_hfm_decisions.c
    rows = await conn.execute(
        select(d.intent_id, d.bar)
        .join(trade_intents, trade_intents.c.id == d.intent_id)
        .where(
            d.intent_id.in_(list(entries)),
            d.mandate_id.cast(Text) == trade_intents.c.details["mandate_id"].astext,
        )
    )
    return {r.intent_id: r.bar + CANDLE for r in rows}


async def of(
    conn: AsyncConnection, holders: Sequence[Holder], unread: Sequence[str] = ()
) -> Together | None:
    """These robots' open trades side by side; None while fewer than two of them hold gold."""
    holding = [h for h in holders if h.trades]
    if len(holding) < 2:
        return None
    signals = await _signals(conn, [entry for h in holding for entry, _ in h.trades])
    return Together(
        tuple(
            Part(
                h.robot,
                t,
                signals.get(entry),
                None if h.price is None else h.price.bid if t.side == "BUY" else h.price.ask,
                h.balance,
            )
            for h in holding
            for entry, t in h.trades
        ),
        tuple(unread),
    )


async def read(conn: AsyncConnection, now: datetime) -> Together | None:
    """Robots A, C and D now, for the dashboard."""
    found = []
    for spec in robot_setup.robots():
        account_id = await robot_setup.own_account(conn, spec) if spec.rule in RULES else None
        held = [] if account_id is None else await morning.holding(conn, account_id, spec.rule)
        if account_id is not None and held:
            found.append((spec, account_id, held))
    if len(found) < 2:
        return None
    holders = []
    for spec, account_id, held in found:
        account = await get_account(conn, account_id=account_id)
        price = await morning.price_of(conn, spec, account, now)
        bid, ask = (ZERO, ZERO) if price is None else (price.bid, price.ask)
        trades = await open_trades(conn, [(h.intent_id, h.quantity) for h in held], bid, ask)
        holders.append(
            Holder(
                spec.name,
                [(h.intent_id, t) for h, t in zip(held, trades, strict=True)],
                price,
                morning.balance_of(await morning.terminal(conn, account)),
            )
        )
    return await of(conn, holders)
