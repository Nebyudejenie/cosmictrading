"""/gold (T5, the owner's request of 2026-12-25): Exness's gold as the robots see it: the price,
today's range, the price gap, the sessions, the trends their rules read, and what each robot waits
for. Facts only: never where the price will go, nor what to do.

It took the place of the old research board (another market's daily candles), which the portal
keeps. Each trend comes from the function the robot itself decides by: Robots A, C and D
(``trend_test.reading_now``), and Robot B's 1-minute rule while it was its own (its last
prediction, read as stored). Gold's Clock (GC-3) reads no trend: it buys by the hour."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.gold import golds_clock_view, predictions, sim, timing, trend_buy, trend_test
from cosmic.market import data as md
from cosmic.market import hfm_candles
from cosmic.notify.telegram.robots import num, usd
from cosmic.notify.telegram.screens import decisions, facts, status, words
from cosmic.notify.telegram.screens.common import (
    OWNER_ZONE,
    Ask,
    Screen,
    Shown,
    clock,
    your_time,
)

USUAL_OVER = timedelta(hours=24)  # the usual price gap: its middle value over this long
HOURS_READ = 48  # 1-hour candles: enough for the last two trading days
B_FRESH = timedelta(minutes=10)  # Robot B judges its trends every minute
FOLLOWERS = "A, C and D"  # one rule (the owner, 2026-12-22)
WAY = {"UP": "up", "DOWN": "down", "FLAT": "flat"}


async def price_lines(conn: AsyncConnection, now: datetime) -> list[str]:
    price, _ = await sim.feed(conn, now)
    if price is None:
        return [await status.price_line(conn, now)]
    gap = price.ask - price.bid
    gold = await md.instrument_by_key(conn, hfm_candles.FEED.instrument)
    share = await md.median_spread(conn, gold.id, now, USUAL_OVER)
    usual = "" if share is None else f"; usually {usd(share * (price.ask + price.bid) / 2)}"
    return [
        f"Sell price {num(price.bid)} · buy price {num(price.ask)}",
        f"(Exness demo price, DELAYED, {clock(price.at, now)})",
        f"Price gap (spread): {usd(gap)} USD an ounce{usual}",
    ]


def _utc_day(t: datetime) -> datetime:
    return t.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


async def day_line(conn: AsyncConnection, now: datetime) -> str | None:
    """The day's highest and lowest price: Exness's own day, from 00:00 UTC, as MT5's daily
    candle has it and the robots count theirs. Before a new day's first price, the last one's."""
    hours = await hfm_candles.candles(conn, "1h", HOURS_READ, complete_only=False)
    if not hours:
        return None
    day = _utc_day(hours[-1].open_time)
    seen = [c for c in hours if c.open_time >= day]
    high, low = max(c.high for c in seen), min(c.low for c in seen)
    name = (
        f"Today since {day.astimezone(OWNER_ZONE):%H:%M}"
        if day == _utc_day(now)
        else f"Its last day, {day.astimezone(OWNER_ZONE):%a %d %b}"
    )
    return f"{name}: high {num(high)} · low {num(low)} · range {usd(high - low)} USD"


def session_line(now: datetime) -> str:
    """Which of gold's big sessions are open, by the clock (``gold.timing``)."""
    here = [
        f"{name} ({opens.astimezone(OWNER_ZONE):%H:%M}-{closes.astimezone(OWNER_ZONE):%H:%M})"
        for name, opens, closes in timing.open_sessions(now)
    ]
    if not here:
        return "No big session is open: the quiet hours of the day"
    busy = {"London", "New York"} <= {name for name, _, _ in timing.open_sessions(now)}
    return f"Open now: {' and '.join(here)}" + (", gold's busiest hours" if busy else "")


def followed(r: trend_buy.Reading, now: datetime) -> list[str]:
    """What Robots A, C and D read from the last closed candles."""
    if r.h4 is None or r.rsi is None:
        return [f"• {FOLLOWERS}: not read now: {words.plain(r.why, now)}"]
    big, small = WAY[r.h4], WAY.get(r.h1 or "", "not known")
    use = (
        f"{FOLLOWERS} trade only when it is up or down"
        if r.h4 == "FLAT"
        else f"{FOLLOWERS} {'buy' if r.h4 == 'UP' else 'sell'} only while it is so"
    )
    hour = "it must agree with the 4 hours" if trend_test.H1_FILTER else "shown only, not used now"
    turn = {
        "UP": "a buy needs it to rise through 50",
        "DOWN": "a sell needs it to fall through 50",
        "FLAT": "a trade needs it to cross 50, and a 4-hour trend",
    }[r.h4]
    return [
        f"• 4 hours: {big} ({use})",
        f"• 1 hour: {small} ({hour})",
        f"• 15-minute momentum (RSI): {r.rsi:.0f} ({turn})",
    ]


async def of_robot_b(conn: AsyncConnection, now: datetime) -> str:
    """Its own two trends, at the last minute it judged; or the hour it buys at."""
    b = facts.spec_of("B")
    if b is not None and b.profile is not None:
        buys, closes = golds_clock_view.times(now)
        return f"• Robot B reads no trend: it buys at {buys} and closes at {closes}, by the clock"
    p = await predictions.latest(conn)
    seen = dict(p.features or {}) if p is not None and now - p.bar <= B_FRESH else {}
    fifteen, five = WAY.get(seen.get("m15", "")), WAY.get(seen.get("m5", ""))
    if fifteen is None or five is None:
        return "• Robot B's 15 and 5 minutes: not read now"
    return f"• Robot B's own: 15 minutes {fifteen}, 5 minutes {five} (it needs both the same way)"


async def waits(conn: AsyncConnection, now: datetime) -> list[str]:
    """What each robot waits for: its last decision while it runs, else what keeps it still."""
    lines = []
    for spec, n in await facts.each(conn, now):
        if n is None:
            lines.append(facts.unread(spec))
            continue
        mark, doing = facts.state(n)
        if n.run is not None and mark == facts.GREEN:
            seen = await decisions.last(conn, (n.run.id,))
            doing = decisions.decided(seen, now, {h.intent_id for h in n.held})
            doing = facts.coming(n) or doing
        lines.append(f"{mark} {n.name}: {doing}")
    return lines


async def build(ask: Ask) -> Shown:
    conn, now = ask.conn, ask.now
    assert conn is not None
    lines = [f"🥇 Gold · {your_time(now)}", *await price_lines(conn, now)]
    day = await day_line(conn, now)
    if day is not None:
        lines.append(day)
    if not timing.weekend(now):
        lines.append(session_line(now))
    reading = await trend_test.reading_now(conn, now, sell=True)
    lines += [
        "",
        "Trends as the robots read them, from closed candles:",
        *followed(reading, now),
        await of_robot_b(conn, now),
        "",
        "What each robot waits for:",
        *await waits(conn, now),
        "",
        "Facts only: nothing here says where the price will go.",
    ]
    return Shown(
        "\n".join(lines),
        [[("❓ Why (no) trade", "m:why"), ("📖 Explain a word", "m:explain")]],
    )


GOLD = Screen("gold", "🥇 Gold now", "Understand", build, cache_seconds=30)
