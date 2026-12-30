"""T2 to T4, the owner's request of 2026-12-25: the bot's "See" screens over the robots' own Exness
demos: the real ``gold.sim_tick`` handler, the real bridge program and emulated MT5 terminals.
Every figure shown is compared with the terminal's own (its positions, its deals, its balance)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from decimal import ROUND_DOWN
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy import event, func, select, text

from cosmic.core.config import Settings
from cosmic.db.schema_execution import post_trade_reviews
from cosmic.gold import controls, robot_setup
from cosmic.notify.telegram import screens
from cosmic.notify.telegram.robots import num
from cosmic.notify.telegram.screens import facts
from cosmic.notify.telegram.screens.common import OWNER_ZONE, signed
from cosmic.reporting import autopsy, morning, race, system_health
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_1
from tests.telegram_screens import line, said
from tests.trading.test_robots_c_d_step import TERMINAL, Four
from tests.trading.test_robots_c_d_step import four as four
from tests.trading.test_robots_on_exness import _reported

pytestmark = [
    pytest.mark.keeps_binance_paused,
    pytest.mark.exness_market,
    pytest.mark.hfm_dormant,
]
SPECS = {s.name[-1]: s for s in robot_setup.robots()}
AT = {**TERMINAL, "B": BRIDGE_EXNESS_1}
Show = Callable[..., Awaitable[str]]
# The most statements one screen may ask the database for, with four robots that hold trades: as
# measured (2026-12-29: /status the most, 235), and a little more. A screen that begins to ask for
# each trade or each day again goes far past it.
BUDGET = {
    "status": 250,
    "robots": 130,
    "robot": 80,
    "trades": 95,  # with the Trade Monitor's lines (TM-1)
    "today": 120,
    "week": 120,
    "health": 100,
    "why": 125,
    "lasttrade": 30,  # with the trade's card (TA-3): 25
    "gold": 135,
    "race": 110,
    "news": 0,
    "lesson": 0,
    "explain": 0,
    "pause": 130,
    "resume": 130,
    "alerts": 3,
}


# An internal code, a tag, a run's name, a UTC time or an empty value: never on a screen
INTERNAL = ("ct-", "WAIT —", "LEARNING", " UTC", "exness-demo-", "None")


@contextmanager
def _counting(f: Four, show: Show) -> Iterator[Callable[..., Awaitable[tuple[str, int]]]]:
    """A screen's answer and how many statements it asked for; only its own: the terminals report
    beside it."""
    counted: ContextVar[list[int] | None] = ContextVar("counted", default=None)

    def statement(*_: Any) -> None:
        n = counted.get()
        if n is not None:
            n[0] += 1

    async def ask(key: str, args: str = "") -> tuple[str, int]:
        n = [0]
        token = counted.set(n)
        try:
            return await show(key, args), n[0]
        finally:
            counted.reset(token)

    engine = f.db.engine.sync_engine
    event.listen(engine, "before_cursor_execute", statement)
    try:
        yield ask
    finally:
        event.remove(engine, "before_cursor_execute", statement)


def _show(f: Four, settings: Settings) -> Show:
    async def show(key: str, args: str = "") -> str:
        return await said(f.db, f.h.env.clock, settings, key, args)

    return show


async def _wait(f: Four, seconds: int) -> None:
    """Later: every terminal that is not silent has reported again."""
    f.h.env.clock.advance(seconds=seconds)
    for e in f.emus.values():
        e.now_ms += seconds * 1000
    for key, e in f.emus.items():
        if key not in f.silent:
            await _reported(e)


async def _opened(f: Four, *keys: str) -> dict[str, Any]:
    """A BUY signal that these robots take: the position each terminal holds."""
    await f.quarter()
    await f.tick(*keys)
    await f.booked()
    await _wait(f, 2)
    held = {}
    for key in keys:
        (held[key],) = f.emus[TERMINAL[key]].positions.values()
    return held


async def _reviewed(f: Four, n: int) -> None:
    """The accounts checked until ``n`` trades are closed, booked and reviewed."""
    for _ in range(20):
        await f.booked()
        async with f.db.connect() as conn:
            if await conn.scalar(select(func.count()).select_from(post_trade_reviews)) == n:
                return
        for m in f.runs.values():
            await f.h.env.svc.reconciler.reconcile(m.account_id, trigger="test")
        await _wait(f, 1)
    raise AssertionError(f"not {n} trades reviewed")


def _net(emu: Any, ticket: int) -> D:
    """The trade's result in the broker's own deals, after commission and swap."""
    deals = [d for d in emu.deals if d.get("position_id") == ticket]
    return sum((D(str(d[k])) for d in deals for k in ("profit", "commission", "swap")), D(0))


async def test_four_robots_on_every_screen_as_their_terminals_have_it(
    four: Any,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = await four("ABCD")
    show = _show(f, settings)
    assert "No robot holds a trade now." in await show("trades")
    assert "No robot has closed a trade yet." in await show("lasttrade")
    assert "No trade closed in it yet." in await show("today")
    assert "It has seen no setup yet." in await show("why", "C")
    held = await _opened(f, "A", "C", "D")
    # the owner's own trade on Robot A's demo, beside its trade: never on the robots' screens
    f.emus[TERMINAL["A"]].by_hand("BUY", "0.07", sl="4050.00")
    await _wait(f, 2)

    # /trades: each trade as its terminal holds it, worked out from the terminal's own numbers
    now = f.h.env.clock.now()
    told = (await show("trades")).split("\n\n")
    parts = {p.split(" · ")[0][-1]: p.split("\n") for p in told if p.startswith("Robot ")}
    assert list(parts) == ["A", "C", "D"]
    for key, pos in held.items():
        ounces, bid = pos.volume * 100, f.emus[TERMINAL["A"]].book["XAUUSD"][0]
        risk, result = pos.price_open - pos.sl, bid - pos.price_open
        first, *rest = parts[key]
        assert first.startswith(f"Robot {key} · BUY {num(ounces)} oz, open "), first
        assert rest[:4] == [
            f"Entry {num(pos.price_open)} · price now {num(bid)}",
            f"Result now: {signed(result * ounces)} USD, {result / risk:+.2f} R",
            f"Stop {num(pos.sl)}: {bid - pos.sl:,.2f} USD of price away; if hit, "
            f"{signed(-risk * ounces)} USD",
            f"Target {num(pos.tp)}: {pos.tp - bid:,.2f} USD of price away; if hit, "
            f"{signed((pos.tp - pos.price_open) * ounces)} USD",
        ]
        assert rest[4] == "✅ Exness holds its stop and its target"
        # TM-1: their figures are in test_monitor.py
        assert [x.split(": ")[0] for x in rest[5:8]] == ["So far", "Chance now", "Price gap now"]
        assert rest[8].startswith("Exness demo price at ") and rest[8].endswith("(DELAYED)")
    assert "0.07" not in "\n".join(told) and "7 oz" not in "\n".join(told)

    # what each holds is what the morning report counts, one statement for all of them
    async with f.db.connect() as conn:
        for key, spec in SPECS.items():
            own = f.runs[key].account_id
            quick = await morning.holding(conn, own, spec.rule)
            slow = await morning.held(conn, own, spec.rule)
            assert [(h.intent_id, h.side, h.instrument_id, h.quantity) for h in quick] == [
                (h.intent_id, h.side, h.instrument_id, h.quantity) for h in slow
            ]
            assert len(quick) == (key in held), key

    # /status, /why, /robots and the cards: all four, running, with their own money
    told_all = await show("status")
    for key in "ABCD":
        money = f"{f.emus[AT[key]].balance:,.2f} USD"
        assert f"🟢 Robot {key}: running" in told_all and money in told_all, (key, told_all)
        card = await show("robot", key)
        assert card.startswith(f"🤖 Robot {key} · ") and "Its rule: " in card
        assert "10 lock its demo" in card and "Since START: no trade closed" in card
        assert money in card
        if key in held:
            size = f"{num(held[key].volume * 100)} oz"
            assert f"BUY {size}: filled at {num(held[key].price_open)}, open now" in told_all
            assert f"BUY {size}: filled at" in await show("why", key)
    assert "at the stop: about 50.00 USD now" in await show("robot", "A")  # 0.5 % of 10,000
    for key, share in (("C", D("0.02")), ("D", D("0.10"))):
        # its open trade counts, at the middle of the price, as its own size rule counts it
        emu, pos = f.emus[AT[key]], held[key]
        behind = (sum(emu.book["XAUUSD"]) / 2 - pos.price_open) * pos.volume * 100
        assert behind < 0
        most = ((emu.balance + behind) * share).quantize(D("0.01"), ROUND_DOWN)
        card = await show("robot", key)
        assert f"now at most {most:,.2f} USD" in card, card

    # /health: what the portal's page calls red, first and by name, and nothing else
    async with f.db.connect() as conn:
        red = [
            p.name
            for p in await system_health.parts(conn, settings, f.h.env.clock.now())
            if not p.ok and p.name != "Website"
        ]
    ill = (await show("health")).split("\n")
    assert red and ill[1].startswith(f"🔴 {len(red)} need")
    assert [x.split(": ")[0] for x in ill if x.startswith("• ")] == [f"• {name}" for name in red]

    # no internal code, tag, version or UTC on any of them, and a bounded number of statements
    asked = {}
    with _counting(f, show) as ask:
        for key, screen in screens.SCREENS.items():
            for args in ("", *(facts.LETTERS if screen.by_robot else "")):
                answer, asked[f"{key} {args}"] = await ask(key, args)
                for word in INTERNAL:
                    assert word not in answer or key == "robots", (key, args, word, answer)
    print(asked)
    over = {k: n for k, n in asked.items() if n > BUDGET[k.split()[0]]}
    assert not over, over

    # one robot that cannot be read hides no other: its failed statement is undone alone
    real, own = morning.terminal, f.runs["C"].account_id

    async def broken(conn: Any, account: Any) -> Any:
        if account.id == own:
            await conn.execute(text("SELECT 1/0"))
        return await real(conn, account)

    with monkeypatch.context() as patch:
        patch.setattr(facts.morning, "terminal", broken)
        for key in ("status", "why", "trades"):
            told_all = await show(key)
            assert "❔ Robot C: could not be read now, so it is UNKNOWN" in told_all, key
            assert "Robot D" in told_all and "Robot A" in told_all

    # terminal 4 silent: Robot C's stop is not confirmed any more, and its money is dated
    f.silent.add(TERMINAL["C"])
    await _wait(f, 100)
    told_all = await show("trades")
    assert told_all.count("✅ Exness holds its stop and its target") == 2
    assert line(told_all, "⚠️").startswith("⚠️ Its stop and target not confirmed: terminal 4 has")
    since = now.astimezone(OWNER_ZONE)
    status = await show("status")
    assert f"🟠 Robot C: running, but terminal 4 has not reported since {since:%H:%M}" in status
    assert f"USD (last report {since:%H:%M})" in status

    # paused by the owner, and switched off with its trade still open
    await f.set("A", controls.PAUSED, "paused by the owner")
    await f.end("D")
    status = await show("status")
    assert "⏸ Robot A: paused by you" in status
    assert (
        "⚪ Robot D: switched off: it waits for a new START; a trade is still open, its stop and "
        "target held by the broker"
    ) in status
    assert "Robot D · BUY" in await show("trades")


async def test_how_the_last_trades_ended_and_the_day_and_week_they_count_in(
    four: Any,
    settings: Settings,
) -> None:
    f = await four("CD")
    show = _show(f, settings)
    clock = f.h.env.clock
    held = await _opened(f, "C", "D")
    c, d = held["C"], held["D"]
    four_, five = f.emus[TERMINAL["C"]], f.emus[TERMINAL["D"]]
    half = ((d.price_open + d.sl) / 2).quantize(D("0.01"))
    ounces, entry, stop = d.volume * 100, d.price_open, d.sl
    (intent,) = await f.intents("C")
    # 1 R as its checks approved it: from the worst price it allowed, as on its card (TA-3)
    at_risk = c.volume * 100 * (intent.limit_price - c.sl)
    # Robot C's trade reaches its target; the owner closes 2 oz of Robot D's by hand, halfway to
    # its stop, and its stop takes the rest
    four_.move("XAUUSD", f"{c.tp + 1}", f"{c.tp + D('1.3')}")
    five.move("XAUUSD", f"{half}", f"{half + D('0.3')}")
    five.by_hand("SELL", "0.02", position=d.ticket)
    four_.now_ms = five.now_ms
    await _wait(f, 5)
    await f.booked()
    five.move("XAUUSD", f"{stop - D('0.5')}", f"{stop - D('0.2')}")
    four_.now_ms = five.now_ms
    await _wait(f, 60)
    await _reviewed(f, 2)

    won, lost = _net(four_, c.ticket), _net(five, d.ticket)
    assert won > 0 > lost
    told = await show("lasttrade", "c")
    assert told.startswith("🏁 Robot C's last closed trade · ")
    assert f"✅ Won {signed(won)} USD, {won / at_risk:+.2f} R, after costs" in told
    assert "Why it ended: its target was hit." in told
    told = await show("lasttrade", "D")
    assert f"Robot D · BUY {num(ounces)} oz" in told and f", at {num(entry)}" in told
    assert f"❌ Lost {signed(lost)} USD, after costs" in told  # no R: half of it was the owner's
    assert (
        f"Why it ended: 2 oz: you closed it by hand in MT5; {num(ounces - 2)} oz: its stop was hit."
    ) in told
    assert "never as a win or a loss of the robot" in told
    # its whole card (TA-3): the one label, what it was judged by, and each part's end
    assert f"🔎 {autopsy.OWNER_ACTION}: {autopsy.MEANS[autopsy.OWNER_ACTION]}." in told
    assert "• Closed by you: 2 oz, by hand in MT5 (limit: none of it)" in told
    assert f": 2 oz, you closed it by hand in MT5, at {half:,.2f}; " in line(told, "How it ended:")
    names = ("Decision", "Its size", "Market at entry", "News", "Execution", "While it was open")
    for name in names:
        assert line(told, f"{name}: ")
    assert "Every test, with its limit:" in told and "✗ Closed by you: 2 oz" in told
    assert "🔎 NORMAL WIN: it won, and nothing went wrong." in await show("lasttrade", "c")
    newest = await show("lasttrade")
    assert newest.startswith("🏁 The robots' last closed trade") and "Robot D · BUY" in newest
    for text_ in (told, newest):
        assert "ct-" not in text_ and "Its code in the portal: T-" in text_

    # the day and the week, from the terminals' own results
    async def period(key: str) -> dict[str, str]:
        lines = (await show(key)).split("\n")
        return {x.split(":")[0]: x for x in lines if ":" in x}

    today = await period("today")
    assert today["Robot C"].startswith(f"Robot C: {signed(won)} USD (+")
    assert today["Robot D"].startswith(f"Robot D: {signed(lost)} USD (-")
    assert today["Together"].startswith(f"Together: {signed(won + lost)} USD, 2 trades (demo, v")
    assert today["Best trade"] == f"Best trade: Robot C, {signed(won)} USD."  # D's: the owner's
    assert today["Not started yet"] == "Not started yet: Robot A, Robot B"
    assert f"1 trade: 1 closed by you ({signed(lost)} USD)" in await show("today")
    assert "By cause" not in await show("today")
    week = (await show("week")).split("\n")
    c_, d_ = (next(i for i, x in enumerate(week) if x.startswith(f"Robot {k}: ")) for k in "CD")
    assert week[c_ + 2] == "   By cause: 1 × NORMAL WIN" and d_ == c_ + 3
    assert week[d_ + 2] == "   By cause: 1 × OWNER ACTION"
    assert week[-1].startswith("By cause: each trade counts once, by its card's main label.")
    # with closed trades and their cards too: as many statements whatever their number
    asked = {}
    with _counting(f, show) as ask:
        for key, args in (("today", ""), ("week", ""), ("why", ""), ("lasttrade", "D")):
            answer, asked[key] = await ask(key, args)
            assert not [word for word in INTERNAL if word in answer], (key, answer)
    assert all(n <= BUDGET[k] for k, n in asked.items()), asked
    card = await show("robot", "C")
    for name in ("Today", "This week", "Since START"):
        assert line(card, f"• {name}: ").startswith(f"• {name}: {signed(won)} USD, 1 trade: 1 won")
    assert "losing trades in a row: 0 now; 10 lock its demo" in card
    assert "losing trades in a row: 1 now" in await show("robot", "D")
    assert "won +" in await show("why", "C") and "closed by you, -" in await show("why", "D")
    assert "No robot holds a trade now." in await show("trades")

    # 00:00 UTC ends the robots' day and Monday's their week, to the minute
    f.silent.update(f.emus)

    async def at(when: datetime) -> tuple[str, str]:
        clock.advance(seconds=(when - clock.now()).total_seconds())
        shown = []
        for key in ("today", "week"):
            told = await show(key)
            (total,) = [
                x for x in told.split("\n") if x.startswith(("Together", "No trade closed"))
            ]
            shown.append(total.split(" USD")[0])
        return shown[0], shown[1]

    night = race.today(clock.now()) + timedelta(days=1)
    total, none = f"Together: {signed(won + lost)}", "No trade closed in it yet."
    assert await at(night - timedelta(minutes=1)) == (total, total)
    assert await at(night) == (none, total)
    monday = race.monday(clock.now()) + timedelta(days=7)
    # Sunday at noon, gold closed: no price is made up, and a money figure says when it was reported
    assert await at(monday - timedelta(hours=12)) == (none, total)
    status = await show("status")
    assert "No Exness price since " in status and ": gold is closed now, or about to open" in status
    assert "USD (last report Wed 14 Oct " in status
    assert await at(monday - timedelta(minutes=1)) == (none, total)
    assert await at(monday) == (none, none)
    # an ordinary Tuesday afternoon without a price: a holiday, or the prices have stopped
    await at(monday + timedelta(days=1, hours=14))
    assert "gold is closed (a holiday), or its prices have stopped" in await show("status")
