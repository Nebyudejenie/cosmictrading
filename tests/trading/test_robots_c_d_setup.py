"""S151d (ADR-061): Robot C's and Robot D's own Exness demos open by themselves on terminals 4 and
5, with their whole balance, and trade nothing: they have no START until their cards (S151e).
Through the real bridge program against emulated MT5 terminals, as the product ships."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from cosmic.core.config import Settings
from cosmic.core.errors import ConflictError
from cosmic.core.ids import uuid7
from cosmic.db.engine import Database
from cosmic.db.schema import notifications
from cosmic.db.schema_execution import trading_mandates
from cosmic.db.schema_gold import robot_starts
from cosmic.db.schema_trading import accounts, bridge_state, broker_contract_runs
from cosmic.gold import robot_setup
from cosmic.trading import ledger, sandbox
from cosmic.trading.brokers.base import VenueBalance
from cosmic.trading.brokers.binance_check import Step
from cosmic.trading.brokers.mt5_bridge import (
    ADAPTER_EXNESS,
    ADAPTER_EXNESS_1,
    ADAPTER_EXNESS_2,
    BRIDGE_EXNESS,
    BRIDGE_EXNESS_4,
    BRIDGE_EXNESS_5,
    BRIDGE_REAL,
)
from tests.helpers import principal_for
from tests.trading.test_hfm import Hfm
from tests.trading.test_robots_on_exness import _exness, _exness_world, _reported, _terminals

pytestmark = [pytest.mark.keeps_binance_paused, pytest.mark.exness_market]
C, SPEC_D = robot_setup.ROBOT_C, robot_setup.ROBOT_D
BOTH = pytest.mark.parametrize("spec", [C, SPEC_D], ids=["C", "D"])
OTHER = {C.key: SPEC_D, SPEC_D.key: C}


async def _tick(h: Hfm, settings: Settings, spec: robot_setup.Spec, adapter: Any = None) -> Any:
    return await robot_setup.tick(h.env.db, h.env.clock, settings, adapter, spec)


async def _told(h: Hfm) -> list[str]:
    async with h.env.db.connect() as conn:
        rows = await conn.execute(
            select(notifications.c.payload)
            .where(notifications.c.channel == "PORTAL")
            .order_by(notifications.c.id)
        )
    return [str(r.payload.get("text", "")) for r in rows if "SETUP" in str(r.payload)]


async def _count(h: Hfm, table: Any, *where: Any) -> int:
    async with h.env.db.connect() as conn:
        return int(await conn.scalar(select(func.count()).select_from(table).where(*where)) or 0)


async def _reports(h: Hfm, bridge: str, *, bound: Any = True, **account: Any) -> None:
    """What a terminal's bridge last reported, written as its report leaves it."""
    snapshot: dict[str, Any] = {
        "terminal": {} if bound is None else {"only_account": bound},
        "account": {"trade_mode": "DEMO", "currency": "USD", "fingerprint": "its-own"} | account,
    }
    values = {"received_at": h.env.clock.now(), "snapshot": snapshot}
    async with h.env.db.transaction() as conn:
        await conn.execute(
            pg_insert(bridge_state)
            .values(bridge=bridge, **values)
            .on_conflict_do_update(index_elements=[bridge_state.c.bridge], set_=values)
        )


async def _open(h: Hfm, alias: str, adapter: str, login: str) -> None:
    """An account opened in the books on that MT5 login, its safety check passed."""
    now = h.env.clock.now()
    async with h.env.db.transaction() as conn:
        await sandbox.record_contract_run(
            conn,
            steps=[Step("all", True)],
            key_fingerprint=login,
            code_version="test",
            started_at=now,
            finished_at=now,
            actor=robot_setup.ACTOR,
            adapter=adapter,
        )
        await sandbox.open_sandbox_account(
            conn,
            alias=alias,
            managed_capital=D(100),
            balances=[VenueBalance("USD", D(100), D(100))],
            key_fingerprint=login,
            now=now,
            actor=robot_setup.ACTOR,
            adapter=adapter,
        )


async def _nothing_opened(h: Hfm, spec: robot_setup.Spec) -> None:
    assert await _count(h, accounts, accounts.c.broker_adapter == spec.adapter) == 0
    assert (
        await _count(h, broker_contract_runs, broker_contract_runs.c.adapter == spec.adapter) == 0
    )


@pytest.mark.parametrize("money", ["10000.00", "12345.67"])
@BOTH
async def test_each_opens_by_itself_with_its_whole_balance_and_never_trades(
    settings: Settings, db: Database, tmp_path: Path, spec: robot_setup.Spec, money: str
) -> None:
    more = {
        BRIDGE_EXNESS_4: _exness(44_440_004, D(money)),
        BRIDGE_EXNESS_5: _exness(55_550_005, D(money)),
    }
    h, emus, adapters, _ = await _exness_world(settings, db, more=more)
    async with _terminals(h, emus, tmp_path):
        assert await _tick(h, settings, spec, adapters[spec.bridge]) == "account opened"
        assert await _tick(h, settings, spec, adapters[spec.bridge]) is None
    async with db.connect() as conn:
        account = (
            await conn.execute(select(accounts).where(accounts.c.broker_adapter == spec.adapter))
        ).one()
        cash = (await ledger.balances(conn, account.id))[("CASH", "USD")]
        setup = await robot_setup.status(conn, h.env.clock.now(), spec)
    assert (account.alias, account.kind, account.status) == (spec.alias, "SANDBOX", "ACTIVE")
    assert cash == D(money) and setup.stage == "READY"
    runs = broker_contract_runs.c
    assert await _count(h, broker_contract_runs, runs.status == "PASSED") == 1
    assert await _count(h, broker_contract_runs, runs.adapter == spec.adapter) == 1
    assert await _count(h, trading_mandates) == 0 and await _count(h, robot_starts) == 0
    for name, emu in emus.items():
        assert not emu.positions and not emu.orders, name  # the check's order was cancelled
    told = await _told(h)
    opened = next(x for x in told if "own demo account is open" in x)
    assert f"({spec.alias}, {D(money):,.2f} USD managed, its demo's whole balance)" in opened
    assert "trades nothing until its START" in opened and "Press START" not in opened


@BOTH
async def test_each_refuses_an_mt5_login_that_is_not_its_own(
    settings: Settings, db: Database, spec: robot_setup.Spec
) -> None:
    """An account opened in the books on that login (A's, B's, the other's, the owner's)."""
    h, _, _, _ = await _exness_world(settings, db)
    holders = {
        ADAPTER_EXNESS_2: ("exness-demo-2", "Robot A's"),
        ADAPTER_EXNESS_1: ("exness-demo-1", "Robot B's"),
        OTHER[spec.key].adapter: (OTHER[spec.key].alias, f"{OTHER[spec.key].name}'s"),
        ADAPTER_EXNESS: ("exness-demo", "your own demo on terminal 3"),
    }
    for n, (adapter, (alias, whose)) in enumerate(holders.items(), start=1):
        login = f"{n:016x}"
        await _open(h, alias, adapter, login)
        await _reports(h, spec.bridge, fingerprint=login)
        assert await _tick(h, settings, spec) == "waiting"
        assert f"signed in to {alias}'s account ({whose})" in (await _told(h))[-1]
    await _nothing_opened(h, spec)


async def test_robots_a_and_b_are_told_about_each_other_as_before(
    settings: Settings, db: Database
) -> None:
    """Their words before S151d, and none of C's and D's extra conditions (an unbound report)."""
    a, b = robot_setup.ROBOT_A, robot_setup.ROBOT_B
    h, _, _, _ = await _exness_world(settings, db)
    await _open(h, b.alias, b.adapter, "b" * 16)
    await _reports(h, a.bridge, bound=None, fingerprint="b" * 16)
    assert await _tick(h, settings, a) == "waiting"
    assert (await _told(h))[-1] == (
        "ROBOT A SETUP — terminal 2 is signed in to exness-demo-1's account (Robot B's): each "
        "robot has its own account, so sign terminal 2 in to Robot A's own demo."
    )
    await _reports(h, a.bridge, bound=None, fingerprint="a" * 16)
    assert await _tick(h, settings, a) == "market closed"


@BOTH
async def test_each_refuses_a_login_another_terminal_reports_now(
    settings: Settings, db: Database, spec: robot_setup.Spec
) -> None:
    h, _, _, _ = await _exness_world(settings, db)
    await _reports(h, spec.bridge)
    for bridge, label in ((BRIDGE_REAL, "Terminal 3"), (BRIDGE_EXNESS, "")):
        await _reports(h, bridge)
        assert await _tick(h, settings, spec) == "waiting"
        last = (await _told(h))[-1]
        assert f"reports the same MT5 login as {spec.terminal}" in last and label in last
        await _reports(h, bridge, fingerprint="another")
    assert len(await _told(h)) == 2  # each told, not one for both
    async with db.transaction() as conn:  # an old report of that login says nothing of now
        await conn.execute(
            bridge_state.update()
            .where(bridge_state.c.bridge == BRIDGE_REAL)
            .values(
                received_at=h.env.clock.now() - timedelta(hours=1),
                snapshot={"account": {"fingerprint": "its-own"}},
            )
        )
        assert (await robot_setup._terminal(conn, h.env.clock.now(), spec))[0] is not None
    await _nothing_opened(h, spec)


@pytest.mark.parametrize(
    ("report", "why"),
    [
        ({"trade_mode": "REAL"}, "is not signed in to a demo account in US dollars"),
        ({"trade_mode": "CONTEST"}, "is not signed in to a demo account in US dollars"),
        ({"currency": "USC"}, "is not signed in to a demo account in US dollars"),
        ({"currency": "EUR"}, "is not signed in to a demo account in US dollars"),
        ({"bound": False}, "is not bound to"),
        ({"bound": None}, "is not bound to"),
        ({"bound": "yes"}, "is not bound to"),
        ({"fingerprint": ""}, "names no MT5 login"),
    ],
)
@BOTH
async def test_each_waits_on_any_report_that_is_not_its_own_bound_usd_demo(
    settings: Settings, db: Database, spec: robot_setup.Spec, report: dict[str, Any], why: str
) -> None:
    h, _, _, _ = await _exness_world(settings, db)
    await _reports(h, spec.bridge, **report)
    assert await _tick(h, settings, spec) == "waiting"
    assert await _tick(h, settings, spec) == "waiting"
    (told,) = await _told(h)  # once a day
    assert why in told
    await _nothing_opened(h, spec)


@BOTH
async def test_each_waits_while_gold_is_closed(
    settings: Settings, db: Database, spec: robot_setup.Spec
) -> None:
    h, _, _, _ = await _exness_world(settings, db)
    await _reports(h, spec.bridge)  # signed in, no price
    assert await _tick(h, settings, spec) == "market closed"
    await _nothing_opened(h, spec)


@pytest.mark.parametrize(
    ("spec", "money", "why"),
    [
        (C, "150", "is too little for Robot C"),
        (SPEC_D, "900", "is too little for Robot D"),
        (SPEC_D, "1000000.01", "is more than an auto-trader may manage"),
    ],
)
async def test_each_opens_only_with_money_its_start_would_accept(
    settings: Settings, db: Database, tmp_path: Path, spec: robot_setup.Spec, money: str, why: str
) -> None:
    emu = _exness(44_440_004, D(money))
    h, emus, adapters, _ = await _exness_world(settings, db, more={spec.bridge: emu})
    async with _terminals(h, emus, tmp_path):
        assert await _tick(h, settings, spec, adapters[spec.bridge]) == "no money"
        assert await _tick(h, settings, spec, adapters[spec.bridge]) == "no money"
        refused = [x for x in await _told(h) if "does not open yet" in x]
        assert len(refused) == 1 and why in refused[0]
        assert "Set its balance to 10,000 USD in your Exness Personal Area." in refused[0]
        assert await _count(h, accounts, accounts.c.broker_adapter == spec.adapter) == 0
        async with db.connect() as conn:  # its line on /robots and in the morning report
            setup = await robot_setup.status(conn, h.env.clock.now(), spec)
        assert setup.text.startswith("its safety check passed; its account is not open yet: ")
        assert why in setup.text
        emu.balance = D(10_000)
        await _reported(emu)
        assert await _tick(h, settings, spec, adapters[spec.bridge]) == "account opened"


@BOTH
async def test_neither_can_be_started_in_any_way(
    settings: Settings, db: Database, tmp_path: Path, spec: robot_setup.Spec
) -> None:
    emu = _exness(44_440_004, D(10_000))
    h, emus, adapters, _ = await _exness_world(settings, db, more={spec.bridge: emu})
    now = h.env.clock.now()
    async with db.transaction() as conn:
        with pytest.raises(ConflictError, match="comes with its own card"):
            await robot_setup.arm(
                conn, principal=principal_for(h.env.owner, h.env.clock), now=now, spec=spec
            )
    assert await _count(h, robot_starts) == 0
    row: uuid.UUID = uuid7()
    async with db.transaction() as conn:  # written some other way
        await conn.execute(
            robot_starts.insert().values(
                id=row,
                robot=spec.key,
                owner_id=h.env.owner.user_id,
                armed_at=now,
                armed_by="test",
                expires_at=now + robot_setup.LIFE,
                terms={},
            )
        )
    async with _terminals(h, emus, tmp_path):
        assert await _tick(h, settings, spec, adapters[spec.bridge]) == "account opened"
        for _ in range(3):
            await _tick(h, settings, spec, adapters[spec.bridge])
    async with db.connect() as conn:
        ended = (await conn.execute(select(robot_starts).where(robot_starts.c.id == row))).one()
        assert await robot_setup.running(conn, h.env.clock.now(), spec) == []
    assert ended.ended == "REFUSED" and "comes with its own card" in ended.reason
    assert await _count(h, trading_mandates) == 0
    assert not emu.positions and not emu.orders
    assert not any("starts now" in x for x in await _told(h))
