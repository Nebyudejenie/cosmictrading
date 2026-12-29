"""S141d, the owner's news guard ("build the news guard", 2026-12-11): both robots hold a new trade
15 minutes before and after big US news, say so, and take the next signal after it; the risk check
refuses any new trade in a window; an exit is never held back; the morning report and the
dashboard say the next window and the last one that held a signal."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from html import unescape
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema_execution import orders, trade_intents
from cosmic.db.schema_gold import gold_hfm_decisions
from cosmic.db.schema_trading import bridge_commands
from cosmic.gold import controls, hfm_demo, predictions, robot_setup, trend_test
from cosmic.notify.telegram.screens.common import OWNER_ZONE
from cosmic.reporting import morning
from cosmic.trading import news
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_1, BRIDGE_EXNESS_2
from cosmic.web.app import create_app
from tests.helpers import client_for, full_login
from tests.telegram_screens import line, said
from tests.trading.test_approved_exit import open_protected, propose_exit
from tests.trading.test_gold_m1 import _setup
from tests.trading.test_gold_trend_test import RISING_HOURS
from tests.trading.test_hfm import paxg
from tests.trading.test_robots_on_exness import (
    _decided,
    _exness_world,
    _later,
    _start,
    _terminals,
)
from tests.trading_env import Env, build_env

pytestmark = [pytest.mark.keeps_binance_paused, pytest.mark.exness_market]


async def _last_reason(db: Database, mandate_id: object) -> str:
    async with db.connect() as conn:
        reasons = await conn.scalar(
            select(gold_hfm_decisions.c.reasons)
            .where(gold_hfm_decisions.c.mandate_id == mandate_id)
            .order_by(gold_hfm_decisions.c.at.desc())
            .limit(1)
        )
    return str(reasons[-1])


async def _intents(db: Database, mandate_id: object) -> int:
    async with db.connect() as conn:
        return len(
            list(
                await conn.execute(
                    select(trade_intents.c.id).where(
                        trade_intents.c.details["mandate_id"].astext == str(mandate_id)
                    )
                )
            )
        )


async def test_robot_a_holds_a_signal_in_a_news_window_says_it_and_trades_after_it(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h, emus, adapters, w = await _exness_world(settings, db)
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_A, adapters[BRIDGE_EXNESS_2], settings)
        release = news.release(news.JOBS, h.env.clock.now() + timedelta(minutes=10))
        monkeypatch.setattr(news, "RELEASES", (release,))
        assert await _decided(h, w, emus) == [f"{m.id}:WAIT"]  # its BUY signal, held
        assert await _last_reason(db, m.id) == f"WAIT — news window: {release.words}"
        assert await _intents(db, m.id) == 0  # nothing asked, nothing sent
        assert not emus[BRIDGE_EXNESS_2].positions
        # The morning report and the dashboard say it.
        async with db.connect() as conn:
            lines = await morning.news_lines(conn, h.env.clock.now())
            report = await morning.morning_lines(conn, h.env.clock.now())
        assert lines[0] == morning.NEWS
        # The robots come first in the morning report, then the news guard.
        assert report[0] == morning.HEADING and report[1].startswith("🤖 Robot ")
        last_robot = max(i for i, x in enumerate(report) if x.startswith("🤖 Robot "))
        assert report.index(morning.NEWS) > last_robot
        assert f"  Next: {release.words}" in lines
        assert (
            f"  Last that held a signal: the US jobs report on {release.at:%d %b} at "
            f"{release.at:%H:%M} UTC (Robot A 1 signal)" in lines
        )
        app = create_app(settings, db=db, clock=h.env.clock)
        async with client_for(app) as c:
            await full_login(c, h.env.owner, h.env.clock)
            home = (await c.get("/")).text
            # outside a window: the rule in its own numbers, and the next window
            ahead = news.release(news.FED, h.env.clock.now() + timedelta(hours=2))
            monkeypatch.setattr(news, "RELEASES", (ahead,))
            quiet = unescape((await c.get("/")).text)
            monkeypatch.setattr(news, "RELEASES", (release,))
        assert f"<strong>News guard:</strong> {release.words}." in home
        assert f"News guard: {news.RULE}. Next: {ahead.words}." in quiet
        # Its /why says it in plain words, for the signal it held back...
        held_back = f"news window ({release.what}): no new trade until {_until(release)}"
        why = await said(db, h.env.clock, settings, "why", "A")
        assert " BUY: not traded: " + held_back in line(why, "Its last decision")
        assert " BUY: not traded: " + held_back in line(why, "• ")  # and among its last setups
        assert f"no new trade until {_until(release)} (news)" in why.split("\n")[1]
        # ...and for every decision in the window, a signal or not: here none.
        await _later(h, emus, int(timedelta(minutes=15).total_seconds()))
        await w.candles("1h", RISING_HOURS, 3.0)
        await w.candles("15m", [4400.0] * 68, 3.0)  # flat: its momentum does not turn
        await _later(h, emus, 1)
        assert await trend_test.decide(db, h.env.clock.now()) == [f"{m.id}:WAIT"]
        async with db.connect() as conn:
            lines = await morning.news_lines(conn, h.env.clock.now())
        why = await said(db, h.env.clock, settings, "why", "A")
        assert " waits: " + held_back in line(why, "Its last decision")
        assert any(line.endswith("(Robot A 1 signal)") for line in lines)  # signals only
        # After the window, the next signal is taken.
        await _later(h, emus, int(timedelta(minutes=30).total_seconds()))
        await _worker_kept_up(h, m)
        assert await _decided(h, w, emus) == [f"{m.id}:PROPOSED"]


async def _worker_kept_up(h: Any, m: Any) -> None:
    """What the worker does in the minutes a test jumps over: the reference price fresh, and the
    account checked against its broker."""
    await paxg(h.env.db, h.env.clock, "4100.10", "4100.40")
    assert (await h.env.svc.reconciler.reconcile(m.account_id, trigger="test")).passed


def _until(release: news.Release) -> str:
    """When its window ends, on the owner's clock."""
    return f"{release.end.astimezone(OWNER_ZONE):%H:%M}"


async def test_a_robot_paused_in_a_news_window_says_both_and_the_window_held_nothing(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Qodo's review of PR #13: a decision that waits for something else says the window too; its
    first cause stays last, and the morning report does not count its signal as held by the news."""
    h, emus, adapters, w = await _exness_world(settings, db)
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_A, adapters[BRIDGE_EXNESS_2], settings)
        release = news.release(news.JOBS, h.env.clock.now() + timedelta(minutes=10))
        monkeypatch.setattr(news, "RELEASES", (release,))
        async with db.transaction() as conn:
            await controls.set_status(
                conn,
                m.id,
                controls.PAUSED,
                "paused by the owner",
                now=h.env.clock.now(),
                actor=controls.ACTOR,
            )
        assert await _decided(h, w, emus) == [f"{m.id}:WAIT"]  # its BUY signal
        async with db.connect() as conn:
            (d,) = list(await conn.execute(select(gold_hfm_decisions)))
            assert await morning.held_by_news(conn, h.env.clock.now()) is None
        assert d.decision == "BUY" and d.reasons[-1].startswith("WAIT — paused")
        assert d.reasons[-2] == f"WAIT — news window: {release.words}"


async def test_robot_b_holds_a_setup_in_a_news_window_and_takes_the_next_after_it(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h, emus, adapters, w = await _exness_world(settings, db)
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        release = news.release(news.FED, h.env.clock.now() + timedelta(minutes=14))
        monkeypatch.setattr(news, "RELEASES", (release,))
        await _setup(w)
        await _later(h, emus, 1)
        assert await hfm_demo.decide(db, h.env.clock.now()) == [f"{m.id}:WAIT"]
        assert await _last_reason(db, m.id) == f"WAIT — news window: {release.words}"
        assert await _intents(db, m.id) == 0 and not emus[BRIDGE_EXNESS_1].positions
        held_back = f"news window ({release.what}): no new trade until {_until(release)}"
        why = await said(db, h.env.clock, settings, "why", "B")
        assert held_back in line(why, "Its last decision")
        # A minute with no setup in the window: its card says the window too.
        await _later(h, emus, 60)
        await w.candles("15m", [3990 + 1.0 * i for i in range(120)], half=1.0)
        await w.candles("5m", [4000 - 0.4 * i for i in range(120)], half=0.5)  # disagree
        await w.candles("1m", [4000.0] * 120, 0.3)
        await _later(h, emus, 1)
        assert await hfm_demo.decide(db, h.env.clock.now()) == [f"{m.id}:WAIT"]
        why = await said(db, h.env.clock, settings, "why", "B")
        assert " waits: " + held_back in line(why, "Its last decision")
        # No estimate in the window: the record says the window too (Qodo's review of PR #13).
        ensure = predictions.ensure

        async def unknown(*args: Any, **kwargs: Any) -> Any:
            return replace(await ensure(*args, **kwargs), p_buy=None, p_sell=None, why="a test")

        await _later(h, emus, 60)
        await _setup(w)
        await _later(h, emus, 1)
        with monkeypatch.context() as patch:
            patch.setattr(predictions, "ensure", unknown)
            assert await hfm_demo.decide(db, h.env.clock.now()) == [f"{m.id}:WAIT"]
        async with db.connect() as conn:
            both = await conn.scalar(
                select(gold_hfm_decisions.c.reasons).order_by(gold_hfm_decisions.c.at.desc())
            )
        assert both[-1] == "NO TRADE — no reliable estimate: a test"
        assert f"WAIT — news window: {release.words}" in both
        # Still held 17 minutes after the decision, where 15 would have ended, and 47 minutes
        # after it, where 45 would have: its press conference (2:30 p.m., about an hour). Then,
        # 92 minutes after it, taken (the owner, 2026-12-13: to 15:30 New York).
        for minutes in (30, 30):
            await _later(h, emus, int(timedelta(minutes=minutes).total_seconds()))
            await _setup(w)
            await _later(h, emus, 1)
            assert await hfm_demo.decide(db, h.env.clock.now()) == [f"{m.id}:WAIT"]
            assert await _last_reason(db, m.id) == f"WAIT — news window: {release.words}"
        await _later(h, emus, int(timedelta(minutes=45).total_seconds()))
        await _setup(w)
        await _later(h, emus, 1)
        await _worker_kept_up(h, m)
        assert await hfm_demo.decide(db, h.env.clock.now()) == [f"{m.id}:PROPOSED"]


async def test_robot_b_s_order_just_before_a_news_window_leaves_before_it_or_not_at_all(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Robot B decides moments before a window begins: the trade is allowed, but the command its
    bridge gets says it must be sent by the window's start, so one that waits in the terminal's
    queue past it is never sent (R13's next window, ``checks.next_blackout``)."""
    h, emus, adapters, w = await _exness_world(settings, db)
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        await _setup(w)
        await _later(h, emus, 1)
        now = h.env.clock.now()
        release = news.release(news.GDP_PCE, now + news.BEFORE + timedelta(milliseconds=400))
        assert news.window_at(now) is None and release.start > now
        monkeypatch.setattr(news, "RELEASES", (release,))
        assert await hfm_demo.decide(db, now) == [f"{m.id}:PROPOSED"]
        for _ in range(4):
            await h.env.svc.execution.run_cycle()
        async with db.connect() as conn:
            (command,) = list(
                await conn.execute(
                    select(bridge_commands).where(
                        bridge_commands.c.bridge == BRIDGE_EXNESS_1,
                        bridge_commands.c.kind == "SUBMIT",
                        bridge_commands.c.payload["purpose"].astext == "ENTRY",
                        bridge_commands.c.created_at >= now,
                    )
                )
            )
        assert command.expires_at == release.start  # sooner than its own second
        assert 0 < int(command.payload["ttl_ms"]) <= 400


@pytest.fixture
async def env(settings: Settings, db: Database) -> Env:
    return await build_env(settings, db)


async def test_any_new_trade_is_refused_in_a_window_and_an_exit_still_goes(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, qty = await open_protected(env)  # bought before the window
    release = news.release(news.CPI, env.clock.now() + timedelta(minutes=5))
    monkeypatch.setattr(news, "RELEASES", (release,))
    more = await env.propose(quantity=D("0.001"))
    assert more.status != "PROPOSED"
    assert f"inside a news window: {release.words}" in "; ".join(more.problems)
    # Closing is never held back: its stop is replaced and the exit is sent in the window.
    out = await propose_exit(env, qty, (first.intent_id,))
    await env.approve(out.intent_id)
    await env.cycle(3)
    assert await env.count(orders, orders.c.purpose == "EXIT") == 1
