"""/status (T2, the owner's request of 2026-12-25): everything on one screen. For each robot:
running or why not, its balance as its broker reports it, today's result, its open trade, its last
decision and why; Robots A, C and D together while two of them hold gold (CE-1); then the system's
health, the gold price and the next news window."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.money import ZERO
from cosmic.gold import sim
from cosmic.notify.telegram.robots import num, ounces
from cosmic.notify.telegram.screens import decisions, facts, health
from cosmic.notify.telegram.screens.common import (
    OWNER_ZONE,
    Ask,
    Screen,
    Shown,
    clock,
    signed,
    your_time,
)
from cosmic.reporting import combined, morning, robot_panel
from cosmic.reporting.robot_panel import OpenTrade
from cosmic.trading import mandates, news, queries
from cosmic.trading.brokers.hfm_trade_check import session_closed
from cosmic.trading.modes import Mode

# What each mode means for the robots' demos; its own name stands beside it.
MODES = {
    Mode.PAPER_TRADING.value: "Demo trading is on",
    Mode.EMERGENCY_STOP.value: "🛑 EMERGENCY STOP is on: no new trade opens",
    Mode.PROTECTION_ONLY.value: "🛑 Protection only: no new trade opens",
    Mode.RESEARCH_ONLY.value: "Research only: no trade opens",
}


async def mode_line(conn: AsyncConnection) -> str:
    banner = await queries.authority_banner(conn)
    mode = banner["mode"]
    live = "ENABLED" if banner["live_enabled"] else "DISABLED"
    return f"{MODES.get(mode, 'Mode')} ({mode}) · real money {live}"


async def today(conn: AsyncConnection, n: facts.Now) -> tuple[list[morning.Closed], Decimal]:
    """Its trades closed today (its own day, from 00:00 UTC) and their result after costs."""
    assert n.account is not None
    start = mandates.day_start(n.at)
    closed = [t for t in await morning.closed_trades(conn, n.account.id, start) if t.at >= start]
    return closed, sum((t.net for t in closed), ZERO)


async def trades_of(conn: AsyncConnection, n: facts.Now) -> list[OpenTrade]:
    """Its open trades, with their result now at the price it decides at."""
    if not n.held:
        return []
    bid, ask = (n.price.bid, n.price.ask) if n.price is not None else (ZERO, ZERO)
    return await robot_panel.open_trades(
        conn, [(h.intent_id, h.quantity) for h in n.held], bid, ask
    )


def open_now(trades: Sequence[OpenTrade]) -> str:
    if not trades:
        return "nothing open"
    said = ", ".join(f"{t.side} {ounces(t.ounces)}" for t in trades)
    results = [t.floating for t in trades]
    if any(r is None for r in results):
        return f"open: {said} (its result now is not known: no fresh price)"
    return f"open: {said}, {signed(sum((r for r in results if r is not None), ZERO))} now"


def together(t: combined.Together, now: datetime) -> list[str]:
    """Robots A, C and D side by side (CE-1): what they hold at once, and what it can cost."""
    gold = " and ".join(f"{ounces(oz)} {side}" for side, oz in t.sides.items())
    lost = ", ".join(
        f"{p.robot[-1]} {'not known' if p.at_stop is None else signed(p.at_stop)}" for p in t.parts
    )
    lines = [
        f"⚖️ {combined.told(t, lambda at: clock(at, now))}: {gold} together",
        f"   If every stop is hit: {_sum(t.at_stop)} ({lost})",
        f"   Together now: {_sum(t.now)}",
    ]
    if t.unread:
        lines.append(f"   Not counted, as it could not be read now: {', '.join(t.unread)}")
    return lines


def _sum(value: Decimal | None) -> str:
    return "not known now" if value is None else f"{signed(value)} USD"


async def robot_lines(
    conn: AsyncConnection, n: facts.Now, trades: Sequence[OpenTrade] = ()
) -> list[str]:
    mark, doing = facts.state(n)
    lines = [f"{mark} {n.name}: {doing}"]
    if n.account is None or (n.run is None and not n.runs):  # it never traded: no figures yet
        return lines
    closed, net = await today(conn, n)
    count = f" ({len(closed)} trade{'s' if len(closed) != 1 else ''})" if closed else ""
    lines.append(f"   {facts.money(n)} · today {signed(net)}{count} · {open_now(trades)}")
    if n.run is not None and mark != facts.STOPPED:  # stopped or locked, it waits for nothing
        seen = await decisions.last(conn, (n.run.id,))
        held = {h.intent_id for h in n.held}
        lines.append(f"   {decisions.decided(seen, n.at, held)}")
    return lines


async def price_line(conn: AsyncConnection, now: datetime) -> str:
    """Gold's price as the robots' terminal reports it, never called live; without one, why."""
    price, _ = await sim.feed(conn, now)
    if price is not None:
        return f"Gold {num(price.bid)} (Exness demo price, DELAYED, {clock(price.at, now)})"
    last = await sim.last_price(conn)
    since = f" since {clock(last.at, now)}" if last is not None else ""
    if session_closed(now) is not None:  # its own calendar: the weekend or the daily break
        return f"No Exness price{since}: gold is closed now, or about to open"
    return f"No Exness price{since}: gold is closed (a holiday), or its prices have stopped"


def news_line(now: datetime) -> str:
    here = news.window_at(now)
    if here is not None:
        until = f"{here.end.astimezone(OWNER_ZONE):%H:%M}"
        return f"News now: {here.what}; no new robot trade until {until}"
    if not news.known(now):
        return "News: the calendar has ended, so no robot opens a trade until it is updated"
    coming = news.next_window(now)
    if coming is None:
        return "News: no window is left in the calendar"
    return (
        f"Next news: {clock(coming.start, now)}-{coming.end.astimezone(OWNER_ZONE):%H:%M}, "
        f"{coming.what}"
    )


async def build(ask: Ask) -> Shown:
    conn, now = ask.conn, ask.now
    assert conn is not None
    lines = [f"📋 Status · {your_time(now)}", await mode_line(conn)]
    holders, unread = [], []
    for spec, n in await facts.each(conn, now):
        lines.append("")
        if n is None:
            lines.append(facts.unread(spec))
            unread += [spec.name] if spec.rule in combined.RULES else []
            continue
        trades = await trades_of(conn, n)
        lines += await robot_lines(conn, n, trades)
        if spec.rule in combined.RULES:
            entries = [h.intent_id for h in n.held]
            found = list(zip(entries, trades, strict=True))
            holders.append(combined.Holder(n.name, found, n.price, facts.balance(n)))
    three = await combined.of(conn, holders, unread)
    if three is not None:
        lines += ["", *together(three, now)]
    lines += [
        "",
        health.in_short(await health.read(ask)),
        await price_line(conn, now),
        news_line(now),
        "Demo accounts, virtual money.",
    ]
    return Shown("\n".join(lines), [[("🩺 What is red", "m:health"), ("❓ Why", "m:why")]])


STATUS = Screen("status", "📋 Status", "See", build, cache_seconds=15)
