"""Robot B's daily cap counts only its filled trades (S139c, the owner's choice (b) of 2026-12-07:
"unfilled, expired and requoted entries never count toward the cap; a filled trade does"). On
2026-12-07 one real trade had used all five of its approvals, the others requoted or expired at
Exness, and it was blocked from 09:03 UTC. Its daily loss limit is unchanged; every other rule's
cap still counts its approved entries."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest
from sqlalchemy import func, select

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema_execution import orders, trade_intents
from cosmic.db.schema_gold import gold_hfm_decisions
from cosmic.db.schema_trading import positions
from cosmic.gold import hfm_demo, robot_setup
from cosmic.trading import mandates
from cosmic.trading.brokers.base import BrokerAmbiguousError, SubmitRequest, SubmitResult
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_1, BRIDGE_EXNESS_2, HfmBridgeAdapter
from tests.mt5_emulator import POSITION_TYPE_BUY, MT5Emulator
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


async def _entry_orders(db: Database, m: mandates.Mandate) -> int:
    async with db.connect() as conn:
        return int(
            await conn.scalar(
                select(func.count())
                .select_from(orders)
                .join(trade_intents, trade_intents.c.id == orders.c.intent_id)
                .where(
                    orders.c.purpose == "ENTRY",
                    trade_intents.c.details["mandate_id"].astext == str(m.id),
                )
            )
            or 0
        )


async def _fill_and_take_profit(
    h: Hfm, w: World, emus: dict[str, MT5Emulator], m: mandates.Mandate
) -> None:
    """One more trade of Robot B: filled at Exness, then closed there at its target (a win, so
    no loss rule stops it), and the books caught up."""
    t1 = emus[BRIDGE_EXNESS_1]
    assert await _decide(h, w, emus) == [f"{m.id}:PROPOSED"]
    await _send(h)
    (pos,) = t1.positions.values()
    tp = D(str(pos.tp))
    if pos.type == POSITION_TYPE_BUY:
        t1.move("XAUUSD", str(tp), str(tp + D("0.30")))
    else:
        t1.move("XAUUSD", str(tp - D("0.30")), str(tp))
    assert not t1.positions  # Exness closed it at its target
    for _ in range(20):
        await _later(h, emus, 1)
        await _send(h)
        await h.env.svc.reconciler.reconcile(m.account_id, trigger="test")
        async with h.env.db.connect() as conn:
            held = await conn.scalar(
                select(func.count())
                .select_from(positions)
                .where(positions.c.account_id == m.account_id, positions.c.quantity != 0)
            )
        if not held:
            return
    raise AssertionError("the books never saw the trade closed")


async def test_robot_b_s_fifth_place_is_held_while_its_entry_may_fill_and_a_sixth_is_refused(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """Both sides of the cap of five, on one day (Qodo's review of S139c): an approved entry
    that may still fill holds a place; one never handed on for sending and past its time to
    leave frees it at once (no expiry sweep needed); a replacement fill takes it; then the next
    setup is refused for the cap, and no order leaves."""
    h, emus, adapters, w = await _exness_world(settings, db)
    t1 = emus[BRIDGE_EXNESS_1]
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        for n in range(1, 5):
            await _fill_and_take_profit(h, w, emus, m)
            assert await _used(h, m) == n
        # the fifth: approved, not yet handed on for sending; it may still fill
        assert await _decide(h, w, emus) == [f"{m.id}:PROPOSED"]
        assert await _used(h, m) == 5
        # two seconds later, still not handed on: past its time to leave (1 s), never sent
        h.env.clock.advance(seconds=2)
        assert await _used(h, m) == 4
        await _send(h)  # the execution finds it too late: nothing leaves
        order, intent, why = await _last_entry(db, m)
        assert (order, intent) == ("REJECTED", "EXECUTION_FAILED") and "too late" in (why or "")
        assert not t1.positions and await _used(h, m) == 4
        # a replacement fills and takes the fifth place
        await _fill_and_take_profit(h, w, emus, m)
        assert await _used(h, m) == 5
        sent = await _entry_orders(db, m)
        (said,) = await _decide(h, w, emus)
        assert said.startswith(f"{m.id}:") and not said.endswith(":PROPOSED")
        assert "today's 5 auto trades are used" in said
        assert await _entry_orders(db, m) == sent and not t1.positions  # nothing left


async def test_an_entry_whose_sending_is_uncertain_keeps_its_place_past_its_time(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Qodo's review of S139c: an entry handed on for sending whose answer was lost may have
    filled; it keeps its place in the cap past its time to leave, until its outcome is known."""
    h, emus, adapters, w = await _exness_world(settings, db)
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        assert await _decide(h, w, emus) == [f"{m.id}:PROPOSED"]

        async def no_answer(
            self: HfmBridgeAdapter, account: object, req: SubmitRequest
        ) -> SubmitResult:
            raise BrokerAmbiguousError("the bridge did not answer: outcome unknown")

        monkeypatch.setattr(HfmBridgeAdapter, "submit_order", no_answer)
        async with db.connect() as conn:
            intent_id = await conn.scalar(
                select(trade_intents.c.id).where(
                    trade_intents.c.details["mandate_id"].astext == str(m.id),
                    trade_intents.c.status == "APPROVED",
                )
            )
        assert intent_id is not None
        outcome = await h.env.svc.execution.execute_intent(intent_id)
        assert outcome.code == "UNKNOWN"
        order, intent, _ = await _last_entry(db, m)
        assert (order, intent) == ("UNKNOWN_ORDER_STATE", "EXECUTING")
        h.env.clock.advance(seconds=5)  # well past its time to leave
        assert await _used(h, m) == 1  # it may have filled: its place is kept


def test_an_entry_s_time_to_leave_is_read_as_the_execution_reads_it() -> None:
    at = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
    details = {"decided_at": at.isoformat(), "send_within_ms": 1000}
    assert not mandates.too_late(details, at + timedelta(milliseconds=1000))
    assert mandates.too_late(details, at + timedelta(milliseconds=1001))
    assert not mandates.too_late({}, at + timedelta(days=1))  # no time set: never too late
    assert not mandates.too_late(None, at)
    assert not mandates.too_late({"decided_at": "soon", "send_within_ms": 1000}, at)
