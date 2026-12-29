"""S151e2 (ADR-061): the owner's START, PAUSE, RESUME and OFF of Robots C and D, on their own cards:
the code typed each time, one transaction each, an entry not sent yet withdrawn, and Robots A and B
never touched. Through the portal, the real loop and bridge program, and emulated MT5 terminals."""

from __future__ import annotations

import asyncio
import contextlib
import html
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN
from decimal import Decimal as D
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, text, update

from cosmic.audit.service import record as audit_record
from cosmic.core.config import Settings
from cosmic.core.errors import ConflictError
from cosmic.core.ids import uuid7
from cosmic.db.schema import audit_events, jobs, notifications
from cosmic.db.schema_execution import (
    approvals,
    order_events,
    orders,
    trade_intents,
    trading_mandates,
)
from cosmic.db.schema_gold import gold_hfm_decisions, robot_controls
from cosmic.db.schema_trading import accounts, equity_snapshots
from cosmic.gold import controls, robot_setup, trend_cd, trend_cd_start, trend_cd_step
from cosmic.identity import mfa
from cosmic.notify.telegram import robots as telegram_robots
from cosmic.reporting import autotrader, morning, robot_panel
from cosmic.trading import connections, context_builder, killswitch, mandates, venue_balance
from cosmic.trading.accounts import get_account
from cosmic.trading.approvals import expire_sweep
from cosmic.trading.authority import Mode, get_state
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_1
from cosmic.trading.jobs import record_equity
from cosmic.trading.policy import active_policy
from cosmic.web.app import create_app
from tests.helpers import client_for, csrf_from, full_login, principal_for
from tests.telegram_screens import said
from tests.trading.test_robots_c_d_step import (
    SPEC,
    TERMINAL,
    Four,
    four,  # noqa: F401  (the fixture)
)
from tests.trading.test_robots_on_exness import _later

pytestmark = [
    pytest.mark.keeps_binance_paused,
    pytest.mark.exness_market,
    pytest.mark.hfm_dormant,
]
BOTH = pytest.mark.parametrize("key", ["C", "D"])
SPECS = {**SPEC, "A": robot_setup.ROBOT_A, "B": robot_setup.ROBOT_B}


async def opened(f: Four, settings: Settings, key: str) -> None:
    """Its demo's account, opened by its own setup; no run."""
    spec = SPEC[key]
    adapter = f.adapters[spec.bridge]
    done = await robot_setup.tick(f.db, f.h.env.clock, settings, adapter, spec)
    assert done == "account opened"
    async with f.db.connect() as conn:
        account_id = await robot_setup.own_account(conn, spec)
    assert account_id is not None
    await f.h.env.svc.reconciler.reconcile(account_id, trigger="opened")
    f.opened |= {o.id for o in await f.orders()}  # its safety check's own


async def runs(f: Four, key: str) -> list[mandates.Mandate]:
    async with f.db.connect() as conn:
        return await robot_setup.running(conn, f.h.env.clock.now(), SPECS[key])


async def status(f: Four, key: str) -> str | None:
    (m,) = await runs(f, key)
    async with f.db.connect() as conn:
        ctl = await controls.get(conn, m.id)
    return None if ctl is None else ctl.status


async def written(f: Four) -> dict[str, int]:
    """How many rows there are of all a START writes."""
    out = {}
    async with f.db.connect() as conn:
        for table in (trading_mandates, robot_controls, audit_events, jobs, notifications):
            out[table.name] = int(await conn.scalar(select(func.count()).select_from(table)) or 0)
        out["policy"], _ = await active_policy(conn)
        out["ledger"] = int(await conn.scalar(text("SELECT count(*) FROM ledger_entries")) or 0)
    return out


class Portal:
    """The owner at My Gold Auto-Trader."""

    def __init__(self, f: Four, c: httpx.AsyncClient, app: Any) -> None:
        self.f, self.c, self.app = f, c, app

    async def back(self) -> None:
        """The owner signs in again: 30 minutes without a page ended the session."""
        await full_login(self.c, self.f.h.env.owner, self.f.h.env.clock)

    async def page(self) -> str:
        r = await self.c.get("/gold/sim")
        assert r.status_code == 200, r.text
        return r.text

    async def card(self, key: str) -> str:
        """Its card alone."""
        found = re.search(
            rf'<section [^>]*aria-labelledby="robot-{key.lower()}-h">.*?</section>',
            await self.page(),
            re.DOTALL,
        )
        assert found, f"no card of Robot {key}"
        return found.group(0)

    async def next_code(self) -> str:
        """The next 30 seconds' code, away from a candle's close."""
        await _later(self.f.h, self.f.emus, 30)
        if trend_cd_start.near_a_close(self.f.h.env.clock.now()):
            await _later(self.f.h, self.f.emus, 10)
        now = self.f.h.env.clock.now()
        secret = self.f.h.env.owner.mfa_secret
        assert secret
        return mfa.code_at(secret, now)

    async def press(self, key: str, what: str, code: str | None = None) -> httpx.Response:
        data = {"csrf_token": csrf_from(await self.page())}
        if code is not None:
            data["code"] = code
        return await self.c.post(f"/gold/robot/{key.lower()}/{what}", data=data)

    async def start(self, key: str) -> mandates.Mandate:
        r = await self.press(key, "start", await self.next_code())
        assert r.status_code == 303, r.text
        assert r.headers["location"] == f"/gold/sim#robot-{key.lower()}-h"
        (m,) = await runs(self.f, key)
        self.f.runs[key] = m
        return m


@contextlib.asynccontextmanager
async def portal(f: Four, settings: Settings) -> AsyncIterator[Portal]:
    clock = f.h.env.clock
    to = clock.now().replace(second=10, microsecond=0) + timedelta(minutes=1)
    await _later(f.h, f.emus, int((to - clock.now()).total_seconds()))
    app = create_app(settings, db=f.db, clock=clock)
    async with client_for(app) as c:
        await full_login(c, f.h.env.owner, clock)
        yield Portal(f, c, app)


async def _approved(f: Four, key: str) -> uuid.UUID:
    """Its entry, decided on a new candle and not sent yet."""
    await f.quarter()
    now = f.h.env.clock.now()
    (due,) = [d for d in await trend_cd_step.due(f.db, now) if d.p.key == SPEC[key].rule]
    decided = await trend_cd_step.decide(f.db, due, now)
    assert decided is not None and decided.action == "PROPOSED" and decided.intent_id is not None
    return decided.intent_id


async def _state(f: Four, intent_id: uuid.UUID) -> tuple[str, set[str]]:
    async with f.db.connect() as conn:
        said = await conn.scalar(
            select(trade_intents.c.status).where(trade_intents.c.id == intent_id)
        )
        rows = await conn.execute(
            select(approvals.c.status).where(approvals.c.intent_id == intent_id)
        )
        return str(said), {r.status for r in rows}


@BOTH
async def test_start_on_its_card_with_a_code_typed_then_and_it_trades(
    four: Any,  # noqa: F811
    settings: Settings,
    key: str,
) -> None:
    f = await four("")
    async with portal(f, settings) as p:
        card = await p.card(key)  # its account is not open yet
        assert "WAITING" in card and f'action="/gold/robot/{key.lower()}/' not in card
        await opened(f, settings, key)
        card = await p.card(key)
        assert "READY" in card and f"START Robot {key}</button>" in card
        # the owner verified a minute ago: the code is asked, and checked, all the same
        assert 'name="code"' in card
        before = await written(f)
        assert (await p.press(key, "start")).status_code == 403
        assert await written(f) == before  # nothing at all: no code was looked at
        r = await p.press(key, "start", "000000")
        assert r.status_code == 403 and "wrong or already used" in r.text
        assert await runs(f, key) == []

        code = await p.next_code()
        r = await p.press(key, "start", code)
        assert r.status_code == 303, r.text
        assert r.headers["location"] == f"/gold/sim#robot-{key.lower()}-h"
        (m,) = await runs(f, key)
        f.runs[key] = m
        profile = trend_cd.profile_of(SPEC[key].rule)
        assert (m.capital, m.max_loss_per_trade, m.risk_pct) == (
            D(10_000),
            profile.loss_cap,
            profile.risk_pct,
        )
        async with f.db.connect() as conn:
            version, policy = await active_policy(conn)
            queued = await conn.scalar(
                select(func.count())
                .select_from(jobs)
                .where(
                    jobs.c.kind == "trading.reconcile",
                    jobs.c.payload["account_id"].astext == str(m.account_id),
                )
            )
        assert version == before["policy"] + 1 and queued
        # its best and its run count from one moment
        assert policy.drawdown_from(SPEC[key].alias, "SANDBOX") == m.granted_at
        # neither a used code nor a second START does anything
        assert (await p.press(key, "start", code)).status_code == 403
        r = await p.press(key, "start", await p.next_code())
        assert r.status_code == 409 and "is running already" in r.text
        assert [x.id for x in await runs(f, key)] == [m.id]

        await f.quarter()
        await f.tick(key)
        row = await f.decided(key)
        assert row.action == "PROPOSED", row.reasons[-1]
        assert [o.bridge for o in await f.orders()] == [TERMINAL[key]]
        assert f.emus[TERMINAL[key]].positions
        async with f.db.connect() as conn:  # the home cockpit's speed is not C's nor D's
            timed = await conn.scalar(
                select(func.count())
                .select_from(order_events.join(orders, orders.c.id == order_events.c.order_id))
                .where(
                    orders.c.account_id == m.account_id,
                    order_events.c.detail.has_key("speed_total_ms"),
                )
            )
            speed = await robot_panel._speed(conn, f.h.env.clock.now(), BRIDGE_EXNESS_1)
        assert timed and speed.last_at is None


async def _everywhere(p: Portal, key: str) -> dict[str, str]:
    """All that shows its limits: its card, its trader page, Operations, Telegram, the reports."""
    f, spec = p.f, SPEC[key]
    now = f.h.env.clock.now()
    out = {"card": await p.card(key)}
    pages = (("trader", f"/trader?account={spec.alias}"), ("ops", "/ops"), ("health", "/health"))
    for name, path in pages:
        r = await p.c.get(path)
        assert r.status_code == 200, r.text
        out[name] = r.text
    assert (await p.c.get("/")).status_code == 200
    async with f.db.connect() as conn:
        out["robots"] = await telegram_robots.card(conn, now)
        out["morning"] = "\n".join((await morning.robot(conn, now, spec))[0])
        board = await autotrader.build(conn, now, spec.alias)
        out["lines"] = "\n".join(autotrader.telegram_lines(board, now))
    for screen in ("status", "why", "robot"):
        out[screen] = await said(f.db, f.h.env.clock, f.h.env.settings, screen, key)
    return out


def _health(page: str, part: str) -> str:
    """The colour System health gives this part."""
    rows = re.findall(r"<tr>.*?</tr>", html.unescape(page), re.DOTALL)
    (row,) = [r for r in rows if part in r]
    (colour,) = re.findall(r"\b(GREEN|RED)\b", row)
    return str(colour)


@BOTH
async def test_every_page_and_message_shows_its_shares_never_its_stored_amounts(
    four: Any,  # noqa: F811
    settings: Settings,
    key: str,
) -> None:
    f = await four("")
    async with portal(f, settings) as p:
        await opened(f, settings, key)
        m = await p.start(key)
        pr = trend_cd.profile_of(SPEC[key].rule)
        shown = await _everywhere(p, key)
        for name, page in shown.items():
            assert "could not be read now" not in page, name
        # 10,000 USD: C risks 200, may lose 600 a day, stops at 5,000; D 1,000, 3,000, 2,000
        risk, day, line = {"C": ("200.00", "600.00", "5,000.00")}.get(
            key, ("1,000.00", "3,000.00", "2,000.00")
        )
        card = shown["card"]
        for figure in (risk, day, line):
            assert figure in card, figure
        assert "UNKNOWN" not in card
        # switched on is all these say: whether it is paused or stopped is on its card (/robots)
        assert "SWITCHED ON" in shown["trader"] and "its status: /robots" in shown["lines"]
        for name in ("trader", "lines"):
            assert "1-hour bars" not in shown[name] and "NO DATA" not in shown[name], name
        assert f"now at most {risk} USD" in shown["robots"]
        assert f"may still lose {day} today" in shown["robots"]
        assert f"Stops for good at {line} USD" in shown["robots"]
        assert f"now at most {risk} USD" in shown["robot"]
        assert f"(today {day} USD, {day} of it left)" in shown["robot"]
        assert f"(at {line} USD; now 0 % below)" in shown["robot"]
        assert f"{pr.day_pct.normalize():f} % of its balance at 00:00 UTC a day" in shown["lines"]
        assert f"{pr.stop_pct.normalize():f} % below its best" in shown["lines"]
        # the day and total amounts stored at START are nobody's limits
        assert m.total_limit is not None
        for name in ("trader", "ops", "lines", "morning"):
            assert "stops for good after losing" not in shown[name].lower(), name
        assert "its losses since START can pass" not in shown["robot"]
        for share in (pr.risk_pct, pr.day_pct, pr.stop_pct):
            assert f'<span class="v">{share.normalize():f} %</span>' in shown["trader"]
        assert f'href="/gold/sim#robot-{key.lower()}-h"' in shown["trader"]
        # System health has a row for its terminal and one for its books
        number = SPEC[key].terminal[-1]
        terminal = f"Terminal {number} · Robot {key}'s demo"
        assert _health(shown["health"], terminal) == "GREEN"
        assert _health(shown["health"], f"Robot {key}'s books against Exness") == "GREEN"
        # just started: no decision yet is no fault
        assert "it decides at the next 15-minute candle" in shown["health"]
        assert "it has stopped deciding" not in shown["health"]
        # a terminal that is silent, and money that is not known now: said, never a zero
        f.silent.add(TERMINAL[key])
        f.h.env.clock.advance(minutes=20)
        shown = await _everywhere(p, key)
        assert "NEEDS ATTENTION" in shown["card"] and "UNKNOWN" in shown["card"]
        assert "it has stopped deciding" in shown["health"]
        assert _health(shown["health"], terminal) == "RED"


async def test_near_a_candle_s_close_start_is_refused_and_its_code_kept(
    four: Any,  # noqa: F811
    settings: Settings,
) -> None:
    near = [s for s in range(60) if _near(s)]
    assert near == [0, 1, 2, 3, 4, 5, 57, 58, 59]
    f = await four("")
    async with portal(f, settings) as p:
        await opened(f, settings, "C")
        clock = f.h.env.clock
        to = clock.now().replace(second=2, microsecond=0) + timedelta(minutes=1)
        await _later(f.h, f.emus, int((to - clock.now()).total_seconds()))
        code = mfa.code_at(f.h.env.owner.mfa_secret, clock.now())
        r = await p.press("C", "start", code)
        assert r.status_code == 409 and "the robots decide at this moment" in r.text
        assert await runs(f, "C") == []
        await _later(f.h, f.emus, 10)  # the same code: it was not looked at
        assert (await p.press("C", "start", code)).status_code == 303
        assert len(await runs(f, "C")) == 1


def _near(second: int) -> bool:
    return trend_cd_start.near_a_close(datetime(2026, 12, 28, 10, 0, second, tzinfo=UTC))


async def _start(f: Four, settings: Settings, key: str = "C") -> uuid.UUID:
    clock = f.h.env.clock
    async with f.db.transaction() as conn:
        return await trend_cd_start.start(
            conn,
            spec=SPEC[key],
            principal=principal_for(f.h.env.owner, clock),
            now=clock.now(),
            settings=settings,
            clock=clock,
        )


async def _away_from_a_close(f: Four) -> None:
    now = f.h.env.clock.now()
    await _later(f.h, f.emus, (70 - now.second) % 60 or 60)


async def _press(f: Four, what: Callable[..., Awaitable[None]], key: str = "C") -> None:
    async with f.db.transaction() as conn:
        await what(
            conn,
            spec=SPEC[key],
            principal=principal_for(f.h.env.owner, f.h.env.clock),
            now=f.h.env.clock.now(),
        )


async def test_a_start_refused_anywhere_undoes_all_of_it(
    four: Any,  # noqa: F811
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = await four("")
    await opened(f, settings, "C")
    await _away_from_a_close(f)
    before = await written(f)

    async def fails(*_a: Any, **_k: Any) -> None:
        raise ConflictError("refused at the very end")

    with monkeypatch.context() as patch:
        patch.setattr(controls, "create", fails)
        with pytest.raises(ConflictError, match="at the very end"):
            await _start(f, settings)
    assert await written(f) == before
    # its clock passes into a close while it works: undone too, and a new code is asked for
    real = trend_cd.start

    async def slow(*a: Any, **k: Any) -> uuid.UUID:
        done = await real(*a, **k)
        f.h.env.clock.advance(seconds=48)
        return done

    with monkeypatch.context() as patch:
        patch.setattr(trend_cd, "start", slow)
        with pytest.raises(ConflictError, match="with a new code"):
            await _start(f, settings)
    assert await written(f) == before
    await _away_from_a_close(f)
    assert await _start(f, settings)


async def test_start_waits_three_seconds_for_a_lock_and_judges_the_close_again(
    four: Any,  # noqa: F811
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = await four("")
    await opened(f, settings, "C")
    await _away_from_a_close(f)
    before = await written(f)
    async with f.db.connect() as conn:
        home = await robot_setup.own_account(conn, SPEC["C"])
    async with f.db.transaction() as holding:
        await holding.execute(select(accounts.c.id).where(accounts.c.id == home).with_for_update())
        began = time.monotonic()
        with pytest.raises(ConflictError, match="the robots were busy: Robot C was not started"):
            await asyncio.wait_for(_start(f, settings), 20)
        assert 2.5 < time.monotonic() - began < 15
    assert await written(f) == before

    async def never(*_a: Any, **_k: Any) -> uuid.UUID:
        raise AssertionError("it took its locks while the robots decide")

    now = f.h.env.clock.now()
    await _later(f.h, f.emus, (58 - now.second) % 60 or 60)
    with monkeypatch.context() as patch:  # its code's check ran into the candle's close
        patch.setattr(trend_cd_start, "_start", never)
        with pytest.raises(ConflictError, match=r"the robots decide at this moment.*new code"):
            await _start(f, settings)
    await _away_from_a_close(f)
    assert await _start(f, settings)  # the lock's limit ended with its own transaction


async def test_wrong_codes_are_limited_and_audited_on_start_and_resume(
    four: Any,  # noqa: F811
    settings: Settings,
) -> None:
    """One budget for both, as every step-up: a stolen session cannot go on guessing."""
    f = await four("")
    async with portal(f, settings) as p:
        await opened(f, settings, "C")
        await opened(f, settings, "D")
        await p.start("C")
        assert (await p.press("C", "pause")).status_code == 303
        await _away_from_a_close(f)
        token = csrf_from(await p.page())
        limiter = p.app.state.cosmic.mfa_limiter
        limiter.reset()  # it counts real minutes, not the test's: the codes typed so far
        e = audit_events.c

        async def failed() -> int:
            async with f.db.connect() as conn:
                n = await conn.scalar(select(func.count()).where(e.action == "auth.mfa_failed"))
            return int(n or 0)

        async def typed(i: int, code: str) -> int:
            path = ("/gold/robot/c/resume", "/gold/robot/d/start")[i % 2]
            r = await p.c.post(path, data={"csrf_token": token, "code": code})
            return r.status_code

        secret = f.h.env.owner.mfa_secret
        assert secret
        right = mfa.code_at(secret, f.h.env.clock.now())
        wrong = [c for c in (f"{i:06d}" for i in range(100_000, 100_020)) if c != right][:11]
        before = await failed()
        assert [await typed(i, c) for i, c in enumerate(wrong)] == [403] * 10 + [429]
        assert await failed() == before + 10
        assert [await typed(i, right) for i in range(2)] == [429, 429]  # not even tried
        assert await status(f, "C") == controls.PAUSED and await runs(f, "D") == []
        limiter.reset()  # its five minutes are over
        assert (await p.press("C", "resume", await p.next_code())).status_code == 303
        assert await status(f, "C") == controls.RUNNING


async def test_a_new_start_the_same_day_does_not_clear_the_day_s_loss(
    four: Any,  # noqa: F811
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C's day ends after its losses, before its limit is reached: all that shows it says so. OFF
    and START the same day change nothing; at 00:00 UTC it goes on, its share and its day taken
    of what it has then."""
    f = await four("")
    async with portal(f, settings) as p:
        await opened(f, settings, "C")
        await p.start("C")

        async def signal() -> Any:
            await f.quarter()
            await f.tick("C")
            return await f.decided("C")

        async def shown() -> dict[str, str]:
            now = f.h.env.clock.now()
            async with f.db.connect() as conn:
                told = await telegram_robots.card(conn, now)
                report = (await morning.robot(conn, now, SPEC["C"]))[0]
            return {"card": await p.card("C"), "robots": told, "morning": report[0]}

        for _ in range(4):
            row = await signal()
            if row.action != "PROPOSED":
                break
            await f.booked()
            for price in (("4080.00", "4080.30"), ("4100.10", "4100.40")):  # through its stop
                for e in f.emus.values():
                    e.move("XAUUSD", *price)
                    e.now_ms -= 1000
                await _later(f.h, f.emus, 2)
                await f.booked()
        assert row.action == "WAIT" and "past its daily limit of 600.00" in row.reasons[-1]
        await p.back()
        for name, text_ in (await shown()).items():
            assert "a full-size trade waits until 00:00 UTC" in text_, name
        assert "too little for a full-size trade" in (await shown())["robots"]

        assert (await p.press("C", "off")).status_code == 303
        await f.h.env.svc.reconciler.reconcile(f.runs["C"].account_id, trigger="closed")
        await _away_from_a_close(f)
        again = await p.start("C")
        assert again.daily_loss_limit < D(570)
        # its day is what it was at 00:00 UTC, not what this START wrote down
        assert '<span class="v">600.00</span>' in await p.card("C")
        row = await signal()
        assert row.action == "WAIT" and "past its daily limit of 600.00" in row.reasons[-1]

        clock = f.h.env.clock
        to = clock.now().replace(hour=14, minute=0, second=20) + timedelta(days=1)
        await _later(f.h, f.emus, int((to - clock.now()).total_seconds()))
        await f.h.env.svc.reconciler.reconcile(f.runs["C"].account_id, trigger="next day")
        await p.back()
        left = f.emus[TERMINAL["C"]].balance
        share, day = (f"{(left * D(x) / 100).quantize(D('0.01'), ROUND_DOWN):,.2f}" for x in (2, 6))
        assert left < D(9_600)
        said = await shown()
        assert f'<span class="v">{share}</span>' in said["card"]  # never the 200 and the 600
        assert f'<span class="v">{day}</span>' in said["card"]
        assert f"now at most {share} USD" in said["robots"]
        assert f"may still lose {day} today" in said["robots"]
        assert said["morning"].endswith("RUNNING")

        real = context_builder.loss_history

        async def ten(*args: Any, **kwargs: Any) -> Any:
            hwm, _ = await real(*args, **kwargs)
            return hwm, 10

        with monkeypatch.context() as patch:
            patch.setattr(context_builder, "loss_history", ten)
            said = await shown()
        assert "STOPPED" in said["card"] and "the account is locked" in said["card"]
        assert "locked: opens nothing more on this demo" in said["robots"]
        assert said["morning"].endswith("RUNNING, locked after 10 losses in a row")
        assert (await signal()).action == "PROPOSED"


async def test_two_starts_at_once_give_one_run(
    four: Any,  # noqa: F811
    settings: Settings,
) -> None:
    f = await four("")
    await opened(f, settings, "C")
    await _away_from_a_close(f)
    before = await written(f)
    done = await asyncio.gather(_start(f, settings), _start(f, settings), return_exceptions=True)
    assert sorted(type(x).__name__ for x in done) == ["ConflictError", "UUID"], done
    after = await written(f)
    assert after["policy"] == before["policy"] + 1
    assert after["trading_mandates"] == before["trading_mandates"] + 1
    assert len(await runs(f, "C")) == 1


async def _held_open(
    f: Four, settings: Settings, stop: Callable[[], Awaitable[None]]
) -> tuple[uuid.UUID, asyncio.Task[None]]:
    """A START whose transaction stays open until a stop pressed meanwhile waits for it."""
    clock = f.h.env.clock

    async def pressed() -> None:
        await stop()

    async with f.db.transaction() as conn:
        started = await trend_cd_start.start(
            conn,
            spec=SPEC["C"],
            principal=principal_for(f.h.env.owner, clock),
            now=clock.now(),
            settings=settings,
            clock=clock,
        )
        task = asyncio.create_task(pressed())
        assert await _waits(conn)
    return started, task


async def _waits(conn: Any, how_many: int = 1) -> bool:
    """Until so many other transactions of this database wait for a lock."""
    waiting = text(
        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
        "AND wait_event_type = 'Lock'"
    )
    for _ in range(400):
        # pg_stat_activity is a snapshot per transaction unless cleared
        await conn.execute(text("SELECT pg_stat_clear_snapshot()"))
        if int(await conn.scalar(waiting) or 0) >= how_many:
            return True
        await asyncio.sleep(0.05)
    return False


async def test_a_stop_pressed_while_a_start_commits_never_leaves_the_new_run_going(
    four: Any,  # noqa: F811
    settings: Settings,
) -> None:
    """Its card's OFF, and the auto-trader page's "Stop" of that account and of all: each ends the
    run a START is just writing. Operations' stop names one run: it says that one had ended."""
    f = await four("")
    await opened(f, settings, "C")
    async with portal(f, settings) as p:
        token = csrf_from(await p.page())

        async def post(path: str, want: int = 303, **data: str) -> None:
            r = await p.c.post(path, data={"csrf_token": token, **data})
            assert r.status_code == want, (path, r.status_code, r.text)

        async def stopped_for_good() -> uuid.UUID:
            await _away_from_a_close(f)
            run = await _start(f, settings)
            async with f.db.transaction() as conn:
                await controls.set_status(
                    conn,
                    run,
                    controls.LOSS_LIMIT,
                    "50 % below its best",
                    now=f.h.env.clock.now(),
                    actor=controls.ACTOR,
                )
            return run

        ways: dict[str, Callable[[], Awaitable[None]]] = {
            "off": lambda: post("/gold/robot/c/off"),
            "this auto-trader": lambda: post("/trader/stop", account=SPEC["C"].alias),
            "stop all": lambda: post("/trader/stop", all="1"),
        }
        for how, stop in ways.items():
            await _away_from_a_close(f)
            _, task = await _held_open(f, settings, stop)  # no run before it
            await asyncio.wait_for(task, 30)
            assert await runs(f, "C") == [], how
            # and with a run that stopped for good, which that START replaces
            old = await stopped_for_good()
            new, task = await _held_open(f, settings, stop)
            await asyncio.wait_for(task, 30)
            assert new != old and await runs(f, "C") == [], how

        old = await stopped_for_good()
        new, task = await _held_open(
            f, settings, lambda: post(f"/ops/auto-trader/{old}/revoke", want=409)
        )
        await asyncio.wait_for(task, 30)
        assert [m.id for m in await runs(f, "C")] == [new]  # said, not answered as done
        await post(f"/ops/auto-trader/{new}/revoke")
        assert await runs(f, "C") == []


async def test_start_says_why_it_is_refused_on_its_card_and_when_pressed(
    four: Any,  # noqa: F811
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = await four("")
    async with portal(f, settings) as p:

        async def refused(words: str, *, shown: bool = True) -> None:
            before = await written(f)
            async with f.db.connect() as conn:
                why = await trend_cd_start.refusal(conn, f.h.env.clock.now(), SPEC["C"])
            assert why is not None and words in why
            with pytest.raises(ConflictError, match=re.escape(words)):
                await _start(f, settings)
            assert await written(f) == before
            card = await p.card("C")
            assert ("START is refused now" in card) is shown
            if shown:
                assert "START Robot C</button>" not in card

        await refused("own Exness demo account is not open yet", shown=False)
        await opened(f, settings, "C")
        await _away_from_a_close(f)
        real = context_builder.loss_history

        async def ten(*args: Any, **kwargs: Any) -> Any:
            hwm, _ = await real(*args, **kwargs)
            return hwm, 10

        with monkeypatch.context() as patch:
            patch.setattr(context_builder, "loss_history", ten)
            await refused("10 losing trades in a row: the account's lock")

        async def none(*_a: Any, **_k: Any) -> None:
            return None

        with monkeypatch.context() as patch:
            patch.setattr(venue_balance, "broker_balance", none)
            await refused("has not reported Robot C's own demo just now")
        f.silent.add(TERMINAL["C"])
        f.h.env.clock.advance(minutes=5)
        await refused("has not reported Robot C's own demo just now")
        f.silent.clear()
        await _later(f.h, f.emus, 60)
        await _away_from_a_close(f)

        async def switched_off(*_a: Any) -> Any:
            return SimpleNamespace(
                usable=True, verified_type="DEMO", execution_enabled=False, nickname="C's demo"
            )

        with monkeypatch.context() as patch:  # its Broker Connection, added but not switched on
            patch.setattr(connections, "on_slot", switched_off)
            await refused("DEMO execution is off for C's demo (Broker Connections)")
        emu = f.emus[TERMINAL["C"]]
        for balance, words in (("150", "too little for Robot C"), ("2000000", "more than")):
            emu.balance = D(balance)
            await _later(f.h, f.emus, 5)
            await refused(words)
        emu.balance = D(10_000)
        emu.orders[1] = {"ticket": 1, "magic": 0, "symbol": "XAUUSD", "volume_current": 0.01}
        await _later(f.h, f.emus, 5)
        await refused("a trade or an order is open on Robot C's demo at Exness")
        emu.orders.clear()
        await _later(f.h, f.emus, 5)

        await p.start("C")
        assert "START Robot C</button>" not in await p.card("C")
        await _press(f, trend_cd_start.pause)
        with pytest.raises(ConflictError, match="is paused: press RESUME"):
            await _start(f, settings)


@BOTH
async def test_pause_withdraws_an_entry_not_sent_and_resume_needs_a_code(
    four: Any,  # noqa: F811
    settings: Settings,
    key: str,
) -> None:
    f = await four("A")
    async with portal(f, settings) as p:
        await opened(f, settings, key)
        await p.start(key)
        intent = await _approved(f, key)
        r = await p.press(key, "pause")
        assert r.status_code == 303, r.text
        assert await status(f, key) == controls.PAUSED and await status(f, "A") == controls.RUNNING
        assert await _state(f, intent) == ("BLOCKED", {"REVOKED"})
        await f.h.env.svc.execution.execute_intent(intent)
        assert await f.orders() == [] and not f.emus[TERMINAL[key]].positions
        card = await p.card(key)
        assert "PAUSED" in card and "paused by the owner" in card and "RESUME" in card
        assert (await p.press(key, "pause")).status_code == 303  # again: nothing changes

        assert (await p.press(key, "resume")).status_code == 403
        assert (await p.press(key, "resume", "000000")).status_code == 403
        assert await status(f, key) == controls.PAUSED
        r = await p.press(key, "resume", await p.next_code())
        assert r.status_code == 303 and await status(f, key) == controls.RUNNING
        r = await p.press(key, "resume", await p.next_code())
        assert r.status_code == 409 and "is not paused" in r.text


async def test_off_leaves_an_open_trade_to_exness_and_start_waits_for_it(
    four: Any,  # noqa: F811
    settings: Settings,
) -> None:
    f = await four("A")
    async with portal(f, settings) as p:
        await opened(f, settings, "C")
        first = await p.start("C")
        await f.quarter()
        await f.tick("A", "C")
        await f.booked()
        (pos,) = f.emus[TERMINAL["C"]].positions.values()
        a_before = await runs(f, "A")
        on = '<strong>SWITCHED ON:</strong> <a href="/gold/sim#test-h">Robot A</a>'
        assert f'{on} · <a href="/gold/sim#robot-c-h">Robot C</a>.' in (await p.c.get("/")).text
        r = await p.press("C", "off")
        assert r.status_code == 303, r.text
        assert f"{on}." in (await p.c.get("/")).text
        async with f.db.connect() as conn:
            told = await telegram_robots.card(conn, f.h.env.clock.now())
        assert "START is refused now: a trade of Robot C is still open" in told
        assert await runs(f, "C") == [] and [x.id for x in await runs(f, "A")] == [
            x.id for x in a_before
        ]
        assert await status(f, "A") == controls.RUNNING
        assert f.emus[TERMINAL["C"]].positions and pos.sl is not None and pos.tp is not None
        card = await p.card("C")
        assert "START is refused now" in card and "START works once it is closed" in card
        r = await p.press("C", "start", await p.next_code())
        assert r.status_code == 409 and "is still open" in r.text
        for e in f.emus.values():
            e.move("XAUUSD", "4160.00", "4160.30")  # its target
            e.now_ms -= 1000
        await _later(f.h, f.emus, 2)
        await f.booked()
        assert not f.emus[TERMINAL["C"]].positions
        await f.h.env.svc.reconciler.reconcile(first.account_id, trigger="closed")
        await _away_from_a_close(f)
        second = await p.start("C")
        assert second.id != first.id and second.capital is not None and first.capital is not None
        assert second.capital > first.capital  # its demo's balance now, the win with it


@pytest.mark.parametrize("how", ["pause", "off", "stop all", "revoke"])
async def test_a_stop_and_the_sending_of_its_entry_never_deadlock(
    four: Any,  # noqa: F811
    settings: Settings,
    how: str,
) -> None:
    """The send holds its entry, then writes its audit record; every stop waits for the entry before
    it writes one of its own. Neither is undone, and what was sent is left to finish."""
    f = await four("AC" if how == "stop all" else "C")
    async with portal(f, settings) as p:
        intent = await _approved(f, "C")
        now, run = f.h.env.clock.now(), f.runs["C"]
        token = csrf_from(await p.page())

        async def stop() -> httpx.Response:
            if how == "stop all":
                return await p.c.post("/trader/stop", data={"csrf_token": token, "all": "1"})
            if how == "revoke":
                return await p.c.post(
                    f"/ops/auto-trader/{run.id}/revoke", data={"csrf_token": token}
                )
            return await p.c.post(f"/gold/robot/c/{how}", data={"csrf_token": token})

        async with f.db.transaction() as sending:
            await sending.execute(text("SET LOCAL lock_timeout = '10s'"))
            await sending.execute(
                select(trade_intents.c.id).where(trade_intents.c.id == intent).with_for_update()
            )
            stopping = asyncio.create_task(stop())
            assert await _waits(sending)
            await sending.execute(
                update(approvals)
                .where(approvals.c.intent_id == intent, approvals.c.status == "ACTIVE")
                .values(status="CONSUMED", consumed_at=now)
            )
            await sending.execute(
                update(trade_intents)
                .where(trade_intents.c.id == intent)
                .values(status="EXECUTING", updated_at=now)
            )
            await audit_record(  # the audit chain is free: no stop holds it while it waits
                sending,
                action="trade.order_authorized",
                actor=principal_for(f.h.env.owner, f.h.env.clock).actor,
                occurred_at=now,
                entity_type="trade_intent",
                entity_id=intent,
                payload={},
            )
        r = await asyncio.wait_for(stopping, 30)
        assert r.status_code == 303, r.text
        assert await _state(f, intent) == ("EXECUTING", {"CONSUMED"})
        if how == "pause":
            assert await status(f, "C") == controls.PAUSED
        else:
            assert await runs(f, "C") == []
            async with f.db.connect() as conn:  # it may still fill: no new run beside it
                why = await trend_cd_start.refusal(conn, f.h.env.clock.now(), SPEC["C"])
            assert why == "a trade of Robot C is on its way: wait until it is done"


async def _stop_all(f: Four, conn: Any) -> None:
    """What the auto-trader page's "Stop all" does in its one transaction."""
    now, owner = f.h.env.clock.now(), principal_for(f.h.env.owner, f.h.env.clock)
    for m in await trend_cd_start.runs_to_stop(conn, now, "stopped by the owner"):
        await mandates.revoke(conn, principal=owner, mandate_id=m.id, reason="stopped", now=now)


async def test_stop_all_and_the_emergency_stop_never_deadlock(
    four: Any,  # noqa: F811
    settings: Settings,
) -> None:
    """C's and D's demos are open, no run on them: "Stop all" holds their accounts' rows, then
    writes the audit record of Robot A's stop. The emergency stop takes the audit chain, then every
    account's row: it has to wait before it holds either, or one of the two would be undone."""
    f = await four("A")
    for key in "CD":
        await opened(f, settings, key)
    clock = f.h.env.clock

    async def emergency() -> None:
        actor = principal_for(f.h.env.owner, clock).actor
        async with f.db.transaction() as conn:
            await killswitch.activate(conn, actor=actor, reason="test", now=clock.now())

    async with f.db.transaction() as conn:
        now, owner = clock.now(), principal_for(f.h.env.owner, clock)
        (run,) = await trend_cd_start.runs_to_stop(conn, now, "stopped by the owner")
        # the equity snapshots of every five minutes refer to those accounts: they do not wait
        assert await asyncio.wait_for(record_equity(f.h.ctx), 20) >= 3
        pressed = asyncio.create_task(emergency())
        assert await _waits(conn)
        await mandates.revoke(conn, principal=owner, mandate_id=run.id, reason="stopped", now=now)
    await asyncio.wait_for(pressed, 30)
    assert await runs(f, "A") == []
    async with f.db.connect() as conn:
        assert (await get_state(conn)).mode is Mode.EMERGENCY_STOP


async def test_stop_all_and_the_expiry_sweep_never_deadlock(
    four: Any,  # noqa: F811
    settings: Settings,
) -> None:
    """D was started before C, and C's entry was written before D's: "Stop all" locks both entries
    in the sweep's own order, by id, not run by run."""
    f = await four("DC")
    first = await _approved(f, "C")
    now = f.h.env.clock.now()
    (due,) = [d for d in await trend_cd_step.due(f.db, now) if d.p.key == SPEC["D"].rule]
    decided = await trend_cd_step.decide(f.db, due, now)
    assert decided is not None and decided.intent_id is not None and decided.intent_id > first
    async with f.db.connect() as conn:
        listed = [m.id for m in await mandates.active_mandates(conn, now)]
    assert listed == [f.runs["D"].id, f.runs["C"].id]

    async def sweep() -> None:
        async with f.db.transaction() as conn:  # both entries' time is over
            await expire_sweep(conn, now=now + timedelta(hours=1))

    async def stop() -> None:
        async with f.db.transaction() as conn:
            await _stop_all(f, conn)

    async with f.db.transaction() as holding:
        await holding.execute(
            select(trade_intents.c.id).where(trade_intents.c.id == first).with_for_update()
        )
        sweeping = asyncio.create_task(sweep())
        assert await _waits(holding)
        stopping = asyncio.create_task(stop())
        assert await _waits(holding, 2)
    await asyncio.wait_for(asyncio.gather(sweeping, stopping), 30)
    assert await runs(f, "C") == [] and await runs(f, "D") == []
    for intent in (first, decided.intent_id):
        said, given = await _state(f, intent)
        assert said in ("EXPIRED", "BLOCKED") and "ACTIVE" not in given


@pytest.mark.parametrize("how", ["off", "stop all", "revoke"])
async def test_every_off_withdraws_its_entry_not_sent_yet(
    four: Any,  # noqa: F811
    settings: Settings,
    how: str,
) -> None:
    f = await four("CD")
    async with portal(f, settings) as p:
        intent = await _approved(f, "C")
        token = csrf_from(await p.page())
        path, more = {
            "off": ("/gold/robot/c/off", {}),
            "stop all": ("/trader/stop", {"all": "1"}),
            "revoke": (f"/ops/auto-trader/{f.runs['C'].id}/revoke", {}),
        }[how]
        r = await p.c.post(path, data={"csrf_token": token, **more})
        assert r.status_code == 303, r.text
        assert await runs(f, "C") == [] and await _state(f, intent) == ("BLOCKED", {"REVOKED"})
        assert len(await runs(f, "D")) == (0 if how == "stop all" else 1)


async def test_money_put_in_while_it_runs_is_said_and_traded_only_after_a_new_start(
    four: Any,  # noqa: F811
    settings: Settings,
) -> None:
    f = await four("")
    async with portal(f, settings) as p:
        await opened(f, settings, "C")
        first = await p.start("C")
        said = "was put in since"
        assert said not in await p.card("C")
        f.emus[TERMINAL["C"]].balance += D(4_000)  # at Exness; accepted on the home page
        await _later(f.h, f.emus, 10)
        await f.h.env.svc.reconciler.reconcile(first.account_id, trigger="put in")
        clock = f.h.env.clock
        async with f.db.transaction() as conn:
            account = await get_account(conn, account_id=first.account_id)
            actor = principal_for(f.h.env.owner, clock).actor
            await venue_balance.accept(conn, account, actor=actor, now=clock.now())
        await _later(f.h, f.emus, 10)
        await f.h.env.svc.reconciler.reconcile(first.account_id, trigger="accepted")
        card = await p.card("C")
        assert "14,000.00" in card and f"4,000.00 {said}: it is not traded until OFF" in card
        assert "equity 10,000.00" in card and "UNKNOWN" not in card
        async with f.db.connect() as conn:
            told = await telegram_robots.card(conn, clock.now())
        assert f"4,000.00 USD of it {said} START: it is not traded until OFF" in told
        assert (await p.press("C", "off")).status_code == 303
        await _away_from_a_close(f)
        second = await p.start("C")
        assert (first.capital, second.capital) == (D(10_000), D(14_000))
        assert said not in await p.card("C")


async def test_after_a_stop_for_good_only_a_new_start_trades_and_counts_a_new_best(
    four: Any,  # noqa: F811
    settings: Settings,
) -> None:
    f = await four("")
    async with portal(f, settings) as p:
        await opened(f, settings, "C")
        first = await p.start("C")
        async with f.db.transaction() as conn:
            await conn.execute(
                equity_snapshots.insert().values(
                    id=uuid7(),
                    account_id=first.account_id,
                    taken_at=f.h.env.clock.now(),
                    equity=D(20_000),
                    cash=D(20_000),
                    positions_value=D(0),
                    price_label="DELAYED",
                    is_simulated=False,
                )
            )
        await f.quarter()
        await f.tick("C")
        assert (await f.decided("C")).action == "WAIT"
        assert await status(f, "C") == controls.LOSS_LIMIT
        card = await p.card("C")
        assert "STOPPED" in card and "stopped for good" in card
        r = await p.press("C", "resume", await p.next_code())
        assert r.status_code == 409 and "a new START is needed" in r.text
        async with f.db.connect() as conn:
            told = await telegram_robots.card(conn, f.h.env.clock.now())
        assert "opens nothing more until a new START" in told
        second = await p.start("C")
        async with f.db.connect() as conn:
            old = await mandates.get_mandate(conn, first.id)
        assert second.id != first.id and old.status == "STOPPED"
        await f.quarter()
        await f.tick("C")
        assert (await f.decided("C")).action == "PROPOSED"


async def test_no_other_button_touches_c_or_d_and_an_unknown_robot_is_not_found(
    four: Any,  # noqa: F811
    settings: Settings,
) -> None:
    f = await four("ABCD")
    async with portal(f, settings) as p:
        token = {"csrf_token": csrf_from(await p.page())}
        d = gold_hfm_decisions.c
        async with f.db.connect() as conn:
            assert await conn.scalar(select(func.count(d.id))) == 0
        # the forms Robots A and B share never reach C's run: a RESUME there would go by an
        # earlier verification, without the code typed then
        for path in ("/gold/robot/pause", "/gold/robot/resume", "/gold/robot/approve-next"):
            r = await p.c.post(path, data=token | {"mandate_id": str(f.runs["C"].id)})
            assert r.status_code == 409 and "that robot is not running" in r.text, path
        r = await p.c.post("/gold/robot/pause", data=token | {"mandate_id": str(f.runs["B"].id)})
        assert r.status_code == 303 and await status(f, "B") == controls.PAUSED
        for path, key in (("/gold/test/off", "A"), ("/gold/hfm/off", "B")):
            r = await p.c.post(path, data=token)
            assert r.status_code == 303 and await runs(f, key) == [], (path, r.text)
        await f.quarter()
        await f.tick("C", "D")
        for key in "CD":
            row = await f.decided(key)
            assert await status(f, key) == controls.RUNNING and row.action == "PROPOSED", key
        for path in ("/gold/robot/a/off", "/gold/robot/e/pause", "/gold/robot/x/off"):
            assert (await p.c.post(path, data=token)).status_code == 404, path
        assert (await p.press("D", "off")).status_code == 303
        assert await runs(f, "D") == [] and await status(f, "C") == controls.RUNNING


async def test_a_card_that_cannot_be_read_hides_no_other_and_keeps_its_off(
    four: Any,  # noqa: F811
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = await four("CD")
    async with portal(f, settings) as p:
        real = trend_cd.standing

        async def breaks(conn: Any, pr: trend_cd.RobotProfile, *a: Any, **k: Any) -> Any:
            if pr.key == trend_cd.ROBOT_C.key:
                await conn.execute(text("SELECT 1/0"))
            return await real(conn, pr, *a, **k)

        monkeypatch.setattr(trend_cd, "standing", breaks)
        card = await p.card("C")
        assert "NEEDS ATTENTION" in card and "/gold/robot/c/off" in card
        assert "Risk a trade now" in await p.card("D")
        async with f.db.connect() as conn:
            told = await telegram_robots.card(conn, f.h.env.clock.now())
        assert "Robot C: could not be read now" in told and "Robot D · Exness demo" in told
        assert (await p.press("C", "off")).status_code == 303
        assert await runs(f, "C") == []
