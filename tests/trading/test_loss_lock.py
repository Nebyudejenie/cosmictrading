"""An account locked after losing trades in a row (R08) is said wherever a robot's state is shown,
and told once. Found on 2026-12-29: Robot B's demo had been locked since 2026-12-23 15:37 UTC, and
every screen still said RUNNING. The lock itself is the risk check's and is not changed."""

from __future__ import annotations

from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema import notifications
from cosmic.db.schema_execution import post_trade_reviews
from cosmic.db.schema_gold import gold_hfm_decisions
from cosmic.gold import board, controls, jobs, loss_lock, robot_setup
from cosmic.notify.telegram import robots as telegram_robots
from cosmic.reporting import morning, race, system_health
from cosmic.trading import context_builder, mandates
from cosmic.trading.accounts import get_account
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_1, BRIDGE_EXNESS_2
from cosmic.trading.policy import active_policy, change_policy
from cosmic.web.app import create_app
from tests.helpers import client_for, full_login, principal_for
from tests.trading.test_hfm import Hfm
from tests.trading.test_robot_b_cap import ASK, BID, _decide, _send, _streak_lock
from tests.trading.test_robots_on_exness import _exness_world, _later, _start, _terminals

pytestmark = [pytest.mark.keeps_binance_paused, pytest.mark.exness_market]
PAGES = {"home": "/", "card": "/gold/sim"}


async def _read(h: Hfm, spec: robot_setup.Spec, m: mandates.Mandate) -> dict[str, str]:
    """What each reader but the portal's pages says of the robot now."""
    now = h.env.clock.now()
    async with h.env.db.connect() as conn:
        account = await get_account(conn, account_id=m.account_id)
        lines, _ = await morning.robot(conn, now, spec)
        parts = {p.name: p for p in await system_health._market_and_robots(conn, now)}
        health = parts[spec.name]
        return {
            "race": await race._not_trading(conn, now, spec, account) or "",
            "morning": "\n".join(lines),
            "health": f"{'green' if health.ok else 'RED'} {health.detail}",
            "robots": await telegram_robots._robot(conn, now, spec),
        }


async def _told(db: Database) -> list[str]:
    n = notifications.c
    async with db.connect() as conn:
        rows = await conn.execute(
            select(n.payload["text"].astext)
            .where(n.dedup_key.like("loss-lock:%"))
            .order_by(n.created_at, n.id)
        )
        return [r[0] for r in rows]


async def test_robot_b_locked_by_its_own_losing_trades_says_so_everywhere_and_once(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h, emus, adapters, w = await _exness_world(settings, db)
    t1 = emus[BRIDGE_EXNESS_1]
    spec = robot_setup.ROBOT_B
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, spec, adapters[BRIDGE_EXNESS_1], settings)
        await _streak_lock(h, settings, 2)
        app = create_app(settings, db=db, clock=h.env.clock)
        async with client_for(app) as c:
            await full_login(c, h.env.owner, h.env.clock)

            async def reviews() -> int:
                async with db.connect() as conn:
                    q = select(func.count()).select_from(post_trade_reviews)
                    return int(await conn.scalar(q) or 0)

            async def loses() -> None:
                before = await reviews()
                assert await _decide(h, w, emus) == [f"{m.id}:PROPOSED"]
                await _send(h)
                (pos,) = t1.positions.values()
                stop = D(str(pos.sl))
                t1.move("XAUUSD", str(stop), str(stop + D("0.30")))
                for _ in range(20):
                    await _later(h, emus, 1)
                    await h.env.svc.execution.run_cycle()
                    await h.env.svc.reconciler.reconcile(m.account_id, trigger="test")
                    if await reviews() > before:
                        break
                assert not t1.positions and await reviews() == before + 1
                t1.move("XAUUSD", BID, ASK)
                await _later(h, emus, 1)
                await jobs.tell_learning(h.ctx, h.env.clock.now())

            async def shown() -> dict[str, str]:
                pages = {name: (await c.get(p)).text for name, p in PAGES.items()}
                card = pages["card"].split('id="robot-b-h"')[1].split("</section>")[0]
                home = pages["home"].split("EMERGENCY STOP")[0]
                return {**await _read(h, spec, m), "card": card, "home": home}

            await loses()
            for where, said in (await shown()).items():
                assert "locked" not in said, where
            assert await _told(db) == []

            await loses()  # the second in a row: R08 locks its account
            async with db.connect() as conn:
                lock = await loss_lock.of(conn, m.account_id)
                last = await conn.scalar(select(func.max(post_trade_reviews.c.created_at)))
            assert lock is not None and last is not None and lock.since == last
            words = (
                f"its account is locked since {last:%d %b %H:%M} UTC: 2 losing trades in a row "
                "(your limit is 2); it opens nothing more on this demo"
            )
            assert lock.words == words
            for where, said in (await shown()).items():
                if where != "robots":  # shorter there
                    assert words in said, where
            said = await shown()
            assert said["race"] == words and said["health"] == f"RED {words}"
            assert "· RUNNING, locked after 2 losses in a row\n" in said["morning"]
            assert f"\n  BLOCKED: {words}\n" in said["morning"]
            assert "· RUNNING, locked after 2 losses in a row\n" in said["robots"]
            assert " · locked: opens nothing more on this demo" in said["robots"]
            assert "may still lose" not in said["robots"]
            assert "<strong>STOPPED</strong>" in said["card"] and "pill-off" in said["card"]
            assert "PAUSE Robot B" in said["card"]  # so that the owner can let it rest
            assert "<strong>Robot B opens no trade:</strong>" in said["home"]

            # the very check that decides says the same: its next setup is refused
            assert not [d for d in await _decide(h, w, emus) if d.endswith(":PROPOSED")]
            async with db.connect() as conn:
                why = await conn.scalar(
                    select(gold_hfm_decisions.c.reasons)
                    .order_by(gold_hfm_decisions.c.at.desc())
                    .limit(1)
                )
            assert "2 consecutive losing trades (limit 2)" in why[-1]
            # told once, however often the job runs
            await jobs.tell_learning(h.ctx, h.env.clock.now())
            once = [f"🔒 Robot B: {words}."]
            assert await _told(db) == once

            # another change of the policy, the same limit in it (a START of Robot C or D writes
            # one): the same lock, from the same time, and not told again
            await _later(h, emus, 60)
            async with db.transaction() as conn:
                version, policy = await active_policy(conn)
                await change_policy(
                    conn,
                    principal=principal_for(h.env.owner, h.env.clock),
                    new_params=policy.model_dump()
                    | {"max_open_positions": policy.max_open_positions + 1},
                    reason="another number, for the test",
                    now=h.env.clock.now(),
                    settings=settings,
                    expected_version=version,
                )
            await jobs.tell_learning(h.ctx, h.env.clock.now())
            async with db.connect() as conn:
                assert await loss_lock.of(conn, m.account_id) == lock
            assert await _told(db) == once

            # its day is over too: the report never says that it starts again by itself
            day_stop = controls.day_stop
            over = "WAIT — stopped for today: its limit; it starts again by itself at 00:00 UTC"
            monkeypatch.setattr(controls, "day_stop", lambda *a: over)
            said = await _read(h, spec, m)
            assert "starts again by itself" not in said["morning"]
            assert "· RUNNING, locked after 2 losses in a row\n" in said["morning"]
            monkeypatch.setattr(controls, "day_stop", day_stop)

            # paused by the owner to let it rest: no red line any more, and RESUME promises nothing
            async def status(to: str, why: str) -> None:
                async with db.transaction() as conn:
                    await controls.set_status(
                        conn, m.id, to, why, now=h.env.clock.now(), actor=controls.ACTOR
                    )

            await status(controls.PAUSED, "paused by the owner")
            said = await shown()
            assert said["health"] == "green paused: paused by the owner"
            assert "<strong>PAUSED</strong>" in said["card"]
            assert f"Its RESUME would open nothing: {words}." in said["card"]
            assert "This ends the pause only: its account stays locked" in said["card"]
            assert "in a row count from 0 again" not in said["card"]
            assert "its account is locked, as said above" in said["home"]
            assert "until you resume it" not in said["home"]
            assert f"\n  BLOCKED: {words}\n" in said["morning"] and said["race"] == words
            paused = "· PAUSED, locked after 2 losses in a row (paused by the owner)\n"
            assert paused in said["robots"]
            await status(controls.RUNNING, "resumed by the owner")
            page = (await c.get("/gold/sim?robot=resumed")).text
            assert "pause is over, but its account is still locked" in page
            assert "Robot B is on again" not in page

            # a higher limit in the owner's risk policy opens it: nothing says locked
            await _streak_lock(h, settings, 10)
            for where, text in (await shown()).items():
                assert "locked" not in text, where

            # the lower one again: another lock, from now on, told once too
            await _later(h, emus, 60)
            await _streak_lock(h, settings, 2)
            now = h.env.clock.now()
            for _ in range(2):
                await jobs.tell_learning(h.ctx, now)
            words = words.replace(f"{last:%d %b %H:%M}", f"{now:%d %b %H:%M}")
            assert await _told(db) == [*once, f"🔒 Robot B: {words}."]

            # switched off: still locked, so nothing says READY alone
            async with db.transaction() as conn:
                await mandates.end(
                    conn,
                    mandate_id=m.id,
                    status="REVOKED",
                    by=controls.ACTOR,
                    reason="switched off",
                    now=now,
                )
            async with db.connect() as conn:
                account = await get_account(conn, account_id=m.account_id)
                report, _ = await morning.robot(conn, now, spec)
                bot = await telegram_robots._robot(conn, now, spec)
                assert await race._not_trading(conn, now, spec, account) == f"switched off; {words}"
            assert "NOT RUNNING (READY)" in report[0] and f"  BLOCKED: {words}" in report
            assert bot.endswith(f"\nA START would open nothing: {words}.")


async def test_robot_a_locked_says_so_on_its_card_running_or_not(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h, emus, adapters, _ = await _exness_world(settings, db)
    spec = robot_setup.ROBOT_A
    real = context_builder.loss_history

    async def ten(*args: Any, **kwargs: Any) -> Any:
        best, _ = await real(*args, **kwargs)
        return best, 10

    async with _terminals(h, emus, tmp_path):
        m = await _start(h, spec, adapters[BRIDGE_EXNESS_2], settings)

        async def status() -> tuple[str, str]:
            async with db.connect() as conn:
                return (await board.test_trader(conn, h.env.clock.now())).status

        assert (await status())[0] != board.STOPPED
        monkeypatch.setattr(context_builder, "loss_history", ten)
        words = (
            "its account is locked: 10 losing trades in a row (your limit is 10); it opens "
            "nothing more on this demo"
        )
        assert await status() == (board.STOPPED, words)
        said = await _read(h, spec, m)
        assert said["race"] == words and said["health"] == f"RED {words}"
        assert "RUNNING, locked after 10 losses in a row" in said["morning"]
        assert "RUNNING, locked after 10 losses in a row" in said["robots"]
        async with db.transaction() as conn:
            await controls.set_status(
                conn,
                m.id,
                controls.LOSS_LIMIT,
                "its own stop",
                now=h.env.clock.now(),
                actor=controls.ACTOR,
            )
        assert (await status())[1].startswith("stopped for good: its own stop")
        assert (await _read(h, spec, m))["race"] == "stopped for good (its own stop)"
