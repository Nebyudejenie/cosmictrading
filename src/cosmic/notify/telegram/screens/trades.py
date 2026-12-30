"""/trades (T4, the owner's request of 2026-12-25: "open trades live: entry, stop, target, result
now in USD and R, distance to stop and target in USD").

The robots' own open trades on their own demos: never a trade the owner opened by hand, and never
the real account. The price is Exness's as the robot's terminal last reported it, a few seconds old:
it is called DELAYED, never live. "Exness holds its stop and its target" is the broker's own record
of that very trade in a fresh report (``morning.protection``); without one it is not confirmed,
never assumed. Its best and worst so far, the chance that its target comes before its stop, and the
price gap are the Trade Monitor's (TM-1, ``reporting.monitor``)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.money import ZERO
from cosmic.gold import learning, sim
from cosmic.notify.telegram.robots import num, ounces, usd
from cosmic.notify.telegram.screens import facts
from cosmic.notify.telegram.screens.common import (
    OWNER_ZONE,
    Ask,
    Screen,
    Shown,
    clock,
    lasted,
    signed,
    your_time,
)
from cosmic.reporting import monitor, morning
from cosmic.reporting.robot_panel import OpenTrade
from cosmic.trading.brokers.hfm_trade_check import session_closed


@dataclass(frozen=True)
class Shape:
    """What the trade planned, and when its entry filled."""

    opened: datetime
    plan: Mapping[str, Any]


def level(name: str, at: Decimal | None, t: OpenTrade, price: sim.Price | None) -> str:
    """ "Stop 4,530.20: 22.10 USD of price away; if hit, -53.70 USD"."""
    if at is None:
        return f"{name}: not on record"
    buy = t.side == "BUY"
    away = ""
    if price is not None:
        # a buy is closed at the bid, a sell at the ask; the stop stands on the losing side
        gone = price.bid - at if buy else at - price.ask
        if name == "Target":
            gone = -gone
        away = f": {usd(gone)} USD of price away" if gone > ZERO else ": the price is there now"
    ends = ""
    if t.entry is not None:
        result = (at - t.entry if buy else t.entry - at) * t.ounces
        ends = f"; if hit, {signed(result)} USD"
    return f"{name} {num(at)}{away}{ends}"


def lines_of(
    t: OpenTrade, shape: Shape | None, price: sim.Price | None, now: datetime
) -> list[str]:
    opened = ""
    if shape is not None:
        opened = f", open {lasted(shape.opened, now)} (since {clock(shape.opened, now)})"
    lines = [f"{t.side} {ounces(t.ounces)}{opened}"]
    out = None if price is None else price.bid if t.side == "BUY" else price.ask
    lines.append(f"Entry {num(t.entry)} · price now {'not known' if out is None else num(out)}")
    if t.floating is None:
        lines.append("Result now: not known without a price")
    else:
        r = learning.result_in_r(t.floating, t.ounces, t.entry, shape.plan if shape else None)
        in_r = "R not known" if r is None else f"{r:+.2f} R"
        lines.append(f"Result now: {signed(t.floating)} USD, {in_r}")
    lines.append(level("Stop", t.stop, t, price))
    lines.append(level("Target", t.take_profit, t, price))
    return lines


async def held_at_broker(conn: AsyncConnection, n: facts.Now, h: morning.Held) -> tuple[str, bool]:
    """Whether the broker itself holds this trade's stop and target now, in words, and whether that
    is a warning: only its own record in a fresh report confirms it."""
    assert n.term is not None and n.home is not None
    return await morning.guarded(conn, n.at, n.spec, n.home, n.term, h, lambda at: clock(at, n.at))


def _held(n: facts.Now, words: str, bad: bool) -> str:
    if bad:
        return f"⚠️ {words[0].upper()}{words[1:]}"
    return f"✅ {n.spec.broker} holds its stop and its target"


async def held_line(conn: AsyncConnection, n: facts.Now, h: morning.Held) -> str:
    return _held(n, *await held_at_broker(conn, n, h))


async def robot_lines(conn: AsyncConnection, n: facts.Now) -> list[str]:
    guards = {h.intent_id: await held_at_broker(conn, n, h) for h in n.held}
    out: list[str] = []
    for w in await monitor.of(conn, n.at, n.spec, n.held, n.price, guards):
        first, *rest = lines_of(w.trade, Shape(w.opened, w.plan), n.price, n.at)
        out += [
            "",
            f"{n.name} · {first}",
            *rest,
            _held(n, *guards[w.entry_id]),
            f"So far: {monitor.so_far(w)}",  # TM-1
            f"Chance now: {monitor.chance(w)}",
        ]
        if n.price is not None:
            out.append(f"Price gap now: {monitor.gap(w)}")
    if n.price is None:
        out.append(_no_price(n.at))
    else:
        at = f"{n.price.at.astimezone(OWNER_ZONE):%H:%M:%S}"
        out.append(f"{n.spec.broker} demo price at {at} your time (DELAYED)")
    return out


def _no_price(now: datetime) -> str:
    if session_closed(now) is not None:
        return "No price now: gold is closed, or about to open"
    return "No price now: gold is closed (a holiday), or its prices have stopped"


async def build(ask: Ask) -> Shown:
    conn = ask.conn
    assert conn is not None
    lines = [f"📈 Open trades · {your_time(ask.now)}"]
    any_open = False
    for spec, n in await facts.each(conn, ask.now, facts.brief):
        if n is None:
            lines += ["", facts.unread(spec)]
            continue
        if not n.held:
            continue
        any_open = True
        lines += await robot_lines(conn, n)
    if not any_open:
        lines += ["", "No robot holds a trade now."]
    lines += ["", monitor.news_line(ask.now, your_time)]
    lines += ["", "The robots' own trades, demo accounts, virtual money; results before any fee."]
    return Shown("\n".join(lines))


TRADES = Screen("trades", "📈 Open trades", "See", build, cache_seconds=5)
