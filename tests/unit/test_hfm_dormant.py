"""S139, the owner's "EXNESS ONLY" of 2026-12-06: HFM's code is kept, dormant behind one switch
(``exness_only.HFM``), off as the product ships. Its tests run it switched on (``tests/conftest.py``);
these test the switch itself."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from cosmic.core import exness_only
from cosmic.core.clock import FrozenClock
from cosmic.gold import daily
from cosmic.gold import jobs as gold_jobs
from cosmic.trading.brokers import mt5_bridge
from cosmic.worker.context import WorkerContext
from cosmic.worker.registry import Registry

pytestmark = pytest.mark.hfm_dormant


def test_the_switch_ships_off() -> None:
    source = Path(exness_only.__file__).read_text()
    assert re.search(r"^HFM = False$", source, re.MULTILINE)
    assert not exness_only.hfm()


def test_names_of_hfm_are_out_of_sight_only_while_it_is_dormant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in (
        "hfm-sim",
        "rehearsal-hfm-cent-100",
        "hfm-demo-2",
        "CFD:XAU/USD@HFM",
        "CFD:XAU/USD@HFM_CENT",
        "HFM_CENT",
        "hfm_mt5_bridge",
    ):
        assert exness_only.hidden(name), name
    for name in (
        "exness-demo-1",
        "CFD:XAU/USD@EXNESS",
        "EXNESS",
        "paper-main",
        "hfm-real",  # terminal 3's bridge: the owner's real Exness account, read-only
        "",
        None,
    ):
        assert not exness_only.hidden(name), name
    monkeypatch.setattr(exness_only, "HFM", True)
    assert not exness_only.hidden("hfm-sim")


def test_the_worker_serves_no_hfm_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    served = {b.name for b in mt5_bridge.served()}
    # S151a: terminals 4 and 5 (Robots C and D) are Exness demos too; none of them says "hfm"
    assert served == {
        "exness-demo",
        "exness-demo-1",
        "exness-demo-2",
        "exness-demo-4",
        "exness-demo-5",
    }
    for b in mt5_bridge.served():
        assert "hfm" not in b.name and "hfm" not in b.adapter, b
        assert not exness_only.hidden(b.name) and not exness_only.hidden(b.adapter), b
    assert not mt5_bridge.shown(mt5_bridge.BRIDGE) and not mt5_bridge.shown(mt5_bridge.BRIDGE_2)
    # terminal 3's bridge holds the owner's real Exness account (read-only): shown, by its label
    assert mt5_bridge.shown(mt5_bridge.BRIDGE_REAL)
    assert mt5_bridge.label(mt5_bridge.BRIDGE_REAL) == "Terminal 3 · real · read-only"
    monkeypatch.setattr(exness_only, "HFM", True)
    assert {b.name for b in mt5_bridge.served()} == set(mt5_bridge.BRIDGES)


async def test_no_hfm_job_is_scheduled_and_the_daily_hfm_robot_never_decides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FrozenClock(datetime(2026, 12, 7, tzinfo=UTC))
    ctx = WorkerContext(settings=None, db=None, clock=clock, worker_id="t")  # type: ignore[arg-type]
    registry = Registry()
    gold_jobs.register(registry, ctx)
    on = {p.kind for p in registry.periodic if p.enabled(ctx)}
    assert "gold.candle_history" in on  # Exness's candles, under a name of their own
    assert not [k for k in on if "hfm" in k.lower()]
    assert "gold.hfm_history" in registry.handlers  # a run queued under its old name still runs

    asked: list[datetime] = []

    async def decide(_db: object, now: datetime) -> list[str]:
        asked.append(now)
        return []

    async def nothing(*_: object, **__: object) -> list[str]:
        return []

    from cosmic.gold import predictions, sim, trend_sim

    monkeypatch.setattr(daily, "decide", decide)
    for module, name in (
        (sim, "watch"),
        (sim, "decide"),
        (predictions, "tick"),
        (trend_sim, "decide"),
        (gold_jobs, "hfm_now"),
        (gold_jobs, "test_now"),
        (gold_jobs, "watch_candles"),
        (gold_jobs, "_newest"),
    ):
        monkeypatch.setattr(module, name, nothing)
    await registry.handlers["gold.sim_tick"](ctx, {})
    assert asked == []  # the daily robot on the second HFM demo: dormant
    monkeypatch.setattr(exness_only, "HFM", True)
    await registry.handlers["gold.sim_tick"](ctx, {})
    assert asked
