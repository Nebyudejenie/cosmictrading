"""S141e: what the owner is told when a robot cannot start, or its signal is refused, on its own
Exness demo (the reliability report of 2026-12-13 marked these "partly" tested): the terminal's
safety check failed, the demo holds no money, its account did not open, the approved start is
refused, and a Robot A signal the risk checks refuse. Each says what to do, on Telegram, at most
once a day for the same reason; nothing is traded."""

from __future__ import annotations

from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select

from cosmic.audit.service import Actor, ChainVerification
from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema_execution import orders
from cosmic.db.schema_gold import robot_starts
from cosmic.db.schema_trading import accounts, broker_contract_runs
from cosmic.gold import hfm_demo, robot_setup
from cosmic.trading.accounts import disable
from cosmic.trading.brokers.hfm_check import CONTRACT_VERSION, run_contract
from cosmic.trading.brokers.mt5_bridge import HfmBridgeAdapter
from cosmic.trading.sandbox import record_contract_run
from cosmic.worker import jobs
from tests.alarms import on_telegram, texts
from tests.helpers import principal_for
from tests.trading import test_robots_on_exness as both
from tests.trading.test_hfm import Hfm

pytestmark = [pytest.mark.keeps_binance_paused, pytest.mark.exness_market]

A, B = robot_setup.ROBOT_A, robot_setup.ROBOT_B


async def _approve(h: Hfm, spec: robot_setup.Spec) -> None:
    """The owner's START WHEN READY, with their code."""
    async with h.env.db.transaction() as conn:
        await robot_setup.arm(
            conn,
            principal=principal_for(h.env.owner, h.env.clock),
            now=h.env.clock.now(),
            spec=spec,
        )


async def _step(
    h: Hfm, adapters: dict[str, HfmBridgeAdapter], spec: robot_setup.Spec
) -> str | None:
    """The worker's setup step of one robot."""
    return await robot_setup.tick(
        h.env.db, h.env.clock, h.env.settings, adapters[spec.bridge], spec
    )


async def _checked(h: Hfm, adapters: dict[str, HfmBridgeAdapter], spec: robot_setup.Spec) -> None:
    """Its terminal's safety check passed, its account not opened yet."""
    adapter = adapters[spec.bridge]
    now = h.env.clock.now()
    steps = await run_contract(adapter)
    async with h.env.db.transaction() as conn:
        _, passed = await record_contract_run(
            conn,
            steps=steps,
            key_fingerprint=await adapter.account_fingerprint(),
            code_version=CONTRACT_VERSION,
            started_at=now,
            finished_at=now,
            actor=Actor.system("test"),
            adapter=spec.adapter,
        )
    assert passed, steps


async def _count(db: Database, table: Any, *where: Any) -> int:
    async with db.connect() as conn:
        return int(await conn.scalar(select(func.count()).select_from(table).where(*where)) or 0)


async def test_a_failed_safety_check_says_why_and_is_tried_again_after_15_minutes(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    h, emus, adapters, _ = await both._exness_world(settings, db)
    await on_telegram(db)
    emus[B.bridge].algo_trading = False  # its terminal's Algo Trading button is off
    async with both._terminals(h, emus, tmp_path):
        await both._later(h, emus, 1)
        assert await _step(h, adapters, B) == "check failed"
        assert await _step(h, adapters, B) == "check failed; waiting to try again"
        await both._later(h, emus, 15 * 60)
        assert await _step(h, adapters, B) == "check failed"  # tried again, the same: said once
        (said,) = await texts(db)
        assert said.startswith("ROBOT B SETUP — terminal 1's safety check failed: ")
        assert "Algo Trading is off in MT5" in said
        assert said.endswith(
            "Nothing was traded. It tries again by itself every 15 minutes while the market is "
            "open."
        )
        assert await _count(db, accounts, accounts.c.broker_adapter == B.adapter) == 0
        assert not emus[B.bridge].orders and not emus[B.bridge].positions

        emus[B.bridge].algo_trading = True
        await both._later(h, emus, 15 * 60)
        assert await _step(h, adapters, B) == "account opened"
        assert any("safety check PASSED on Robot B's own demo" in t for t in await texts(db))


async def test_a_demo_without_money_is_said_once_and_opens_once_it_is_topped_up(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    h, emus, adapters, _ = await both._exness_world(settings, db)
    await on_telegram(db)
    async with both._terminals(h, emus, tmp_path):
        await _checked(h, adapters, B)
        emus[B.bridge].balance = D(0)  # its money is gone before its account opens
        await both._later(h, emus, 1)
        for _ in range(2):
            assert await _step(h, adapters, B) == "no money"
        assert await texts(db) == [
            "ROBOT B SETUP — Robot B's own demo holds no free US dollars: top it up to 100 USD in "
            "your Exness Personal Area."
        ]
        assert await _count(db, accounts, accounts.c.broker_adapter == B.adapter) == 0
        emus[B.bridge].balance = D(100)
        await both._later(h, emus, 1)
        assert await _step(h, adapters, B) == "account opened"


async def test_an_account_that_cannot_open_is_said_once_a_day(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """Its account was opened and then disabled: the same name cannot be opened a second time, and
    the owner is told so instead of nothing happening."""
    h, emus, adapters, _ = await both._exness_world(settings, db)
    await on_telegram(db)
    async with both._terminals(h, emus, tmp_path):
        assert await _step(h, adapters, A) == "account opened"
        async with db.transaction() as conn:
            account = await robot_setup.own_account(conn, A)
            assert account is not None
            assert await disable(
                conn,
                account_id=account,
                actor=Actor.system("test"),
                reason="its demo was closed",
                now=h.env.clock.now(),
            )
        for _ in range(2):
            assert await _step(h, adapters, A) == "open refused"
        refused = [t for t in await texts(db) if "did not open" in t]
        assert refused == [
            "ROBOT A SETUP — its demo account did not open: account alias already exists."
        ]


async def test_an_approved_start_the_system_refuses_is_said_with_its_reason(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """START WHEN READY approved, and then Robot B's demo no longer has its own limits in the risk
    policy (they are set with the owner's code, as they approve it on the gold page, and the
    policy can change after): its account opens, the start is refused and ended, and the owner is
    told why and what to do."""
    h, emus, adapters, _ = await both._exness_world(settings, db)
    await on_telegram(db)
    async with both._terminals(h, emus, tmp_path):
        await both._later(h, emus, 1)
        await _approve(h, B)  # without its demo's own limits in the policy
        assert await _step(h, adapters, B) == "start refused"
        assert await _step(h, adapters, B) is None  # the approval ended: nothing tries again
        async with db.connect() as conn:
            (start,) = list(await conn.execute(select(robot_starts)))
            assert await robot_setup.running(conn, h.env.clock.now(), B) == []
        assert start.ended == "REFUSED" and start.reason == hfm_demo.NO_LIMITS
        refused = [t for t in await texts(db) if "did not start" in t]
        assert refused == [
            f"ROBOT B did not start: {hfm_demo.NO_LIMITS}. Your START WHEN READY ended; nothing "
            "was traded."
        ]
        assert await _count(db, orders) == 0


async def test_robot_a_s_refused_signal_is_said_with_the_check_that_refused_it(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hourly audit check fails (its alarm says new trades are refused on every account): the
    next signal of Robot A is refused by R15, told once, and no order is made."""
    h, emus, adapters, w = await both._exness_world(settings, db)
    await on_telegram(db)
    async with both._terminals(h, emus, tmp_path):
        m = await both._start(h, A, adapters[A.bridge], settings)
        checks = await _count(db, broker_contract_runs)
        before = await _count(db, orders)

        async def broken(_conn: Any) -> ChainVerification:
            return ChainVerification(
                ok=False, checked=3, first_bad_seq=2, reason="content hash mismatch"
            )

        monkeypatch.setattr(jobs, "verify_chain", broken)
        await jobs.build_registry(h.ctx).handlers["ops.audit_verify"](h.ctx, {})
        assert await both._decided(h, w, emus) == [f"{m.id}:REFUSED"]
        refused = [t for t in await texts(db) if "was refused before it was sent" in t]
        assert len(refused) == 1
        assert ": a BUY signal was refused before it was sent: " in refused[0]
        assert "open critical incident(s): SECURITY" in refused[0]
        for _ in range(3):
            await h.env.svc.execution.run_cycle()
        assert await _count(db, orders) == before
        assert await _count(db, broker_contract_runs) == checks
        assert not any(e.positions for e in emus.values())
