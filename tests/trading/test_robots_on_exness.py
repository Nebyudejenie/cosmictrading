"""Both robots on their own Exness demos, with gold's market data from Exness (S125, the owner's
directive of 2026-11-28, ADR-046), end to end through the real bridge program against emulated
MT5 terminals, as the product ships:

- gold's candles come from one Exness demo bridge at a time, terminal 1's first;
- each robot's own demo sets itself up (its safety check, its account) and starts with the
  owner's START when ready;
- Robot B (terminal 1) and Robot A (terminal 2) each trade only their own demo, in learning
  mode, the stop and target held by Exness;
- once a robot's Exness account is open, its run on its earlier HFM demo ends and that HFM
  account is disabled, while nothing of it is open there.
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import json
import time
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from bridge.cosmic_mt5_bridge import Bridge, Config, Journal, _fingerprint
from sqlalchemy import func, select, text, update

from cosmic.audit.service import record as audit_record
from cosmic.core.config import Settings
from cosmic.core.errors import ConflictError
from cosmic.core.ids import uuid7
from cosmic.db.engine import Database
from cosmic.db.schema import audit_events, incidents, notifications
from cosmic.db.schema_execution import (
    approvals,
    fills,
    orders,
    post_trade_reviews,
    trade_intents,
    trading_mandates,
)
from cosmic.db.schema_gold import gold_hfm_decisions, robot_controls, robot_starts
from cosmic.db.schema_market import bars, instruments, sources
from cosmic.db.schema_trading import accounts, bridge_state, equity_snapshots
from cosmic.gold import (
    board,
    cent_book,
    controls,
    hfm_demo,
    learning,
    robot_setup,
    sim,
    trend_test,
)
from cosmic.market import hfm_candles
from cosmic.notify.telegram import robots as telegram_robots
from cosmic.reporting.daily import daily_report
from cosmic.trading import approvals as approval_flow
from cosmic.trading import killswitch, mandates, venue_balance
from cosmic.trading.accounts import get_account
from cosmic.trading.approvals import expire_sweep
from cosmic.trading.approvals import revoke as revoke_approval
from cosmic.trading.authority import get_state
from cosmic.trading.bridge_fast import BridgeFast, apply_fast
from cosmic.trading.bridge_sync import BridgeSync, apply_sync
from cosmic.trading.brokers.mt5_bridge import (
    BRIDGE_EXNESS,
    BRIDGE_EXNESS_1,
    BRIDGE_EXNESS_2,
    BRIDGES,
    HfmBridgeAdapter,
    feeds_market,
    market_bridge,
    symbols_of,
)
from cosmic.trading.context_builder import account_state, critical_categories, money_restarted_at
from cosmic.trading.modes import Mode
from cosmic.trading.policy import active_policy, change_policy
from cosmic.trading.risk.checks import Status, loss_limits
from cosmic.trading.services import TradingServices
from cosmic.web.app import create_app
from tests.helpers import client_for, csrf_from, full_login, principal_for
from tests.mt5_emulator import POSITION_TYPE_BUY, MT5Emulator
from tests.telegram_screens import said
from tests.trading.test_gold_m1 import _setup
from tests.trading.test_gold_sim import World
from tests.trading.test_gold_trend_test import RISING_HOURS, TURN_UP
from tests.trading.test_hfm import (
    WEDNESDAY,
    Hfm,
    bridge_running,
    build,
    open_account,
    paxg,
)

pytestmark = [pytest.mark.keeps_binance_paused, pytest.mark.exness_market]
EXNESS_GOLD = "CFD:XAU/USD@EXNESS"
# Production's risk policy as it stood on 2026-11-28 (version 8, read-only probe), value for
# value: the robots' trades on their Exness demos are checked by exactly these limits.
PRODUCTION_V8: dict[str, Any] = {
    "allowed_instruments": [
        "SPOT:BTC/USDT@BINANCE",
        "SPOT:PAXG/USDT@BINANCE",
        "SPOT:BTC/USDT@BINANCE_TESTNET",
        "CFD:XAU/USD@HFM",
        "CFD:BTC/USD@HFM",
        "CFD:XAU/USD@HFM_CENT",
        "CFD:XAU/USD@EXNESS",
    ],
    "allowed_venues": ["BINANCE", "BINANCE_TESTNET", "HFM", "HFM_CENT", "EXNESS"],
    "allowed_quote_currencies": ["USDT", "USD"],
    "allowed_order_types": ["LIMIT"],
    "allowed_time_in_force": ["GTC", "GTD", "IOC"],
    "allow_short": False,
    "max_leverage": "1",
    "max_order_notional": "5000",
    "max_position_notional": "10000",
    "max_gross_exposure": "20000",
    "max_concentration_pct": "50",
    "max_daily_loss": "100",
    "max_drawdown_pct": "20",
    "max_loss_streak": 10,
    "max_open_orders": 10,
    "max_open_positions": 3,
    "max_open_risk_pct": "4",
    "max_price_age_seconds": 120,
    "allow_delayed_data": True,
    "max_spread_bps": "25",
    "require_cross_source_check": True,
    "max_cross_source_deviation_bps": "50",
    "require_venue_status": True,
    "max_slippage_bps": "20",
    "max_cost_bps": "100",
    "rounding_tolerance_bps": "10",
    "fee_bps_assumption": "60",
    "venue_fees": [
        {"venue": "BINANCE", "bps": "10"},
        {"venue": "EXNESS", "bps": "0"},
        {"venue": "HFM", "bps": "0"},
        {"venue": "HFM_CENT", "bps": "0"},
    ],
    "short_venues": ["EXNESS", "HFM"],
    "margin_venues": [
        {"venue": "EXNESS", "max_leverage": "50"},
        {"venue": "HFM", "max_leverage": "50"},
    ],
    "account_limits": [
        {"account": "exness-demo", "max_drawdown_pct": "60", "max_open_risk_pct": "20"},
        {"account": "hfm-demo-2", "max_drawdown_pct": "60", "max_open_risk_pct": "75"},
    ],
    "approval_ttl_seconds": 900,
    "intent_ttl_seconds": 3600,
    "reconciliation_max_age_seconds": 900,
    "blackout_windows": [],
    "risk_per_trade_pct": "1",
    "uncertainty_haircut_pct": "25",
    "protective_retry_max": 2,
    "emergency": {
        "cancel_unfilled_entries": True,
        "cancel_protective_orders": False,
        "liquidate_positions": False,
    },
}


def _exness(number: int, balance: D = D(100)) -> MT5Emulator:
    """A robot's own Exness demo as MT5 reports it: a Pro account (gold is XAUUSD), 100 USD
    unless told otherwise."""
    emu = MT5Emulator(
        number=number,
        server="Exness-MT5Trial9",
        company="Exness Technologies Ltd",
        balance=balance,
        instant={"XAUUSD"},  # Exness Pro: instant execution
    )
    emu.server_offset_ms = 1_000  # as test_exness_demo: a price a second old confirms the clock
    return emu


def _adapter(h: Hfm, name: str) -> HfmBridgeAdapter:
    return HfmBridgeAdapter(
        h.env.db,
        h.env.clock,
        symbols_of(BRIDGES[name]),
        bridge=name,
        wait=timedelta(seconds=10),
        poll_seconds=0.02,
        slow_wait=0.2,
    )


@contextlib.asynccontextmanager
async def _terminals(
    h: Hfm, emus: dict[str, MT5Emulator], tmp: Path
) -> AsyncIterator[tuple[dict[str, Bridge], set[str]]]:
    """Each robot's terminal bridge, bound in its own config to its own demo (bridge 17), its
    report and its fast lane in process every 20 ms; and the names the test silences."""
    made = {
        name: Bridge(
            emu,
            Config(
                "https://x.invalid",
                name,
                "terminal64.exe",
                ("XAUUSD",),
                "t",
                only_account=_fingerprint(emu.number, emu.server),
            ),
            lambda p: {},
            Journal(tmp / f"{name}.jsonl"),
            clock=lambda: h.env.clock.now(),
        )
        for name, emu in emus.items()
    }
    silent: set[str] = set()

    async def loop(name: str, emu: MT5Emulator) -> None:
        bridge = made[name]
        while True:
            if name not in silent and bridge.on_own_account():
                payload = bridge.snapshot()
                payload["results"] = bridge.journal.waiting()
                sync = BridgeSync.model_validate(json.loads(json.dumps(payload)))
                commands = await apply_sync(h.env.db, h.env.clock, sync)
                bridge.journal.delivered(payload["results"])
                for c in commands:
                    bridge.journal.record(bridge.run_command(c))
                emu.reports += 1
            await asyncio.sleep(0.02)

    async def lane(name: str, emu: MT5Emulator) -> None:
        bridge = made[name]
        bridge.fast_offer = {"hold_ms": 0}
        while True:
            if name not in silent and bridge.on_own_account():
                payload = bridge.fast_request()
                started = time.monotonic()
                asked = BridgeFast.model_validate(json.loads(json.dumps(payload)))
                commands = await apply_fast(h.env.db, h.env.clock, asked)
                bridge.fast_answer(payload, {"commands": commands}, started, time.monotonic())
                emu.lane_rounds += 1
            await asyncio.sleep(0.02)

    tasks = [asyncio.create_task(loop(n, e)) for n, e in emus.items()]
    tasks += [asyncio.create_task(lane(n, e)) for n, e in emus.items()]
    try:
        for emu in emus.values():
            await _reported(emu)
        yield made, silent
    finally:
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await t


async def _reported(emu: MT5Emulator, rounds: int = 3) -> None:
    start = emu.reports
    for _ in range(1000):
        if emu.reports >= start + rounds:
            return
        await asyncio.sleep(0.02)
    raise AssertionError("a terminal never reported")


async def _exness_world(
    settings: Settings, db: Database, *, more: dict[str, MT5Emulator] | None = None
) -> tuple[Hfm, dict[str, MT5Emulator], dict[str, HfmBridgeAdapter], World]:
    """Production as it ships: its own risk policy (version 8, value for value), the robots'
    two Exness demos of 100 USD each, a Wednesday morning in New York (gold trades). ``more``:
    other terminals by their bridge (Robot C's and Robot D's)."""
    h = await build(settings, db, MT5Emulator())
    emus = {BRIDGE_EXNESS_1: _exness(11_110_001), BRIDGE_EXNESS_2: _exness(22_220_002)}
    emus |= more or {}
    adapters = {name: _adapter(h, name) for name in emus}
    svc = TradingServices.build(
        db,
        h.env.clock,
        settings,
        hfm=h.adapter,
        hfm_more={BRIDGES[name].adapter: a for name, a in adapters.items()},
    )
    h.env.svc = svc
    h.ctx.services["trading"] = svc
    h.env.clock.set(WEDNESDAY)
    for e in (*emus.values(), h.emu):
        e.now_ms = int(WEDNESDAY.timestamp() * 1000)
    await paxg(db, h.env.clock, "4100.10", "4100.40")
    async with db.transaction() as conn:
        version, _ = await active_policy(conn)
        await change_policy(
            conn,
            principal=principal_for(h.env.owner, h.env.clock),
            new_params=PRODUCTION_V8,
            reason="as production (version 8)",
            now=h.env.clock.now(),
            settings=settings,
            expected_version=version,
        )
    return h, emus, adapters, World(db, h.env.clock, h.env.owner.user_id)


async def _later(h: Hfm, emus: dict[str, MT5Emulator], seconds: int) -> None:
    h.env.clock.advance(seconds=seconds)
    for e in emus.values():
        e.now_ms += seconds * 1000
    for e in emus.values():
        await _reported(e)


async def _start(
    h: Hfm, spec: robot_setup.Spec, adapter: HfmBridgeAdapter, settings: Settings
) -> mandates.Mandate:
    """The owner's START when ready (their code is checked by the page), then the robot's own
    setup step: its safety check on its own demo, its account, and its start."""
    p = principal_for(h.env.owner, h.env.clock)
    async with h.env.db.transaction() as conn:
        own_limits = (
            trend_test.own_limits if spec.rule == mandates.GOLD_TREND_BUY else hfm_demo.own_limits
        )  # as the page does when the owner approves with their code
        await own_limits(
            conn, principal=p, alias=spec.alias, now=h.env.clock.now(), settings=settings
        )
        await robot_setup.arm(conn, principal=p, now=h.env.clock.now(), spec=spec)
    done = await robot_setup.tick(h.env.db, h.env.clock, settings, adapter, spec)
    if done != "started":
        async with h.env.db.connect() as conn:
            why = await conn.scalar(
                select(robot_starts.c.reason).order_by(robot_starts.c.armed_at.desc()).limit(1)
            )
        raise AssertionError(f"{done}: {why}")
    async with h.env.db.connect() as conn:
        (m,) = await robot_setup.running(conn, h.env.clock.now(), spec)
        account = (await conn.execute(select(accounts).where(accounts.c.alias == spec.alias))).one()
    assert account.broker_adapter == spec.adapter and account.kind == "SANDBOX"
    assert m.instruments == (EXNESS_GOLD,) and m.strategy_key == spec.rule
    await h.env.svc.reconciler.reconcile(account.id, trigger="opened")
    return m


async def _bars(db: Database, tf: str = "1m") -> int:
    async with db.connect() as conn:
        inst = await conn.scalar(
            select(instruments.c.id).where(instruments.c.canonical_key == EXNESS_GOLD)
        )
        src = await conn.scalar(select(sources.c.id).where(sources.c.key == "exness_mt5_bridge"))
        rows = await conn.execute(
            select(bars.c.volume).where(
                bars.c.instrument_id == inst, bars.c.source_id == src, bars.c.timeframe == tf
            )
        )
        return int(sum(r.volume for r in rows))


def test_the_market_data_is_exness_as_the_product_ships() -> None:
    assert hfm_candles.FEED is hfm_candles.EXNESS
    assert (hfm_candles.INSTRUMENT, hfm_candles.SOURCE) == (EXNESS_GOLD, "exness_mt5_bridge")
    assert hfm_candles.server_offset_ms(WEDNESDAY) == 0  # Exness's server clock is UTC
    assert robot_setup.robots() == (
        robot_setup.ROBOT_A,
        robot_setup.ROBOT_B,
        robot_setup.ROBOT_C,
        robot_setup.ROBOT_D,
    )
    assert robot_setup.robot_a() is robot_setup.ROBOT_A
    assert (robot_setup.ROBOT_B.bridge, robot_setup.ROBOT_A.bridge) == (
        BRIDGE_EXNESS_1,
        BRIDGE_EXNESS_2,
    )


async def test_gold_candles_come_from_one_exness_demo_at_a_time_terminal_1_first(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    h, emus, _, _ = await _exness_world(settings, db)
    async with _terminals(h, emus, tmp_path) as (_, silent):
        await _later(h, emus, 1)
        async with db.connect() as conn:
            now = h.env.clock.now()
            assert await feeds_market(conn, BRIDGE_EXNESS_1, now)
            assert not await feeds_market(conn, BRIDGE_EXNESS_2, now)  # one feed at a time
            assert not await feeds_market(conn, BRIDGE_EXNESS, now)
            assert await market_bridge(conn, now) == BRIDGE_EXNESS_1
            price = await sim.price_now(conn, now)
        assert price is not None and (price.bid, price.ask) == (D("4100.00"), D("4100.30"))
        assert await _bars(db) > 0
        # Terminal 1 silent for more than 15 s: terminal 2's prices make the candles.
        silent.add(BRIDGE_EXNESS_1)
        h.env.clock.advance(seconds=20)
        emus[BRIDGE_EXNESS_2].now_ms += 20_000
        emus[BRIDGE_EXNESS_2].move("XAUUSD", "4101.00", "4101.30")
        await _reported(emus[BRIDGE_EXNESS_2])
        async with db.connect() as conn:
            now = h.env.clock.now()
            assert await feeds_market(conn, BRIDGE_EXNESS_2, now)
            assert await market_bridge(conn, now) == BRIDGE_EXNESS_2
            price = await sim.price_now(conn, now)
            closes = await hfm_candles.candles(conn, "1m", 5, complete_only=False)
        assert price is not None and price.bid == D("4101.00")
        assert closes and closes[-1].close == D("4101.00")


async def test_robot_b_sets_up_its_own_exness_demo_and_takes_a_setup_there_by_itself(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    h, emus, adapters, w = await _exness_world(settings, db)
    t1, t2 = emus[BRIDGE_EXNESS_1], emus[BRIDGE_EXNESS_2]
    async with _terminals(h, emus, tmp_path):
        async with db.connect() as conn:
            setup = await robot_setup.status(conn, h.env.clock.now(), robot_setup.ROBOT_B)
        assert setup.stage == "CHECKING"
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        # S134: 10 % of its balance a trade, a stop after 60 % lost; its day: 30 USD, its rule's
        # own (the owner's decision of 2026-12-14, in place of three trades' worth)
        assert (m.capital, m.risk_pct, m.max_loss_per_trade) == (D(100), D(10), D(10))
        assert (m.daily_loss_limit, m.total_limit, m.max_open_positions) == (D(30), D(60), 2)
        # A 1-minute setup at about 27 %: learning mode on the demo takes it by itself.
        await _setup(w)
        await _later(h, emus, 1)
        assert await hfm_demo.decide(db, h.env.clock.now()) == [f"{m.id}:PROPOSED"]
        for _ in range(4):
            await h.env.svc.execution.run_cycle()
        (pos,) = t1.positions.values()
        # S137 (Directive v3 §3): it sizes itself, inside the 10 % of its 100 USD (10.00 at the
        # stop, 5 ounces at its 2.00 an ounce). With no measured edge yet that is its probe size,
        # 0.50 USD: below Exness's smallest trade, which a demo allows up to 5 % of its money
        # (2.00 is 2 %): 1 ounce (0.01 lot), not 5.
        assert pos.volume == D("0.01") and pos.sl is not None and pos.tp is not None
        assert not t2.positions  # Robot A's terminal is never touched
        async with db.connect() as conn:
            (intent,) = list(
                await conn.execute(
                    select(trade_intents).where(
                        trade_intents.c.details["mandate_id"].astext == str(m.id)
                    )
                )
            )
            card = await learning.card(conn, m)
        assert intent.details["learning"] is True
        assert intent.plain_summary.startswith("Exness demo 1: buy 1 ounce of gold. LEARNING")
        sized = intent.details["adaptive_risk"]
        assert (sized["mode"], sized["branch"], sized["quantity"]) == ("ENFORCE", "MIN_LOT", "1")
        assert sized["reason"].startswith("unproven: no measured edge; probe size 0.50 %")
        assert card is not None and card.record.robot == "Robot B" and card.trades == 0
        assert (card.sent, card.filled, card.expired) == (1, 1, 0)  # S127: its orders at Exness
        # S136: the owner's /robots and /why on Telegram, from the same records
        async with db.connect() as conn:
            robots_now = await telegram_robots.card(conn, h.env.clock.now())
        why = await said(db, h.env.clock, settings, "why")
        assert "🤖 Robot B · Exness demo · RUNNING" in robots_now
        # S137: its own size, never more than 10 % of its balance (or of its equity while its
        # open BUY is below its entry)
        assert (
            "Its size: its own, from its measured edge. No measured edge yet: it trades its "
            "probe size (its broker's smallest trade)" in robots_now
        )
        risk_now = robots_now.split("Never more than ")[1]
        assert D("9.00") <= D(risk_now.split(" USD")[0]) <= D("10.00")
        assert "Open: BUY 1 oz (its stop and target held by Exness)" in robots_now
        assert "Record: 0 trade(s)" in robots_now and "LEARNING · DEMO" in robots_now
        assert "Last setup" in robots_now and "BUY, sent to the broker" in robots_now
        assert "🤖 Robot A · Exness demo" in robots_now  # not started: its setup stage
        assert "🟢 Robot B: running" in why and "⚪ Robot A: not started: " in why
        assert " BUY 1 oz: filled at " in why and ", open now" in why


async def test_the_owner_moves_robot_b_to_10_percent_of_its_balance_with_their_code(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """S134, the owner's choice of 2026-12-04: Robot B runs at 2 USD a trade (its terms since
    S125, as on production); on the gold page, with their code, the owner moves it to 10 % of
    its balance a trade. Its run is replaced by one of the balance its demo holds (at most 100),
    its demo alone gets its own limits in the risk policy, and Robot A's demo keeps the
    policy's."""
    h, emus, adapters, _ = await _exness_world(settings, db)
    async with _terminals(h, emus, tmp_path):
        spec = robot_setup.ROBOT_B
        done = await robot_setup.tick(
            h.env.db, h.env.clock, settings, adapters[BRIDGE_EXNESS_1], spec
        )
        assert done == "account opened"  # its demo set itself up; nothing approved in advance
        p = principal_for(h.env.owner, h.env.clock)
        async with db.transaction() as conn:
            before = mandates.terms_from_money(  # Robot B's terms from S125 to S133
                account_alias=spec.alias,
                money=D(100),
                care="NORMAL",
                mode="AUTO",
                instruments=(EXNESS_GOLD,),
                strategy_key=mandates.GOLD_M1,
                timeframe=mandates.HOURLY,
                days=mandates.UNTIL_STOPPED_DAYS,
                risk_pct=D(2),
                open_positions=2,
                daily_loss=D(6),
                total_loss=D(20),
            )
            old = await mandates.grant(
                conn, principal=p, terms=before, now=h.env.clock.now(), settings=settings
            )
            await controls.create(
                conn, controls.Controls(old), now=h.env.clock.now(), actor=robot_setup.ACTOR
            )
            _, policy = await active_policy(conn)
        assert all(x.account != spec.alias for x in policy.account_limits)
        app = create_app(settings, db=db, clock=h.env.clock)
        async with client_for(app) as c:
            await full_login(c, h.env.owner, h.env.clock)
            # the home page with only the robots running: their gold has no stored series
            assert (await c.get("/")).status_code == 200
            page = (await c.get("/gold/sim")).text
            assert "Robot B: risk 10 % of its balance a trade" in page
            assert (  # S141k: its day as it really is, before the owner's code
                "No new trade for the rest of the day after 30.00 USD lost; losses in a row never "
                f"stop it (the account stops new trades after {policy.max_loss_streak} in a row); "
                "a stop for good after 60 % of its money lost" in _card(page)
            )
            assert "three losses in a row" not in _card(page)
            r = await c.post("/gold/robot-b/start", data={"csrf_token": csrf_from(page)})
            assert r.status_code == 303
            assert r.headers["location"] == "/gold/sim?started=robot-b#robot-b-h"
            page = (await c.get("/gold/sim?started=robot-b")).text
            assert "Robot B now risks 10 % of its balance a trade" in page
            assert "Robot B: risk 10 % of its balance a trade" not in page  # done: not offered
        async with db.connect() as conn:
            (m,) = await robot_setup.running(conn, h.env.clock.now(), spec)
            ended = await conn.scalar(
                select(trading_mandates.c.status).where(trading_mandates.c.id == old)
            )
            _, policy = await active_policy(conn)
        assert ended == "REVOKED"
        assert (m.capital, m.risk_pct, m.max_loss_per_trade) == (D(100), D(10), D(10))
        assert (m.daily_loss_limit, m.total_limit, m.max_open_positions) == (D(30), D(60), 2)
        mine = policy.for_account(spec.alias, "SANDBOX")
        assert (mine.max_order_notional, mine.max_position_notional) == (25_000, 50_000)
        assert (mine.max_drawdown_pct, mine.max_open_risk_pct) == (60, 20)
        assert mine.margin_for("EXNESS", "CFD", "SANDBOX") == 500
        robot_a = policy.for_account(robot_setup.ROBOT_A.alias, "SANDBOX")
        assert robot_a.max_order_notional == D(PRODUCTION_V8["max_order_notional"])
        assert robot_a.margin_for("EXNESS", "CFD", "SANDBOX") == 50


def _card(page: str) -> str:
    """Robot B's own card on My Gold Auto-Trader, as its words are read."""
    return html.unescape(page.split('id="robot-b-h"', 1)[1].split("</section>", 1)[0])


@pytest.mark.parametrize(
    "hfm",
    [
        # as production ships: its RESUME used to be in HFM's hidden section
        pytest.param("dormant", marks=pytest.mark.hfm_dormant),
        # Qodo's review of PR #9: HFM's section shown too, the card is still found by its account
        "shown",
    ],
)
async def test_robot_b_s_own_card_pauses_and_resumes_it_and_says_which_it_is(
    settings: Settings, db: Database, tmp_path: Path, hfm: str
) -> None:
    """S141a, 2026-12-10: the owner could not find Robot B's PAUSE (only the dashboard had one,
    under its account's name), its card on My Gold Auto-Trader said RUNNING while it was paused,
    and its RESUME was only in the HFM section, hidden since S139. Its card now says what it is
    and carries PAUSE (no code) or RESUME (with the owner's code); the dashboard names Robot B
    and sends its RESUME to that card."""
    h, emus, adapters, w = await _exness_world(settings, db)
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        await _setup(w)  # a 1-minute BUY setup, which it would take
        app = create_app(settings, db=db, clock=h.env.clock)
        async with client_for(app) as c:
            await full_login(c, h.env.owner, h.env.clock)

            async def shown() -> tuple[str, str]:
                """Robot B's card, and the dashboard."""
                page, home = await c.get("/gold/sim"), await c.get("/")
                assert (page.status_code, home.status_code) == (200, 200)
                return _card(page.text), html.unescape(home.text)

            card, home = await shown()
            assert "<strong>RUNNING</strong>" in card and "pill-on" in card
            assert "PAUSE Robot B</button>" in card and "RESUME" not in card
            assert "<strong>RUNNING</strong> — Robot B (Exness demo 1) · exness-demo-1:" in home
            assert "PAUSE Robot B</button>" in home
            form = {
                "csrf_token": csrf_from((await c.get("/gold/sim")).text),
                "mandate_id": str(m.id),
            }
            r = await c.post("/gold/robot/pause", data=form)
            assert r.status_code == 303
            assert r.headers["location"] == "/gold/sim?robot=paused#robot-b-h"
            assert "✓ Robot B is paused." in _card((await c.get("/gold/sim?robot=paused")).text)
            card, home = await shown()
            at = f"{h.env.clock.now():%d %b %H:%M}"
            assert f"<strong>PAUSED</strong> — since {at} UTC: paused by the owner. Robot B" in card
            assert "RUNNING" not in card and "pill-ask" in card and "pill-on" not in card
            # it may have paused itself because Exness does not hold a stop: never said to be held
            assert "held by Exness" not in card
            assert "each order sent to Exness with its stop-loss 1.90 and its target 4.00" in card
            assert "RESUME Robot B</button>" in card and "PAUSE Robot B" not in card
            assert "losing trades in a row count from 0 again" in card  # what RESUME starts afresh
            assert "Today's loss limit (30.00) still counts the whole day" in card
            assert "<strong>PAUSED</strong> — Robot B (Exness demo 1) · exness-demo-1:" in home
            assert '<a href="/gold/sim#robot-b-h">RESUME Robot B</a>' in home
            assert "PAUSE Robot B</button>" not in home
            assert "starts again by itself" not in home  # not while it is paused
            assert await hfm_demo.decide(db, h.env.clock.now()) == [f"{m.id}:WAIT"]
            async with db.connect() as conn:
                reasons = await conn.scalar(
                    select(gold_hfm_decisions.c.reasons)
                    .where(gold_hfm_decisions.c.mandate_id == m.id)
                    .order_by(gold_hfm_decisions.c.at.desc())
                    .limit(1)
                )
            assert reasons[-1] == "WAIT — paused: paused by the owner"  # the setup is not taken
            # An old page's PAUSE renames no pause of the robot's own, and stops no closing.
            unheld = (
                "The broker does not hold the stop-loss of G-20261210-AB12: no new trade until "
                "you have looked at it and resumed the robot"
            )
            for status, reason, words in (
                (controls.PAUSED, unheld, "<strong>PAUSED</strong>"),
                (
                    controls.LOSS_LIMIT,
                    "today's loss limit is reached",
                    "<strong>LOSS LIMIT</strong>",
                ),
            ):
                async with db.transaction() as conn:
                    await controls.set_status(
                        conn, m.id, status, reason, now=h.env.clock.now(), actor=controls.ACTOR
                    )
                assert (await c.post("/gold/robot/pause", data=form)).status_code == 303
                card, _ = await shown()
                assert f"{words} — since {at} UTC: {reason}. Robot B" in card
                assert "keeps the stop-loss" not in card  # never said of a trade it may not hold
                assert "RESUME Robot B</button>" in card
            async with db.connect() as conn:
                pressed = await conn.scalar(
                    select(func.count())
                    .select_from(audit_events)
                    .where(
                        audit_events.c.action == "robot.paused",
                        audit_events.c.payload["reason"].astext == "paused by the owner",
                    )
                )
                told = set(
                    await conn.scalars(
                        select(notifications.c.payload["text"].astext).where(
                            notifications.c.kind == "gold_sim"
                        )
                    )
                )
            assert pressed == 1  # the one press that paused it
            assert "Robot B (Exness demo 1): PAUSED — paused by the owner" in told
            r = await c.post("/gold/robot/resume", data=form)  # their code is fresh here
            assert r.status_code == 303
            assert r.headers["location"] == "/gold/sim?robot=resumed#robot-b-h"
            assert "✓ Robot B is on again" in _card((await c.get("/gold/sim?robot=resumed")).text)
            card, home = await shown()
            assert "<strong>RUNNING</strong>" in card and "PAUSE Robot B</button>" in card
            assert "PAUSE Robot B</button>" in home
        async with db.connect() as conn:
            ctl = await controls.get(conn, m.id)
        assert ctl is not None
        assert (ctl.status, ctl.status_reason) == (controls.RUNNING, "resumed by the owner")


async def test_an_entry_the_price_has_left_is_not_filled_never_chased_and_never_a_trade(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """S127 (Robot B's three entries of 2026-11-18 expired): gold moves past the entry's 0.10
    allowance between the decision and the order. Exness fills nothing; the order is not sent
    again at the new price; the card counts it as sent and not filled, never as a trade."""
    h, emus, adapters, w = await _exness_world(settings, db)
    t1 = emus[BRIDGE_EXNESS_1]
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        await _setup(w)
        await _later(h, emus, 1)
        assert await hfm_demo.decide(db, h.env.clock.now()) == [f"{m.id}:PROPOSED"]
        t1.move("XAUUSD", "4100.50", "4100.80")  # the ask 0.40 past the BUY's limit of 4100.40
        await _reported(t1)
        for _ in range(4):
            await h.env.svc.execution.run_cycle()
        assert not t1.positions
        async with db.connect() as conn:
            entries = list(
                await conn.execute(
                    select(orders.c.status, orders.c.limit_price)
                    .join(trade_intents, trade_intents.c.id == orders.c.intent_id)
                    .where(
                        orders.c.purpose == "ENTRY",
                        trade_intents.c.details["mandate_id"].astext == str(m.id),
                    )
                )
            )
            card = await learning.card(conn, m)
        assert len(entries) == 1 and entries[0].limit_price == D("4100.40")  # never chased
        assert entries[0].status in ("EXPIRED", "REJECTED")
        assert card is not None and card.trades == 0 and (card.sent, card.filled) == (1, 0)
        assert card.expired + card.rejected == 1
        assert "orders sent 1: filled 0, not filled" in card.line()


async def test_robot_a_sets_up_its_own_exness_demo_and_trades_a_signal_there_by_itself(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    h, emus, adapters, w = await _exness_world(settings, db)
    t1, t2 = emus[BRIDGE_EXNESS_1], emus[BRIDGE_EXNESS_2]
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_A, adapters[BRIDGE_EXNESS_2], settings)
        await w.candles("1h", RISING_HOURS, 3.0)
        await w.candles("15m", TURN_UP, 3.0)
        await _later(h, emus, 1)
        decided: list[str] = []
        for _ in range(50):
            decided = await trend_test.decide(db, h.env.clock.now())
            if decided:
                break
            await asyncio.sleep(0.05)
        assert decided == [f"{m.id}:PROPOSED"]
        for _ in range(4):
            await h.env.svc.execution.run_cycle()
        (pos,) = t2.positions.values()
        assert pos.volume == D("0.01") and pos.sl is not None and pos.tp is not None
        assert not t1.positions  # Robot B's terminal is never touched
        async with db.connect() as conn:
            (intent,) = list(
                await conn.execute(
                    select(trade_intents).where(
                        trade_intents.c.details["mandate_id"].astext == str(m.id)
                    )
                )
            )
        assert intent.details["learning"] is True
        assert intent.plain_summary.startswith("Exness demo 2 (Robot A): buy 1 ounce")


async def test_robot_a_s_learning_run_on_its_10000_usd_demo_sizes_itself_with_the_owners_code(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """S138, the owner's decision of 2026-12-06: Robot A's demo at 10,000 USD for learning, its
    results in R. Its 100 USD run trades 1 ounce; the owner sets the demo to 10,000 in Exness's
    Personal Area (the books still hold 100: the check blocks new trades), then presses START on
    the gold page with their code: Exness's balance is accepted, all of it is Robot A's, its run
    of 10,000 replaces the 100 USD one, its demo alone gets its own size limits, and its trades
    are its own size (AdaptiveRisk ENFORCE): its probe, 0.5 % a trade, until 100 of its own demo
    trades show an edge (the owner's rule of 2026-12-06)."""
    h, emus, adapters, w = await _exness_world(settings, db)
    t1, t2 = emus[BRIDGE_EXNESS_1], emus[BRIDGE_EXNESS_2]
    spec = robot_setup.ROBOT_A
    async with _terminals(h, emus, tmp_path):
        old = await _start(h, spec, adapters[BRIDGE_EXNESS_2], settings)
        assert (old.capital, old.max_loss_per_trade) == (D(100), D(30))
        async with db.connect() as conn:
            (account_id,) = (
                await conn.execute(select(accounts.c.id).where(accounts.c.alias == spec.alias))
            ).one()
        t2.balance = D(10_000)  # the owner's "Set balance" in their Exness Personal Area
        await _reported(t2)
        assert not (await h.env.svc.reconciler.reconcile(account_id, trigger="test")).passed
        app = create_app(settings, db=db, clock=h.env.clock)
        async with client_for(app) as c:
            await full_login(c, h.env.owner, h.env.clock)
            page = (await c.get("/gold/sim")).text
            assert "a learning run on its demo's 10,000.00 USD" in page
            assert "START Robot A's learning run with 10,000.00 USD" in page
            assert (  # S141k: its day as it really is, before the owner's code
                "no new trade for the rest of the day after 100.00 lost, a stop for good after "
                "30 % lost" in page
            )
            assert "6 % a day" not in page
            r = await c.post("/gold/test/start", data={"csrf_token": csrf_from(page)})
            assert r.status_code == 303
            page = (await c.get("/gold/sim?started=test")).text
            assert "Robot A's learning run started on all 10,000.00 USD" in page
            assert "a learning run on its demo" not in page  # done: not offered again
        async with db.connect() as conn:
            (m,) = await robot_setup.running(conn, h.env.clock.now(), spec)
            ended = await conn.scalar(
                select(trading_mandates.c.status).where(trading_mandates.c.id == old.id)
            )
            account = await get_account(conn, account_id=account_id)
            managed, outside = await venue_balance.amounts(conn, account)
            _, policy = await active_policy(conn)
        assert ended == "REVOKED"
        assert (m.capital, m.risk_pct, m.max_loss_per_trade) == (D(10_000), D(5), D(500))
        assert (m.daily_loss_limit, m.total_limit, m.max_open_positions) == (D(600), D(3000), 1)
        assert (managed, outside) == (D(10_000), D(0))
        mine = policy.for_account(spec.alias, "SANDBOX")
        assert (mine.max_order_notional, mine.max_gross_exposure) == (100_000, 100_000)
        assert mine.margin_for("EXNESS", "CFD", "SANDBOX") == 50
        robot_b = policy.for_account(robot_setup.ROBOT_B.alias, "SANDBOX")
        assert robot_b.max_order_notional == D(PRODUCTION_V8["max_order_notional"])  # untouched
        assert (await h.env.svc.reconciler.reconcile(account_id, trigger="test")).passed
        # A BUY signal: no demo trade of its own measured yet, so its probe size, 0.5 %
        await w.candles("1h", RISING_HOURS, 3.0)
        await w.candles("15m", TURN_UP, 3.0)
        await _later(h, emus, 1)
        decided: list[str] = []
        for _ in range(50):
            decided = await trend_test.decide(db, h.env.clock.now())
            if decided:
                break
            await asyncio.sleep(0.05)
        assert decided == [f"{m.id}:PROPOSED"]
        for _ in range(4):
            await h.env.svc.execution.run_cycle()
        (pos,) = t2.positions.values()
        assert not t1.positions  # Robot B's terminal is never touched
        async with db.connect() as conn:
            (intent,) = list(
                await conn.execute(
                    select(trade_intents).where(
                        trade_intents.c.details["mandate_id"].astext == str(m.id)
                    )
                )
            )
        sized = intent.details["adaptive_risk"]
        assert (sized["mode"], sized["branch"]) == ("ENFORCE", "PROBE")
        assert sized["reason"].startswith("unproven: no measured edge; probe size 0.50 %")
        assert D(sized["quantity"]) == intent.quantity > 1  # more than its 100 USD run's 1 oz
        assert pos.volume == intent.quantity / 100  # lots of 100 ounces
        assert D(0) < D(sized["risk_pct"]) <= D("0.5")
        # Option A beside it: the robots' trades on a SIMULATED 100 USD Cent book
        async with db.connect() as conn:
            robots_now = await telegram_robots.card(conn, h.env.clock.now())
        assert (
            "Its size: its own (learning run; results in R). No measured edge yet: it trades its "
            "probe size (0.5 % of its money)"
        ) in robots_now
        assert "Your 100 USD real account, SIMULATED" in robots_now
        assert "Robot A: 100" in robots_now and "SIMULATED 100 USD Cent book" in robots_now
        async with client_for(app) as c:
            await full_login(c, h.env.owner, h.env.clock)
            page = (await c.get("/gold/sim")).text
        assert "Your 100 USD real account, simulated" in page


async def _decided(h: Hfm, w: World, emus: dict[str, MT5Emulator]) -> list[str]:
    """A BUY signal on a new 15-minute candle, and Robot A's decision on it."""
    await w.candles("1h", RISING_HOURS, 3.0)
    await w.candles("15m", TURN_UP, 3.0)
    await _later(h, emus, 1)
    decided: list[str] = []
    for _ in range(50):
        decided = await trend_test.decide(h.env.db, h.env.clock.now())
        if decided:
            break
        await asyncio.sleep(0.05)
    return decided


def _limits(policy: Any, alias: str) -> tuple[Any, ...]:
    """A demo account's own loss and size limits, as the risk checks apply them."""
    x = policy.for_account(alias, "SANDBOX")
    return (
        x.max_drawdown_pct,
        x.max_open_risk_pct,
        x.max_order_notional,
        x.max_position_notional,
        x.max_gross_exposure,
    )


async def _account_stop(h: Hfm, settings: Settings, alias: str, pct: D, **tighter: object) -> None:
    """Its demo account's own stop in the risk policy at ``pct`` below its best (and any limit
    the owner made tighter)."""
    async with h.env.db.transaction() as conn:
        version, policy = await active_policy(conn)
        params = policy.model_dump()
        own = trend_test.account_limits(alias, learning=True).model_copy(
            update={"max_drawdown_pct": pct, **tighter}
        )
        params["account_limits"] = [
            x.model_dump() for x in policy.account_limits if x.account != alias
        ] + [own.model_dump()]
        await change_policy(
            conn,
            principal=principal_for(h.env.owner, h.env.clock),
            new_params=params,
            reason=f"its account's own stop at {pct} % below its best",
            now=h.env.clock.now(),
            settings=settings,
            expected_version=version,
        )


async def test_robot_a_s_learning_run_stops_for_good_30_percent_below_its_best_two_locks(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S139a (Qodo's P1 on S137+S138; the owner's approval of 2026-12-06, "two locks"): Robot A's
    learning run stops for good 30 % below its best since START, also while it is above the money
    it started with (where its 3,000 USD total stop does not act). Each lock is tested alone:
    its own decision step, and its demo account's own stop in the risk policy, set by START; a
    run started before S139a (its account at 60 %, as production's) gets it with the owner's code
    on the gold page."""
    h, emus, adapters, w = await _exness_world(settings, db)
    t1, t2 = emus[BRIDGE_EXNESS_1], emus[BRIDGE_EXNESS_2]
    spec = robot_setup.ROBOT_A
    app = create_app(settings, db=db, clock=h.env.clock)
    async with _terminals(h, emus, tmp_path) as (_, silent):
        old = await _start(h, spec, adapters[BRIDGE_EXNESS_2], settings)
        t2.balance = D(10_000)  # the owner's "Set balance" in their Exness Personal Area
        await _reported(t2)
        assert not (await h.env.svc.reconciler.reconcile(old.account_id, trigger="test")).passed
        async with client_for(app) as c:
            await full_login(c, h.env.owner, h.env.clock)
            page = (await c.get("/gold/sim")).text
            r = await c.post("/gold/test/start", data={"csrf_token": csrf_from(page)})
            assert r.status_code == 303
            page = (await c.get("/gold/sim")).text
        assert (
            "lost in all; and 30 % below its best since START; its demo account's own stop in "
            "the risk policy: 30 % below its best"
        ) in page
        assert "Set Robot A's account stop" not in page  # its START set it: nothing to press
        async with db.connect() as conn:
            (m,) = await robot_setup.running(conn, h.env.clock.now(), spec)
            account = await get_account(conn, account_id=m.account_id)
            _, policy = await active_policy(conn)
        assert policy.for_account(spec.alias, "SANDBOX").max_drawdown_pct == 30
        assert policy.drawdown_from(spec.alias, "SANDBOX") == m.granted_at  # its best from START
        assert (m.capital, m.total_limit) == (D(10_000), D(3_000))
        assert (await h.env.svc.reconciler.reconcile(account.id, trigger="test")).passed
        # Production since its START of 2026-12-06 (before S139a): its account's stop at 60 %;
        # and an order limit the owner made tighter, which the button must keep (Qodo's review)
        await _account_stop(h, settings, spec.alias, D(60), max_order_notional=D(50_000))
        # Its best since START, 14,500 (it gained 45 % and gave it back): back at 10,000 it is
        # 31.03 % below its best, and has lost nothing of the money it started with.
        await _later(h, emus, 120)
        async with db.transaction() as conn:
            await conn.execute(
                equity_snapshots.insert().values(
                    id=uuid7(),
                    account_id=account.id,
                    taken_at=h.env.clock.now(),
                    equity=D(14_500),
                    cash=D(14_500),
                    positions_value=D(0),
                    price_label="DELAYED",
                    is_simulated=False,
                )
            )
        await _later(h, emus, 60)
        async with db.connect() as conn:
            below = await trend_test.below_best(conn, account, m, h.env.clock.now())
            state = await account_state(conn, account, h.env.clock.now())
            _, policy = await active_policy(conn)
        assert below is not None and (below.equity, below.best) == (D(10_000), D(14_500))
        assert f"{below.pct:.2f}" == "31.03"
        r08 = loss_limits(state, policy.for_account(spec.alias, "SANDBOX"))
        assert r08.status == Status.PASS  # at 60 % the policy alone lets it trade
        robot_b = _limits(policy, robot_setup.ROBOT_B.alias)

        # Qodo's second review: the stop is latched on a new candle even while the venue's status
        # is too old for an order (that check only builds one); nothing is decided then
        can_see = trend_test.daily._checks_can_see

        async def stale(*_args: object) -> bool:
            return False

        monkeypatch.setattr(trend_test.daily, "_checks_can_see", stale)
        await w.candles("1h", RISING_HOURS, 3.0)
        await w.candles("15m", TURN_UP, 3.0)
        await _later(h, emus, 1)
        ctl = None
        for _ in range(50):
            assert await trend_test.decide(db, h.env.clock.now()) == []
            async with db.connect() as conn:
                ctl = await controls.get(conn, m.id)
            if ctl is not None and ctl.status == controls.LOSS_LIMIT:
                break
            await asyncio.sleep(0.05)
        assert ctl is not None and ctl.status == controls.LOSS_LIMIT
        monkeypatch.setattr(trend_test.daily, "_checks_can_see", can_see)

        # Lock 1 alone: its own step stops it for good, and tells the owner
        assert await _decided(h, w, emus) == [f"{m.id}:WAIT"]
        async with db.connect() as conn:
            ctl = await controls.get(conn, m.id)
            (why,) = (
                await conn.execute(
                    select(gold_hfm_decisions.c.reasons)
                    .where(gold_hfm_decisions.c.mandate_id == m.id)
                    .order_by(gold_hfm_decisions.c.bar.desc())
                    .limit(1)
                )
            ).one()
            told = [
                n.payload["text"]
                for n in await conn.execute(
                    select(notifications.c.payload).where(notifications.c.kind == "gold_sim")
                )
            ]
            sent = await conn.scalar(
                select(trade_intents.c.id).where(
                    trade_intents.c.details["mandate_id"].astext == str(m.id)
                )
            )
        assert ctl is not None and ctl.status == controls.LOSS_LIMIT
        assert ctl.status_reason.startswith(
            "its demo's equity 10,000.00 is 31.03 % below its best since START (14,500.00): a "
            "learning run stops for good 30 % below its best"
        )
        assert why[-1].startswith("WAIT — stopped for good: its demo's equity 10,000.00")
        assert any(t.startswith("Robot A (Exness demo 2): LOSS LIMIT — its demo's") for t in told)
        assert sent is None and not t2.positions and not t1.positions
        # the next candle: still stopped, it does not start again by itself
        await _later(h, emus, 15 * 60)
        assert await _decided(h, w, emus) == [f"{m.id}:WAIT"]
        # nor once its equity is back above the line (Qodo's second review)
        monkeypatch.setattr(trend_test, "breaker", lambda _b: None)
        await _later(h, emus, 15 * 60)
        assert await _decided(h, w, emus) == [f"{m.id}:WAIT"]
        async with db.connect() as conn:
            (why,) = (
                await conn.execute(
                    select(gold_hfm_decisions.c.reasons)
                    .where(gold_hfm_decisions.c.mandate_id == m.id)
                    .order_by(gold_hfm_decisions.c.bar.desc())
                    .limit(1)
                )
            ).one()
            sent = await conn.scalar(
                select(trade_intents.c.id).where(
                    trade_intents.c.details["mandate_id"].astext == str(m.id)
                )
            )
        assert why[-1].startswith("WAIT — loss limit: its demo's equity 10,000.00 is 31.03 %")
        assert sent is None

        # The page shows it stopped, and offers the second lock, with the owner's code
        async with client_for(app) as c:
            await full_login(c, h.env.owner, h.env.clock)
            page = (await c.get("/gold/sim")).text
            assert "stopped for good: its demo&#39;s equity 10,000.00 is 31.03 % below" in page
            assert "its demo account's own stop in the risk policy: 60 % below its best" in page
            assert "Set Robot A's account stop at 30 % below its best" in page
            r = await c.post("/gold/test/account-stop", data={"csrf_token": csrf_from(page)})
            assert r.status_code == 303 and r.headers["location"].startswith(
                "/gold/sim?stop=robot-a"
            )
            page = (await c.get("/gold/sim?stop=robot-a")).text
        assert "Robot A's demo account stops new trades 30 % below its best" in page
        assert "Set Robot A's account stop" not in page
        async with db.connect() as conn:
            _, policy = await active_policy(conn)
            state = await account_state(conn, account, h.env.clock.now())
        mine = policy.for_account(spec.alias, "SANDBOX")
        assert (mine.max_drawdown_pct, mine.max_order_notional) == (30, 50_000)  # only the stop
        assert policy.drawdown_from(spec.alias, "SANDBOX") == m.granted_at  # from its START
        assert _limits(policy, robot_setup.ROBOT_B.alias) == robot_b  # untouched
        r08 = loss_limits(state, policy.for_account(spec.alias, "SANDBOX"))
        assert r08.status == Status.FAIL and "drawdown 31.03% reached limit 30" in r08.message

        # Stopped with a trade still open while terminal 2 is silent: the card says both, as its
        # 24-hour exit needs the terminal (Qodo's second review)
        async def one_held(*_args: object) -> list[tuple[str, D]]:
            return [("an entry", D(1))]

        monkeypatch.setattr(board.hfm_demo, "_held_entries", one_held)
        async with db.connect() as conn:
            tt = await board.test_trader(conn, h.env.clock.now())
        assert tt.status[0] == board.STOPPED  # its terminal reports: its exit can run
        # Qodo's third review: as soon as its exit would wait (a report 20 s old), not a minute
        # later; no threshold overridden
        silent.add(BRIDGE_EXNESS_2)
        await asyncio.sleep(0.1)  # its loops see it
        h.env.clock.advance(seconds=20)
        async with db.connect() as conn:
            tt = await board.test_trader(conn, h.env.clock.now())
        assert tt.status[0] == board.ATTENTION
        assert tt.status[1].startswith("stopped for good: its demo's equity 10,000.00")
        assert "1 trade open, its stop-loss and target held by Exness" in tt.status[1]
        assert "bridge is not reporting: its 24-hour exit waits for it" in tt.status[1]

        # Qodo's third review: a risk policy that cannot be read leaves the card standing
        async def unreadable(*_args: object) -> tuple[D, bool]:
            raise ConflictError("no sound risk policy")

        monkeypatch.setattr(board.trend_test, "account_stop", unreadable)
        async with db.connect() as conn:
            tt = await board.test_trader(conn, h.env.clock.now())
        assert tt.status[0] == board.ATTENTION and tt.account_stop is None
        monkeypatch.undo()  # its terminal and its holdings as they are
        silent.discard(BRIDGE_EXNESS_2)
        await _later(h, emus, 1)

        # Lock 2 alone: without its own step's stop, the risk policy refuses the trade
        monkeypatch.setattr(trend_test, "breaker", lambda _b: None)
        async with db.transaction() as conn:
            await controls.set_status(
                conn, m.id, controls.RUNNING, "resumed", now=h.env.clock.now(), actor=controls.ACTOR
            )
        await _later(h, emus, 15 * 60)
        assert await _decided(h, w, emus) == [f"{m.id}:REFUSED"]
        async with db.connect() as conn:
            (why,) = (
                await conn.execute(
                    select(gold_hfm_decisions.c.reasons)
                    .where(gold_hfm_decisions.c.mandate_id == m.id)
                    .order_by(gold_hfm_decisions.c.bar.desc())
                    .limit(1)
                )
            ).one()
        assert "drawdown 31.03% reached limit 30" in why[-1]
        # The portfolio and the morning report show that same limit, its own, not the policy's (S141b).
        async with db.connect() as conn:
            report = await daily_report(conn, h.env.clock.now())
        assert "drawdown 31.03 of 30.00%" in report
        for _ in range(4):
            await h.env.svc.execution.run_cycle()
        assert not t2.positions and not t1.positions  # nothing reached either demo


def test_a_learning_run_s_own_stop_is_30_percent_below_its_best() -> None:
    """S139a: the first lock's line, 30 % below its best, R08's own formula."""
    assert trend_test.breaker(trend_test.BelowBest(D("10150.01"), D(14_500))) is None  # 29.99 %
    at = trend_test.breaker(trend_test.BelowBest(D(10_150), D(14_500)))  # 30.00 %
    assert at is not None and "30.00 % below its best since START (14,500.00)" in at
    assert trend_test.BelowBest(D(0), D(0)).pct == 0
    own = trend_test.account_limits("exness-demo-2", learning=True)
    assert own.max_drawdown_pct == trend_test.LEARNING_TOTAL_PCT == 30
    assert trend_test.account_limits("exness-demo-2").max_drawdown_pct == 60  # its 100 USD run


async def _snapshot(h: Hfm, account_id: uuid.UUID, equity: D) -> None:
    """An equity snapshot of the account now (its best, as R08 reads it)."""
    async with h.env.db.transaction() as conn:
        await conn.execute(
            equity_snapshots.insert().values(
                id=uuid7(),
                account_id=account_id,
                taken_at=h.env.clock.now(),
                equity=equity,
                cash=equity,
                positions_value=D(0),
                price_label="DELAYED",
                is_simulated=False,
            )
        )


async def test_a_new_learning_run_counts_its_account_s_best_from_its_own_start(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """S139a, Qodo's second review: its demo account's own stop (the second lock) counts its best
    from the run's START, as the run's own stop does. A new learning run on the same 10,000 (no
    money accepted or moved) is never stopped by the best of the run before it; a 30 % fall from
    a best after its own START is. The button never pins a limit the account takes from the
    policy: without its own limits it refuses."""
    h, emus, adapters, _w = await _exness_world(settings, db)
    t2 = emus[BRIDGE_EXNESS_2]
    spec = robot_setup.ROBOT_A
    app = create_app(settings, db=db, clock=h.env.clock)
    async with _terminals(h, emus, tmp_path):
        old = await _start(h, spec, adapters[BRIDGE_EXNESS_2], settings)
        t2.balance = D(10_000)  # the owner's "Set balance" in their Exness Personal Area
        await _reported(t2)
        assert not (await h.env.svc.reconciler.reconcile(old.account_id, trigger="test")).passed
        async with client_for(app) as c:
            await full_login(c, h.env.owner, h.env.clock)
            page = (await c.get("/gold/sim")).text
            r = await c.post("/gold/test/start", data={"csrf_token": csrf_from(page)})
            assert r.status_code == 303
        async with db.connect() as conn:
            (first,) = await robot_setup.running(conn, h.env.clock.now(), spec)
            account = await get_account(conn, account_id=first.account_id)
            restarted = await money_restarted_at(conn, account.id)
        assert (await h.env.svc.reconciler.reconcile(account.id, trigger="test")).passed
        # its first run's best, 14,500; back at 10,000: 31.03 % below it, refused
        await _later(h, emus, 120)
        await _snapshot(h, account.id, D(14_500))
        await _later(h, emus, 60)
        async with db.connect() as conn:
            state = await account_state(conn, account, h.env.clock.now())
            version, policy = await active_policy(conn)
        r08 = loss_limits(state, policy.for_account(spec.alias, "SANDBOX"))
        assert r08.status == Status.FAIL and "drawdown 31.03% reached limit 30" in r08.message

        # Qodo's P2: without its own limits (its START always sets them) the button refuses
        params = policy.model_dump()
        params["account_limits"] = [
            x.model_dump() for x in policy.account_limits if x.account != spec.alias
        ]
        async with db.transaction() as conn:
            version = await change_policy(
                conn,
                principal=principal_for(h.env.owner, h.env.clock),
                new_params=params,
                reason="Robot A's demo without its own limits (test)",
                now=h.env.clock.now(),
                settings=settings,
                expected_version=version,
            )
        async with client_for(app) as c:
            await full_login(c, h.env.owner, h.env.clock)
            page = (await c.get("/gold/sim")).text
            r = await c.post("/gold/test/account-stop", data={"csrf_token": csrf_from(page)})
        assert r.status_code == 409
        async with db.connect() as conn:
            assert (await active_policy(conn))[0] == version  # nothing pinned
            _, without_own = await active_policy(conn)

        # The owner STARTs a new learning run on the same 10,000: nothing to accept or move
        await _later(h, emus, 60)
        async with client_for(app) as c:
            await full_login(c, h.env.owner, h.env.clock)
            page = (await c.get("/gold/sim")).text
            r = await c.post("/gold/test/start", data={"csrf_token": csrf_from(page)})
            assert r.status_code == 303
        async with db.connect() as conn:
            (second,) = await robot_setup.running(conn, h.env.clock.now(), spec)
            again = await money_restarted_at(conn, account.id)
            state = await account_state(conn, account, h.env.clock.now())
            _, policy = await active_policy(conn)
        assert second.id != first.id and second.capital == D(10_000)
        assert again == restarted  # no money accepted or moved: its money did not restart
        assert policy.drawdown_from(spec.alias, "SANDBOX") == second.granted_at
        assert state.high_water_mark == D(10_000)  # the first run's 14,500 is not its best
        r08 = loss_limits(state, policy.for_account(spec.alias, "SANDBOX"))
        assert r08.status == Status.PASS  # its first entry may go
        # Qodo's third review: a check's history window comes from the policy it judges with,
        # not from a newer one read again (here the version before this START)
        async with db.connect() as conn:
            earlier = await account_state(conn, account, h.env.clock.now(), policy=without_own)
        assert earlier.high_water_mark == D(14_500)
        # ... and the button, pressed on a page read before this START, never moves this run's
        # boundary back to the earlier run's
        with pytest.raises(ConflictError, match="run changed"):
            async with db.transaction() as conn:
                await trend_test.stop_at_learning_pct(
                    conn,
                    principal=principal_for(h.env.owner, h.env.clock),
                    account=account,
                    since=first.granted_at,
                    now=h.env.clock.now(),
                    settings=settings,
                )
        async with db.connect() as conn:
            _, now_policy = await active_policy(conn)
        assert now_policy.drawdown_from(spec.alias, "SANDBOX") == second.granted_at

        # a 30 % fall from a best after its own START is refused
        await _later(h, emus, 120)
        await _snapshot(h, account.id, D(14_500))
        await _later(h, emus, 60)
        async with db.connect() as conn:
            state = await account_state(conn, account, h.env.clock.now())
        r08 = loss_limits(state, policy.for_account(spec.alias, "SANDBOX"))
        assert r08.status == Status.FAIL and "drawdown 31.03% reached limit 30" in r08.message


async def test_robot_a_s_account_stop_leaves_robot_b_s_approved_entry_to_be_sent(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """S139a, Qodo's review: an approval binds the rules that check its own account. Robot B's
    entry, approved and not yet sent when the owner sets Robot A's account stop, is still sent:
    Robot B's rules did not change (a change to the policy's own rules still voids it,
    tests/trading/test_acceptance.py's AT05)."""
    h, emus, adapters, w = await _exness_world(settings, db)
    t1, t2 = emus[BRIDGE_EXNESS_1], emus[BRIDGE_EXNESS_2]
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        await _setup(w)
        await _later(h, emus, 1)
        assert await hfm_demo.decide(db, h.env.clock.now()) == [f"{m.id}:PROPOSED"]
        async with db.connect() as conn:
            before, _ = await active_policy(conn)
        await _account_stop(h, settings, robot_setup.ROBOT_A.alias, D(30))  # Robot A's alone
        async with db.connect() as conn:
            after, _ = await active_policy(conn)
        assert after == before + 1
        for _ in range(4):
            await h.env.svc.execution.run_cycle()
        (pos,) = t1.positions.values()  # sent as approved
        assert pos.sl is not None and pos.tp is not None and not t2.positions


async def test_a_stop_and_the_sending_of_the_same_entry_never_deadlock(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """S139a, Qodo's second review: a stop withdraws a robot's entries in the order the sending
    of an entry locks them, the entry and then its approval, so the two never deadlock (which
    would undo the stop). Here the sending holds the entry; the stop waits for it; the sending
    then takes the approval and sends; the stop finds it sent and leaves it to finish."""
    h, emus, adapters, w = await _exness_world(settings, db)
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        await _setup(w)
        await _later(h, emus, 1)
        assert await hfm_demo.decide(db, h.env.clock.now()) == [f"{m.id}:PROPOSED"]
        async with db.connect() as conn:
            intent_id = await conn.scalar(
                select(trade_intents.c.id).where(
                    trade_intents.c.details["mandate_id"].astext == str(m.id),
                    trade_intents.c.status == "APPROVED",
                )
            )
        assert intent_id is not None
        stop_pid: list[int] = []

        async def stop() -> int:
            async with db.transaction() as conn:
                stop_pid.append(int(await conn.scalar(text("SELECT pg_backend_pid()"))))
                await conn.execute(text("SET LOCAL lock_timeout = '10s'"))
                return await controls.withdraw_entries(conn, m, "a stop", h.env.clock.now())

        async with db.transaction() as sending:
            await sending.execute(text("SET LOCAL lock_timeout = '10s'"))
            await sending.execute(
                select(trade_intents.c.id).where(trade_intents.c.id == intent_id).with_for_update()
            )
            task = asyncio.create_task(stop())
            waits = 0
            for _ in range(200):  # until the stop waits for the entry's lock
                if stop_pid:
                    # pg_stat_activity is read once per transaction unless cleared: each poll
                    # must see now, or a first poll before the wait hides it for good
                    await sending.execute(text("SELECT pg_stat_clear_snapshot()"))
                    waits = int(
                        await sending.scalar(
                            text(
                                "SELECT count(*) FROM pg_stat_activity "
                                "WHERE pid = :p AND wait_event_type = 'Lock'"
                            ),
                            {"p": stop_pid[0]},
                        )
                    )
                    if waits:
                        break
                await asyncio.sleep(0.05)
            assert waits == 1
            await sending.execute(
                select(approvals.c.id).where(approvals.c.intent_id == intent_id).with_for_update()
            )
            await sending.execute(
                update(approvals)
                .where(approvals.c.intent_id == intent_id, approvals.c.status == "ACTIVE")
                .values(status="CONSUMED", consumed_at=h.env.clock.now())
            )
            await sending.execute(
                update(trade_intents)
                .where(trade_intents.c.id == intent_id)
                .values(status="EXECUTING", updated_at=h.env.clock.now())
            )
        assert await asyncio.wait_for(task, 30) == 0  # sent: left to finish
        async with db.connect() as conn:
            (status,) = (
                await conn.execute(
                    select(trade_intents.c.status).where(trade_intents.c.id == intent_id)
                )
            ).one()
            states = {
                r.status
                for r in await conn.execute(
                    select(approvals.c.status).where(approvals.c.intent_id == intent_id)
                )
            }
        assert status == "EXECUTING" and states == {"CONSUMED"}


async def test_robot_b_s_stop_for_good_never_deadlocks_with_a_send_of_its_entry(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S141b: a send holds its entry and writes its audit record last. Robot B's stop takes its
    entries back before it writes its own record: holding the audit chain while it waited for that
    entry, it would have been undone, or have undone the send."""
    h, emus, adapters, w = await _exness_world(settings, db)
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        await _setup(w)
        await _later(h, emus, 1)
        assert await hfm_demo.decide(db, h.env.clock.now()) == [f"{m.id}:PROPOSED"]
        async with db.connect() as conn:
            intent_id = await conn.scalar(
                select(trade_intents.c.id).where(
                    trade_intents.c.details["mandate_id"].astext == str(m.id),
                    trade_intents.c.status == "APPROVED",
                )
            )
        assert intent_id is not None
        monkeypatch.setattr(
            controls, "judge", lambda *_a, **_k: (controls.SHUT[0], "its goal is reached")
        )
        await _setup(w)
        await _later(h, emus, 60)
        now = h.env.clock.now()
        async with db.transaction() as sending:
            await sending.execute(text("SET LOCAL lock_timeout = '10s'"))
            await sending.execute(
                select(trade_intents.c.id).where(trade_intents.c.id == intent_id).with_for_update()
            )
            stopping = asyncio.create_task(hfm_demo.decide(db, now))
            waits = 0
            for _ in range(400):  # until its stop waits for the entry
                # read afresh each time: pg_stat_activity is a snapshot per transaction, and a
                # first poll before the stop waits would hide its wait for good (the full check
                # of 2026-12-13)
                await sending.execute(text("SELECT pg_stat_clear_snapshot()"))
                waits = int(
                    await sending.scalar(
                        text(
                            "SELECT count(*) FROM pg_stat_activity WHERE "
                            "datname = current_database() AND wait_event_type = 'Lock'"
                        )
                    )
                )
                if waits:
                    break
                await asyncio.sleep(0.05)
            assert waits == 1
            await sending.execute(
                update(approvals)
                .where(approvals.c.intent_id == intent_id, approvals.c.status == "ACTIVE")
                .values(status="CONSUMED", consumed_at=now)
            )
            await sending.execute(
                update(trade_intents)
                .where(trade_intents.c.id == intent_id)
                .values(status="EXECUTING", updated_at=now)
            )
            await audit_record(  # the send's own record: the audit chain is free
                sending,
                action="trade.order_authorized",
                actor=principal_for(h.env.owner, h.env.clock).actor,
                occurred_at=now,
                entity_type="trade_intent",
                entity_id=intent_id,
                payload={},
            )
        (done,) = await asyncio.wait_for(stopping, 30)
        async with db.connect() as conn:
            ctl = await controls.get(conn, m.id)
        assert done.startswith(f"{m.id}:") and ctl is not None
        assert (ctl.status, ctl.status_reason) == (controls.SHUT[0], "its goal is reached")


async def _own_limits(h: Hfm, settings: Settings, alias: str, own: Any) -> None:
    """That account's own limits in the risk policy set to ``own`` (an ``AccountLimits``)."""
    async with h.env.db.transaction() as conn:
        version, policy = await active_policy(conn)
        params = policy.model_dump()
        params["account_limits"] = [
            x.model_dump() for x in policy.account_limits if x.account != alias
        ] + [own.model_dump()]
        await change_policy(
            conn,
            principal=principal_for(h.env.owner, h.env.clock),
            new_params=params,
            reason=f"{alias}'s own limits (test)",
            now=h.env.clock.now(),
            settings=settings,
            expected_version=version,
        )


async def test_an_approval_is_void_once_its_account_s_rules_changed_even_if_put_back(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """S139a, Qodo's third review: an approval binds the rules that check its own account, in
    every policy version since it was given. Robot B's entry, approved, then its account's
    rules tightened and put back before it is sent: it is not sent (R14), as before S139a."""
    h, emus, adapters, w = await _exness_world(settings, db)
    t1 = emus[BRIDGE_EXNESS_1]
    alias = robot_setup.ROBOT_B.alias
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        await _setup(w)
        await _later(h, emus, 1)
        assert await hfm_demo.decide(db, h.env.clock.now()) == [f"{m.id}:PROPOSED"]
        async with db.connect() as conn:
            before, policy = await active_policy(conn)
        mine = policy.own_limits_of(alias, "SANDBOX")
        assert mine is not None
        tighter = mine.model_copy(update={"max_drawdown_pct": mine.max_drawdown_pct - 10})
        await _own_limits(h, settings, alias, tighter)
        await _own_limits(h, settings, alias, mine)  # put back as they were
        async with db.connect() as conn:
            after, now_policy = await active_policy(conn)
        assert after == before + 2 and now_policy.own_limits_of(alias, "SANDBOX") == mine
        for _ in range(4):
            await h.env.svc.execution.run_cycle()
        assert not t1.positions  # not sent
        async with db.connect() as conn:
            row = (
                await conn.execute(
                    select(trade_intents.c.status, trade_intents.c.status_reason).where(
                        trade_intents.c.details["mandate_id"].astext == str(m.id)
                    )
                )
            ).one()
        assert row.status != "EXECUTED"
        assert "risk policy changed since approval" in (row.status_reason or "")


async def _waits_for_a_lock(conn: Any, pid: list[int]) -> bool:
    """Whether the other transaction (its backend ``pid``) waits for a lock now; counted, never
    a fixed sleep."""
    for _ in range(200):
        if pid:
            await conn.execute(text("SELECT pg_stat_clear_snapshot()"))  # read afresh each time
        if pid and await conn.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity WHERE pid = :p AND wait_event_type = 'Lock'"
            ),
            {"p": pid[0]},
        ):
            return True
        await asyncio.sleep(0.05)
    return False


@pytest.mark.parametrize("other", ["send", "revoke", "expiry", "emergency"])
async def test_a_robot_s_stop_never_deadlocks_with_whatever_else_holds_its_entry(
    settings: Settings, db: Database, tmp_path: Path, other: str
) -> None:
    """S139a, Qodo's third review: every writer of an entry and its approval takes its locks in
    one order (the authority state shared, the entry, its approval, then the audit chain; the
    emergency stop holds the authority state alone). A robot's stop for good (``latch``) meets a
    send that writes its audit record, the owner's revocation, the expiry sweep and the
    emergency stop on the same approved entry: both sides commit, never a deadlock (which would
    undo one of them)."""
    h, emus, adapters, w = await _exness_world(settings, db)
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        await _setup(w)
        await _later(h, emus, 1)
        assert await hfm_demo.decide(db, h.env.clock.now()) == [f"{m.id}:PROPOSED"]
        async with db.connect() as conn:
            intent_id, approval_id = (
                await conn.execute(
                    select(trade_intents.c.id, approvals.c.id)
                    .join(approvals, approvals.c.intent_id == trade_intents.c.id)
                    .where(
                        trade_intents.c.details["mandate_id"].astext == str(m.id),
                        trade_intents.c.status == "APPROVED",
                        approvals.c.status == "ACTIVE",
                    )
                )
            ).one()
        now = h.env.clock.now()
        pid: list[int] = []

        async def in_turn(step: Any) -> Any:
            async with db.transaction() as conn:
                pid.append(int(await conn.scalar(text("SELECT pg_backend_pid()"))))
                await conn.execute(text("SET LOCAL lock_timeout = '10s'"))
                return await step(conn)

        async def stop(conn: Any) -> None:
            await trend_test.latch(conn, m, "a stop for good", now)

        async def revoke(conn: Any) -> None:
            await revoke_approval(
                conn,
                principal=principal_for(h.env.owner, h.env.clock),
                approval_id=approval_id,
                reason="the owner revokes it",
                now=now,
            )

        async def expiry(conn: Any) -> dict[str, int]:
            return await expire_sweep(conn, now=now + timedelta(minutes=20))

        outcome: Any = None
        if other in ("send", "emergency"):
            # the other side holds the entry (a send) or the authority state and the approvals
            # (the emergency stop) first; the stop waits, then finishes after it
            async with db.transaction() as first:
                await first.execute(text("SET LOCAL lock_timeout = '10s'"))
                if other == "send":
                    await get_state(first, lock="share")
                    await first.execute(
                        select(trade_intents.c.id)
                        .where(trade_intents.c.id == intent_id)
                        .with_for_update()
                    )
                else:
                    await get_state(first, lock="update")
                    await first.execute(
                        update(approvals)
                        .where(approvals.c.status == "ACTIVE")
                        .values(status="REVOKED", status_reason="emergency stop")
                    )
                task = asyncio.create_task(in_turn(stop))
                assert await _waits_for_a_lock(first, pid)
                if other == "send":
                    await first.execute(
                        update(approvals)
                        .where(approvals.c.id == approval_id)
                        .values(status="CONSUMED", consumed_at=now)
                    )
                    await first.execute(
                        update(trade_intents)
                        .where(trade_intents.c.id == intent_id)
                        .values(status="EXECUTING", updated_at=now)
                    )
                    await audit_record(
                        first,
                        action="trade.authorized",
                        actor=controls.ACTOR,
                        occurred_at=now,
                        entity_type="trade_intent",
                        entity_id=intent_id,
                        payload={"test": "a send writes its audit record"},
                    )
                else:
                    await first.execute(
                        update(trade_intents)
                        .where(trade_intents.c.status.in_(["PROPOSED", "APPROVED"]))
                        .values(status="BLOCKED", status_reason="emergency stop", updated_at=now)
                    )
            await asyncio.wait_for(task, 30)
        else:
            # the stop holds the entry first; the owner's revocation or the expiry sweep waits
            # for it, then finds it withdrawn
            async with db.transaction() as first:
                await first.execute(text("SET LOCAL lock_timeout = '10s'"))
                await get_state(first, lock="share")
                await first.execute(
                    select(trade_intents.c.id)
                    .where(trade_intents.c.id == intent_id)
                    .with_for_update()
                )
                task = asyncio.create_task(in_turn(revoke if other == "revoke" else expiry))
                assert await _waits_for_a_lock(first, pid)
                await stop(first)
            if other == "revoke":
                with pytest.raises(ConflictError, match="only an unconsumed active approval"):
                    await asyncio.wait_for(task, 30)
            else:
                outcome = await asyncio.wait_for(task, 30)
        async with db.connect() as conn:
            ctl = await controls.get(conn, m.id)
            status = await conn.scalar(
                select(trade_intents.c.status).where(trade_intents.c.id == intent_id)
            )
            states = {
                r.status
                for r in await conn.execute(
                    select(approvals.c.status).where(approvals.c.intent_id == intent_id)
                )
            }
        assert ctl is not None and ctl.status == controls.LOSS_LIMIT  # the stop committed
        assert status == {"send": "EXECUTING", "emergency": "BLOCKED"}.get(other, "BLOCKED")
        assert states == {"CONSUMED"} if other == "send" else states == {"REVOKED"}
        if other == "expiry":
            assert outcome is not None  # the sweep committed too, finding it withdrawn


async def _in_turn(db: Database, pid: list[int], step: Any) -> Any:
    """``step`` in its own transaction, its backend's pid noted for ``_waits_for_a_lock``."""
    async with db.transaction() as conn:
        pid.append(int(await conn.scalar(text("SELECT pg_backend_pid()"))))
        await conn.execute(text("SET LOCAL lock_timeout = '10s'"))
        return await step(conn)


async def _next_minute(h: Hfm, w: World, emus: dict[str, MT5Emulator], bid: str, ask: str) -> None:
    """A minute later, a new 1-minute setup; gold at Exness and the reference quote at bid/ask."""
    await _later(h, emus, 59)
    await _setup(w)
    for emu in emus.values():
        emu.move("XAUUSD", bid, ask)
    await _later(h, emus, 1)
    await paxg(h.env.db, h.env.clock, bid, ask)


async def test_robot_b_s_profit_goal_never_deadlocks_with_the_emergency_stop(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S139a, Qodo's fourth review: Robot B reaches its profit goal, records its stop for good
    (its status and its audit record) and is about to withdraw its waiting entries when the
    owner presses the emergency stop. A robot's decision takes the authority state shared before
    it writes anything, so the emergency stop waits for the decision under way: both commit,
    never a deadlock (which would undo the emergency stop or the robot's stop)."""
    h, emus, adapters, w = await _exness_world(settings, db)
    t1 = emus[BRIDGE_EXNESS_1]
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        await _setup(w)
        await _later(h, emus, 1)
        assert await hfm_demo.decide(db, h.env.clock.now()) == [f"{m.id}:PROPOSED"]
        for _ in range(4):
            await h.env.svc.execution.run_cycle()
        (pos,) = t1.positions.values()
        assert pos.type == POSITION_TYPE_BUY
        # gold 3.00 higher: its floating gain passes a daily goal of 0.01 counted with it
        up = D(str(pos.price_open)) + 3
        async with db.transaction() as conn:
            await conn.execute(
                update(robot_controls)
                .where(robot_controls.c.mandate_id == m.id)
                .values(daily_target=D("0.01"), measure=controls.WITH_FLOATING)
            )
        await _next_minute(h, w, emus, str(up), str(up + D("0.30")))
        reached, go = asyncio.Event(), asyncio.Event()
        withdraw = controls.withdraw_entries

        async def at_the_barrier(conn: Any, *args: Any) -> int:
            reached.set()  # its stop has begun: its entries first (S141b), then its record
            await go.wait()
            return await withdraw(conn, *args)

        monkeypatch.setattr(controls, "withdraw_entries", at_the_barrier)
        now = h.env.clock.now()
        deciding = asyncio.create_task(hfm_demo.decide(db, now))
        await asyncio.wait_for(reached.wait(), 30)
        owner = principal_for(h.env.owner, h.env.clock)
        pid: list[int] = []

        async def emergency(conn: Any) -> Any:
            return await killswitch.activate(
                conn, actor=owner.actor, principal=owner, reason="the owner's stop", now=now
            )

        stopping = asyncio.create_task(_in_turn(db, pid, emergency))
        async with db.connect() as watch:
            assert await _waits_for_a_lock(watch, pid)  # for the decision under way
        go.set()
        assert await asyncio.wait_for(deciding, 30) == [f"{m.id}:EXIT"]
        await asyncio.wait_for(stopping, 30)
        async with db.connect() as conn:
            authority = await get_state(conn)
            ctl = await controls.get(conn, m.id)
        assert authority.mode is Mode.EMERGENCY_STOP  # the emergency stop committed
        assert ctl is not None and ctl.status == controls.TARGET_REACHED  # and the robot's stop
        assert "the daily profit goal of 0.01 is reached" in (ctl.status_reason or "")


async def test_the_expiry_sweep_never_deadlocks_with_a_robot_s_stop_across_its_entries(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S139a, Qodo's fourth review: the expiry sweep locks every entry it may touch in one pass,
    in id order. Robot B's older proposal has no approval and has expired; its newer entry's
    approval has expired. The sweep holds what it locked when a robot's stop for good comes for
    both: both commit, the stop stays, and neither entry can still be sent."""
    h, emus, adapters, w = await _exness_world(settings, db)
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        await _setup(w)
        await _later(h, emus, 1)
        assert await hfm_demo.decide(db, h.env.clock.now()) == [f"{m.id}:PROPOSED"]

        async def newest() -> uuid.UUID:
            async with db.connect() as conn:
                found = await conn.scalar(
                    select(trade_intents.c.id)
                    .where(trade_intents.c.details["mandate_id"].astext == str(m.id))
                    .order_by(trade_intents.c.id.desc())
                    .limit(1)
                )
            assert found is not None
            return found

        older = await newest()
        # the older one becomes a proposal without an approval, kept aside while the robot
        # makes its newer entry
        async with db.transaction() as conn:
            await conn.execute(
                update(approvals)
                .where(approvals.c.intent_id == older)
                .values(status="REVOKED", status_reason="a proposal without an approval")
            )
            await conn.execute(
                update(trade_intents).where(trade_intents.c.id == older).values(status="BLOCKED")
            )
        await _next_minute(h, w, emus, "4100.10", "4100.40")
        assert await hfm_demo.decide(db, h.env.clock.now()) == [f"{m.id}:PROPOSED"]
        newer = await newest()
        assert older < newer  # uuid7: the older entry has the lower id
        async with db.transaction() as conn:
            await conn.execute(
                update(trade_intents).where(trade_intents.c.id == older).values(status="PROPOSED")
            )
        later = h.env.clock.now() + timedelta(minutes=20)  # both expired, and the approval
        reached, go = asyncio.Event(), asyncio.Event()
        set_status = approval_flow.set_intent_status

        async def at_the_barrier(conn: Any, *args: Any, **kwargs: Any) -> Any:
            reached.set()  # the newer entry's approval is expired; the sweep holds its locks
            await go.wait()
            return await set_status(conn, *args, **kwargs)

        monkeypatch.setattr(approval_flow, "set_intent_status", at_the_barrier)

        async def sweep(conn: Any) -> dict[str, int]:
            return await expire_sweep(conn, now=later)

        async def stop(conn: Any) -> None:
            await trend_test.latch(conn, m, "a stop for good", later)

        sweeping = asyncio.create_task(_in_turn(db, [], sweep))
        await asyncio.wait_for(reached.wait(), 30)
        pid: list[int] = []
        stopping = asyncio.create_task(_in_turn(db, pid, stop))
        async with db.connect() as watch:
            assert await _waits_for_a_lock(watch, pid)  # for an entry the sweep holds
        go.set()
        assert await asyncio.wait_for(sweeping, 30) == {"approvals": 1, "intents": 2}
        await asyncio.wait_for(stopping, 30)
        async with db.connect() as conn:
            ctl = await controls.get(conn, m.id)
            status = {
                r.id: r.status
                for r in await conn.execute(
                    select(trade_intents.c.id, trade_intents.c.status).where(
                        trade_intents.c.id.in_([older, newer])
                    )
                )
            }
            active = await conn.scalar(
                select(func.count())
                .select_from(approvals)
                .where(approvals.c.intent_id.in_([older, newer]), approvals.c.status == "ACTIVE")
            )
        assert ctl is not None and ctl.status == controls.LOSS_LIMIT  # the stop committed
        assert status == {older: "EXPIRED", newer: "EXPIRED"} and active == 0  # never sent


async def _hfm_run_of_robot_b(h: Hfm, tmp_path: Path, settings: Settings) -> uuid.UUID:
    """Robot B running on its HFM demo before the move (its mandate and rules)."""
    async with bridge_running(h.env.db, h.env.clock, h.emu, tmp_path):
        await open_account(h, "100")
        async with h.env.db.transaction() as conn:
            old = await mandates.grant(
                conn,
                principal=principal_for(h.env.owner, h.env.clock),
                terms=hfm_demo.robot_b_terms("hfm-demo", hfm_demo.GOLD),
                now=h.env.clock.now(),
                settings=settings,
            )
            await controls.create(
                conn, controls.Controls(old), now=h.env.clock.now(), actor=robot_setup.ACTOR
            )
    return old


async def _run_state(db: Database, mandate_id: uuid.UUID) -> tuple[str, str, str]:
    async with db.connect() as conn:
        status = await conn.scalar(
            select(trading_mandates.c.status).where(trading_mandates.c.id == mandate_id)
        )
        ctl = await controls.get(conn, mandate_id)
        hfm = (await conn.execute(select(accounts).where(accounts.c.alias == "hfm-demo"))).one()
    assert status is not None and ctl is not None
    return status, ctl.status, hfm.status


async def test_the_move_waits_for_the_owners_start_then_ends_the_hfm_run(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """S128 (the owner, 2026-11-28: "do not silently switch Robot B from HFM to Exness"): its own
    Exness account opening by itself changes nothing on its HFM demo; the owner's START moves
    it: with nothing open there, that run ends and the HFM account is disabled (books kept)."""
    h, emus, adapters, _ = await _exness_world(settings, db)
    old = await _hfm_run_of_robot_b(h, tmp_path, settings)
    async with _terminals(h, emus, tmp_path):
        opened = await robot_setup.tick(
            h.env.db, h.env.clock, settings, adapters[BRIDGE_EXNESS_1], robot_setup.ROBOT_B
        )
        assert opened == "account opened"
        assert await _run_state(db, old) == ("ACTIVE", controls.RUNNING, "ACTIVE")  # unchanged
        await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
    assert await _run_state(db, old) == ("REVOKED", controls.RUNNING, "DISABLED")


async def test_an_hfm_run_with_a_trade_still_open_opens_nothing_more_until_it_closes(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S128: started on its Exness demo while a trade of its HFM run is still open (the broker
    holds that trade's stop and target): the HFM run is PAUSED, so it opens nothing more there,
    and ends once nothing of it is open."""
    h, emus, adapters, _ = await _exness_world(settings, db)
    old = await _hfm_run_of_robot_b(h, tmp_path, settings)
    flat = False

    async def _flat(*_: Any) -> bool:
        return flat

    monkeypatch.setattr(robot_setup, "_flat", _flat)
    async with _terminals(h, emus, tmp_path):
        await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        assert await _run_state(db, old) == ("ACTIVE", controls.PAUSED, "ACTIVE")
        flat = True  # its trade closed at the broker's stop or target
        await robot_setup.tick(
            h.env.db, h.env.clock, settings, adapters[BRIDGE_EXNESS_1], robot_setup.ROBOT_B
        )
    assert await _run_state(db, old) == ("REVOKED", controls.PAUSED, "DISABLED")


async def test_a_terminal_signed_in_to_another_account_reports_nothing_and_trades_nothing(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """Fail closed: terminal 1's bridge is bound to Robot B's own demo; signed in to another
    account it reports nothing, so no candle, no setup and no order comes from it."""
    h, emus, _, _ = await _exness_world(settings, db)
    t1 = emus[BRIDGE_EXNESS_1]
    async with _terminals(h, {BRIDGE_EXNESS_1: t1}, tmp_path) as (made, _):
        bridge = made[BRIDGE_EXNESS_1]
        t1.number = 99_999_999  # another account signed in on terminal 1
        assert not bridge.on_own_account()
        before = t1.reports
        await asyncio.sleep(0.3)
        assert t1.reports == before
    async with db.connect() as conn:
        setup = await robot_setup.status(
            conn, h.env.clock.now() + timedelta(seconds=90), robot_setup.ROBOT_B
        )
        received = await conn.scalar(
            select(bridge_state.c.received_at).where(bridge_state.c.bridge == BRIDGE_EXNESS_1)
        )
    assert setup.stage == "WAITING" and "not reporting" in setup.text
    assert received is not None


async def _alarm(db: Database, key: str) -> tuple[str, str | None] | None:
    async with db.connect() as conn:
        row = (
            await conn.execute(
                select(incidents.c.status, incidents.c.resolution).where(
                    incidents.c.dedup_key == key
                )
            )
        ).first()
    return None if row is None else (row.status, row.resolution)


async def test_a_moved_terminals_old_hfm_alarm_ends_once_its_bound_bridge_reports_its_demo(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """S130 (production, 2026-11-30): the owner signed terminal 1 in to Robot B's Exness demo while
    its old HFM bridge still ran. That bridge saw an account other than its HFM demo and raised
    the CRITICAL security alarm, which stops every account (R15); once it is gone it never reports
    again to clear it. The terminal's bound bridge reporting its own demo ends that alarm, only
    after the old bridge has been silent for two minutes (while it reports, its alarm stands)."""
    h, emus, _, _ = await _exness_world(settings, db)
    key = "trading.bridge_not_demo:hfm-demo"
    async with bridge_running(h.env.db, h.env.clock, h.emu, tmp_path):
        await open_account(h, "100")
        h.emu.number = 99_000_001  # the owner signs terminal 1 in to another (Exness) account
        await _reported(h.emu)
    assert await _alarm(db, key) == ("OPEN", None)
    async with db.connect() as conn:
        assert "SECURITY" in await critical_categories(conn)
    async with _terminals(h, emus, tmp_path):
        assert (await _alarm(db, key) or ("",))[0] == "OPEN"  # the old bridge reported just now
        await _later(h, emus, 150)  # it stays silent: the terminal's bridge was rebound
    status, why = await _alarm(db, key) or ("", None)
    assert status == "RESOLVED" and why is not None and "moved to exness-demo-1" in why
    async with db.connect() as conn:
        assert "SECURITY" not in await critical_categories(conn)


async def test_robot_a_s_learning_run_starts_right_after_the_balance_is_accepted_and_its_r_is_of_its_fills(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """S139b (Qodo's review of S137+S138). The owner accepts Exness's balance on the home page,
    then presses START before the next check: the run starts (accepting again would change
    nothing). Its trade fills at Exness's price, not at its limit; its result in R, and the edge
    that sizes it, are of what was really at risk: the filled ounces from the filled price to
    its stop."""
    from cosmic.gold import edge

    h, emus, adapters, w = await _exness_world(settings, db)
    t1, t2 = emus[BRIDGE_EXNESS_1], emus[BRIDGE_EXNESS_2]
    spec = robot_setup.ROBOT_A
    async with _terminals(h, emus, tmp_path):
        await _start(h, spec, adapters[BRIDGE_EXNESS_2], settings)
        t2.balance = D(10_000)
        await _reported(t2)
        async with db.connect() as conn:
            (account_id,) = (
                await conn.execute(select(accounts.c.id).where(accounts.c.alias == spec.alias))
            ).one()
        assert not (await h.env.svc.reconciler.reconcile(account_id, trigger="test")).passed
        async with db.transaction() as conn:  # the home page's "Accept balance", their code
            account = await get_account(conn, account_id=account_id)
            await venue_balance.accept(
                conn,
                account,
                actor=principal_for(h.env.owner, h.env.clock).actor,
                now=h.env.clock.now(),
            )
        await _later(h, emus, 1)
        app = create_app(settings, db=db, clock=h.env.clock)
        async with client_for(app) as c:
            await full_login(c, h.env.owner, h.env.clock)
            page = (await c.get("/gold/sim")).text
            assert "START Robot A's learning run with 10,000.00 USD" in page
            r = await c.post("/gold/test/start", data={"csrf_token": csrf_from(page)})
            assert r.status_code == 303
        async with db.connect() as conn:
            (m,) = await robot_setup.running(conn, h.env.clock.now(), spec)
            assert await venue_balance.amounts(conn, account) == (D(10_000), D(0))
        assert m.capital == D(10_000)
        assert (await h.env.svc.reconciler.reconcile(account_id, trigger="test")).passed
        # its trade: a BUY, filled at Exness's ask, below its limit (the ask + 0.30)
        await w.candles("1h", RISING_HOURS, 3.0)
        await w.candles("15m", TURN_UP, 3.0)
        await _later(h, emus, 1)
        decided: list[str] = []
        for _ in range(50):
            decided = await trend_test.decide(db, h.env.clock.now())
            if decided:
                break
            await asyncio.sleep(0.05)
        assert decided == [f"{m.id}:PROPOSED"]
        for _ in range(4):
            await h.env.svc.execution.run_cycle()
        (pos,) = t2.positions.values()
        assert not t1.positions
        # Exness closes it at its stop
        sl = D(str(pos.sl))
        t2.move("XAUUSD", str(sl - 1), str(sl - D("0.70")))
        await _later(h, emus, 1)
        review = None
        for _ in range(20):
            await h.env.svc.execution.run_cycle()
            await h.env.svc.reconciler.reconcile(account_id, trigger="test")
            async with db.connect() as conn:
                intent = (
                    await conn.execute(
                        select(trade_intents).where(
                            trade_intents.c.details["mandate_id"].astext == str(m.id)
                        )
                    )
                ).one()
                review = await conn.scalar(
                    select(post_trade_reviews.c.realized_pnl).where(
                        post_trade_reviews.c.intent_id == intent.id
                    )
                )
                entry = (
                    await conn.execute(
                        select(orders.c.filled_qty, orders.c.avg_fill_price).where(
                            orders.c.intent_id == intent.id, orders.c.purpose == "ENTRY"
                        )
                    )
                ).one()
            if review is not None:
                break
            await _later(h, emus, 1)
        assert review is not None
        net = D(str(review))
        stop = D(str(intent.management_plan["stop_loss"]["stop_price"]))
        assert entry.avg_fill_price != intent.limit_price  # filled better than its limit
        filled_r = (net / (entry.filled_qty * abs(entry.avg_fill_price - stop))).quantize(D("0.01"))
        planned_r = (net / (intent.quantity * abs(intent.limit_price - stop))).quantize(D("0.01"))
        assert filled_r != planned_r
        edge.forget()
        async with db.connect() as conn:
            measured = await edge.robot_a(conn, h.env.clock.now())
            card = await learning.card(conn, m)
        assert measured.stats is not None and measured.stats.n == 1
        assert measured.stats.mean_r == filled_r
        assert card is not None and card.trades == 1
        # the SIMULATED Cent book closes it when its exit filled, not when its review was written
        async with db.connect() as conn:
            exit_at = await conn.scalar(
                select(func.max(fills.c.filled_at))
                .select_from(fills.join(orders, orders.c.id == fills.c.order_id))
                .where(orders.c.intent_id == intent.id, orders.c.purpose != "ENTRY")
            )
            (replayed,) = await cent_book.demo_trades(conn, cent_book.ROBOTS[0])
        assert exit_at is not None and replayed.closed_at == exit_at
