"""TM-1, the Trade Monitor part 1 (the owner's plan of 2026-12-13, asked again on 2026-12-25): the
robots' open trades minute by minute, on the page, in the bot's /trades and in its messages. Each
figure is worked out from the robots' own emulated terminals."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal as D
from functools import partial
from html import unescape
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select, text

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema import notifications
from cosmic.gold import hfm_demo, odds, robot_setup
from cosmic.notify.telegram.robots import num
from cosmic.notify.telegram.screens.common import clock
from cosmic.reporting import monitor, morning, trade_watch
from cosmic.reporting.autopsy import signed
from cosmic.reporting.monitor import Watched
from cosmic.trading import news
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_1
from cosmic.web.app import create_app
from cosmic.web.filters import fmt_signed
from cosmic.worker import jobs as worker_jobs
from cosmic.worker.registry import Registry
from tests.e2e.test_accessibility import audit
from tests.helpers import client_for, full_login
from tests.telegram_screens import said
from tests.trading.test_autopsy import AT, _price
from tests.trading.test_gold_m1 import _setup
from tests.trading.test_robots_c_d_step import TERMINAL, Four
from tests.trading.test_robots_c_d_step import four as four
from tests.trading.test_robots_on_exness import _exness_world, _later, _start, _terminals
from tests.trading.test_telegram_see import _opened, _reviewed, _wait

pytestmark = [
    pytest.mark.keeps_binance_paused,
    pytest.mark.exness_market,
    pytest.mark.hfm_dormant,
]
CENT = D("0.01")
Page = Callable[[], Awaitable[str]]


async def _watched(db: Database, server: Any) -> dict[str, Watched]:
    async with db.connect() as conn:
        found, unread = await monitor.read(conn, server.now())
    assert not unread
    return {w.robot[-1]: w for w in found}


@asynccontextmanager
async def _portal(f: Four, settings: Settings) -> AsyncIterator[Page]:
    """The owner signed in once, and what the page says then, in words."""
    server = f.h.env.clock
    before = server.now()
    app = create_app(settings, db=f.db, clock=server)
    async with client_for(app) as c:
        await full_login(c, f.h.env.owner, server)
        for e in f.emus.values():  # signing in waits for the next code: the terminals too
            e.now_ms += int((server.now() - before).total_seconds() * 1000)
        await _wait(f, 1)

        async def page() -> str:
            r = await c.get("/gold/monitor")
            assert r.status_code == 200 and not audit(r.text)
            body = r.text.split("<main", 1)[1].split("</main>")[0]
            return " ".join(re.sub(r"<[^>]+>", " ", unescape(body)).split())

        yield page


async def _minute(db: Database, ctx: Any) -> list[str]:
    """The minute job, once; every message of it there is, each told once for a channel."""
    registry = Registry()
    worker_jobs._register_reports(registry)
    await registry.handlers["notify.trade_watch"](ctx, {})
    n = notifications.c
    async with db.connect() as conn:
        rows = list(
            await conn.execute(
                select(n.payload, n.dedup_key)
                .where(n.kind == trade_watch.KIND, n.channel == "PORTAL")
                .order_by(n.created_at, n.id)
            )
        )
        every = await conn.scalar(
            select(func.count()).select_from(notifications).where(n.kind == trade_watch.KIND)
        )
    assert every is not None and every <= 2 * len(rows)  # the portal's and Telegram's copy
    return [r.payload["text"] for r in rows]


async def test_the_open_trades_of_robots_a_c_and_d(
    four: Any, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = await four("ABCD")
    server = f.h.env.clock
    async with _portal(f, settings) as page:
        assert await _watched(f.db, server) == {}
        assert "No robot holds a trade now." in await page()
        told = await said(f.db, server, settings, "trades")
        assert "No robot holds a trade now." in told and "ext news window: " in told
        assert await _minute(f.db, f.h.ctx) == []

        # one signal, three trades: each as its own terminal has it
        held = await _opened(f, "A", "C", "D")
        f.emus[TERMINAL["A"]].by_hand("BUY", "0.07", sl="4050.00")  # the owner's own: never here
        await _wait(f, 2)
        now = server.now()
        signal = now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0)
        entry, stop, target = held["A"].price_open, held["A"].sl, held["A"].tp
        one = entry - stop
        found = await _watched(f.db, server)
        assert list(found) == ["A", "C", "D"] and len({w.group for w in found.values()}) == 1
        for key, w in found.items():
            pos, t = held[key], w.trade
            assert (t.side, t.ounces) == ("BUY", pos.volume * 100)
            assert (t.entry, t.stop, t.take_profit) == (pos.price_open, pos.sl, pos.tp)
            assert (w.one_r, w.signal) == (pos.price_open - pos.sl, signal)
            assert w.out == f.emus[TERMINAL["A"]].book["XAUUSD"][0]
            assert w.open_for < timedelta(minutes=1) and w.guard is not None and not w.guard[1]
            assert w.now_r is not None and w.chance == odds.read(w.now_r, w.open_for)
            assert w.spread_then == D("0.30") and "4-hour trend UP" in w.why
            assert w.below is not None and w.below >= 0  # its demo's own money, a cent of it gone
        because = {k: dict(monitor.told(w, monitor.utc))["Why this size"] for k, w in found.items()}
        assert because["A"].startswith("its edge is not proven yet"), because["A"]
        assert because["C"].startswith("a fixed 2 % of its balance (10,000.00 USD then)")
        assert because["D"].startswith("a fixed 10 % of its balance (10,000.00 USD then)")
        assert await _minute(f.db, f.h.ctx) == []  # nothing to tell of yet

        # the price goes up past +1 R: one message for the three of them, once
        up = (entry + one * D("1.04")).quantize(CENT)
        _price(f, up, *AT)
        await _wait(f, 20)
        (gained,) = await _minute(f.db, f.h.ctx)
        first, *rest = gained.split("\n")
        assert first == "📈 Robots A, C and D: BUY of gold, +1 R reached"
        for key, said_of in zip("ACD", rest, strict=False):
            ounces = held[key].volume * 100
            made = f"{signed((up - entry) * ounces)} USD, +1.04 R"
            assert said_of == f"Robot {key}, {num(ounces)} oz: best so far {made}; now {made}"
        assert "Exness holds their stops and targets; nothing was changed." in rest
        await _wait(f, 5)
        assert await _minute(f.db, f.h.ctx) == [gained]

        # then down, near the stop: its best stays, its result is the one now
        down = (entry - one * D("0.8")).quantize(CENT)
        _price(f, down, *AT)
        await _wait(f, 20)
        found = await _watched(f.db, server)
        for key, w in found.items():
            assert (w.made(w.out), w.best, w.worst) == (down - entry, up - entry, down - entry), key
            assert (w.to_stop, w.to_target) == (down - stop, target - down)
            assert w.pips == (down - entry) * 100
        html = await page()
        for key, w in found.items():
            ounces = held[key].volume * 100
            assert f"Robot {key}: BUY {num(ounces)} oz of gold" in html
            for figure in ((down - entry) * ounces, (stop - entry) * ounces):
                assert fmt_signed(figure) in html or signed(figure) in html, (key, figure)
            assert w.code in html
        assert "-0.80 R now" in html and "BUY 7 oz" not in html and "NOT KNOWN" not in html
        assert "Tested on years it had not seen" in html

        # the bot says the same of each, beside what it said before
        told = await said(f.db, server, settings, "trades")
        found = await _watched(f.db, server)
        for part in told.split("\n\n"):
            if not part.startswith("Robot "):
                continue
            w = found[part[6]]
            lines = part.split("\n")
            at = lines.index("✅ Exness holds its stop and its target")
            assert lines[at + 1 : at + 4] == [
                f"So far: best {signed((up - entry) * w.trade.ounces)} USD, +1.04 R; worst "
                f"{signed((down - entry) * w.trade.ounces)} USD, -0.80 R",
                f"Chance now: {monitor.chance(w)}",
                "Price gap now: 0.30 USD (0.30 when it decided)",
            ]
            assert "target first " in lines[at + 2]
        assert told.count("Chance now: ") == 3

        # one that cannot be read never hides the others, and says so
        real, own = morning.terminal, f.runs["C"].account_id

        async def broken(conn: Any, account: Any) -> Any:
            if account.id == own:
                await conn.execute(text("SELECT 1/0"))
            return await real(conn, account)

        with monkeypatch.context() as patch:
            patch.setattr(morning, "terminal", broken)
            html = await page()
            assert "Robot C could not be read just now" in html and "Robot D: BUY" in html
            both = await _minute(f.db, f.h.ctx)
            assert both[0] == gained and both[1].startswith(
                "📉 Robots A and D: BUY of gold, near its"
            )
        await _wait(f, 2)
        assert await _minute(f.db, f.h.ctx) == both  # one for the signal, whoever of them it named

        # a news window starts while they are open: told once, with each of them
        at = server.now() + timedelta(minutes=15, seconds=1)
        release = news.release(news.JOBS, at)
        with monkeypatch.context() as patch:
            patch.setattr(news, "RELEASES", (release,))
            assert await _minute(f.db, f.h.ctx) == both
            await _wait(f, 2)
            *_, window = await _minute(f.db, f.h.ctx)
            begins, ends = (clock(x, server.now()) for x in (release.start, release.end))
            assert window.split("\n")[0] == (
                f"📰 A news window has started: the US jobs report, {begins} to {ends} your time"
            )
            assert [x[:7] for x in window.split("\n")[2:5]] == ["Robot A", "Robot C", "Robot D"]
            await _wait(f, 2)
            assert await _minute(f.db, f.h.ctx) == [*both, window]
            assert "News window now: the US jobs report" in await page()

        # Robot C's stop is hit at its terminal: it is no longer here
        _price(f, stop, "C")
        await _wait(f, 5)
        await _reviewed(f, 1)
        assert list(await _watched(f.db, server)) == ["A", "D"]


async def test_robot_bs_trade_has_no_chance_that_was_not_measured(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    h, emus, adapters, w = await _exness_world(settings, db)
    t1 = emus[BRIDGE_EXNESS_1]
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        await _setup(w)
        await _later(h, emus, 1)
        assert await hfm_demo.decide(db, h.env.clock.now()) == [f"{m.id}:PROPOSED"]
        for _ in range(6):
            await h.env.svc.execution.run_cycle()
        (pos,) = t1.positions.values()
        entry, stop = D(str(pos.price_open)), D(str(pos.sl))
        near = (entry - (entry - stop) * D("0.9")).quantize(CENT)
        t1.move("XAUUSD", str(near), str(near + D("0.30")))
        await _later(h, emus, 1)
        found = (await _watched(db, h.env.clock))["B"]
        assert (found.trade.entry, found.trade.stop) == (entry, stop)
        assert found.made(found.out) == near - entry and found.signal is None
        assert found.group == str(found.entry_id)
        card = dict(monitor.told(found, partial(clock, now=h.env.clock.now())))
        assert card["Chance now"].startswith("not calibrated: its rule has a record for a new")
        assert "at the latest" not in card["Open since"]  # its rule has no time limit
        assert "by its model" in card["Chance when it opened"], card["Chance when it opened"]
        assert "its model's chance" in card["Volatility when it opened"]
        assert "momentum had just turned with them" in card["Why it opened"]
        (told,) = await _minute(db, h.ctx)
        assert told.startswith("📉 Robot B: BUY of gold, near its stop\nRobot B, 1 oz: now ")
        assert "Chance now" not in told and "Exness holds its stop and its target" in told
        answer = await said(db, h.env.clock, settings, "trades")
        assert "Chance now: not calibrated: " in answer
