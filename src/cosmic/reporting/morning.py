"""The owner's morning report (S140, their request of 2026-12-06: "every morning: each robot's
trades, wins and losses in R, balance, the SIMULATED 100 USD Cent book, anything blocked").

It opens the 05:00 UTC daily report, so Telegram's length limit never cuts it (the report was
cut at 3,900 characters every day, and the robots' lines came near its end). For each robot on
its own demo:

- whether it runs, or why not;
- its balance as its broker reports it, and its result since START;
- the trades it closed in the last 24 hours, each in R (its net over what it would lose at its
  stop, from the entry as it really filled: ``learning.entry_fills``) and in USD; wins and losses;
- its record since START, and what is open;
- what kept its entries of the last 24 hours from the market, in plain words and counted (its
  daily cap, a risk check, the broker's answer), and a terminal that is not reporting.

Then the SIMULATED 100 USD Cent book. Read-only; the demos' money is virtual, and said so."""

from __future__ import annotations

import re
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.money import ZERO
from cosmic.db.schema_execution import orders, post_trade_reviews, trade_intents
from cosmic.gold import cent_book, controls, hfm_demo, learning, robot_setup, sim
from cosmic.gold.home import of as home_of
from cosmic.market import data as md
from cosmic.notify.telegram.robots import (
    CHECKS,
    REPORT_FRESH,
    broker_report,
    ounces,
    plain_reason,
    usd,
)
from cosmic.trading import mandates
from cosmic.trading.accounts import get_account

DAY = timedelta(hours=24)
TRADES_SHOWN = 5  # the most recent closed trades listed one by one
REASONS_SHOWN = 4  # the commonest reasons an entry was not traded
FILLED = frozenset({"FILLED", "PARTIALLY_FILLED"})
HEADING = "Your robots, last 24 h (demos: real orders, virtual money):"


@dataclass(frozen=True)
class Closed:
    """One closed trade of a robot: when, its side, its net after costs and its result in R."""

    at: datetime
    side: str
    net: Decimal
    r: Decimal | None


async def closed_trades(conn: AsyncConnection, account_id: object, since: datetime) -> list[Closed]:
    """The robots' trades on this account closed since ``since`` (a robot's trade names its
    mandate; the owner's own trades at the broker are not intents, and are never counted)."""
    filled = learning.entry_fills()
    rows = await conn.execute(
        select(
            post_trade_reviews.c.realized_pnl,
            post_trade_reviews.c.created_at,
            trade_intents.c.side,
            func.coalesce(filled.c.qty, trade_intents.c.quantity).label("quantity"),
            func.coalesce(filled.c.price, trade_intents.c.limit_price).label("price"),
            trade_intents.c.management_plan,
        )
        .select_from(post_trade_reviews)
        .join(trade_intents, trade_intents.c.id == post_trade_reviews.c.intent_id)
        .outerjoin(filled, filled.c.intent_id == trade_intents.c.id)
        .where(
            trade_intents.c.account_id == account_id,
            trade_intents.c.details.has_key("mandate_id"),
            post_trade_reviews.c.created_at >= since,
            post_trade_reviews.c.realized_pnl.is_not(None),
        )
        .order_by(post_trade_reviews.c.created_at)
    )
    out = []
    for r in rows:
        net = Decimal(str(r.realized_pnl))
        out.append(
            Closed(
                r.created_at,
                r.side,
                net,
                learning.result_in_r(net, r.quantity, r.price, r.management_plan),
            )
        )
    return out


def why_not(status: str, reason: str | None, order_status: str | None) -> str | None:
    """Why one entry never reached the market or was not filled there, in the owner's words;
    None when it filled or may still fill."""
    if order_status in FILLED or status == "EXECUTED" or status in mandates.IN_FLIGHT:
        return None
    text = (reason or "").strip()
    cap = re.search(r"today's (\d+) auto trades are used", text)
    if cap:  # Robot B's cap counts its filled trades (S139c); another rule's, its approvals
        return f"its {cap.group(1)}-a-day cap was full"
    code = text[:3]
    if re.fullmatch(r"R\d\d", code):
        return f"{CHECKS.get(code, 'a risk check')} ({code})"
    if "EXPIRED" in text or order_status == "EXPIRED":
        return "it expired at the broker unfilled"
    if text.startswith("demo mandate: "):
        return "its mandate: " + text.removeprefix("demo mandate: ")
    return plain_reason(text.removeprefix("venue rejected: "))


async def entries(
    conn: AsyncConnection, account_id: object, since: datetime
) -> tuple[int, int, Counter[str]]:
    """The robots' entries on this account since ``since``: how many, how many filled, and why
    the others were not traded."""
    rows = await conn.execute(
        select(trade_intents.c.status, trade_intents.c.status_reason, orders.c.status)
        .select_from(trade_intents)
        .outerjoin(
            orders, (orders.c.intent_id == trade_intents.c.id) & (orders.c.purpose == "ENTRY")
        )
        .where(
            trade_intents.c.account_id == account_id,
            trade_intents.c.effect.in_(("OPEN", "INCREASE")),
            trade_intents.c.details.has_key("mandate_id"),
            trade_intents.c.created_at >= since,
        )
    )
    tried, filled, why = 0, 0, Counter[str]()
    for status, reason, order_status in rows:
        tried += 1
        if order_status in FILLED or status == "EXECUTED":
            filled += 1
        words = why_not(status, reason, order_status)
        if words is not None:
            why[words] += 1
    return tried, filled, why


def _closed_lines(closed: list[Closed]) -> list[str]:
    if not closed:
        return ["  Closed: no trade"]
    won = sum(1 for c in closed if c.net > 0)
    lost = sum(1 for c in closed if c.net < 0)
    known = [c.r for c in closed if c.r is not None]
    in_r = (
        f" · {sum(known, ZERO):+.2f} R"
        if len(known) == len(closed)
        else f" · {sum(known, ZERO):+.2f} R on {len(known)} of them (the others' stop unknown)"
        if known
        else ""
    )
    out = [
        f"  Closed {len(closed)} trade(s): {won} won, {lost} lost{in_r} · net "
        f"{usd(sum((c.net for c in closed), ZERO), sign=True)} USD"
    ]
    if len(closed) > TRADES_SHOWN:
        out.append(f"   … {len(closed) - TRADES_SHOWN} earlier, then:")
    for c in closed[-TRADES_SHOWN:]:
        r = f"{c.r:+.2f} R" if c.r is not None else "R unknown"
        out.append(f"   • {c.at:%H:%M} {c.side} {r} ({usd(c.net, sign=True)} USD)")
    return out


def _age(at: datetime, now: datetime) -> str:
    minutes = int((now - at).total_seconds() // 60)
    return f"{minutes} min" if minutes < 120 else f"{minutes // 60} h"


async def robot(conn: AsyncConnection, now: datetime, spec: robot_setup.Spec) -> list[str]:
    """One robot's morning lines."""
    head = f"🤖 {spec.name} · {spec.broker} demo"
    account_id = await robot_setup.own_account(conn, spec)
    if account_id is None:
        setup = await robot_setup.status(conn, now, spec)
        return [f"{head} · {setup.stage}: {setup.text[:200]}"]
    account = await get_account(conn, account_id=account_id)
    running = await robot_setup.running(conn, now, spec)
    m = running[0] if running else None
    ctl = await controls.get(conn, m.id) if m is not None else None
    if m is None:
        setup = await robot_setup.status(conn, now, spec)
        lines = [f"{head} · NOT RUNNING ({setup.stage}): it takes no trade until its START"]
    elif ctl is not None and ctl.status != controls.RUNNING:
        said = f" ({ctl.status_reason})" if ctl.status_reason else ""
        lines = [f"{head} · {ctl.status.replace('_', ' ')}{said}"]
    else:
        lines = [f"{head} · RUNNING"]
    balance, equity, at = await broker_report(conn, account.broker_adapter)
    held: list[tuple[uuid.UUID, Decimal]] = []
    res = None
    if m is not None:
        home = home_of(account)
        inst = await md.instrument_by_key(conn, home.gold)
        held = await hfm_demo._held_entries(conn, account, inst.id, {str(m.id)})
        price = await sim.price_now(conn, now, bridge=home.prices, symbol=home.symbol)
        if ctl is not None and price is not None:
            res = await controls.results(conn, m, ctl, now, held, price.bid, price.ask)
    money = (
        f"  Balance {usd(balance)} USD at {spec.broker}"
        if balance is not None
        else f"  Balance: {spec.broker} has not reported it"
    )
    if equity is not None and balance is not None and str(equity) != str(balance):
        money += f" · equity {usd(equity)}"
    if res is not None:
        money += f" · since START {usd(res.total, sign=True)} USD"
    lines.append(money)
    lines += _closed_lines(await closed_trades(conn, account.id, now - DAY))
    if m is not None and learning.on(account):
        card = await learning.card(conn, m)
        if card is not None and card.trades:
            lines.append(
                f"  Record since START: {card.trades} trade(s) · won {card.won} · lost "
                f"{card.lost} · net {usd(card.net, sign=True)} USD{card.in_r}"
            )
    for intent_id, qty in held:
        side = await conn.scalar(
            select(trade_intents.c.side).where(trade_intents.c.id == intent_id)
        )
        lines.append(f"  Open: {side} {ounces(qty)}, its stop and target held by {spec.broker}")
    tried, filled, why = await entries(conn, account.id, now - DAY)
    if tried:
        text = f"  Entries: {tried} tried, {filled} filled"
        if why:
            shown = why.most_common(REASONS_SHOWN)
            text += "; not traded: " + "; ".join(f"{n}× {words}" for words, n in shown)
            rest = sum(why.values()) - sum(n for _, n in shown)
            if rest:
                text += f"; {rest} for other reasons"
        lines.append(text)
    else:
        lines.append("  Entries: none in the last 24 h")
    if at is None or now - at > REPORT_FRESH:
        silent = "has never reported" if at is None else f"has not reported for {_age(at, now)}"
        lines.append(f"  BLOCKED: {spec.terminal} {silent}: its orders wait for it")
    return lines


async def morning_lines(conn: AsyncConnection, now: datetime) -> list[str]:
    """The morning section: each robot apart, then the SIMULATED Cent book."""
    out = [HEADING]
    for spec in robot_setup.robots():
        out += await robot(conn, now, spec)
    books = await cent_book.books(conn, now)
    out.append("Your 100 USD real account, SIMULATED (the demos' trades on a 100 USD Cent book):")
    out += [f"  • {line}" for line in cent_book.summary(books)]
    return out
