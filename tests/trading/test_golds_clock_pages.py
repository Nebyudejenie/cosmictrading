"""GC-3 (Gold's Clock, ADR-065): Robot B's new rule on every page and Telegram screen, from its START
to its close, and a day without its BUY. Everything that shows it says "EXPERIMENT: no evidence in
the lab"; its old rule starts nowhere. Through the portal, the robots' real loop, the real bridge
program and emulated MT5 terminals."""

from __future__ import annotations

import contextlib
import re
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from decimal import Decimal as D
from html import unescape
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select

from cosmic.core.config import Settings
from cosmic.db.schema_execution import trading_mandates
from cosmic.gold import cent_book, controls, golds_clock_view, robot_setup, trend_cd_start
from cosmic.identity import mfa
from cosmic.notify.telegram import robots as telegram_robots
from cosmic.reporting import (
    autopsy,
    autopsy_facts,
    autopsy_signals,
    autopsy_signals_facts,
    autotrader,
    monitor,
    morning,
    race,
    system_health,
)
from cosmic.trading import mandates, news
from cosmic.web.app import create_app
from tests.e2e.test_accessibility import audit
from tests.helpers import client_for, csrf_from, full_login
from tests.telegram_screens import said
from tests.trading.golds_clock_world import (
    BRIDGE_EXNESS_1,
    SPEC,
    ClockWorld,
    clock_world,  # noqa: F401  (the fixture)
    utc,
)
from tests.trading.test_autopsy_signals import FLAT, _minutes
from tests.trading.test_gold_m1 import _setup
from tests.trading.test_gold_sim import World
from tests.trading.test_golds_clock_grant import _closed
from tests.trading.test_robots_on_exness import _start as start_m1

pytestmark = [
    pytest.mark.keeps_binance_paused,
    pytest.mark.exness_market,
    pytest.mark.hfm_dormant,
]
LABEL = "Gold's Clock, EXPERIMENT: no evidence in the lab"
TAG = "EXPERIMENT: no evidence in the lab"


class Desk:
    """The owner at the portal and the bot."""

    def __init__(self, f: ClockWorld, c: httpx.AsyncClient) -> None:
        self.f, self.c = f, c

    async def back(self) -> None:
        """The owner signs in: waiting for their next code took a while, for the terminals too."""
        await full_login(self.c, self.f.h.env.owner, self.f.h.env.clock)
        await self.f.go(self.f.now + timedelta(seconds=1))

    async def page(self, path: str = "/gold/sim") -> str:
        r = await self.c.get(path)
        assert r.status_code == 200, (path, r.text)
        assert audit(r.text) == [], path
        return r.text

    async def words(self, path: str) -> str:
        """What a page says, without its menu."""
        body = (await self.page(path)).split("<main", 1)[1].split("</main>")[0]
        return " ".join(re.sub(r"<[^>]+>", " ", unescape(body)).split())

    async def card(self) -> str:
        """Robot B's card alone: there is one."""
        (found,) = re.findall(
            r'<section [^>]*aria-labelledby="robot-b-h">.*?</section>',
            await self.page(),
            re.DOTALL,
        )
        return " ".join(unescape(found).split())

    async def press(self, what: str, code: str | None = None) -> httpx.Response:
        data = {"csrf_token": csrf_from(await self.page())}
        if code is not None:
            data["code"] = code
        return await self.c.post(f"/gold/{what}", data=data)

    async def code(self) -> str:
        """The next 30 seconds' code, away from a candle's close."""
        await self.f.go(self.f.now + timedelta(seconds=30))
        if trend_cd_start.near_a_close(self.f.now):
            await self.f.go(self.f.now + timedelta(seconds=10))
        secret = self.f.h.env.owner.mfa_secret
        assert secret
        return mfa.code_at(secret, self.f.now)

    async def screen(self, key: str, args: str = "") -> str:
        return await said(self.f.db, self.f.h.env.clock, self.f.h.env.settings, key, args)


@contextlib.asynccontextmanager
async def desk(f: ClockWorld, settings: Settings) -> AsyncIterator[Desk]:
    app = create_app(settings, db=f.db, clock=f.h.env.clock)
    async with client_for(app) as c:
        p = Desk(f, c)
        await p.back()
        yield p


async def _runs(f: ClockWorld) -> list[mandates.Mandate]:
    async with f.db.connect() as conn:
        found = await mandates.active_mandates(conn, f.now)
    return [m for m in found if m.strategy_key == mandates.GOLD_CLOCK]


async def _grants(f: ClockWorld) -> int:
    async with f.db.connect() as conn:
        return int(await conn.scalar(select(func.count()).select_from(trading_mandates)) or 0)


async def _everywhere(p: Desk) -> dict[str, str]:
    """All that shows the robot while it runs: the portal, the bot, and the daily messages."""
    f = p.f
    out = {
        "its card": await p.card(),
        "its trader page": unescape(await p.page(f"/trader?account={SPEC.alias}")),
        "Operations": unescape(await p.page("/ops")),
    }
    async with f.db.connect() as conn:
        out["/robots' card"] = await telegram_robots.card(conn, f.now)
        out["the morning report"] = "\n".join((await morning.robot(conn, f.now, SPEC))[0])
        board = await autotrader.build(conn, f.now, SPEC.alias)
        out["its lines"] = "\n".join(autotrader.telegram_lines(board, f.now))
        out["the Cent books"] = "\n".join(cent_book.summary(await cent_book.books(conn, f.now)))
    out["/robot B"] = await p.screen("robot", "B")
    out["/race"] = await p.screen("race")
    return out


async def _health(f: ClockWorld) -> Any:
    async with f.db.connect() as conn:
        parts = await system_health._market_and_robots(conn, f.now)
    (found,) = [x for x in parts if x.name == "Robot B"]
    return found


async def test_from_its_start_to_its_close_on_every_page_and_screen(
    clock_world: Any,  # noqa: F811
    settings: Settings,
) -> None:
    f: ClockWorld = await clock_world(start=False)
    async with desk(f, settings) as p:
        # 1. Before its START: its card says the plan the owner said yes to
        card = await p.card()
        assert "READY" in card and "START Robot B</button>" in card and 'name="code"' in card
        for words in (
            "one BUY a day at 18:00 your time (11:00 New York), closed at 09:00 the next day gold "
            "trades (02:00 New York); Friday's trade stays open until Monday",
            "Its stop-loss is one average day of gold below the price, its target twice as far: "
            "both go with the order and are held by Exness",
            "It risks at most <strong>0.5 % of its balance a trade</strong>, in whole ounces "
            "rounded down",
            "It never holds more gold than its balance can pay",
            f"<strong>{TAG}.</strong> {golds_clock_view.IN_THE_LAB}",
            "50,000.00 USD:",
            "(now 250.00 USD), never more than 500.00; one trade at a time",
            "no new trade for the rest of the day once it has lost 1 % of its balance at 00:00 UTC",
            "it stops for good 15 % below its best",
            "after 10 losing trades in a row the account is locked",
            "The count starts at 0 with its first START",
            "your news guard holds back its new trades",
            "most of all over a weekend",
            "Robots A, C and D and their demos are not touched",
        ):
            assert words in card, words
        everything = unescape(await p.page())
        assert everything.count("START Robot B</button>") == 1
        assert "/gold/robot-b/" not in everything  # the 1-minute rule's own buttons
        home = await p.words("/")
        assert "Old 1-minute rule (closed)" in home
        assert "Market direction" not in home and "Prediction accuracy" not in home
        assert (await p.screen("gold")).count("Robot B reads no trend: it buys at 18:00 and") == 1

        # its old rule starts nowhere, and a START without its code writes nothing
        before = await _grants(f)
        for old in ("robot-b/arm", "robot-b/start"):
            r = await p.press(old, await p.code())
            assert r.status_code == 409 and "you closed Robot B's 1-minute rule" in unescape(r.text)
        assert (await p.press("robot/b/start")).status_code == 403
        assert (await p.press("robot/b/start", "000000")).status_code == 403
        assert await _runs(f) == [] and await _grants(f) == before

        # 2. START
        r = await p.press("robot/b/start", await p.code())
        assert r.status_code == 303, r.text
        assert r.headers["location"] == "/gold/sim#robot-b-h"
        (f.run,) = await _runs(f)
        assert f.run.capital == D(50_000)
        await f.checked()
        shown = await _everywhere(p)
        for name, text in shown.items():
            assert TAG in text, name
            assert "could not be read now" not in text and "1-minute" not in text, name
        card = shown["its card"]
        coming = "Wed 14 Oct 18:00 your time (15:00 UTC)"
        assert f"waiting for its next BUY: {coming}, one trade a day" in card
        for figure in (
            "about 2 ounces at the last price, at most 181.20 USD to lose at the stop",
            '<span class="v">90.00</span>',  # its stop now: one average day
            '<span class="v">250.00</span>',  # a trade's risk, a day's, and its stop for good
            '<span class="v">500.00</span>',
            '<span class="v">at 42,500.00</span>',
        ):
            assert figure in card, figure
        assert f"its next BUY: {coming}" in shown["the morning report"]
        assert f"Next BUY {coming}" in shown["/robots' card"]
        assert "0.5 %" in shown["/robot B"] and "15 %" in shown["/robot B"]
        assert "its next BUY: Wed 14 Oct 18:00 your time" in await p.screen("status")
        found = await _health(f)
        assert found.ok is True and f"its next BUY is due {coming}" in found.detail

        # 3. Its BUY: every open trade says its rule and its hour
        await f.look("2026-10-14 15:00:05")
        await f.booked()
        await f.go("2026-10-14 15:00:09")
        assert f.emu.positions
        await p.back()
        watched = await p.words("/gold/monitor")
        assert f"Robot B: BUY 2 oz of gold {TAG}" in watched
        for words in (
            f"Its rule {LABEL}",
            "its robot closes it at 15 Oct 06:00 UTC at the latest",
            f"not calibrated: {TAG}, and no record of its trades once they are open",
            "its stop stood one average day of gold away, 90.00 USD of price then",
            "Gold's Clock buys at 11:00 New York on every day gold trades",
        ):
            assert words in watched, words
        trades = await p.screen("trades")
        assert LABEL in trades and "✅ Exness holds its stop and its target" in trades
        assert "Its robot closes it at Thu 15 Oct 09:00 at the latest" in trades
        status = await p.screen("status")
        assert "its time is out Thu 15 Oct 09:00 your time, unless its stop or target" in status
        card = await p.card()
        assert "PAUSE Robot B</button>" in card and "Robot B OFF</button>" in card
        assert "its close at 02:00 New York still runs" in card

        # 4. Its close at 02:00 New York, and the trade's record
        await f.look("2026-10-15 06:00:05")
        for _ in range(3):
            await f.booked()
            await f.checked()
        assert not f.emu.positions
        await p.back()
        last = await p.screen("lasttrade", "B")
        assert f"By {LABEL}" in last
        assert "its time was out (02:00 New York), so the robot closed it, as its rule says" in last
        async with f.db.connect() as conn:
            (t,), older = await autopsy_facts.closed(conn, limit=5)
            (racer,) = [x for x in await race.side_by_side(conn, f.now) if x.robot == "B"]
            book = {b.robot.key: b for b in await cent_book.books(conn, f.now)}
        assert not older and (t.robot, t.rule) == ("Robot B", LABEL)
        assert racer.won + racer.lost + racer.even == 1
        assert [b.key for b in cent_book.replayed()] == list(book)
        assert len(book["gold_clock"].rows) == 1 and not book["gold_m1"].rows
        its = dict(autopsy.told(t))
        assert "its time is out (02:00 New York)" in its["How it ended"], its["How it ended"]
        written = unescape(await p.page("/gold/autopsy"))
        (one,) = written.split('<details class="card"')[1:]
        assert LABEL in one and "whatever the price did" in one
        assert "Robot B has had two rules" in written
        assert "1 won" in await p.screen("today") or "1 lost" in await p.screen("today")
        setups = await p.screen("why", "B")
        assert "18:00 BUY 2 oz: " in setups
        card = await p.card()
        assert "closing the buy of 2 ounces at 02:00 New York, as the rule says" in card
        assert "its BUY of the day and its close" in card

        # 5. PAUSE needs no code, RESUME does; OFF ends its run
        assert (await p.press("robot/b/pause")).status_code == 303
        card = await p.card()
        assert "PAUSED" in card and "RESUME Robot B</button>" in card
        assert "buy again from its next time, 18:00 your time on Thu 15 Oct" in card
        assert (await p.press("robot/b/resume")).status_code == 403
        assert (await p.press("robot/b/resume", await p.code())).status_code == 303
        async with f.db.connect() as conn:
            ctl = await controls.get(conn, f.run.id)
        assert ctl is not None and ctl.status == controls.RUNNING
        assert (await p.press("robot/b/off")).status_code == 303
        assert await _runs(f) == []
        # its next START counts on: the 50,000 it has now, and no fresh count of losses
        assert "START Robot B</button>" in await p.card()


async def test_a_day_without_its_buy_is_one_signal_and_a_missed_day_is_red(
    clock_world: Any,  # noqa: F811
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f: ClockWorld = await clock_world()
    f.emu.moves = [D(5), D(-5), D(5), D(-5)]  # a requote at each of its four looks
    await f.minute("2026-10-14 15:00:00")
    await f.look("2026-10-14 15:01:20")
    assert len(await f.rows()) == 5 and not f.emu.positions
    with monkeypatch.context() as patch:  # the news guard, with the price known and no stop yet
        patch.setattr(news, "window_at", lambda _now: news.RELEASES[0])
        await f.look("2026-10-15 15:00:05")
    await f.go("2026-10-16 14:59:30")
    f.silent.add(BRIDGE_EXNESS_1)  # and a terminal that says nothing
    await f.look("2026-10-16 15:00:50")
    f.silent.clear()
    await f.look("2026-10-16 15:01:20")
    assert [a for *_, a in await f.acts()][5:] == ["WAIT", "WAIT"]

    # what the price did: flat on Wednesday and Thursday, to its time out
    await _minutes(f, utc("2026-10-14 15:00:00"), utc("2026-10-16 15:01:00"))  # type: ignore[arg-type]
    async with f.db.connect() as conn:
        cards, older = await autopsy_signals_facts.cards(conn, now=f.now, limit=20)
        week = await autopsy_signals_facts.tally(
            conn, autopsy_facts.ROBOTS, utc("2026-10-12 00:00:00"), f.now + timedelta(minutes=1)
        )
    assert not older and [c.at.day for c in cards] == [16, 15, 14]  # one a day, whatever its looks
    silent, held, tried = cards
    s = autopsy_signals
    assert [(c.stop.kind, c.stop.what) for c in cards] == [
        (s.MISSED, s.NO_PRICE),
        (s.REFUSED, s.NEWS),
        (s.MISSED, s.REQUOTE),
    ]
    for c in cards:
        assert (c.robot, c.side, c.rule, c.time_out) == ("Robot B", "BUY", LABEL, "02:00 New York")
        assert "Gold's Clock buys at 11:00 New York" in c.why
    assert tried.plan is not None and tried.plan.own
    # worked out by its rule afterwards: one average day below the bid, two above it
    assert held.plan is not None and not held.plan.own
    assert (held.plan.stop, held.plan.target) == (FLAT - 90, FLAT + 180)
    assert silent.plan is None and silent.after is None
    assert held.after == s.After(s.TIME, utc("2026-10-16 06:00:00"), FLAT)
    assert tried.after is not None and tried.after.at == utc("2026-10-15 06:00:00")
    numbers = week["Robot B"]
    assert (sum(numbers.refused.values()), sum(numbers.missed.values())) == (1, 2)
    assert s.SILENT not in numbers.others  # it decides once a day: no candle is missing

    why = await said(f.db, f.h.env.clock, f.h.env.settings, "why", "B")
    assert "in its whole first minute no fresh price from the broker" in why
    assert "its BUY did not go through in its first minute, so there is none that day" in why
    async with desk(f, settings) as p:
        text = await p.words("/gold/autopsy/signals")
        assert text.count(f"Its rule {LABEL}") == 3
        assert "before its time was out, 02:00 New York" in text

    # the days it wrote are green; a day it did not look at all is red from three minutes past 11
    found = await _health(f)
    assert found.ok is True and "its next BUY is due Mon 19 Oct" in found.detail
    await f.go("2026-10-19 15:02:50")
    assert (await _health(f)).ok is True
    await f.go("2026-10-19 15:04:00")
    found = await _health(f)
    assert found.ok is False and "no decision on Mon 19 Oct" in found.detail


async def test_its_open_trade_is_read_with_its_own_time_out(clock_world: Any) -> None:  # noqa: F811
    """Friday's trade: every page that says when it ends says Monday, and nothing calls the silence
    of a weekend a fault."""
    f: ClockWorld = await clock_world()
    await f.look("2026-10-16 15:00:05")
    await f.booked()
    await f.go("2026-10-16 15:10:00")
    async with f.db.connect() as conn:
        (w,), unread = await monitor.read(conn, f.now)
    assert not unread and w.tag == TAG
    assert monitor.ends(w, lambda at: f"{at:%a %H:%M}") == (
        "; its robot closes it at Mon 06:00 at the latest"
    )
    assert w.why.startswith("Gold's Clock buys at 11:00 New York")
    f.shut = True
    await f.go(datetime.fromisoformat("2026-10-18T12:00:00+00:00"))
    found = await _health(f)
    assert found.ok is True and "its next BUY is due Mon 19 Oct 18:00 your time" in found.detail


async def test_its_old_rules_trades_and_its_new_ones_never_mix(
    clock_world: Any,  # noqa: F811
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The day of the release: a trade of its 1-minute rule is closed, ten losses in a row locked
    its demo, and that rule ends. Before the new START nothing says "locked"; after it nothing of
    the old rule counts in the new one's results, and each trade says whose it is."""
    f: ClockWorld = await clock_world(money=D(100), start=False, old=True)
    with monkeypatch.context() as patch:  # before the release
        patch.setattr(mandates, "ENDED_RULES", frozenset())
        old = await start_m1(f.h, robot_setup.ROBOT_B, f.adapters[SPEC.bridge], f.settings)
        for e in f.emus.values():  # a candle with its setup: one trade of its own
            e.now_ms += 60_000
        f.h.env.clock.advance(seconds=60)
        await _setup(World(f.db, f.h.env.clock, f.h.env.owner.user_id))
        await f.reported()
        await f.h.env.svc.reconciler.reconcile(old.account_id, trigger="test")
        for _ in range(30):
            await f.tick()
            if f.emu.positions:
                break
        await f.booked()
    (pos,) = f.emu.positions.values()
    f.price(str(pos.sl - 1), str(pos.sl - D("0.70")))  # its stop, at the broker
    await f.go(f.now + timedelta(seconds=5))
    assert not f.emu.positions
    await f.booked()
    await f.h.env.svc.reconciler.reconcile(old.account_id, trigger="test")
    f.price("4100.00", "4100.30")
    before = f.now - timedelta(minutes=30)
    await _closed(f.db, old.account_id, ["-4"] * 10, before, rule=mandates.GOLD_M1)

    await f.setup()  # the release
    assert len(await f.said("its old rule is closed")) == 1
    f.emu.balance = D(50_000)
    await f.go(f.now + timedelta(seconds=40))
    async with desk(f, settings) as p:
        card = await p.card()  # before its books have seen the new balance: said before a code
        assert "START is refused now" in card and "50,000.00 USD at Exness and " in card, card
        assert "START works after the next comparison" in card
        refused = "not started; START is refused now: Robot B's demo holds 50,000.00 USD at Exness"
        for key, args in (("status", ""), ("robot", "B")):
            assert refused in await p.screen(key, args)
        await f.checked()
        card = await p.card()
        assert "START Robot B</button>" in card and "START is refused now" not in card, card
        for key, args in (("status", ""), ("robot", "B"), ("robots", "")):
            text = await p.screen(key, args)
            assert "locks its demo" not in text and "is locked" not in text, text
            assert key == "robots" or "ready: it waits for your START" in text, text
        assert "losing trades in a row: 0 now" in await p.screen("robot", "B")
        last = await p.screen("lasttrade", "B")
        assert "By its old 1-minute rule" in last and TAG not in last
        trader = await p.words(f"/trader?account={SPEC.alias}")
        assert "These results are of its old 1-minute rule, which is closed." in trader, trader
        assert "Trades 11 " in trader and "Kept apart" not in trader
        home = await p.words("/")
        assert "Old 1-minute rule (closed) 1 demo " in home
        assert "the record of Robot B's old rule, kept as it is" in home
        assert "PAUSE Robot B" not in home and "RESUME Robot B" not in home
        # its START takes the new balance over: no second button, no second code
        assert "Your Exness demo's balance changed outside the system" in home
        assert "nothing to accept here: Robot B's START on My Gold Auto-Trader takes all" in home
        assert "Accept Exness's balance" not in home, home

        r = await p.press("robot/b/start", await p.code())
        assert r.status_code == 303, r.text
        (f.run,) = await _runs(f)
        assert f.run.account_id == old.account_id
        await f.checked()
        told = await p.screen("robot", "B")
        assert "losing trades in a row: 0 now" in told and "locked" not in told, told
        assert "Robot B: no trade closed" in await p.screen("today")
        async with f.db.connect() as conn:
            (racer,) = [x for x in await race.side_by_side(conn, f.now) if x.robot == "B"]
            book = {b.robot.key: b for b in await cent_book.books(conn, f.now)}
            board = await autotrader.build(conn, f.now, SPEC.alias)
        assert (racer.won, racer.lost, racer.change) == (0, 0, D(0))
        assert len(book["gold_m1"].rows) == 1 and not book["gold_clock"].rows
        assert "balance changed outside the system" not in await p.words("/")
        f.emu.balance += 100  # while its run goes, a new balance is the owner's to accept
        await f.go(f.now + timedelta(seconds=40))
        await f.checked()
        home = await p.words("/")
        assert "Accept Exness's balance (50,100.00 USD, exness-demo-1)" in home, home
        assert "nothing to accept here" not in home
        f.emu.balance -= 100
        await f.go(f.now + timedelta(seconds=40))
        await f.checked()
        assert board.mandate is not None and board.mandate.id == f.run.id
        assert (board.totals.closed, board.totals.total, board.closed) == (0, D(0), [])
        assert board.apart == {mandates.GOLD_M1: 11}  # its stop above, and the ten

        # its first trade, closed: two cards, each of its own rule
        await f.look("2026-10-14 15:00:05")
        await f.booked()
        await f.look("2026-10-15 06:00:05")
        for _ in range(3):
            await f.booked()
            await f.checked()
        async with f.db.connect() as conn:
            trades, _ = await autopsy_facts.closed(conn, limit=5)
            (racer,) = [x for x in await race.side_by_side(conn, f.now) if x.robot == "B"]
            book = {b.robot.key: b for b in await cent_book.books(conn, f.now)}
            board = await autotrader.build(conn, f.now, SPEC.alias)
        assert [t.rule for t in trades] == [LABEL, "its old 1-minute rule"]
        result = board.totals.total
        assert (board.totals.closed, len(board.closed), board.totals.today) == (1, 1, result)
        apart = "11 closed trades of its old 1-minute rule"
        lines = "\n".join(autotrader.telegram_lines(board, f.now))  # the daily report's too
        assert f"Result: {result:+,.2f} total" in lines and "1 closed (" in lines, lines
        assert f"kept apart: {apart}" in lines, lines
        assert racer.won + racer.lost + racer.even == 1
        assert [len(book[k].rows) for k in ("gold_clock", "gold_m1")] == [1, 1]
        await p.back()
        trader = await p.words(f"/trader?account={SPEC.alias}")
        assert "Trades 1 " in trader and f"Kept apart: {apart}" in trader, trader
        assert "It buys once a day, by the clock" in trader and "Robot A's signals" not in trader
        written = unescape(await p.page("/gold/autopsy?robot=B"))
        one, two = written.split('<details class="card"')[1:]
        assert LABEL in one and "its old 1-minute rule" not in one
        assert "its old 1-minute rule" in two and LABEL not in two
