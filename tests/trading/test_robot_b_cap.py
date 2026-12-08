"""Robot B's daily cap counts only its filled trades (S139c, the owner's choice (b) of 2026-12-07:
"unfilled, expired and requoted entries never count toward the cap; a filled trade does"). On
2026-12-07 one real trade had used all five of its approvals, the others requoted or expired at
Exness, and it was blocked from 09:03 UTC. Its daily loss limit is unchanged; every other rule's
cap still counts its approved entries."""

from __future__ import annotations

from decimal import Decimal as D
from pathlib import Path

import pytest
from sqlalchemy import select

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema_execution import orders, trade_intents
from cosmic.db.schema_gold import gold_hfm_decisions
from cosmic.gold import hfm_demo, robot_setup
from cosmic.trading import mandates
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_1, BRIDGE_EXNESS_2
from tests.mt5_emulator import MT5Emulator
from tests.trading.test_gold_m1 import _setup
from tests.trading.test_gold_sim import World
from tests.trading.test_hfm import Hfm, paxg
from tests.trading.test_robots_on_exness import (
    _exness_world,
    _later,
    _reported,
    _start,
    _terminals,
)

pytestmark = [pytest.mark.keeps_binance_paused, pytest.mark.exness_market]
BID, ASK = "4100.10", "4100.40"  # Exness's gold in this world


async def _decide(h: Hfm, w: World, emus: dict[str, MT5Emulator]) -> list[str]:
    """A minute later, a new 1-minute setup, decided: gold ticks at Exness as a live market does,
    and the reference quote with it."""
    await _later(h, emus, 59)
    await _setup(w)
    for emu in emus.values():
        emu.move("XAUUSD", BID, ASK)
    await _later(h, emus, 1)
    await paxg(h.env.db, h.env.clock, BID, ASK)
    decided = await hfm_demo.decide(h.env.db, h.env.clock.now())
    async with h.env.db.connect() as conn:
        why = await conn.scalar(
            select(gold_hfm_decisions.c.reasons).order_by(gold_hfm_decisions.c.at.desc()).limit(1)
        )
    return [f"{d} ({(why or [''])[-1]})" if not d.endswith(":PROPOSED") else d for d in decided]


async def _send(h: Hfm) -> None:
    for _ in range(4):
        await h.env.svc.execution.run_cycle()


async def _last_entry(db: Database, m: mandates.Mandate) -> tuple[str, str, str | None]:
    """The newest entry's order status, its intent's status and why."""
    async with db.connect() as conn:
        row = (
            await conn.execute(
                select(orders.c.status, trade_intents.c.status, trade_intents.c.status_reason)
                .join(trade_intents, trade_intents.c.id == orders.c.intent_id)
                .where(
                    orders.c.purpose == "ENTRY",
                    trade_intents.c.details["mandate_id"].astext == str(m.id),
                )
                .order_by(orders.c.created_at.desc())
                .limit(1)
            )
        ).one()
    return row[0], row[1], row[2]


async def _used(h: Hfm, m: mandates.Mandate) -> int:
    async with h.env.db.connect() as conn:
        return (await mandates.usage(conn, m, h.env.clock.now())).trades_today


async def test_unfilled_expired_and_requoted_entries_never_count_toward_robot_b_s_cap(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    h, emus, adapters, w = await _exness_world(settings, db)
    t1, t2 = emus[BRIDGE_EXNESS_1], emus[BRIDGE_EXNESS_2]
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        assert m.strategy_key in mandates.CAP_COUNTS_FILLS
        assert (m.max_trades_per_day, m.daily_loss_limit) == (5, D(30))  # both unchanged
        outcomes: list[str] = []
        # Requoted, five times: Exness's price moves past the order's deviation as it arrives.
        for _ in range(5):
            t1.moved = D("1")
            assert await _decide(h, w, emus) == [f"{m.id}:PROPOSED"]
            await _send(h)
            t1.moved = D(0)
            t1.move("XAUUSD", BID, ASK)  # back where it was
            await _reported(t1)
            order, intent, why = await _last_entry(db, m)
            assert (order, intent) == ("REJECTED", "EXECUTION_FAILED") and "10004" in (why or "")
            outcomes.append("requoted")
            assert await _used(h, m) == 0
        # Expired: the price leaves the entry's allowance before it is sent; never chased.
        assert await _decide(h, w, emus) == [f"{m.id}:PROPOSED"]
        t1.move("XAUUSD", "4100.50", "4100.80")
        await _reported(t1)
        await _send(h)
        t1.move("XAUUSD", BID, ASK)
        await _reported(t1)
        order, intent, _ = await _last_entry(db, m)
        assert order in ("EXPIRED", "REJECTED") and intent == "EXECUTION_FAILED"
        outcomes.append("expired")
        assert await _used(h, m) == 0
        # Not filled: the terminal refuses it (Algo Trading switched off there as it is sent).
        assert await _decide(h, w, emus) == [f"{m.id}:PROPOSED"]
        t1.algo_trading = False
        await _send(h)
        t1.algo_trading = True
        order, intent, _ = await _last_entry(db, m)
        assert (order, intent) == ("REJECTED", "EXECUTION_FAILED")
        outcomes.append("refused")
        assert await _used(h, m) == 0
        assert not t1.positions and len(outcomes) == 7  # seven entries, more than its cap of 5
        # Before S139c the cap counted approvals: all seven were approved today.
        # The eighth setup still trades, and its fill is the first to count.
        assert await _decide(h, w, emus) == [f"{m.id}:PROPOSED"]
        await _send(h)
        (pos,) = t1.positions.values()
        assert pos.volume == D("0.01")
        order, intent, _ = await _last_entry(db, m)
        assert order == "FILLED"
        assert await _used(h, m) == 1
        assert not t2.positions  # Robot A's terminal is never touched


def test_only_robot_b_s_rule_counts_fills() -> None:
    """Every other rule's cap still counts its approved entries (the owner chose for Robot B)."""
    assert frozenset({mandates.GOLD_M1}) == mandates.CAP_COUNTS_FILLS
