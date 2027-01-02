"""Robot B's day of trades counts only its filled trades (S139c, the owner's choice (b) of
2026-12-07: "unfilled, expired and requoted entries never count toward the cap; a filled trade
does"). On 2026-12-07 one real trade had used all five of its approvals, the others requoted or
expired at Exness, and it was blocked from 09:03 UTC. Since 2026-12-14 Robot B has no daily cap
at all (the owner's decision): the count is still kept and shown, and its sixth trade of a day
goes like the first. Its daily loss limit is unchanged; every other rule's cap still counts its
approved entries."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema_execution import orders, trade_intents
from cosmic.db.schema_gold import gold_hfm_decisions
from cosmic.db.schema_trading import bridge_state, positions
from cosmic.gold import hfm_demo, robot_setup
from cosmic.trading import mandates
from cosmic.trading.brokers.base import BrokerAmbiguousError, SubmitRequest, SubmitResult
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_1, BRIDGE_EXNESS_2, HfmBridgeAdapter
from cosmic.trading.policy import active_policy, change_policy
from cosmic.web.app import create_app
from tests.helpers import client_for, full_login, principal_for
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
        # the cap term as granted (no cap is read for Robot B), its day its rule's 30 USD
        assert (m.max_trades_per_day, m.daily_loss_limit) == (5, D(30))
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
    """Every other rule's cap still counts its approved entries (the owner chose for Robot B).
    GC-1: Robot B's rules are two now, and its Gold's Clock may take a few tries for its one."""
    assert frozenset({mandates.GOLD_M1, mandates.GOLD_CLOCK}) == mandates.CAP_COUNTS_FILLS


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


async def test_robot_b_s_fifth_place_is_held_while_its_entry_may_fill_and_a_sixth_is_taken(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """The day's count (Qodo's review of S139c): an approved entry that may still fill counts;
    one never handed on for sending and past its time to leave frees its place at once (no expiry
    sweep needed); a replacement fill takes it. Then, with no daily cap (the owner's decision of
    2026-12-14), the sixth trade of the day is taken like the first."""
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
        # no daily cap for Robot B (the owner, 2026-12-14): its sixth trade of the day is taken
        await _fill_and_take_profit(h, w, emus, m)
        assert await _used(h, m) == 6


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


async def _streak_lock(h: Hfm, settings: Settings, losses: int) -> None:
    """The risk policy's lock: no new trade on an account after this many losses in a row (R08)."""
    async with h.env.db.transaction() as conn:
        version, policy = await active_policy(conn)
        await change_policy(
            conn,
            principal=principal_for(h.env.owner, h.env.clock),
            new_params=policy.model_dump() | {"max_loss_streak": losses},
            reason="another lock, for the test",
            now=h.env.clock.now(),
            settings=settings,
            expected_version=version,
        )


async def test_each_robot_s_card_shows_its_own_day(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """The owner's decisions of 2026-12-14, on each robot's card: its daily loss limit (Robot A
    100 USD, on its section of the gold page; Robot B 30 USD, on its card on the dashboard), no
    daily trade cap, and that losses in a row never stop it."""
    h, emus, adapters, _w = await _exness_world(settings, db)
    async with _terminals(h, emus, tmp_path):
        a = await _start(h, robot_setup.ROBOT_A, adapters[BRIDGE_EXNESS_2], settings)
        b = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        assert (a.day_limit, b.day_limit) == (D(100), D(30))
        app = create_app(settings, db=db, clock=h.env.clock)
        async with client_for(app) as c:
            await full_login(c, h.env.owner, h.env.clock)
            home = (await c.get("/")).text
            gold = (await c.get("/gold/sim")).text
            await _streak_lock(h, settings, 7)
            locked_at_7 = [(await c.get(p)).text for p in ("/", "/gold/sim")]
    # S141k (Qodo's review of PR #10): the account's lock is the risk policy's number, not a word
    assert all("(the account stops after 7 in a row)" in page for page in locked_at_7)
    assert not any("after 10 in a row" in page for page in locked_at_7)
    assert (
        "loss limit 30.00" in home
        and (
            "no daily trade cap; no new trade for the rest of the day after 30.00 USD lost, again "
            "from 00:00 UTC; losses in a row never stop it (the account stops after 10 in a row)"
        )
        in home
    )
    assert (
        '<span class="k">A day may lose</span><span class="v">100.00</span><span class="s">then '
        "no new trade until 00:00 UTC; no daily trade cap; losses in a row never stop it (the "
        "account stops after 10 in a row)</span>"
    ) in gold


@pytest.mark.parametrize(
    "spec",
    [robot_setup.ROBOT_A, robot_setup.ROBOT_B, robot_setup.ROBOT_C, robot_setup.ROBOT_D],
    ids=["A", "B", "C", "D"],
)
async def test_a_robot_never_sets_itself_up_on_a_real_account(
    settings: Settings, db: Database, spec: robot_setup.Spec
) -> None:
    """The owner's requirement of 2026-12-14 for the switch to real (Directive v3 Addendum A, not
    built yet): each robot's daily loss limit and stop for good are shown in USD and as % of the
    real account's balance, and the owner confirms them or types new USD values before the switch
    completes. Until that switch exists, a robot's own limits (Robot A's 100 USD a day would be a
    whole 100 USD account) never reach a real account. Two locks: its bridge, bound to the
    robot's own demo, reports nothing from any other account
    (``test_a_terminal_signed_in_to_another_account_reports_nothing_and_trades_nothing``); and,
    were a fresh report of a REAL account to arrive anyway, the robot's setup refuses it and no
    run starts (this test)."""
    h, _emus, adapters, _w = await _exness_world(settings, db)
    bridge = spec.bridge
    real = {"trade_mode": "REAL", "currency": "USD", "fingerprint": "a-real-account"}
    async with h.env.db.transaction() as conn:
        await conn.execute(
            pg_insert(bridge_state)
            .values(bridge=bridge, received_at=h.env.clock.now(), snapshot={"account": real})
            .on_conflict_do_update(
                index_elements=[bridge_state.c.bridge],
                set_={"received_at": h.env.clock.now(), "snapshot": {"account": real}},
            )
        )
        p = principal_for(h.env.owner, h.env.clock)
        if spec.profile is None:
            await robot_setup.arm(conn, principal=p, now=h.env.clock.now(), spec=spec)
    done = await robot_setup.tick(h.env.db, h.env.clock, settings, adapters.get(bridge), spec)
    async with h.env.db.connect() as conn:
        setup = await robot_setup.status(conn, h.env.clock.now(), spec)
        running = await robot_setup.running(conn, h.env.clock.now(), spec)
    assert done != "started" and running == [] and setup.stage != "RUNNING"
    assert "is not signed in to a demo account in US dollars" in setup.text
