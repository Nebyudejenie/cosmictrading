"""/lasttrade (or /lasttrade A) (T4, the owner's request of 2026-12-25: "how the last trade went:
entry, exit, why it ended"): the robots' newest closed trade, or one robot's.

Why it ended is read from the orders that closed it, never guessed from its result: its stop, its
target, its own rule (after 24 hours, at 02:00 New York, or its stop for good), the guard of its
stop, or the owner, by hand in MT5 or from the portal, in whole or in part.

Under it stands the trade's whole card (TA-3, ADR-063), as the portal's Trade autopsy has it: its
one main label, every broken test, what happened line by line, and each test with its limit; in the
owner's time. With a card, the result's R is the card's: 1 R is the loss its checks approved."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.logs import get_logger
from cosmic.core.money import ZERO
from cosmic.db.schema_execution import (
    fills,
    order_events,
    orders,
    post_trade_reviews,
    trade_intents,
)
from cosmic.gold import learning, robot_setup
from cosmic.notify.telegram.robots import num, ounces
from cosmic.notify.telegram.screens import facts, words
from cosmic.notify.telegram.screens.common import (
    Ask,
    Screen,
    Shown,
    clock,
    lasted,
    signed,
    your_time,
)
from cosmic.reporting import autopsy, autopsy_facts
from cosmic.trading import hand_close
from cosmic.trading.execution.protection import GAP_CREATED_BY

log = get_logger(__name__)
NEWEST = 10  # reviews looked at: some are written at one moment, after an outage
AT_TARGET = "closed_at_take_profit"  # an exit's first event, booked from the broker's own deal
BY_RULE = "exit_intent_id"  # an exit the robot itself decided: its exit's own words say why
MARKS = {False: "✓", True: "✗", None: "?"}  # a test of its card: passed, broken, not judged
NO_CARD = "It has no card: a test trade, or its fills are not on record."
CARD_UNREAD = "Its card could not be read now: see Trade autopsy in the portal."


@dataclass(frozen=True)
class Exit:
    """One order that closed the trade, or a part of it."""

    at: datetime
    quantity: Decimal
    price: Decimal
    why: str
    by_you: bool = False


@dataclass(frozen=True)
class Trade:
    spec: robot_setup.Spec
    code: str
    side: str
    size: Decimal
    entry: Decimal | None
    opened: datetime | None
    net: Decimal
    r: Decimal | None
    exits: tuple[Exit, ...]

    @property
    def closed(self) -> datetime | None:
        return max((x.at for x in self.exits), default=None)

    @property
    def price(self) -> Decimal | None:
        """The average of its exits' prices."""
        size = sum((x.quantity for x in self.exits), ZERO)
        if size <= ZERO:
            return None
        return (sum((x.quantity * x.price for x in self.exits), ZERO) / size).quantize(
            Decimal("0.01")
        )


def _why(
    purpose: str,
    first: dict[str, Any],
    own: str | None,
    at: datetime,
    by: tuple[str, str] | None = None,
) -> tuple[str, bool]:
    """Why an exit happened, and whether it was the owner's own. ``by``: who decided an exit made
    here (its kind, its name): the robot, the owner on the portal, or the guard of its stop; said
    as its card says it (``autopsy_facts``)."""
    if purpose == "STOP_LOSS":
        return "its stop was hit", False
    if purpose == "TAKE_PROFIT" or AT_TARGET in first:
        return "its target was hit", False
    if hand_close.MARK in first:
        return "you closed it by hand in MT5", True
    if by is not None and by[0] == "USER":
        return "you closed it from the portal", True
    if by is not None and by[1] == GAP_CREATED_BY:
        return "the price had jumped past its stop, so it was closed at once", False
    if own is not None and "24 hours" in own:
        return "it was still open after 24 hours, so the robot closed it, as its rule says", False
    if own is not None and "its time is out" in own:  # Gold's Clock
        return "its time was out (02:00 New York), so the robot closed it, as its rule says", False
    if own is not None:
        said = own.split(" of gold: ", 1)[-1].rstrip(". ")
        return f"the robot closed it: {words.plain(said, at)}", False
    return "the robot closed it", False


async def _exits(conn: AsyncConnection, intent_id: uuid.UUID) -> list[Exit]:
    first = (
        select(order_events.c.detail)
        .where(order_events.c.order_id == orders.c.id)
        .order_by(order_events.c.seq)
        .limit(1)
        .scalar_subquery()
    )
    rows = await conn.execute(
        select(
            orders.c.purpose,
            orders.c.filled_qty,
            orders.c.avg_fill_price,
            func.max(fills.c.filled_at).label("at"),
            first.label("first"),
        )
        .join(fills, fills.c.order_id == orders.c.id)
        .where(orders.c.intent_id == intent_id, orders.c.purpose != "ENTRY")
        .group_by(orders.c.id)
    )
    out = []
    for r in rows:
        detail = r.first or {}
        own = by = None
        if BY_RULE in detail:
            made = (
                await conn.execute(
                    select(
                        trade_intents.c.plain_summary,
                        trade_intents.c.created_by_kind,
                        trade_intents.c.created_by,
                    ).where(trade_intents.c.id == uuid.UUID(str(detail[BY_RULE])))
                )
            ).one_or_none()
            if made is not None:
                own, by = made.plain_summary, (made.created_by_kind, made.created_by)
        why, by_you = _why(r.purpose, detail, own, r.at, by)
        out.append(Exit(r.at, Decimal(r.filled_qty), Decimal(r.avg_fill_price), why, by_you))
    return sorted(out, key=lambda x: x.at)


async def newest(conn: AsyncConnection, specs: list[robot_setup.Spec]) -> Trade | None:
    """The trade of these robots that closed last."""
    homes = {}
    for spec in specs:
        home = await robot_setup.own_account(conn, spec)
        if home is not None:
            homes[home] = spec
    if not homes:
        return None
    filled = learning.entry_fills()
    rows = await conn.execute(
        select(
            trade_intents.c.id,
            trade_intents.c.account_id,
            trade_intents.c.trade_code,
            trade_intents.c.side,
            trade_intents.c.management_plan,
            post_trade_reviews.c.realized_pnl,
            filled.c.qty,
            filled.c.price,
        )
        .select_from(post_trade_reviews)
        .join(trade_intents, trade_intents.c.id == post_trade_reviews.c.intent_id)
        .outerjoin(filled, filled.c.intent_id == trade_intents.c.id)
        .where(
            trade_intents.c.account_id.in_(homes),
            trade_intents.c.details.has_key("mandate_id"),
            post_trade_reviews.c.realized_pnl.is_not(None),
        )
        .order_by(desc(post_trade_reviews.c.created_at))
        .limit(NEWEST)
    )
    found = [(r, await _exits(conn, r.id)) for r in rows]
    if not found:
        return None
    # the last to close: reviews written together keep no order of their own
    r, exits = max(found, key=lambda x: x[1][-1].at.timestamp() if x[1] else 0.0)
    opened = await conn.scalar(
        select(func.min(fills.c.filled_at))
        .join(orders, orders.c.id == fills.c.order_id)
        .where(orders.c.intent_id == r.id, orders.c.purpose == "ENTRY")
    )
    net = Decimal(str(r.realized_pnl))
    return Trade(
        spec=homes[r.account_id],
        code=r.trade_code,
        side=r.side,
        size=Decimal(r.qty) if r.qty is not None else ZERO,
        entry=r.price,
        opened=opened,
        net=net,
        r=learning.result_in_r(net, r.qty, r.price, r.management_plan),
        exits=tuple(exits),
    )


def why_ended(exits: tuple[Exit, ...]) -> str:
    """One reason, or how much each part had: "2 oz: you closed it ...; 1 oz: its stop was hit"."""
    if not exits:
        return "not on record"
    if len({x.why for x in exits}) == 1:
        return exits[0].why
    return "; ".join(f"{ounces(x.quantity)}: {x.why}" for x in exits)


def shown(t: Trade, now: datetime, card: autopsy.Card | None = None) -> list[str]:
    mark, word = (
        ("✅", "Won") if t.net > ZERO else ("❌", "Lost") if t.net < ZERO else ("➖", "Even")
    )
    price = None if t.entry is None else t.entry.quantize(Decimal("0.01"))
    lines = [f"{t.spec.name} · {t.side} {ounces(t.size)}"]
    if card is not None and card.facts.rule:
        lines.append(f"By {card.facts.rule}")
    into = "" if t.opened is None else f"{clock(t.opened, now)}, "
    lines.append(f"In: {into}at {num(price)}")
    if t.closed is not None:
        long = "" if t.opened is None else f", open {lasted(t.opened, t.closed)}"
        lines.append(f"Out: {clock(t.closed, now)}, at {num(t.price)}{long}")
    # the robot did not choose that end: its R is no result of the robot's (S141c)
    by_you = any(x.by_you for x in t.exits) or (card is not None and not card.robots_own)
    r = t.r if card is None else card.facts.result_r
    in_r = "" if by_you else ", R not known" if r is None else f", {autopsy.in_r(r)}"
    lines.append(f"{mark} {word} {signed(t.net)} USD{in_r}, after costs")
    lines.append(f"Why it ended: {why_ended(t.exits)}.")
    if by_you:
        lines.append("So it counts in the money, never as a win or a loss of the robot.")
    lines.append(f"Its code in the portal: {t.code}")
    return lines


def whole(card: autopsy.Card, now: datetime) -> list[str]:
    """The trade's card. What ``shown`` has said already is not said twice: how it ended stands
    here only when it ended in parts, and its result only with costs."""
    t = card.facts

    def mine(text: str) -> str:
        return words.in_owner_time(text, t.closed)

    lines = [f"🔎 {card.label}: {autopsy.MEANS[card.label]}."]
    for c in card.causes:
        also = "" if c.label == card.label else f"Also {c.label}: "
        lines.append(mine(f"• {also}{c.name}: {c.found} (limit: {c.limit})"))
    lines.append("")
    said = {
        "Its rule",
        *(() if len(t.exits) > 1 else ("How it ended",)),
        *(() if t.costs else ("Result",)),
    }
    lines += [
        mine(f"{name}: {text}")
        for name, text in autopsy.told(t, lambda at: clock(at, now))
        if name not in said
    ]
    lines += ["", "Every test, with its limit:"]
    lines += [mine(f"{MARKS[c.broken]} {c.name}: {c.found} ({c.limit})") for c in card.checks]
    return lines


async def _card(conn: AsyncConnection, code: str) -> tuple[autopsy.Card | None, str]:
    """The trade's card, or why there is none: a card's trouble never hides the trade."""
    try:
        async with conn.begin_nested():
            t = await autopsy_facts.one(conn, code)
    except Exception as exc:
        log.warning("telegram_card_failed", error=type(exc).__name__)
        return None, CARD_UNREAD
    return (None, NO_CARD) if t is None else (autopsy.judge(t), "")


async def build(ask: Ask) -> Shown:
    assert ask.conn is not None
    spec = facts.spec_of(ask.args)
    of = list(robot_setup.robots()) if spec is None else [spec]
    t = await newest(ask.conn, of)
    who = "The robots'" if spec is None else f"{spec.name}'s"
    lines = [f"🏁 {who} last closed trade · {your_time(ask.now)}", ""]
    if t is None:
        lines.append(
            f"{'No robot has' if spec is None else f'{spec.name} has not'} closed a trade yet."
        )
    else:
        card, gone = await _card(ask.conn, t.code)
        lines += [*shown(t, ask.now, card), ""]
        lines += [gone] if card is None else whole(card, ask.now)
    lines += ["", "Demo accounts, virtual money."]
    return Shown("\n".join(lines))


LASTTRADE = Screen(
    "lasttrade", "🏁 Last trade", "Understand", build, cache_seconds=15, by_robot=True
)
