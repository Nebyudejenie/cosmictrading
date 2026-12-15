"""The owner's HFM demo balance, changed outside the system (S99; the owner, 2026-11-17, set their
demo to 100 USD in myHF and chose to keep it): the check refuses it, the home page says so, the
owner accepts HFM's balance with their code, the books follow it, and HFM's gold may then be
held on margin on demo accounts, at most 50 × the account."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select, text

from cosmic.audit.service import Actor
from cosmic.core.config import Settings
from cosmic.core.errors import ConflictError
from cosmic.core.ids import uuid7
from cosmic.db.engine import Database
from cosmic.db.schema import audit_events, jobs
from cosmic.db.schema_trading import equity_snapshots
from cosmic.trading import ledger, venue_balance
from cosmic.trading.accounts import get_account
from cosmic.trading.brokers.binance_check import Step
from cosmic.trading.brokers.hfm_check import CONTRACT_VERSION
from cosmic.trading.brokers.mt5_bridge import ADAPTER, account_fingerprint, opened_on
from cosmic.trading.context_builder import account_state, loss_history, money_restarted_at
from cosmic.trading.policy import RiskPolicyParams, active_policy
from cosmic.trading.risk.checks import Status, loss_limits
from cosmic.trading.sandbox import record_contract_run
from cosmic.web.app import create_app
from tests.helpers import client_for, csrf_from, full_login, principal_for
from tests.mt5_emulator import ORDER_STATE_PLACED, ORDER_TYPE_BUY_LIMIT, MT5Emulator
from tests.trading.test_gold_hfm_demo import _no_hfm_fee
from tests.trading.test_hfm import bridge_running, build, next_report, open_account

pytestmark = pytest.mark.keeps_binance_paused


async def test_the_owner_accepts_hfms_new_balance_and_the_books_follow_it(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    emu = MT5Emulator()  # 100,000 at HFM; the system manages 20,000 of it
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        await _no_hfm_fee(h)
        assert (await h.env.svc.reconciler.reconcile(h.env.account_id, trigger="test")).passed
        async with db.connect() as conn:
            account = await get_account(conn, account_id=h.env.account_id)
            assert await venue_balance.gap(conn, account) is None  # nothing to accept
        # The owner sets the demo's balance to 100 in myHF.
        emu.balance = D(100)
        await next_report(emu)
        r = await h.env.svc.reconciler.reconcile(h.env.account_id, trigger="test")
        assert not r.passed
        async with db.connect() as conn:
            found = await venue_balance.gap(conn, account)
        assert found is not None
        assert (found.hfm, found.managed, found.outside) == (D(100), D(20000), D(80000))
        assert (found.managed_after, found.outside_after) == (D(100), D(0))
        app = create_app(settings, db=db, clock=h.env.clock)
        async with client_for(app) as c:
            await full_login(c, h.env.owner, h.env.clock)
            home = (await c.get("/")).text
            assert "Your HFM demo's balance changed outside the system</strong> (hfm-demo)" in home
            assert "Accept HFM's balance (100.00 USD, hfm-demo)" in home
            assert "at most 50 × the account" in home
            r2 = await c.post(
                "/gold/hfm/accept-balance",
                data={"csrf_token": csrf_from(home), "account_alias": "hfm-demo"},
            )
            assert r2.status_code == 303 and r2.headers["location"] == "/?balance=accepted"
            again = await c.post(
                "/gold/hfm/accept-balance",
                data={"csrf_token": csrf_from(home), "account_alias": "hfm-demo"},
            )
            assert again.status_code == 409  # nothing left to accept (the books moved)
        async with db.connect() as conn:
            books = await ledger.balances(conn, h.env.account_id)
            _, policy = await active_policy(conn)
            queued = await conn.scalar(
                select(jobs.c.payload).where(jobs.c.kind == "trading.reconcile")
            )
            audit = await conn.scalar(
                select(audit_events.c.payload).where(
                    audit_events.c.action == "account.venue_balance_accepted"
                )
            )
        assert books.get(("CASH", "USD")) == D(100)
        assert books.get(("UNMANAGED", "USD"), D(0)) == D(0)
        assert policy.margin_for("HFM", "CFD", "SANDBOX") == D(50)
        assert policy.margin_for("HFM", "CFD", "LIVE") is None
        assert D(audit["hfm_balance"]) == D(100) == D(audit["managed_after"])
        assert queued["account_id"] == str(h.env.account_id)  # the worker checks it again
        # The worker's check (queued) then finds the books equal to HFM's balance.
        assert (await h.env.svc.reconciler.reconcile(h.env.account_id, trigger="test")).passed
        async with db.connect() as conn:
            assert await venue_balance.gap(conn, account) is None
        await _the_old_moneys_best_is_no_drawdown(db, account.id, policy)


async def _snapshot(db: Database, account_id: uuid.UUID, at: datetime, equity: D) -> None:
    async with db.transaction() as conn:
        await conn.execute(
            equity_snapshots.insert().values(
                id=uuid7(),
                account_id=account_id,
                taken_at=at,
                equity=equity,
                cash=equity,
                positions_value=D(0),
                price_label="DELAYED",
                is_simulated=True,
            )
        )


async def _the_old_moneys_best_is_no_drawdown(
    db: Database, account_id: uuid.UUID, policy: RiskPolicyParams
) -> None:
    """S100 (production, 2026-11-18): after the acceptance R08 read 20,105.09, the old money's
    best, against the new 100: "drawdown 99.50 %", every trade refused. The best now counts from
    the acceptance; before it, it stands as it stood."""
    async with db.connect() as conn:
        restarted = await money_restarted_at(conn, account_id)
    assert restarted is not None
    await _snapshot(db, account_id, restarted - timedelta(hours=1), D("20105.09"))
    # taken while the acceptance was being booked: may still hold the old money
    await _snapshot(db, account_id, restarted + timedelta(seconds=30), D("20105.09"))
    async with db.connect() as conn:
        assert (await loss_history(conn, account_id))[0] is None
        before = await loss_history(conn, account_id, before=restarted - timedelta(seconds=1))
        assert before[0] == D("20105.09")
    await _snapshot(db, account_id, restarted + timedelta(minutes=5), D(100))
    async with db.connect() as conn:
        account = await get_account(conn, account_id=account_id)
        state = await account_state(conn, account, restarted + timedelta(minutes=6))
    assert (state.equity, state.high_water_mark) == (D(100), D(100))
    r08 = loss_limits(state, policy)
    assert r08.status == Status.PASS and "drawdown 0.00%" in r08.message


async def test_nothing_is_accepted_while_a_trade_is_open_or_for_another_reason(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        async with db.transaction() as conn:
            account = await get_account(conn, account_id=h.env.account_id)
            with pytest.raises(ConflictError, match="no balance difference to accept"):
                await venue_balance.accept(
                    conn,
                    account,
                    actor=principal_for(h.env.owner, h.env.clock).actor,
                    now=h.env.clock.now(),
                )


async def test_the_owner_gives_a_robot_all_of_its_demos_money_only_once_the_books_hold_it(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """S138 (the owner's decision of 2026-12-06: Robot A's demo at 10,000 for learning): with
    more at the broker than the system manages, the rest is kept apart as the owner's; the
    owner may then give it all to the system. Never before the books hold the broker's
    balance, never with nothing to give, and R08's best counts from there."""
    emu = MT5Emulator()  # 100,000 at the broker; the system manages 20,000 of it
    h = await build(settings, db, emu)
    actor = principal_for(h.env.owner, h.env.clock).actor
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        await _no_hfm_fee(h)
        emu.balance = D(150_000)  # the owner sets the demo's balance higher
        await next_report(emu)
        assert not (await h.env.svc.reconciler.reconcile(h.env.account_id, trigger="test")).passed
        async with db.transaction() as conn:
            account = await get_account(conn, account_id=h.env.account_id)
            assert await venue_balance.amounts(conn, account) == (D(20_000), D(80_000))
            assert await venue_balance.broker_balance(conn, account) == D(150_000)
            with pytest.raises(ConflictError, match="accept the broker's balance first"):
                await venue_balance.manage_all(
                    conn, account, actor=actor, now=h.env.clock.now(), clock=h.env.clock, why="test"
                )
        async with db.transaction() as conn:
            accepted = await venue_balance.accept(conn, account, actor=actor, now=h.env.clock.now())
            assert (accepted.managed_after, accepted.outside_after) == (D(20_000), D(130_000))
        h.env.clock.advance(seconds=1)
        async with db.transaction() as conn:
            managed = await venue_balance.manage_all(
                conn, account, actor=actor, now=h.env.clock.now(), clock=h.env.clock, why="test"
            )
            assert managed == D(150_000)
            assert await venue_balance.amounts(conn, account) == (D(150_000), D(0))
            # nothing more to give: the same answer, nothing booked
            again = await venue_balance.manage_all(
                conn, account, actor=actor, now=h.env.clock.now(), clock=h.env.clock, why="test"
            )
            assert again == D(150_000)
            audit = await conn.scalar(
                select(audit_events.c.payload).where(
                    audit_events.c.action == "account.venue_balance_managed"
                )
            )
            restarted = await money_restarted_at(conn, account.id)
        assert D(audit["managed_after"]) == D(150_000) and audit["why"] == "test"
        assert restarted == h.env.clock.now()  # R08's best counts from here
        assert (await h.env.svc.reconciler.reconcile(h.env.account_id, trigger="test")).passed


async def test_two_presses_at_once_give_the_money_once_and_only_from_the_account_s_own_login(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """S139b (Qodo's review of S137+S138): giving a robot all of its demo's money locks the
    account first, so two presses at once move it once; and it trusts only a fresh report of the
    MT5 login the account was opened on, never another account's balance on its terminal."""
    emu = MT5Emulator()  # 100,000 at the broker; the system manages 20,000 of it
    h = await build(settings, db, emu)
    actor = principal_for(h.env.owner, h.env.clock).actor
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        await _no_hfm_fee(h)
        emu.balance = D(150_000)
        await next_report(emu)
        assert not (await h.env.svc.reconciler.reconcile(h.env.account_id, trigger="test")).passed
        async with db.transaction() as conn:
            account = await get_account(conn, account_id=h.env.account_id)
            await venue_balance.accept(conn, account, actor=actor, now=h.env.clock.now())
        own = emu.number
        emu.number = 87654321  # its terminal signed in to another account
        await next_report(emu)
        h.env.clock.advance(seconds=1)
        async with db.transaction() as conn:
            assert await venue_balance.broker_balance(conn, account) == D(150_000)  # as shown
            assert await venue_balance.broker_balance(conn, account, h.env.clock.now()) is None
            with pytest.raises(ConflictError, match="this account's own MT5 login"):
                await venue_balance.manage_all(
                    conn, account, actor=actor, now=h.env.clock.now(), clock=h.env.clock, why="test"
                )
        emu.number = own
        await next_report(emu)

        async def press(k: int) -> D:
            async with db.transaction() as conn:
                return await venue_balance.manage_all(
                    conn,
                    account,
                    actor=actor,
                    now=h.env.clock.now() + timedelta(microseconds=k),
                    clock=h.env.clock,
                    why=f"press {k}",
                )

        assert await asyncio.gather(press(1), press(2)) == [D(150_000), D(150_000)]
        async with db.connect() as conn:
            assert await venue_balance.amounts(conn, account) == (D(150_000), D(0))
            moved = await conn.scalar(
                select(func.count())
                .select_from(audit_events)
                .where(audit_events.c.action == "account.venue_balance_managed")
            )
        assert moved == 1
        assert (await h.env.svc.reconciler.reconcile(h.env.account_id, trigger="test")).passed


async def _accepted(h: Any, emu: MT5Emulator, actor: Actor) -> Any:
    """Its demo at 150,000 USD at the broker, the books holding it (accepted): the system
    manages 20,000 of it, the rest the owner's; ready to be given all of it."""
    await open_account(h)
    await _no_hfm_fee(h)
    emu.balance = D(150_000)
    await next_report(emu)
    assert not (await h.env.svc.reconciler.reconcile(h.env.account_id, trigger="test")).passed
    async with h.env.db.transaction() as conn:
        account = await get_account(conn, account_id=h.env.account_id)
        await venue_balance.accept(conn, account, actor=actor, now=h.env.clock.now())
    h.env.clock.advance(seconds=1)
    return account


async def test_only_the_login_an_account_was_opened_on_ever_moves_its_money(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """Qodo's review of PR #4 (High): two logins passed the broker contract on one terminal; the
    account was opened on the older. Only that login, as the record of the account's opening
    holds it, can give the robot its money, even when the other reports the same balance.
    Before, the login was inferred from the newest contract run, and the other one was
    trusted."""
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    actor = principal_for(h.env.owner, h.env.clock).actor
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        account = await _accepted(h, emu, actor)
        own, other = emu.number, 87654321
        # the other login passes the contract too, after the first and before the account's
        # opening counts as settled (the 5 minutes the inference allowed)
        async with db.transaction() as conn:
            await record_contract_run(
                conn,
                steps=[Step("its own contract, passed", True)],
                key_fingerprint=account_fingerprint(other, emu.server),
                code_version=CONTRACT_VERSION,
                started_at=account.created_at + timedelta(minutes=1),
                finished_at=account.created_at + timedelta(minutes=1),
                actor=Actor.system("test"),
                adapter=ADAPTER,
            )
            assert await opened_on(conn, ADAPTER) == account_fingerprint(own, emu.server)
        emu.number = other  # its terminal signed in to the other login: the same balance
        await next_report(emu)
        h.env.clock.advance(seconds=1)
        async with db.transaction() as conn:
            assert await venue_balance.broker_balance(conn, account) == D(150_000)  # as shown
            assert await venue_balance.broker_balance(conn, account, h.env.clock.now()) is None
            with pytest.raises(ConflictError, match="this account's own MT5 login"):
                await venue_balance.manage_all(
                    conn, account, actor=actor, now=h.env.clock.now(), clock=h.env.clock, why="test"
                )
        emu.number = own
        await next_report(emu)
        h.env.clock.advance(seconds=1)
        async with db.transaction() as conn:
            assert await venue_balance.manage_all(
                conn, account, actor=actor, now=h.env.clock.now(), clock=h.env.clock, why="test"
            ) == D(150_000)


async def test_an_order_reported_while_the_books_are_read_stops_the_money_moving(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Qodo's review of PR #4: one report, read after the books, answers everything. A report of
    the account's own login with a pending order and an unchanged balance arrives while the
    books are read: no money moves."""
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    actor = principal_for(h.env.owner, h.env.clock).actor
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        account = await _accepted(h, emu, actor)
        balances = ledger.balances
        arrived = False

        async def an_order_arrives(conn: Any, account_id: uuid.UUID) -> Any:
            nonlocal arrived
            found = await balances(conn, account_id)
            if not arrived:
                arrived = True
                emu.orders[990001] = {
                    "ticket": 990001,
                    "time_setup_msc": emu.now_ms,
                    "time_done_msc": 0,
                    "type": ORDER_TYPE_BUY_LIMIT,  # resting at the broker
                    "state": ORDER_STATE_PLACED,
                    "magic": 0,
                    "position_id": 0,
                    "volume_initial": 0.01,
                    "volume_current": 0.01,
                    "price_open": 4000.0,
                    "sl": 0.0,
                    "tp": 0.0,
                    "symbol": "XAUUSD",
                    "comment": "",
                }
                await next_report(emu)
            return found

        monkeypatch.setattr(ledger, "balances", an_order_arrives)
        async with db.transaction() as conn:
            with pytest.raises(ConflictError, match="an order is open at the broker"):
                await venue_balance.manage_all(
                    conn, account, actor=actor, now=h.env.clock.now(), clock=h.env.clock, why="test"
                )
        monkeypatch.undo()
        async with db.connect() as conn:
            assert await venue_balance.amounts(conn, account) == (D(20_000), D(130_000))


async def test_start_finds_the_balance_accepted_by_a_press_that_committed_while_it_waited(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """Qodo's review of PR #4: a learning run's START accepts the broker's balance only if that
    is still needed, decided under the account's lock. The owner's own acceptance holds the
    lock as START begins, then commits: START goes on, and the books hold one acceptance and
    one transfer."""
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    actor = principal_for(h.env.owner, h.env.clock).actor
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        await _no_hfm_fee(h)
        emu.balance = D(150_000)
        await next_report(emu)
        assert not (await h.env.svc.reconciler.reconcile(h.env.account_id, trigger="test")).passed
        async with db.connect() as conn:
            account = await get_account(conn, account_id=h.env.account_id)
        now = h.env.clock.now() + timedelta(seconds=1)
        waiting = asyncio.Event()

        pid: list[int] = []

        async def start() -> D:
            async with db.transaction() as conn:
                pid.append(int(await conn.scalar(text("SELECT pg_backend_pid()"))))
                waiting.set()
                await venue_balance.accept_if_needed(conn, account, actor=actor, now=now)
                return await venue_balance.manage_all(
                    conn, account, actor=actor, now=now, clock=h.env.clock, why="START"
                )

        async with db.transaction() as first:
            await venue_balance.accept(first, account, actor=actor, now=now)
            pressed = asyncio.create_task(start())
            await asyncio.wait_for(waiting.wait(), 10)
            async with db.connect() as watch:  # START waits for the account's lock
                for _ in range(200):
                    await watch.execute(
                        text("SELECT pg_stat_clear_snapshot()")
                    )  # read afresh each time
                    if await watch.scalar(
                        text(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE pid = :p AND wait_event_type = 'Lock'"
                        ),
                        {"p": pid[0]},
                    ):
                        break
                    await asyncio.sleep(0.05)
                else:
                    raise AssertionError("START never waited for the account's lock")
            assert not pressed.done()
        assert await asyncio.wait_for(pressed, 30) == D(150_000)
        async with db.connect() as conn:
            done = {
                r.action: r.n
                for r in await conn.execute(
                    select(audit_events.c.action, func.count().label("n"))
                    .where(
                        audit_events.c.action.in_(
                            ["account.venue_balance_accepted", "account.venue_balance_managed"]
                        )
                    )
                    .group_by(audit_events.c.action)
                )
            }
            assert await venue_balance.amounts(conn, account) == (D(150_000), D(0))
        assert done == {"account.venue_balance_accepted": 1, "account.venue_balance_managed": 1}


async def test_start_that_waited_past_its_terminal_s_report_moves_no_money(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """Qodo's second review of PR #4 (High): START judges its terminal's report when it reads
    it, after waiting for the account's lock, not when it began. The owner's acceptance holds
    the lock as START begins; the terminal falls silent and its last report grows older than
    its 15 seconds while START waits. START then refuses, and no money moves. Before, START
    judged the report by the time it began, and moved the money on the expired report."""
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    actor = principal_for(h.env.owner, h.env.clock).actor
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        await _no_hfm_fee(h)
        emu.balance = D(150_000)
        await next_report(emu)
        assert not (await h.env.svc.reconciler.reconcile(h.env.account_id, trigger="test")).passed
    # its terminal is silent from here: its last report was read just now
    async with db.connect() as conn:
        account = await get_account(conn, account_id=h.env.account_id)
    now = h.env.clock.now()  # START begins with a fresh report
    waiting = asyncio.Event()
    pid: list[int] = []

    async def start() -> D:
        async with db.transaction() as conn:
            pid.append(int(await conn.scalar(text("SELECT pg_backend_pid()"))))
            waiting.set()
            await venue_balance.accept_if_needed(conn, account, actor=actor, now=now)
            return await venue_balance.manage_all(
                conn, account, actor=actor, now=now, clock=h.env.clock, why="START"
            )

    async with db.transaction() as first:
        await venue_balance.accept(first, account, actor=actor, now=now)
        pressed = asyncio.create_task(start())
        await asyncio.wait_for(waiting.wait(), 10)
        async with db.connect() as watch:  # START waits for the account's lock
            for _ in range(200):
                await watch.execute(
                    text("SELECT pg_stat_clear_snapshot()")
                )  # read afresh each time
                if await watch.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE pid = :p AND wait_event_type = 'Lock'"
                    ),
                    {"p": pid[0]},
                ):
                    break
                await asyncio.sleep(0.05)
            else:
                raise AssertionError("START never waited for the account's lock")
        assert not pressed.done()
        h.env.clock.advance(seconds=20)  # longer than a report stays fresh (15 s)
    with pytest.raises(ConflictError, match="this account's own MT5 login just now"):
        await asyncio.wait_for(pressed, 30)
    async with db.connect() as conn:
        assert await venue_balance.amounts(conn, account) == (D(20_000), D(130_000))
        moved = await conn.scalar(
            select(func.count())
            .select_from(audit_events)
            .where(audit_events.c.action == "account.venue_balance_managed")
        )
    assert moved == 0
