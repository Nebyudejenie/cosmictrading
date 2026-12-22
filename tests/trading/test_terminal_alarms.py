"""S141e: the alarms about the robots' own Exness terminals, through the real bridge program and
emulated MT5s. Since the move to Exness (S125) the robots' terminals store their prices under the
owner's demo's sources, so the watch by source never looked at their fast lanes: a robot's lane
could stop while its report went on, its robot open nothing, and nobody say so (S96's 40 minutes
of 2026-11-17 again)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema import incidents
from cosmic.market.jobs import check_source_freshness
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_1, BRIDGE_EXNESS_2
from tests.alarms import alarm, on_telegram, told
from tests.mt5_emulator import MT5Emulator
from tests.trading import test_robots_on_exness as both
from tests.trading.test_hfm import Hfm

pytestmark = [pytest.mark.keeps_binance_paused, pytest.mark.exness_market]

LANE = "data.fast_lane_silent:"
OFFLINE = "data.bridge_offline:exness-demo"  # the source all the Exness terminals share


async def _open(db: Database) -> set[str]:
    """The open alarms about a bridge or its lane."""
    async with db.connect() as conn:
        keys = await conn.scalars(
            select(incidents.c.dedup_key).where(incidents.c.status != "RESOLVED")
        )
        return {k for k in keys if k and k.startswith(("data.fast_lane", "data.bridge"))}


async def _pass(h: Hfm, emus: dict[str, MT5Emulator], seconds: int, silent: set[str]) -> None:
    """``seconds`` later: every terminal that runs has reported and used its lane since."""
    h.env.clock.advance(seconds=seconds)
    for e in emus.values():
        e.now_ms += seconds * 1000
    for name, e in emus.items():
        if name in silent:
            continue
        reports, rounds = e.reports, e.lane_rounds
        for _ in range(1000):
            if e.reports >= reports + 3 and e.lane_rounds >= rounds + 3:
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError(f"{name} never reported")


async def test_a_robots_own_silent_lane_is_told(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h, emus, _, _ = await both._exness_world(settings, db)
    await on_telegram(db)
    stuck: set[str] = set()
    real = both.apply_fast

    async def lane(database: Database, clock: Any, asked: Any) -> list[dict[str, Any]]:
        return [] if asked.bridge in stuck else await real(database, clock, asked)

    monkeypatch.setattr(both, "apply_fast", lane)
    async with both._terminals(h, emus, tmp_path) as (_made, silent):
        await _pass(h, emus, 1, silent)
        await check_source_freshness(h.ctx)
        assert await _open(db) == set()

        stuck.add(BRIDGE_EXNESS_1)  # Robot B's lane stops; its report goes on
        await _pass(h, emus, 45, silent)
        await check_source_freshness(h.ctx)
        assert await _open(db) == set()  # not yet a minute
        await _pass(h, emus, 30, silent)
        await check_source_freshness(h.ctx)
        assert await _open(db) == {LANE + BRIDGE_EXNESS_1}  # and nothing about Robot A's
        a = await alarm(db, LANE + BRIDGE_EXNESS_1)
        assert a is not None and (a.severity, a.category) == ("WARNING", "DATA")
        assert a.title == "Bridge exness-demo-1: the fast lane is silent"
        assert a.sent == told("WARNING")
        assert a.says["what_happened"].startswith("The bridge exness-demo-1 still sends its report")
        assert a.says["risk_now"].startswith("No robot opens a trade there")
        await check_source_freshness(h.ctx)
        again = await alarm(db, LANE + BRIDGE_EXNESS_1)
        assert again is not None and again.sent == told("WARNING")  # said once

        stuck.clear()
        await _pass(h, emus, 1, silent)
        await check_source_freshness(h.ctx)
        assert await _open(db) == set()
        a = await alarm(db, LANE + BRIDGE_EXNESS_1)
        assert a is not None and a.resolution == "the fast lane runs again"


async def test_a_terminal_switched_off_is_not_told_as_a_silent_lane(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Production, 2026-12-12 and 12-19: terminal 3 was closed and the owner was told, beside its
    terminal's own alarm, that it "still sends its report, but its fast lane" is silent: the
    robots' terminals kept the shared source fresh. Now a lane's alarm needs the bridge's own
    report, and ends when the whole bridge falls silent. All the Exness terminals silent for three
    minutes: "not reporting", told once, until one reports again."""
    h, emus, _, _ = await both._exness_world(settings, db)
    await on_telegram(db)
    stuck: set[str] = set()
    real = both.apply_fast

    async def lane(database: Database, clock: Any, asked: Any) -> list[dict[str, Any]]:
        return [] if asked.bridge in stuck else await real(database, clock, asked)

    monkeypatch.setattr(both, "apply_fast", lane)
    async with both._terminals(h, emus, tmp_path) as (_made, silent):
        await _pass(h, emus, 1, silent)
        silent.add(BRIDGE_EXNESS_2)  # closed altogether
        for _ in range(4):
            await _pass(h, emus, 70, silent)
            await check_source_freshness(h.ctx)
            assert await _open(db) == set()

        silent.clear()
        stuck.add(BRIDGE_EXNESS_2)  # back, without its lane
        await _pass(h, emus, 5, silent)
        await check_source_freshness(h.ctx)
        assert await _open(db) == {LANE + BRIDGE_EXNESS_2}
        silent.add(BRIDGE_EXNESS_2)  # and closed again
        await _pass(h, emus, 70, silent)
        await check_source_freshness(h.ctx)
        assert await _open(db) == set()
        a = await alarm(db, LANE + BRIDGE_EXNESS_2)
        assert a is not None and a.resolution == "the whole bridge is silent: its own alarm"

        silent.add(BRIDGE_EXNESS_1)  # now none of them reports
        await _pass(h, emus, 200, silent)
        for _ in range(2):
            await check_source_freshness(h.ctx)
            assert await _open(db) == {OFFLINE}
        a = await alarm(db, OFFLINE)
        assert a is not None and (a.severity, a.category) == ("WARNING", "DATA")
        assert a.title == "Bridge exness-demo not reporting"
        assert a.sent == told("WARNING")
        assert "no new order goes to that venue" in a.says["risk_now"]

        stuck.clear()
        silent.clear()
        await _pass(h, emus, 1, silent)
        await check_source_freshness(h.ctx)
        assert await _open(db) == set()
        a = await alarm(db, OFFLINE)
        assert a is not None and a.resolution == "the bridge reports again"
