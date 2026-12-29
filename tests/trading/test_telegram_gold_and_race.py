"""T5 and T9, the owner's request of 2026-12-25: /gold and /race over the robots' own Exness demos
(the real ``gold.sim_tick`` handler, the real bridge program, emulated MT5 terminals). /gold's
figures are compared with the terminal's price and the stored candles, its trends with the
functions the robots decide by; /race with the daily message and the terminals' balances."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy import func, select

from cosmic.core.config import Settings
from cosmic.db.schema_gold import gold_predictions
from cosmic.gold import predictions, trend_test
from cosmic.market import hfm_candles
from cosmic.notify.telegram import menu, runner
from cosmic.notify.telegram.handlers import Update
from cosmic.notify.telegram.robots import num, usd
from cosmic.notify.telegram.screens.common import OWNER_ZONE, your_time
from cosmic.reporting import race
from cosmic.trading import mandates
from tests.telegram_screens import line
from tests.trading.test_robots_c_d_step import TERMINAL
from tests.trading.test_robots_c_d_step import four as four
from tests.trading.test_telegram import TG_ID, linked
from tests.trading.test_telegram_see import AT, _opened, _show, _wait

pytestmark = [
    pytest.mark.keeps_binance_paused,
    pytest.mark.exness_market,
    pytest.mark.hfm_dormant,
]
WAY = {"UP": "up", "DOWN": "down", "FLAT": "flat"}


async def test_gold_as_the_robots_see_it(four: Any, settings: Settings) -> None:
    f = await four("ABCD")
    show, clock = _show(f, settings), f.h.env.clock
    held = await _opened(f, "A", "C", "D")
    async with f.db.connect() as conn:
        before = await conn.scalar(select(func.count()).select_from(gold_predictions))
        now = clock.now()
        reading = await trend_test.reading_now(conn, now, sell=True)
        of_b = await predictions.latest(conn)
        hours = [
            c
            for c in await hfm_candles.candles(conn, "1h", 48, complete_only=False)
            if c.open_time >= mandates.day_start(now)
        ]
    told = await show("gold")
    bid, ask = f.emus[TERMINAL["A"]].book["XAUUSD"]
    assert told.startswith(f"🥇 Gold · {your_time(now)}\n")
    assert line(told, "Sell price") == f"Sell price {num(bid)} · buy price {num(ask)}"
    assert "(Exness demo price, DELAYED, 17:15)" in told  # 14:15 UTC, the owner's clock
    assert line(told, "Price gap").startswith(f"Price gap (spread): {usd(ask - bid)} USD an ounce")
    high, low = max(c.high for c in hours), min(c.low for c in hours)
    assert line(told, "Today since 03:00:") == (
        f"Today since 03:00: high {num(high)} · low {num(low)} · range {usd(high - low)} USD"
    )
    # Wednesday 14:15 UTC, summer time: London 07:00 to 16:00 UTC, New York 12:00 to 21:00
    assert line(told, "Open now:") == (
        "Open now: London (10:00-19:00) and New York (15:00-00:00), gold's busiest hours"
    )
    # the trends as the robots' own functions read them
    assert reading.h4 == "UP" and reading.h1 is not None and reading.rsi is not None
    assert "• 4 hours: up (A, C and D buy only while it is so)" in told
    assert f"• 1 hour: {WAY[reading.h1]} (shown only, not used now)" in told
    momentum = line(told, "• 15-minute momentum")
    assert momentum.startswith(f"• 15-minute momentum (RSI): {reading.rsi:.0f} (a buy needs it")
    own = line(told, "• Robot B's")
    if of_b is not None and of_b.features and now - of_b.bar <= timedelta(minutes=10):
        assert f"15 minutes {WAY[of_b.features['m15']]}, 5 minutes" in own
    else:
        assert own == "• Robot B's 15 and 5 minutes: not read now"
    # each robot, as /why has its last decision
    why = await show("why")
    for key in held:
        said = line(told, f"🟢 Robot {key}: ")
        assert "filled at" in said and said.split(": ", 1)[1] in why
    assert "🟢 Robot B: " in told
    # looking makes no prediction and asks no one else's market
    async with f.db.connect() as conn:
        after = await conn.scalar(select(func.count()).select_from(gold_predictions))
    assert after == before
    assert not {w for w in ("PAXG", "Binance", "HFM", " UTC", "None") if w in told}

    # Sunday at noon, gold closed: no price, trend or session is made up
    f.silent.update(f.emus)
    monday = race.monday(clock.now()) + timedelta(days=7)
    clock.advance(seconds=(monday - timedelta(hours=12) - clock.now()).total_seconds())
    told = await show("gold")
    assert "No Exness price since " in told and ": gold is closed now, or about to open" in told
    assert line(told, "Its last day, Wed 14 Oct:").startswith("Its last day, Wed 14 Oct: high ")
    assert "Open now" not in told and "No big session" not in told
    closed = "not read now: no new candle: gold is closed, or its prices have stopped"
    assert f"• A, C and D: {closed}" in told
    assert "• Robot B's 15 and 5 minutes: not read now" in told


async def test_the_race_when_the_owner_asks_before_c_and_d_start_and_after(
    four: Any, settings: Settings
) -> None:
    f = await four("AB")
    show, clock = _show(f, settings), f.h.env.clock
    assert "🏁" in await show("race")
    async with f.db.connect() as conn:
        assert await race.racers(conn, clock.now()) == []  # no daily message yet
        rows = await race.side_by_side(conn, clock.now())
    assert [r.robot for r in rows] == ["A", "B"]
    # each from the START of the run that runs now, not from an earlier one on the same demo
    assert {r.robot: r.since for r in rows} == {k: m.granted_at for k, m in f.runs.items()}
    held = await _opened(f, "A")
    a = f.emus[AT["A"]]
    pos = held["A"]
    a.move("XAUUSD", f"{pos.tp + 1}", f"{pos.tp + D('1.3')}")
    f.emus[AT["B"]].now_ms = a.now_ms
    await _wait(f, 5)
    for _ in range(20):
        await f.booked()
        for m in f.runs.values():
            await f.h.env.svc.reconciler.reconcile(m.account_id, trigger="test")
        async with f.db.connect() as conn:
            rows = await race.side_by_side(conn, clock.now())
        if rows[0].won:
            break
        await _wait(f, 1)
    told = await show("race")
    ahead = f"{rows[0].change:+,.2f}%"
    assert rows[0].won == 1 and rows[0].change is not None and rows[0].change > 0
    assert f"First now: Robot A, {ahead} since its own START." in told
    assert f"A{a.balance:>10,.2f}{ahead:>9}   1    0" in told
    assert "Robots C and D join when you press their START" in told
    assert "your time" in told.split("\n")[0] and " UTC" not in told
    there = min(r.since for r in rows).astimezone(OWNER_ZONE)
    assert f"Counted since {there:%a} {there.day} {there:%b %H:%M} your time" in told

    # the owner's phone: the table in one width, in the pressed message too
    h, _ = await linked(f.h.env)
    (pressed,) = await h.handle(
        Update(TG_ID, TG_ID, "private", callback_data=menu.data("race"), message_id=7)
    )
    assert pressed.table is not None and pressed.edit == 7
    text, how = runner.written(pressed.text, pressed)
    assert how == {"parse_mode": "HTML"} and text.count("<pre>") == text.count("</pre>") == 1
    assert "Balance" in text.split("<pre>")[1].split("</pre>")[0]
