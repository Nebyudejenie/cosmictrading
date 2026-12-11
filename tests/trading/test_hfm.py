"""HFM end to end (ADR-028): bridge code on the MT5 emulator, the sync, the HFM adapter, the
execution engine and reconciliation — contract check, account opening, buy, stop on the
position, owner exit, stop-out with swap."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import bridge.cosmic_mt5_bridge as bridge_program
import pytest
from bridge.cosmic_mt5_bridge import VERSION as BRIDGE_VERSION
from bridge.cosmic_mt5_bridge import Bridge, Config, Journal
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from cosmic.audit.service import Actor
from cosmic.core.clock import FrozenClock
from cosmic.core.config import Settings
from cosmic.core.ids import uuid7
from cosmic.db.engine import Database
from cosmic.db.schema import incidents, notifications, users
from cosmic.db.schema_execution import fills, orders
from cosmic.db.schema_market import fetch_runs, instruments, quotes, sources
from cosmic.db.schema_trading import bridge_commands, bridge_fast, bridge_state, positions
from cosmic.market import data as md
from cosmic.market.jobs import check_source_freshness
from cosmic.notify.telegram.format import proposal_summary
from cosmic.reporting.daily import daily_report, health_lines
from cosmic.sources.ingest import ensure_registry
from cosmic.trading import authority, ledger
from cosmic.trading.accounts import get_account
from cosmic.trading.bridge_fast import FAST_VERSION, BridgeFast, apply_fast
from cosmic.trading.bridge_sync import BridgeSync, apply_sync
from cosmic.trading.brokers.base import BrokerUnavailableError
from cosmic.trading.brokers.hfm_check import CONTRACT_VERSION, run_contract
from cosmic.trading.brokers.mt5_bridge import ADAPTER, HfmBridgeAdapter, hfm_symbols
from cosmic.trading.exits import propose_close
from cosmic.trading.jobs import open_sandbox
from cosmic.trading.modes import Mode
from cosmic.trading.policy import active_policy, change_policy, ensure_default_policy
from cosmic.trading.proposals import latest_packet
from cosmic.trading.sandbox import record_contract_run
from cosmic.trading.services import TradingServices
from cosmic.worker.context import WorkerContext
from tests.helpers import make_user, principal_for
from tests.mt5_emulator import MT5Emulator
from tests.trading_env import CAPTURE, Env

XAU = "CFD:XAU/USD@HFM"


@dataclass
class Hfm:
    env: Env
    emu: MT5Emulator
    adapter: HfmBridgeAdapter
    ctx: WorkerContext

    async def book(self, book: str, asset: str) -> D:
        async with self.env.db.connect() as conn:
            return await ledger.book_balance(conn, self.env.account_id, book, asset)

    async def reconcile(self) -> tuple[str, ...]:
        return (
            await self.env.svc.reconciler.reconcile(self.env.account_id, trigger="t")
        ).mismatches


async def paxg(db: Database, clock: FrozenClock, bid: str, ask: str) -> None:
    """A fresh PAXG/USDT quote: the reference that checks HFM's gold price."""
    await a_quote(db, clock, "SPOT:PAXG/USDT@BINANCE", "binance_public", bid, ask)


async def a_quote(
    db: Database, clock: FrozenClock, key: str, source: str, bid: str, ask: str
) -> None:
    now = clock.now()
    async with db.transaction() as conn:
        inst = await conn.scalar(select(instruments.c.id).where(instruments.c.canonical_key == key))
        src = await conn.scalar(select(sources.c.id).where(sources.c.key == source))
        run = uuid7()
        await conn.execute(
            fetch_runs.insert().values(
                id=run, source_id=src, kind="t", started_at=now, finished_at=now, status="SUCCESS"
            )
        )
        await conn.execute(
            pg_insert(quotes)
            .values(
                id=uuid7(),
                instrument_id=inst,
                source_id=src,
                bid=D(bid),
                ask=D(ask),
                last=D(bid),
                source_ts=now,
                ingested_at=now,
                fetch_run_id=run,
            )
            .on_conflict_do_nothing()  # the bridge may have stored one in the same second
        )


@contextlib.asynccontextmanager
async def bridge_running(
    db: Database, clock: FrozenClock, emu: MT5Emulator, tmp: Path
) -> AsyncIterator[Bridge]:
    """The Windows bridge's two loops, in process, every 20 ms: the report (snapshot → sync →
    run commands) and, from bridge 8, the fast lane (prices up, orders down and run at once:
    the bridge program's own ``fast_request`` and ``fast_answer``)."""
    cfg = Config("https://x.invalid", "hfm-demo", "terminal64.exe", ("XAUUSD", "#BTCUSD"), "t")
    bridge = Bridge(
        emu, cfg, lambda p: {}, Journal(tmp / "journal.jsonl"), clock=lambda: clock.now()
    )

    async def loop() -> None:
        while True:
            payload = bridge.snapshot()
            payload["results"] = bridge.journal.waiting()
            sync = BridgeSync.model_validate(json.loads(json.dumps(payload)))
            commands = await apply_sync(db, clock, sync)
            bridge.journal.delivered(payload["results"])
            for c in commands:
                bridge.journal.record(bridge.run_command(c))
            emu.reports += 1
            await asyncio.sleep(0.02)

    async def fast() -> None:
        bridge.fast_offer = {"hold_ms": 0}  # as the server's answer to a report offers it
        while True:
            if int(bridge_program.VERSION) >= FAST_VERSION:  # a test may run an older bridge
                payload = bridge.fast_request()
                started = time.monotonic()
                asked = BridgeFast.model_validate(json.loads(json.dumps(payload)))
                commands = await apply_fast(db, clock, asked)
                bridge.fast_answer(payload, {"commands": commands}, started, time.monotonic())
            emu.lane_rounds += 1
            await asyncio.sleep(0.02)

    task = asyncio.gather(loop(), fast())
    try:
        lanes = [bridge_state]  # until the first report has arrived, as it has in real use
        if int(bridge_program.VERSION) >= FAST_VERSION:
            lanes.append(bridge_fast)  # and the fast lane's first prices
        for _ in range(1000):
            async with db.connect() as conn:
                up = [(await conn.execute(select(t.c.bridge))).first() is not None for t in lanes]
            if all(up):
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("the bridge never reported")
        yield bridge
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def next_report(emu: MT5Emulator, rounds: int = 2) -> None:
    """Until the server holds a report, and the fast lane's prices, read from MT5 after now.
    Two rounds of each: the one in progress may have read MT5 before. Counted, not timed: a
    fixed wait was outlasted on a busy machine (the full check of 2026-11-13: one test waited
    0.3 s and read the report from before)."""
    report, lane = emu.reports + rounds, emu.lane_rounds + rounds
    for _ in range(6000):
        if emu.reports >= report and emu.lane_rounds >= lane:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the bridge did not report again (is it running here?)")


async def build(settings: Settings, db: Database, emu: MT5Emulator) -> Hfm:
    clock = FrozenClock(CAPTURE)
    emu.now_ms = int(CAPTURE.timestamp() * 1000)
    async with db.transaction() as conn:
        await ensure_registry(conn, clock.now())
        await ensure_default_policy(conn, clock.now())
    owner = await make_user(db, clock)
    adapter = HfmBridgeAdapter(
        db, clock, hfm_symbols(), wait=timedelta(seconds=10), poll_seconds=0.02, slow_wait=0.2
    )
    svc = TradingServices.build(db, clock, settings, hfm=adapter)
    ctx = WorkerContext(settings=settings, db=db, clock=clock, worker_id="test")
    ctx.services["trading"] = svc
    p = principal_for(owner, clock)
    async with db.transaction() as conn:
        await authority.change_mode(
            conn,
            principal=p,
            target=Mode.PAPER_TRADING,
            reason="HFM demo for tests",
            now=clock.now(),
            settings=settings,
        )
        _, policy = await active_policy(conn)
        params = policy.model_dump()
        params.update(
            allowed_instruments=(XAU,),
            allowed_venues=("HFM",),
            allowed_quote_currencies=("USD",),
            max_order_notional=D(10_000),
            max_position_notional=D(20_000),
            max_gross_exposure=D(40_000),
        )
        await change_policy(
            conn,
            principal=p,
            new_params=params,
            reason="allow HFM gold for tests",
            now=clock.now(),
            settings=settings,
        )
    await paxg(db, clock, "4100.10", "4100.40")
    env = Env(settings, db, clock, svc, owner, uuid7())
    return Hfm(env, emu, adapter, ctx)


async def open_account(h: Hfm, capital: str = "20000") -> None:
    steps = await run_contract(h.adapter)
    assert [s.name for s in steps if not s.passed] == [], steps
    assert "the resting order carries its stop-loss" in [s.name for s in steps]
    async with h.env.db.transaction() as conn:
        await record_contract_run(
            conn,
            steps=steps,
            key_fingerprint=await h.adapter.account_fingerprint(),
            code_version=CONTRACT_VERSION,
            started_at=h.env.clock.now(),
            finished_at=h.env.clock.now(),
            actor=Actor.system("test"),
            adapter=ADAPTER,
        )
    account_id = await open_sandbox(
        h.ctx,
        {
            "alias": "hfm-demo",
            "managed_capital": capital,
            "user_id": str(h.env.owner.user_id),
            "adapter": ADAPTER,
        },
    )
    assert account_id is not None
    h.env.account_id = account_id


async def propose_gold(h: Hfm) -> Any:
    r = await h.env.propose(
        account_alias="hfm-demo",
        instrument_key=XAU,
        quantity=D("1"),
        limit_price=D("4101.00"),
        price_band_low=D("4090.00"),
        price_band_high=D("4110.00"),
        management_plan={"stop_loss": {"stop_price": D("4000.00"), "limit_price": D("3990.00")}},
        entry_conditions="Buy 1 oz at or below 4,101.",
    )
    assert r.status == "PROPOSED", r.problems
    await h.env.approve(r.intent_id)
    return r


async def buy_gold(h: Hfm) -> Any:
    r = await propose_gold(h)
    for _ in range(3):  # entry sent and filled; fill imported; stop recorded on the position
        await h.env.svc.execution.run_cycle()
    return r


async def test_contract_check_and_opening(settings: Settings, db: Database, tmp_path: Path) -> None:
    emu = MT5Emulator(server_offset_ms=3 * 3_600_000)  # HFM's clock: UTC+3
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        async with db.connect() as conn:
            acct = await get_account(conn, account_id=h.env.account_id)
        assert (acct.kind, acct.venue_key, acct.broker_adapter) == ("SANDBOX", "HFM", ADAPTER)
        assert acct.reconciliation_status == "OK"
        assert await h.book("CASH", "USD") == D("20000")
        assert await h.book("UNMANAGED", "USD") == D("80000")
        assert not emu.orders  # the check's resting order was cancelled
        async with db.connect() as conn:
            cancels = await conn.scalar(
                select(func.count())
                .select_from(bridge_commands)
                .where(bridge_commands.c.kind == "CANCEL")
            )
        assert cancels == 1  # once confirmed, the clean-up does not cancel again
        async with db.connect() as conn:
            report = await daily_report(conn, h.env.clock.now())
        # The system's 20,000 and HFM's 100,000, said together (S64).
        assert "at the venue 100,000.00 in all, of which 80,000.00 is yours" in report


async def test_buy_stop_and_exit_through_the_bridge(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        entry = await buy_gold(h)
        async with db.connect() as conn:
            packet = (await latest_packet(conn, entry.intent_id)).packet
            rows = {
                o.purpose: o
                for o in await conn.execute(
                    select(orders).where(orders.c.intent_id == entry.intent_id)
                )
            }
            held = await conn.scalar(
                select(positions.c.quantity).where(positions.c.account_id == h.env.account_id)
            )
        # What the owner approved describes HFM as it is: a demo account, a CFD in the broker's
        # hours with an overnight swap, and a broker stop that fills at the market price.
        assert packet["account"]["environment"] == "DEMO"
        assert packet["plain_language"]["account"] == (
            "hfm-demo (DEMO — MetaTrader 5 demo account, virtual funds)"
        )
        assert packet["instrument"]["asset_class"] == "CFD"
        assert "weekends" in packet["instrument"]["session"]
        assert "long -78.56, short 0.0 per lot" in packet["costs"]["funding_borrow"]
        assert packet["management_plan"]["stop_loss"]["type"].startswith("broker stop-loss")
        assert "gap" in packet["risk"]["assumptions"]
        assert rows["ENTRY"].status == "FILLED" and rows["ENTRY"].is_simulated
        assert held == D("1")
        (pos,) = emu.positions.values()
        assert pos.sl == D("4000.00") and rows["STOP_LOSS"].status in ("ACKNOWLEDGED", "SUBMITTED")
        deal = next(r for r in emu.sent if r["action"] == emu.TRADE_ACTION_DEAL)
        assert deal["sl"] == 4000.0  # the stop travelled with the buy itself
        assert "HFM holds it" in packet["management_plan"]["atomic_bracket"]
        assert packet["strategy"]["name"] == "manual proposal by the operator"
        card = proposal_summary(entry.trade_code, packet, "PROPOSED")
        assert "Stop-loss: 4000 · take-profit: none" in card  # packets keep canonical decimals
        assert "% of equity)" in card and "Risk checks: " in card
        assert await h.book("CASH", "USD") == D("20000") - D("4100.30") - D("0.03")
        assert await h.reconcile() == ()
        # The owner closes it: the long is sold by its position (IOC) with its stop still on;
        # MT5 removes the stop with the position, so there is never a moment without one.
        sent_before = len(emu.sent)
        async with db.transaction() as conn:
            acct = await get_account(conn, account_id=h.env.account_id)
            inst = await md.instrument_by_key(conn, XAU)
            exit_ = await propose_close(
                conn,
                account=acct,
                inst=inst,
                reason="close the test position",
                actor=Actor.user(h.env.owner.user_id),
                now=h.env.clock.now(),
            )
        assert exit_.status == "PROPOSED", exit_.problems
        await h.env.approve(exit_.intent_id)
        for _ in range(4):
            await h.env.svc.execution.run_cycle()
        assert not emu.positions and all(
            s.get("type") != emu.ORDER_TYPE_SELL or "position" in s for s in emu.sent
        )
        async with db.connect() as conn:
            held = await conn.scalar(
                select(positions.c.quantity).where(positions.c.account_id == h.env.account_id)
            )
        assert held == 0
        assert await h.reconcile() == ()  # cash and holdings match the broker exactly
        after = emu.sent[sent_before:]
        assert [r["action"] for r in after] == [emu.TRADE_ACTION_DEAL]  # no stop cleared first
        async with db.connect() as conn:
            cancels = await conn.scalar(
                select(func.count())
                .select_from(bridge_commands)
                .where(bridge_commands.c.kind == "CANCEL")
            )
            stop = await conn.scalar(
                select(orders.c.status).where(
                    orders.c.intent_id == entry.intent_id, orders.c.purpose == "STOP_LOSS"
                )
            )
            alarms = await conn.scalar(
                select(func.count())
                .select_from(incidents)
                .where(incidents.c.dedup_key.like("trading.protection_ended_at_venue:%"))
            )
        # The stop ended with its position, by our exit: recorded, not an alarm.
        assert (cancels, stop, alarms) == (1, "CANCELLED", 0)  # 1: the opening check's own


async def test_a_take_profit_on_hfm_sells_with_the_stop_still_on(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plan's target reached: on HFM the sell closes the position with its stop-loss on
    (S63); before, the stop was cleared first and the position briefly had none. Bridge 6: the
    robot watches the target itself (bridge 7 leaves it to HFM: S83's test)."""
    monkeypatch.setattr("bridge.cosmic_mt5_bridge.VERSION", "6")
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        r = await h.env.propose(
            account_alias="hfm-demo",
            instrument_key=XAU,
            quantity=D("1"),
            limit_price=D("4101.00"),
            price_band_low=D("4090.00"),
            price_band_high=D("4110.00"),
            management_plan={
                "stop_loss": {"stop_price": D("4000.00"), "limit_price": D("3990.00")},
                "take_profit_price": D("4150.00"),
            },
            entry_conditions="Buy 1 oz at or below 4,101.",
        )
        assert r.status == "PROPOSED", r.problems
        await h.env.approve(r.intent_id)
        for _ in range(3):
            await h.env.svc.execution.run_cycle()
        (pos,) = emu.positions.values()
        assert pos.sl == D("4000.00")
        sent_before = len(emu.sent)
        emu.move("XAUUSD", "4151.00", "4151.30")  # the target is reached
        h.env.clock.advance(seconds=2)
        emu.now_ms += 2_000
        await a_quote(db, h.env.clock, XAU, "hfm_mt5_bridge", "4151.00", "4151.30")
        for _ in range(4):
            await h.env.svc.execution.run_cycle()
        assert not emu.positions
        after = emu.sent[sent_before:]
        assert [x["action"] for x in after] == [emu.TRADE_ACTION_DEAL]  # no stop cleared first
        async with db.connect() as conn:
            rows = {
                o.purpose: o.status
                for o in await conn.execute(select(orders).where(orders.c.intent_id == r.intent_id))
            }
            alarms = await conn.scalar(
                select(func.count())
                .select_from(incidents)
                .where(incidents.c.dedup_key.like("trading.protection_ended_at_venue:%"))
            )
        assert (rows["TAKE_PROFIT"], rows["STOP_LOSS"], alarms) == ("FILLED", "CANCELLED", 0)
        assert await h.reconcile() == ()


async def test_a_stop_out_with_swap_is_booked_and_reconciled(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        entry = await buy_gold(h)
        emu.rollover("XAUUSD", "-78.56")  # one night of swap on 0.01 lot
        emu.move("XAUUSD", "3999.00", "3999.30")  # the stop on the position is touched
        for _ in range(3):
            await h.env.svc.execution.run_cycle()
        async with db.connect() as conn:
            stop = (
                await conn.execute(
                    select(orders).where(
                        orders.c.intent_id == entry.intent_id, orders.c.purpose == "STOP_LOSS"
                    )
                )
            ).one()
            sold = (await conn.execute(select(fills).where(fills.c.order_id == stop.id))).one()
        assert stop.status == "FILLED" and sold.quantity == D("1")
        assert sold.fee == D("0.03") + D("0.7856")  # commission and the night's swap
        assert await h.reconcile() == ()


@pytest.mark.parametrize("mode", ["REAL"])
async def test_a_real_account_is_never_traded(
    settings: Settings, db: Database, tmp_path: Path, mode: str
) -> None:
    from tests.mt5_emulator import ACCOUNT_TRADE_MODE_REAL

    emu = MT5Emulator(trade_mode=ACCOUNT_TRADE_MODE_REAL)
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        steps = await run_contract(h.adapter)
    assert steps and not steps[-1].passed and not emu.sent


async def test_an_account_in_cents_is_never_traded_or_reconciled(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """A Cent account keeps its money in US cents (USC), which would be read as dollars: until
    it is handled, nothing is sent and its balances are not read (S55, fail closed)."""
    emu = MT5Emulator(currency="USC")
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        steps = await run_contract(h.adapter)
        with pytest.raises(BrokerUnavailableError, match="money is in USC"):
            await h.adapter.get_balances(uuid.uuid4())
    assert steps and not steps[-1].passed and not emu.sent


async def test_the_check_never_leaves_its_order_resting(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    from cosmic.trading.brokers.base import BrokerUnavailableError

    emu = MT5Emulator()
    h = await build(settings, db, emu)

    async def broken(*_a: object, **_k: object) -> list[object]:
        raise BrokerUnavailableError("listing failed (test)")

    h.adapter.list_open_orders = broken  # type: ignore[method-assign]
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        steps = await run_contract(h.adapter)
    assert not steps[-1].passed and not emu.orders  # failed, and the order was removed


async def test_the_entry_is_protected_before_its_stop_order_exists(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """HFM holds the stop from the fill. If it closes the position before the protection step
    has recorded the stop order, that order is booked as filled and the books stay exact."""
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        entry = await propose_gold(h)
        # Only the entry is sent: filled at HFM with its stop, before any stop order exists.
        await h.env.svc.execution.execute_intent(entry.intent_id)
        (pos,) = emu.positions.values()
        assert pos.sl == D("4000.00")
        async with db.connect() as conn:
            purposes = [
                o.purpose
                for o in await conn.execute(
                    select(orders).where(orders.c.intent_id == entry.intent_id)
                )
            ]
        assert purposes == ["ENTRY"]
        assert await h.reconcile() == ()  # the entry's own stop is not an unknown order
        emu.move("XAUUSD", "3999.00", "3999.30")  # HFM's stop closes the position
        for _ in range(4):
            await h.env.svc.execution.run_cycle()
        async with db.connect() as conn:
            stop = (
                await conn.execute(
                    select(orders).where(
                        orders.c.intent_id == entry.intent_id, orders.c.purpose == "STOP_LOSS"
                    )
                )
            ).one()
            sold = (await conn.execute(select(fills).where(fills.c.order_id == stop.id))).one()
            held = await conn.scalar(
                select(positions.c.quantity).where(positions.c.account_id == h.env.account_id)
            )
        assert stop.status == "FILLED" and sold.quantity == D("1") and sold.price == D("3999.00")
        assert held == 0 and not emu.positions
        assert await h.reconcile() == ()


async def test_an_old_bridge_is_refused_an_entry_with_a_stop(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bridge that cannot send the stop with the buy gets no entry at all: nothing is sent."""
    import bridge.cosmic_mt5_bridge as program

    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        monkeypatch.setattr(program, "VERSION", "1")
        for _ in range(1000):  # until the old version's report has arrived (up to 20 s)
            async with db.connect() as conn:
                snap = await conn.scalar(select(bridge_state.c.snapshot))
            if snap["version"] == "1":
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("the old bridge version never reported")
        sent = len(emu.sent)
        entry = await propose_gold(h)
        await h.env.svc.execution.run_cycle()
        async with db.connect() as conn:
            row = (
                await conn.execute(
                    select(orders).where(
                        orders.c.intent_id == entry.intent_id, orders.c.purpose == "ENTRY"
                    )
                )
            ).one()
        assert row.status == "REJECTED"
        assert len(emu.sent) == sent and not emu.positions  # nothing reached MT5


async def _open_incidents(db: Database) -> dict[str, str]:
    """Open incidents about HFM (other feeds never fetch in these tests)."""
    async with db.connect() as conn:
        rows = await conn.execute(
            select(incidents.c.dedup_key, incidents.c.severity).where(
                incidents.c.status != "RESOLVED"
            )
        )
        return {r.dedup_key: r.severity for r in rows if "hfm" in r.dedup_key}


async def test_a_silent_fast_lane_beside_a_reporting_bridge_is_said(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S96. On 2026-11-17 the bridge's lanes stopped at 05:19 UTC and its report only at
    05:59: for 40 minutes the robot could open nothing and nothing said so. Now the bridge
    that still reports but whose lane is silent for a minute is an incident, and it ends when
    the lane runs again."""
    import sys

    harness = sys.modules[__name__]
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        await check_source_freshness(h.ctx)
        assert "data.fast_lane_silent:hfm-demo" not in await _open_incidents(db)
        real = harness.apply_fast

        async def lane_stuck(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            return []  # the lane's requests reach the server no more

        monkeypatch.setattr(harness, "apply_fast", lane_stuck)
        h.env.clock.advance(seconds=30)
        emu.now_ms += 30_000
        await next_report(emu)
        await check_source_freshness(h.ctx)
        assert "data.fast_lane_silent:hfm-demo" not in await _open_incidents(db)  # not yet
        h.env.clock.advance(seconds=45)
        emu.now_ms += 45_000
        await next_report(emu)  # the report arrives as always
        await check_source_freshness(h.ctx)
        assert await _open_incidents(db) == {"data.fast_lane_silent:hfm-demo": "WARNING"}
        async with db.connect() as conn:
            title = await conn.scalar(
                select(incidents.c.title).where(
                    incidents.c.dedup_key == "data.fast_lane_silent:hfm-demo"
                )
            )
        assert title == "Bridge hfm-demo: the fast lane is silent"
        monkeypatch.setattr(harness, "apply_fast", real)  # the lane runs again
        await next_report(emu)
        await check_source_freshness(h.ctx)
        assert await _open_incidents(db) == {}
    # A bridge before version 8 has no lane: nothing to say about it.
    monkeypatch.setattr(bridge_program, "VERSION", "7")
    h.env.clock.advance(minutes=5)
    emu.now_ms += 300_000
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await next_report(emu)
        await check_source_freshness(h.ctx)
        assert "data.fast_lane_silent:hfm-demo" not in await _open_incidents(db)


async def test_a_silent_bridge_is_one_incident_and_never_a_disagreement(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """When the bridge stops, its two sources go stale together and reconciliation cannot reach
    HFM: one bridge incident, and an honest 'not reconciled' one (WARNING while flat, CRITICAL
    with a position) instead of 'our records and the venue disagree'."""
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
    h.env.clock.advance(seconds=200)  # the bridge has gone quiet
    emu.now_ms += 200_000  # the market itself keeps ticking
    await check_source_freshness(h.ctx)
    assert await h.reconcile() != ()  # not reconciled: the venue cannot be reached
    assert await _open_incidents(db) == {
        "data.bridge_offline:hfm-demo": "WARNING",
        "accounting.venue_unreachable:hfm-demo": "WARNING",
    }
    async with db.connect() as conn:
        title = await conn.scalar(
            select(incidents.c.title).where(
                incidents.c.dedup_key == "accounting.venue_unreachable:hfm-demo"
            )
        )
    assert title == "hfm-demo [SIMULATED · DEMO]: venue unreachable, account not reconciled"
    async with db.connect() as conn:
        lines = await health_lines(conn, h.env.clock.now())
    assert any(
        line.endswith(f"(bridge v{BRIDGE_VERSION}): NOT REPORTING for 3 min: orders wait")
        for line in lines
    )
    async with bridge_running(db, h.env.clock, emu, tmp_path):  # back
        for _ in range(250):  # until its heartbeat from now has been stored
            async with db.connect() as conn:
                beat = await conn.scalar(
                    select(sources.c.last_success_at).where(sources.c.key == "hfm_mt5_status")
                )
            if beat == h.env.clock.now():
                break
            await asyncio.sleep(0.02)
        await check_source_freshness(h.ctx)
        assert await h.reconcile() == ()
        assert await _open_incidents(db) == {}
        async with db.connect() as conn:
            lines = await health_lines(conn, h.env.clock.now())
        assert any(
            line.endswith(f"(bridge v{BRIDGE_VERSION}): report 0 s ago (DEMO)") for line in lines
        )
        await paxg(db, h.env.clock, "4100.10", "4100.40")  # a fresh reference price (R10)
        await buy_gold(h)
    h.env.clock.advance(seconds=200)
    emu.now_ms += 200_000
    await h.reconcile()
    assert (await _open_incidents(db))["accounting.venue_unreachable:hfm-demo"] == "CRITICAL"


async def _status_ingested(db: Database, at: object) -> None:
    for _ in range(1000):  # until the bridge's status from ``at`` has been stored (up to 20 s)
        async with db.connect() as conn:
            done = await conn.scalar(
                select(sources.c.last_success_at).where(sources.c.key == "hfm_mt5_status")
            )
        if done == at:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the bridge's status was not stored")


async def test_a_disconnected_terminal_blocks_new_hfm_trades_until_it_reconnects(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """Directive Phase 11: MT5 loses its own connection to HFM while the bridge keeps
    reporting. HFM's status is no longer OPERATIONAL, so R10 refuses new trades; once the
    terminal reconnects, trading resumes."""
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        emu.connected = False
        h.env.clock.advance(seconds=31)  # the next status report is due
        emu.now_ms += 31_000
        await _status_ingested(db, h.env.clock.now())
        await paxg(db, h.env.clock, "4100.10", "4100.40")
        cut = await h.env.propose(
            account_alias="hfm-demo",
            instrument_key=XAU,
            quantity=D("1"),
            limit_price=D("4101.00"),
            price_band_low=D("4090.00"),
            price_band_high=D("4110.00"),
            management_plan={
                "stop_loss": {"stop_price": D("4000.00"), "limit_price": D("3990.00")}
            },
            entry_conditions="Buy 1 oz at or below 4,101.",
        )
        assert cut.status == "NON_EXECUTABLE"
        assert any(p.startswith("R10") for p in cut.problems), cut.problems
        emu.connected = True
        h.env.clock.advance(seconds=31)
        emu.now_ms += 31_000
        await _status_ingested(db, h.env.clock.now())
        await paxg(db, h.env.clock, "4100.10", "4100.40")
        back = await propose_gold(h)  # proposes and approves
        assert back.status == "PROPOSED", back.problems


async def test_a_cancel_with_the_bridge_silent_fails_at_once_and_queues_nothing(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """With the bridge silent, a cancel used to wait the adapter's full answer time while it
    held the execution cycle. It now fails at once; the follow-up sends it again later."""
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
    async with db.connect() as conn:
        coid = next(
            c.payload["client_order_id"]
            for c in await conn.execute(
                select(bridge_commands).where(bridge_commands.c.kind == "SUBMIT")
            )
        )
        before = await conn.scalar(select(func.count()).select_from(bridge_commands))
    h.env.clock.advance(seconds=200)  # the bridge has gone quiet
    started = asyncio.get_running_loop().time()
    with pytest.raises(BrokerUnavailableError, match="last reported 200 s ago"):
        await h.adapter.cancel_order(h.env.account_id, coid)
    assert asyncio.get_running_loop().time() - started < 2  # the adapter would wait 10 s
    async with db.connect() as conn:
        assert await conn.scalar(select(func.count()).select_from(bridge_commands)) == before


async def _intent_orders(db: Database, intent_id: Any) -> list[Any]:
    async with db.connect() as conn:
        return list(
            await conn.execute(
                select(orders).where(orders.c.intent_id == intent_id).order_by(orders.c.created_at)
            )
        )


async def test_an_old_stops_cancel_never_clears_the_stop_a_newer_one_holds(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """HFM keeps one stop-loss per position: every stop order of an entry sets the same stop,
    and a cancel clears it for all of them. Half the entry fills and gets SL1; SL1's cancel is
    lost; the rest fills and gets SL2. SL1's cancel is then not sent again, because it would
    clear the stop-loss SL2 holds. Found by review on 2026-10-17."""
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    ex = h.env.svc.execution
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        r = await h.env.propose(
            account_alias="hfm-demo",
            instrument_key=XAU,
            quantity=D("2"),
            limit_price=D("4095.00"),
            price_band_low=D("4090.00"),
            price_band_high=D("4110.00"),
            management_plan={
                "stop_loss": {"stop_price": D("4000.00"), "limit_price": D("3990.00")}
            },
            entry_conditions="Buy 2 oz at or below 4,095.",
        )
        assert r.status == "PROPOSED", r.problems
        await h.env.approve(r.intent_id)
        await ex.run_cycle()  # the BUY_LIMIT rests, carrying its stop-loss
        ((ticket, pending),) = emu.orders.items()
        sl = D(repr(pending["sl"]))
        emu._buy("XAUUSD", D("0.01"), D("4095.00"), pending["magic"], pending["comment"], None, sl)
        pending["volume_current"] = 0.01  # half fills, the rest keeps resting
        for _ in range(3):
            await ex.run_cycle()
        sl1 = next(o for o in await _intent_orders(db, r.intent_id) if o.purpose == "STOP_LOSS")
        assert sl1.status == "ACKNOWLEDGED"
        emu.faults = ["none"]  # the terminal answers nothing: the cancel never happened
        await ex.request_cancel(sl1.id, reason="approved plan: take-profit target reached")
        del emu.orders[ticket]  # the rest fills
        emu._buy(
            "XAUUSD", D("0.01"), D("4095.00"), pending["magic"], pending["comment"], ticket, sl
        )
        for _ in range(250):  # until that fill is imported and SL2 protects it
            await ex.run_cycle()
            if sum(o.purpose == "STOP_LOSS" for o in await _intent_orders(db, r.intent_id)) > 1:
                break
            await asyncio.sleep(0.02)
        for _ in range(3):  # the follow-up would resend SL1's cancel in each of these
            h.env.clock.advance(seconds=61)
            await _status_ingested(db, h.env.clock.now())  # a fresh bridge: nothing fails fast
            await ex.run_cycle()
        stops = {
            o.client_order_id.rsplit("-", 1)[1]: o.status
            for o in await _intent_orders(db, r.intent_id)
            if o.purpose == "STOP_LOSS"
        }
        async with db.connect() as conn:
            sl1_cancels = await conn.scalar(
                select(func.count())
                .select_from(bridge_commands)
                .where(
                    bridge_commands.c.kind == "CANCEL",
                    bridge_commands.c.payload["client_order_id"].astext == sl1.client_order_id,
                )
            )
            ended = await conn.scalar(
                select(func.count())
                .select_from(incidents)
                .where(
                    incidents.c.status != "RESOLVED",
                    incidents.c.dedup_key.like("trading.protection_ended_at_venue:%"),
                )
            )
    assert sl1_cancels == 1  # the lost request only: never sent again
    assert [p.sl for p in emu.positions.values()] == [sl, sl]  # still protected at MT5
    assert stops == {"SL1": "CANCELLED", "SL2": "ACKNOWLEDGED"} and ended == 0  # SL2 replaced SL1


async def _reported(db: Database, at: Any) -> None:
    for _ in range(1000):  # until the bridge has reported at or after ``at`` (up to 20 s)
        async with db.connect() as conn:
            got = await conn.scalar(select(bridge_state.c.received_at))
        if got is not None and got >= at:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the bridge did not report")


async def test_a_stop_out_after_a_partial_fill_leaves_the_books_flat(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """Half the entry fills (SL1), then the rest. On HFM one stop-loss covers the whole entry,
    so SL2 is placed for all 2 oz and replaces SL1 in our books, with nothing sent to cancel it.
    MT5 then stops both positions out: every stop-loss deal goes to SL2, the books end flat,
    and nothing is refused as an overfill. Found by review on 2026-10-18."""
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    ex = h.env.svc.execution
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        r = await h.env.propose(
            account_alias="hfm-demo",
            instrument_key=XAU,
            quantity=D("2"),
            limit_price=D("4095.00"),
            price_band_low=D("4090.00"),
            price_band_high=D("4110.00"),
            management_plan={
                "stop_loss": {"stop_price": D("4000.00"), "limit_price": D("3990.00")}
            },
            entry_conditions="Buy 2 oz at or below 4,095.",
        )
        assert r.status == "PROPOSED", r.problems
        await h.env.approve(r.intent_id)
        await ex.run_cycle()  # the BUY_LIMIT rests, carrying its stop-loss
        ((ticket, pending),) = emu.orders.items()
        sl = D(repr(pending["sl"]))
        emu._buy("XAUUSD", D("0.01"), D("4095.00"), pending["magic"], pending["comment"], None, sl)
        pending["volume_current"] = 0.01  # half fills, the rest keeps resting
        for _ in range(3):
            await ex.run_cycle()
        h.env.clock.advance(seconds=2)
        await _reported(db, h.env.clock.now())
        del emu.orders[ticket]  # the rest fills
        emu._buy(
            "XAUUSD", D("0.01"), D("4095.00"), pending["magic"], pending["comment"], ticket, sl
        )
        for _ in range(250):  # until that fill is imported and SL2 protects it
            await ex.run_cycle()
            if sum(o.purpose == "STOP_LOSS" for o in await _intent_orders(db, r.intent_id)) > 1:
                break
            await asyncio.sleep(0.02)
        cancels = len([x for x in emu.sent if x.get("sl") == 0.0])
        before = {
            o.client_order_id.rsplit("-", 1)[1]: (o.status, o.quantity)
            for o in await _intent_orders(db, r.intent_id)
            if o.purpose == "STOP_LOSS"
        }
        emu.now_ms = int(h.env.clock.now().timestamp() * 1000)
        emu.move("XAUUSD", "3999.00", "3999.30")  # MT5 stops out both positions
        for _ in range(4):
            h.env.clock.advance(seconds=5)
            await _reported(db, h.env.clock.now())
            await ex.run_cycle()
        after = {
            o.client_order_id.rsplit("-", 1)[1]: (o.status, o.filled_qty)
            for o in await _intent_orders(db, r.intent_id)
            if o.purpose == "STOP_LOSS"
        }
        async with db.connect() as conn:
            held = await conn.scalar(
                select(positions.c.quantity).where(positions.c.account_id == h.env.account_id)
            )
        mismatches = await h.reconcile()
    assert before == {"SL1": ("CANCELLED", D("1")), "SL2": ("ACKNOWLEDGED", D("2"))}
    assert cancels == 0  # replacing SL1 sent nothing that clears the stop-loss
    assert after == {"SL1": ("CANCELLED", D("0")), "SL2": ("FILLED", D("2"))}
    assert held == 0 and not emu.positions
    assert not [k for k in await _open_incidents_all(db) if "overfill" in k]
    assert mismatches == ()


async def _open_incidents_all(db: Database) -> list[str]:
    async with db.connect() as conn:
        rows = await conn.execute(
            select(incidents.c.dedup_key).where(incidents.c.status != "RESOLVED")
        )
        return [r.dedup_key for r in rows]


async def test_the_commission_is_measured_from_the_venues_own_fills(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """B-08 made easy: what HFM charged on the entry, as a fee per side, with advice when
    the policy assumes something else; paper fills are never measured (they echo the policy)."""
    from cosmic.trading import measured
    from cosmic.trading.policy import active_policy

    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        await buy_gold(h)
        async with db.connect() as conn:
            fees = await measured.measured_fees(conn)
            _, policy = await active_policy(conn)
    hfm = fees["HFM"]
    assert (hfm.fills, hfm.fees, hfm.notional) == (1, D("0.03"), D("4100.30"))
    assert hfm.bps == D("0.07")  # 0.03 on 4,100.30
    hint = measured.advice(hfm, policy.fee_bps_for("HFM"))
    if policy.fee_bps_for("HFM") >= 5:
        assert hint is not None and "Set Fee per venue HFM=0.07" in hint
    assert measured.advice(hfm, D("0.5")) is None  # close enough: nothing to say
    assert "COINBASE" not in fees  # the paper account's fills are not measured


WEDNESDAY = datetime(2026, 10, 14, 14, 0, tzinfo=UTC)  # 10:00 in New York: gold trades


async def test_a_trade_cycle_on_the_demo_agrees_with_hfms_history(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """The trade check (S56), on a demo where no account is open yet: HFM rejects a volume below
    its minimum; a market buy with its stop-loss fills, is not bought twice, is read back and
    closed by a sell read back as that sell's; the balance moved by exactly what HFM's deals
    booked; nothing is left open."""
    from cosmic.trading.brokers.hfm_trade_check import run_trade_check

    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        steps = await run_trade_check(h.adapter, WEDNESDAY)
    assert [s.name for s in steps if not s.passed] == [], steps
    assert [s.name for s in steps] == [
        "the bridge reports a connected demo terminal",
        "no broker account is open here on this demo",
        "gold trades for the next half hour",
        "no earlier check's position is open",
        "The broker reports gold's rules and a current price",
        "The broker rejects a buy below its minimum volume (10014), and nothing is bought",
        "a market buy of the smallest volume fills at the broker",
        "The broker holds the stop-loss on the position",
        "The broker holds the take-profit on the position",  # bridge 7 (S84)
        "sending the same order again buys nothing more",
        "the fill is read back from the broker's deals",
        "a sell naming the trade closes it, read back as that sell's",
        "The broker's balance moved by exactly what the check's deals booked",
        "nothing the check bought is left open",
    ]
    assert not emu.positions


async def test_the_trade_check_never_trades_a_real_account(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    from cosmic.trading.brokers.hfm_trade_check import run_trade_check
    from tests.mt5_emulator import ACCOUNT_TRADE_MODE_REAL

    emu = MT5Emulator(trade_mode=ACCOUNT_TRADE_MODE_REAL)
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        steps = await run_trade_check(h.adapter, WEDNESDAY)
    assert steps and not steps[-1].passed and not emu.sent


async def test_the_trade_check_never_runs_on_the_demo_an_account_is_open_on(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """Found by review: its deals would be unknown to that account's books, and reconciliation
    would fail for good, blocking every account (R15)."""
    from cosmic.trading.brokers.hfm_trade_check import run_trade_check

    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        sent = len(emu.sent)
        steps = await run_trade_check(h.adapter, WEDNESDAY)
        assert await h.reconcile() == ()
    assert steps[-1].name == "no broker account is open here on this demo" and not steps[-1].passed
    assert "hfm-demo" in steps[-1].detail and len(emu.sent) == sent


async def test_the_trade_check_waits_for_gold_to_trade_for_half_an_hour(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    from cosmic.trading.brokers.hfm_trade_check import run_trade_check

    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        for at in (
            datetime(2026, 10, 14, 20, 45, tzinfo=UTC),  # 16:45 New York: the break is near
            datetime(2026, 10, 16, 20, 40, tzinfo=UTC),  # Friday 16:40 New York: the close
            datetime(2026, 10, 18, 22, 30, tzinfo=UTC),  # Sunday 18:30 New York: just reopened
        ):
            steps = await run_trade_check(h.adapter, at)
            assert steps[-1].name == "gold trades for the next half hour" and not steps[-1].passed
    assert not emu.sent


class _Unseen(MT5Emulator):
    """The buy executes, MT5 answers 10012 and its history has not caught up at the bridge's
    next lookup: the bridge reports an unknown outcome (found by review)."""

    hide: bool = False

    def order_send(self, request: dict[str, Any]) -> Any:
        if self.faults and self.faults[0] == "timeout_unseen":
            self.faults.pop(0)
            self.sent.append(dict(request))
            self._execute(request)
            self.hide = True
            from tests.mt5_emulator import TRADE_RETCODE_TIMEOUT

            return self._result(TRADE_RETCODE_TIMEOUT)
        return super().order_send(request)

    def history_deals_get(self, start: Any, end: Any) -> Any:
        return () if self.hide else super().history_deals_get(start, end)

    def history_orders_get(self, start: Any, end: Any) -> Any:
        if self.hide:
            self.hide = False
            return ()
        return super().history_orders_get(start, end)


async def test_an_ambiguous_buy_is_closed_by_the_trade_check(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    from cosmic.trading.brokers.hfm_trade_check import run_trade_check

    emu = _Unseen()
    emu.faults = ["ok", "timeout_unseen"]  # the tiny one (refused), then the real buy
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        steps = await run_trade_check(h.adapter, WEDNESDAY)
    assert not emu.positions, steps
    assert steps[-1] == next(s for s in steps if s.name == "nothing the check bought is left open")
    assert steps[-1].passed and not all(s.passed for s in steps)


async def test_a_lost_or_late_close_is_tried_again_until_it_is_closed(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    from cosmic.trading.brokers.hfm_trade_check import run_trade_check

    emu = MT5Emulator()
    emu.faults = ["ok", "ok", "none"]  # the tiny one, the buy, then MT5 answers nothing
    h = await build(settings, db, emu)
    real = h.adapter._command

    async def command(kind: str, payload: dict[str, Any], **kw: Any) -> Any:
        if payload.get("purpose") == "EXIT":
            emu.move("XAUUSD", "4087.70", "4088.00")  # -0.3 % before the bridge sells
        return await real(kind, payload, **kw)

    h.adapter._command = command  # type: ignore[method-assign]
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        steps = await run_trade_check(h.adapter, WEDNESDAY)
    assert not emu.positions
    closed = next(s for s in steps if s.name.startswith("a sell naming the trade closes it"))
    assert closed.passed and "-X2" in closed.detail, closed
    assert steps[-1].name == "nothing the check bought is left open" and steps[-1].passed


class _ExitTaggedWithPosition(MT5Emulator):
    """HFM tags the closing deal with the position's magic, not the sell's."""

    def _close(self, pos: Any, volume: Any, price: Any, m: int, comment: str, reason: int) -> Any:
        return super()._close(pos, volume, price, pos.magic, comment, reason)


async def test_a_closing_deal_not_read_back_as_the_sells_fails_the_check(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """The fact the check exists to establish on HFM: an exit deal booked to the entry would
    overfill it in real trading (found by review)."""
    from cosmic.trading.brokers.hfm_trade_check import run_trade_check

    emu = _ExitTaggedWithPosition()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        steps = await run_trade_check(h.adapter, WEDNESDAY)
    closed = next(s for s in steps if s.name.startswith("a sell naming the trade closes it"))
    assert not closed.passed and not emu.positions


async def test_a_passed_trade_check_is_not_the_contract_that_opens_an_account(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    from cosmic.trading.brokers.hfm_trade_check import CONTRACT_VERSION as TRADE_VERSION
    from cosmic.trading.brokers.hfm_trade_check import run_trade_check

    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        steps = await run_trade_check(h.adapter, WEDNESDAY)
        assert all(s.passed for s in steps)
        async with db.transaction() as conn:
            await record_contract_run(
                conn,
                steps=steps,
                key_fingerprint=await h.adapter.account_fingerprint(),
                code_version=TRADE_VERSION,
                started_at=h.env.clock.now(),
                finished_at=h.env.clock.now(),
                actor=Actor.system("test"),
                adapter=ADAPTER,
            )
        opened = await open_sandbox(
            h.ctx,
            {
                "alias": "hfm-demo",
                "managed_capital": "20000",
                "user_id": str(h.env.owner.user_id),
                "adapter": ADAPTER,
            },
        )
    assert opened is None  # the broker contract itself must have passed


async def test_an_orders_speed_record_counts_the_way_it_came_by(
    settings: Settings, db: Database
) -> None:
    """S91: the bridge has two ways to the server. An order's record counts the way there on
    the path the order came by, which bridge 10 says with the order; a bridge before it had
    one path, and its last measurement is that path's."""
    h = await build(settings, db, MT5Emulator())
    at = h.env.clock.now()
    req: Any = SimpleNamespace(decided_at=at - timedelta(milliseconds=120))
    times = {"sent_at": at}

    async def speed(**timing: Any) -> dict[str, str]:
        return await h.adapter._speed(
            req, {"timing": {"wait_ms": 2, "send_ms": 40, **timing}}, times
        )

    assert await speed(lane="direct", rtt_ms=4) == {
        "speed_lane": "direct",
        "speed_handed_ms": "120",
        "speed_network_ms": "2",
        "speed_bridge_ms": "2",
        "speed_total_ms": "124",
        "speed_hfm_answer_ms": "40",
    }
    internet = await speed(lane="fast", rtt_ms=380)  # the link was down for this one
    assert (internet["speed_network_ms"], internet["speed_total_ms"]) == ("190", "312")
    async with db.transaction() as conn:
        await conn.execute(
            pg_insert(bridge_fast).values(
                bridge=h.adapter.bridge, received_at=at, ticks={}, info={"rtt_ms": 60}
            )
        )
    assert (await speed(lane="fast"))["speed_network_ms"] == "30"  # bridge 8 and 9
    assert (await speed(lane="report"))["speed_network_ms"] == "0"  # came with the report


async def test_another_mt5_account_is_never_traded_or_read_as_this_one(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """MT5 logged into another HFM account: the adapter refuses it (orders and reconciliation),
    and the server hands no command to the bridge (found by review)."""
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        emu.number = 87654321
        await next_report(emu)
        with pytest.raises(BrokerUnavailableError, match="different account"):
            await h.adapter.get_balances(h.env.account_id)
        sent = len(emu.sent)
        r = await h.env.svc.reconciler.reconcile(h.env.account_id, trigger="test")
    assert not r.passed and len(emu.sent) == sent
    async with db.connect() as conn:
        advice = await conn.scalar(
            select(incidents.c.detail).where(incidents.c.status != "RESOLVED").limit(1)
        )
    assert advice is not None


async def test_a_new_reason_is_a_new_incident_with_its_own_advice(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """The bridge silent, then back on an account in cents: the owner is told the new reason
    and its advice, not left with "restore the connection" (found by review)."""
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
    h.env.clock.advance(minutes=1)  # silent
    await h.env.svc.reconciler.reconcile(h.env.account_id, trigger="test")
    emu.currency = "USC"
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await next_report(emu)
        await h.env.svc.reconciler.reconcile(h.env.account_id, trigger="test")
    async with db.connect() as conn:
        rows = {
            r.dedup_key: (r.status, r.detail)
            for r in await conn.execute(
                select(incidents.c.dedup_key, incidents.c.status, incidents.c.detail).where(
                    incidents.c.dedup_key.like("accounting.venue_unreachable:hfm-demo%")
                )
            )
        }
    assert rows["accounting.venue_unreachable:hfm-demo"][0] == "RESOLVED"
    assert rows["accounting.venue_unreachable:hfm-demo:money"][0] == "OPEN"
    assert "money is in USC" in rows["accounting.venue_unreachable:hfm-demo:money"][1]["error"]


async def test_a_reconnect_inside_an_outage_is_that_outage_and_is_told_once(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """S141a, Qodo's review of PR #9: a position held; the bridge silent, back with MT5
    reconnecting (its account without its currency), silent again, then complete. One outage:
    one incident, one message on Telegram, new trades blocked until it reconciles. A reconnect on
    its own is said in the portal only (its advice is to wait); a silence after it is told, with
    its own advice."""
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with db.transaction() as conn:  # the owner's Telegram is linked
        await conn.execute(
            update(users).where(users.c.id == h.env.owner.user_id).values(telegram_user_id=4242)
        )
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        await paxg(db, h.env.clock, "4100.10", "4100.40")
        await buy_gold(h)  # a position held: what is at stake
    base = "accounting.venue_unreachable:hfm-demo"

    async def told() -> int:
        async with db.connect() as conn:
            rows = await conn.execute(
                select(notifications.c.payload).where(notifications.c.channel == "TELEGRAM")
            )
            alerts = [(r.payload.get("alert") or {}).get("title", "") for r in rows]
            return sum("venue unreachable" in title for title in alerts)

    async def state() -> tuple[dict[str, tuple[str, str]], str]:
        async with db.connect() as conn:
            rows = await conn.execute(
                select(incidents.c.dedup_key, incidents.c.severity, incidents.c.detail).where(
                    incidents.c.status != "RESOLVED", incidents.c.dedup_key.like(base + "%")
                )
            )
            open_ = {r.dedup_key: (r.severity, r.detail["alert"]["owner_action"][:7]) for r in rows}
            account = await get_account(conn, account_id=h.env.account_id)
        return open_, account.reconciliation_status

    def silent() -> None:
        h.env.clock.advance(seconds=200)
        emu.now_ms += 200_000

    async def reporting(currency: str) -> tuple[str, ...]:
        emu.currency = currency
        async with bridge_running(db, h.env.clock, emu, tmp_path):
            await next_report(emu)
            return await h.reconcile()

    silent()
    assert await h.reconcile() != ()
    assert await state() == ({base: ("CRITICAL", "Restore")}, "FAILED")
    assert await told() == 1
    assert await reporting("") != ()  # back, MT5 reconnecting: the same outage, its words now
    assert await state() == ({base: ("CRITICAL", "Nothing")}, "FAILED")
    silent()
    assert await h.reconcile() != ()  # silent again: still that outage, not told again
    assert await state() == ({base: ("CRITICAL", "Restore")}, "FAILED")
    assert await told() == 1
    assert await reporting("USD") == ()  # complete: reconciled, over
    assert await state() == ({}, "OK")
    # A reconnect on its own: in the portal only. A silence after it: told, with its own advice.
    assert await reporting("") != ()
    assert await state() == ({base + ":reconnecting": ("WARNING", "Nothing")}, "FAILED")
    assert await told() == 1
    silent()
    assert await h.reconcile() != ()
    assert await state() == ({base: ("CRITICAL", "Restore")}, "FAILED")
    assert await told() == 2
