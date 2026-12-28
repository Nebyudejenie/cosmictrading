"""Terminals 4 and 5 (S151a, the owner's request of 2026-12-22, ADR-061): Robot C's and Robot D's
own Exness demos, known to the server and dormant. Each terminal's token syncs only as its own
bridge; neither bridge ever makes the gold candles; both are demo adapters only, never real."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy import func, select

from cosmic.core.clock import FrozenClock
from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema import incidents, jobs
from cosmic.db.schema_market import fetch_runs, quotes, venue_status
from cosmic.db.schema_trading import accounts, bridge_state
from cosmic.sources.ingest import ensure_registry
from cosmic.trading import modes, venue_terms
from cosmic.trading.authority import LIVE_ADAPTERS
from cosmic.trading.bridge_sync import BridgeSync, apply_sync, first_reconnecting
from cosmic.trading.brokers import mt5_bridge
from cosmic.trading.brokers.mt5_bridge import (
    ADAPTER_EXNESS_4,
    ADAPTER_EXNESS_5,
    BRIDGE_EXNESS,
    BRIDGE_EXNESS_1,
    BRIDGE_EXNESS_2,
    BRIDGE_EXNESS_4,
    BRIDGE_EXNESS_5,
    BRIDGE_REAL,
    feeds_market,
    market_bridge,
)
from cosmic.trading.context_builder import critical_categories
from cosmic.trading.jobs import open_sandbox
from cosmic.trading.sandbox import SANDBOXES
from cosmic.web.app import create_app
from cosmic.web.routes.bridge import TERMINALS
from tests.e2e.test_bridge_sync import fast
from tests.helpers import client_for, csrf_from, full_login, make_user
from tests.mt5_emulator import MT5Emulator
from tests.trading.test_hfm_two_bridges import _snapshot

# The product as it ships: Exness's gold is the market data, HFM's code dormant.
pytestmark = [pytest.mark.exness_market, pytest.mark.hfm_dormant]

TOKEN_4 = "terminal-4-token-" + "4" * 40
TOKEN_5 = "terminal-5-token-" + "5" * 40
TOKEN_2 = "terminal-2-token-" + "2" * 40


def test_terminals_4_and_5_are_robot_c_and_robot_d_demos_and_never_real() -> None:
    assert mt5_bridge.SLOTS[BRIDGE_EXNESS_4].label == "Terminal 4 · Exness demo (Robot C)"
    assert mt5_bridge.SLOTS[BRIDGE_EXNESS_5].label == "Terminal 5 · Exness demo (Robot D)"
    for bridge, adapter in (
        (BRIDGE_EXNESS_4, ADAPTER_EXNESS_4),
        (BRIDGE_EXNESS_5, ADAPTER_EXNESS_5),
    ):
        spec = mt5_bridge.BRIDGES[bridge]
        assert (spec.adapter, spec.venue, spec.primary) == (adapter, "EXNESS", False)
        assert mt5_bridge.SLOTS[bridge].kind == "DEMO"
        assert mt5_bridge.SLOTS[bridge].brokers == frozenset({"EXNESS"})
        assert bridge in mt5_bridge.EXNESS_DEMOS
        assert mt5_bridge.BY_ADAPTER[adapter].name == bridge
        # a demo adapter only: virtual funds as a SANDBOX, real money as nothing at all
        assert modes.environment_of("SANDBOX", adapter).code == "DEMO"
        assert modes.environment_of("LIVE", adapter).code == "LIVE"  # unknown: never safer
        assert adapter not in LIVE_ADAPTERS
        assert adapter in SANDBOXES and SANDBOXES[adapter].venue == "EXNESS"
        assert venue_terms.protection_terms(adapter) is venue_terms.PROTECTION["exness_mt5_demo_2"]
    # the real account's read-only bridge is still no trading bridge, and has no adapter
    assert BRIDGE_REAL not in mt5_bridge.BRIDGES and mt5_bridge.SLOTS[BRIDGE_REAL].adapter is None


def test_each_new_terminal_has_its_own_token_for_its_own_bridge_only() -> None:
    tokens = dict(TERMINALS)
    assert tokens["exness_demo4_token"] == (BRIDGE_EXNESS_4,)
    assert tokens["exness_demo5_token"] == (BRIDGE_EXNESS_5,)
    for key, names in TERMINALS:  # no other terminal's token may sync as 4 or 5
        if key not in ("exness_demo4_token", "exness_demo5_token"):
            assert not {BRIDGE_EXNESS_4, BRIDGE_EXNESS_5} & set(names), key


async def test_terminals_4_and_5_sync_only_as_themselves(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    emu4, emu5 = MT5Emulator(number=44444444), MT5Emulator(number=55555555)
    clock = FrozenClock(datetime.fromtimestamp(emu4.now_ms / 1000, tz=UTC))
    async with db.transaction() as conn:
        await ensure_registry(conn, clock.now())
    configured = settings.model_copy(
        update={
            "exness_demo4_token": SecretStr(TOKEN_4),
            "exness_demo5_token": SecretStr(TOKEN_5),
            "hfm_bridge2_token": SecretStr(TOKEN_2),
        }
    )
    async with client_for(create_app(configured, db=db, clock=clock)) as c:
        auth4 = {"Authorization": f"Bearer {TOKEN_4}"}
        auth5 = {"Authorization": f"Bearer {TOKEN_5}"}
        auth2 = {"Authorization": f"Bearer {TOKEN_2}"}
        r = await c.post(
            "/bridge/v1/sync", json=_snapshot(emu4, BRIDGE_EXNESS_4, tmp_path), headers=auth4
        )
        assert r.status_code == 200 and r.json()["commands"] == []
        r = await c.post(
            "/bridge/v1/sync", json=_snapshot(emu5, BRIDGE_EXNESS_5, tmp_path), headers=auth5
        )
        assert r.status_code == 200 and r.json()["commands"] == []
        for auth, others in (
            (
                auth4,
                (BRIDGE_EXNESS_5, BRIDGE_EXNESS_2, BRIDGE_EXNESS_1, BRIDGE_EXNESS, BRIDGE_REAL),
            ),
            (
                auth5,
                (BRIDGE_EXNESS_4, BRIDGE_EXNESS_2, BRIDGE_EXNESS_1, BRIDGE_EXNESS, BRIDGE_REAL),
            ),
            (auth2, (BRIDGE_EXNESS_4, BRIDGE_EXNESS_5)),  # Robot A's terminal never as C's or D's
        ):
            for other in others:
                r = await c.post(
                    "/bridge/v1/sync", json=_snapshot(emu4, other, tmp_path), headers=auth
                )
                assert r.status_code == 403, (other, r.status_code)
        r = await c.post(
            "/bridge/v1/sync",
            json=_snapshot(emu4, BRIDGE_EXNESS_4, tmp_path),
            headers={"Authorization": "Bearer nope"},
        )
        assert r.status_code == 401
    async with db.connect() as conn:
        stored = {r.bridge for r in await conn.execute(select(bridge_state.c.bridge))}
    assert stored == {BRIDGE_EXNESS_4, BRIDGE_EXNESS_5}


async def test_terminals_4_and_5_never_make_the_gold_candles(db: Database) -> None:
    """Their prices are their own demo's, for their own orders: the candles every robot reads
    keep coming from terminals 1, 2 and 3, even when 4 and 5 are the only ones reporting."""
    assert mt5_bridge.MARKET_BRIDGES == (BRIDGE_EXNESS_1, BRIDGE_EXNESS_2, BRIDGE_EXNESS)
    assert mt5_bridge.market_bridges() == mt5_bridge.MARKET_BRIDGES
    now = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)
    async with db.transaction() as conn:
        for name in (BRIDGE_EXNESS_4, BRIDGE_EXNESS_5):
            await conn.execute(
                bridge_state.insert().values(bridge=name, received_at=now, snapshot={})
            )
    async with db.connect() as conn:
        for name in (BRIDGE_EXNESS_4, BRIDGE_EXNESS_5):
            assert not await feeds_market(conn, name, now), name
        assert await market_bridge(conn, now) == BRIDGE_EXNESS_1


@pytest.mark.parametrize(
    ("adapter", "robot"), [(ADAPTER_EXNESS_4, "ROBOT_C"), (ADAPTER_EXNESS_5, "ROBOT_D")]
)
def test_only_robot_c_uses_terminal_4_and_only_robot_d_terminal_5(
    adapter: str, robot: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S151d: each on its own terminal; Robot A's and Robot B's adapters are unchanged."""
    from cosmic.gold import robot_setup
    from cosmic.market import hfm_candles
    from cosmic.trading import mandates

    assert adapter not in mandates.ROBOT_A_ADAPTERS
    monkeypatch.setattr(hfm_candles, "FEED", hfm_candles.EXNESS)
    assert [s.key for s in robot_setup.robots() if s.adapter == adapter] == [robot]


def test_neither_new_terminal_ever_feeds_exness_market() -> None:
    """A review: their reports never write the prices, symbol rules or status every robot on
    Exness reads (R10); terminals 1 to 3 still do."""
    assert not mt5_bridge.BRIDGES[BRIDGE_EXNESS_4].feeds_venue
    assert not mt5_bridge.BRIDGES[BRIDGE_EXNESS_5].feeds_venue
    for name in (BRIDGE_EXNESS, BRIDGE_EXNESS_1, BRIDGE_EXNESS_2):
        assert mt5_bridge.BRIDGES[name].feeds_venue, name
    assert frozenset({ADAPTER_EXNESS_4, ADAPTER_EXNESS_5}) == mt5_bridge.ROBOT_OPENED


def _sync(emu: MT5Emulator, name: str, tmp: Path, **account: Any) -> BridgeSync:
    """The bridge's own report, bound to its demo (bridge 15), with ``account`` changed."""
    snap = _snapshot(emu, name, tmp)
    snap["terminal"]["only_account"] = True
    snap["account"].update(account)
    return BridgeSync.model_validate(json.loads(json.dumps(snap)))


async def _count(db: Database, table: Any) -> int:
    async with db.connect() as conn:
        return int(await conn.scalar(select(func.count()).select_from(table)) or 0)


async def test_their_reports_never_write_exness_shared_prices_rules_or_status(
    db: Database, tmp_path: Path
) -> None:
    """A review: while no account is opened on terminal 4 its USD demo counts as "demo", and its
    reports used to write Exness's shared quotes, rules and venue status (whichever bridge came
    first won). Now only its own state is kept; terminal 1's report still writes them."""
    emu = MT5Emulator(number=44444444)
    clock = FrozenClock(datetime.fromtimestamp(emu.now_ms / 1000, tz=UTC))
    async with db.transaction() as conn:
        await ensure_registry(conn, clock.now())
    for name in (BRIDGE_EXNESS_4, BRIDGE_EXNESS_5):
        assert await apply_sync(db, clock, _sync(emu, name, tmp_path)) == []
    assert (await _count(db, fetch_runs), await _count(db, quotes)) == (0, 0)
    assert await _count(db, venue_status) == 0
    assert await _count(db, bridge_state) == 2
    await apply_sync(db, clock, _sync(emu, BRIDGE_EXNESS_1, tmp_path))  # the control
    assert await _count(db, fetch_runs) > 0 and await _count(db, venue_status) > 0


OWN: dict[str, Any] = {"trade_mode": "DEMO", "currency": "", "fingerprint": "f4"}


def test_a_bound_new_terminal_reconnecting_before_its_account_is_opened() -> None:
    """A review: ``reconnecting`` needs an opened account, and C's and D's open only in S151d."""
    bound = {"only_account": True}
    assert first_reconnecting(BRIDGE_EXNESS_4, bound, OWN, None)
    assert first_reconnecting(BRIDGE_EXNESS_5, bound, {**OWN, "currency": None}, None)
    for name, terminal, account, expected in (
        (BRIDGE_EXNESS_4, bound, {**OWN, "currency": "USD"}, None),  # complete: plain demo
        (BRIDGE_EXNESS_4, bound, {**OWN, "currency": "USC"}, None),
        (BRIDGE_EXNESS_4, bound, {**OWN, "trade_mode": "REAL"}, None),
        (BRIDGE_EXNESS_4, bound, {**OWN, "trade_mode": None}, None),
        (BRIDGE_EXNESS_4, bound, {**OWN, "fingerprint": None}, None),
        (BRIDGE_EXNESS_4, {"only_account": False}, OWN, None),  # an unbound bridge
        (BRIDGE_EXNESS_4, {}, OWN, None),
        (BRIDGE_EXNESS_4, bound, OWN, "f4"),  # opened: ``reconnecting`` decides then
        (BRIDGE_REAL, bound, OWN, None),
        ("hfm-demo-2", bound, OWN, None),
        (BRIDGE_EXNESS_4, bound, {}, None),
    ):
        assert not first_reconnecting(name, terminal, account, expected), (name, terminal, account)


@pytest.mark.parametrize(
    ("change", "only_account", "critical"),
    [
        ({"currency": ""}, True, False),  # MT5's full synchronization: a note, not the alarm
        ({"currency": "", "trade_mode": "REAL"}, True, True),
        ({"currency": "USC"}, True, True),
        ({"currency": ""}, False, True),  # not bound: nothing vouched for the account
    ],
)
async def test_a_reconnect_on_a_new_terminal_never_stops_every_account(
    db: Database, tmp_path: Path, change: dict[str, Any], only_account: bool, critical: bool
) -> None:
    """The CRITICAL SECURITY alarm stops Robot A's and Robot B's accounts too (R15): a reconnect
    on terminal 4 before C's account exists must not raise it; anything else still does."""
    emu = MT5Emulator(number=44444444)
    clock = FrozenClock(datetime.fromtimestamp(emu.now_ms / 1000, tz=UTC))
    async with db.transaction() as conn:
        await ensure_registry(conn, clock.now())
    sync = _sync(emu, BRIDGE_EXNESS_4, tmp_path, **change)
    sync.terminal["only_account"] = only_account
    assert await apply_sync(db, clock, sync) == []
    async with db.connect() as conn:
        key = await conn.scalar(
            select(incidents.c.severity).where(
                incidents.c.dedup_key == f"trading.bridge_not_demo:{BRIDGE_EXNESS_4}",
                incidents.c.status != "RESOLVED",
            )
        )
        stops = await critical_categories(conn)
    assert (key == "CRITICAL") is critical
    assert ("SECURITY" in stops) is critical


async def test_the_fast_lane_takes_each_new_token_only_as_its_own_bridge(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    emu = MT5Emulator()
    configured = settings.model_copy(
        update={"exness_demo4_token": SecretStr(TOKEN_4), "exness_demo5_token": SecretStr(TOKEN_5)}
    )
    async with client_for(create_app(configured, db=db)) as c:
        body = fast(emu, tmp_path)
        for token, other in ((TOKEN_4, BRIDGE_EXNESS_1), (TOKEN_5, BRIDGE_EXNESS_4)):
            r = await c.post(
                "/bridge/v1/fast",
                json={**body, "bridge": other},
                headers={"Authorization": f"Bearer {token}"},
            )
            assert r.status_code == 403, (other, r.status_code)


@pytest.mark.parametrize("adapter", [ADAPTER_EXNESS_4, ADAPTER_EXNESS_5])
async def test_their_demos_are_never_opened_by_hand(
    settings: Settings, db: Database, adapter: str
) -> None:
    """A review: the Operations page offered an "Open ... account" form for them. Their robot's
    own setup opens each (S151d); the page shows no form, and its route refuses one."""
    from cosmic.web.routes.trading import SANDBOX_TEXT

    assert "nothing uses it yet" in SANDBOX_TEXT[adapter]["note"]
    clock = FrozenClock(datetime(2026, 12, 29, 10, 0, tzinfo=UTC))
    owner = await make_user(db, clock)
    async with client_for(create_app(settings, db=db, clock=clock)) as c:
        await full_login(c, owner, clock)
        page = (await c.get("/ops")).text
        assert f'name="adapter" value="{adapter}"' not in page
        assert "Opened by the robot's own setup, in a later release; never by hand." in page
        r = await c.post(
            "/ops/sandbox-account",
            data={
                "csrf_token": csrf_from(page),
                "alias": "robot-c",
                "capital": "10000",
                "adapter": adapter,
            },
        )
        assert r.status_code == 422
    async with db.connect() as conn:
        assert not await conn.scalar(
            select(func.count())
            .select_from(jobs)
            .where(jobs.c.kind == "trading.open_sandbox_account")
        )


@pytest.mark.parametrize("adapter", [ADAPTER_EXNESS_4, ADAPTER_EXNESS_5])
async def test_the_worker_never_opens_their_demos_by_hand(
    settings: Settings, db: Database, adapter: str
) -> None:
    """The worker refuses a queued hand opening too (an incident says why; nothing is made)."""
    from tests.trading.test_sandbox import build, count

    sbx = await build(settings, db, passed=False, open_account=False)
    payload = {"alias": "robot-c", "managed_capital": "10000", "adapter": adapter}
    assert await open_sandbox(sbx.ctx, payload) is None
    assert await count(db, accounts) == 0
    assert await count(db, incidents, incidents.c.dedup_key == "trading.sandbox_not_opened:robot-c")
