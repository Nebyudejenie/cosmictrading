"""S141b, Qodo's review of PR #10: a risk check judges one moment of the account. No other entry of
it is authorised beside the check, and no fill is booked in the middle of what it reads."""

from __future__ import annotations

import asyncio
import contextlib
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy import update

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema_execution import orders, trade_intents
from cosmic.gold import hfm_demo
from cosmic.reporting.daily import daily_report
from cosmic.trading import context_builder, ledger, queries
from cosmic.trading.accounts import get_account
from cosmic.trading.execution import entry
from cosmic.web.app import create_app
from tests.helpers import client_for, full_login
from tests.trading_env import Env, build_env


@pytest.fixture
async def env(settings: Settings, db: Database) -> Env:
    return await build_env(settings, db)


async def test_two_approved_entries_of_one_account_are_never_authorised_at_once(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cycle and a robot's own sending each take an approved entry at the same moment. Each
    would see the account without the other's order, and both would be sent."""

    async def status(intent_id: Any, value: str) -> None:
        async with env.db.transaction() as conn:
            await conn.execute(
                update(trade_intents).where(trade_intents.c.id == intent_id).values(status=value)
            )

    a = await env.propose()
    await env.approve(a.intent_id)
    await status(a.intent_id, "BLOCKED")  # out of the second proposal's sight, as in a race
    b = await env.propose(quantity=D("0.003"))
    await env.approve(b.intent_id)
    await status(a.intent_id, "APPROVED")

    read = 0
    both = asyncio.Event()
    real = entry.build_context

    async def together(conn: Any, **kw: Any) -> Any:
        nonlocal read
        ctx = await real(conn, **kw)
        read += 1
        if read == 2:
            both.set()
        with contextlib.suppress(TimeoutError):  # the other one, if it can read now too
            await asyncio.wait_for(both.wait(), 1)
        return ctx

    monkeypatch.setattr(entry, "build_context", together)
    done = await asyncio.gather(
        env.svc.execution.execute_intent(a.intent_id),
        env.svc.execution.execute_intent(b.intent_id),
    )
    assert sorted(o.code == "ACKNOWLEDGED" for o in done) == [False, True], done
    assert await env.count(orders, orders.c.purpose == "ENTRY") == 1
    (refused,) = [o for o in done if o.code != "ACKNOWLEDGED"]
    assert "an open order on the same instrument and side exists" in refused.detail


async def test_a_fill_booked_while_the_account_is_read_never_counts_twice(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cash from before a buy beside the ounces from after it: an equity too high by the whole
    trade, on which another trade would be let in."""
    p = await env.propose()
    await env.approve(p.intent_id)
    real = ledger.cash_and_size
    reads: list[D] = []

    async def then_a_fill(conn: Any, *args: Any) -> tuple[D, int]:
        got = await real(conn, *args)
        reads.append(got[0])
        if len(reads) == 1:
            await env.cycle(2)  # the buy is filled and booked just after the cash was read
        return got

    monkeypatch.setattr(ledger, "cash_and_size", then_a_fill)
    async with env.db.connect() as conn:
        account = await get_account(conn, alias="paper-main")
        state = await context_builder.account_state(conn, account, env.clock.now())
    (held,) = state.positions or ()
    assert held.quantity == D("0.004") and held.mark_price is not None
    assert reads[0] == D(10000) and state.cash_available == reads[-1] < D(9700)  # read again
    assert state.equity == state.cash_available + held.quantity * held.mark_price
    assert D(9990) < state.equity < D(10000)  # the fee and half the spread; not 10,332

    # A fill after every reading: what it holds is not known, and no check that needs it passes.
    async def always(conn: Any, *args: Any) -> tuple[D, int]:
        got = await real(conn, *args)
        reads.append(got[0])
        return got[0], len(reads)

    monkeypatch.setattr(ledger, "cash_and_size", always)
    async with env.db.connect() as conn:
        unsure = await context_builder.account_state(conn, account, env.clock.now())
        (view,) = [
            v
            for v in await queries.portfolio(conn, env.clock.now())
            if v.account.alias == "paper-main"
        ]
        report = await daily_report(conn, env.clock.now())
    assert (unsure.cash_available, unsure.equity, unsure.realized_pnl_today) == (None, None, None)
    assert view.cash is None and "equity UNKNOWN · cash UNKNOWN" in report  # never 0.00
    app = create_app(env.settings, db=env.db, clock=env.clock)
    async with client_for(app) as c:
        await full_login(c, env.owner, env.clock)
        home = (await c.get("/")).text
        portfolio = (await c.get("/portfolio")).text
    assert 'UNKNOWN USD</td><td class="num">UNKNOWN</td>' in home
    assert '<th scope="row">Cash (USD)</th><td>UNKNOWN</td>' in portfolio


async def test_a_trade_that_closes_while_the_account_is_read_counts_once_in_the_day(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its floating loss from before its stop beside its result from after it: the day's loss
    would hold it twice (a winner's gain twice: a limit reached, and not seen)."""
    p = await env.propose()
    await env.approve(p.intent_id)
    await env.cycle(2)
    real = context_builder.mark_price
    closed: list[int] = []

    async def then_stopped(conn: Any, *args: Any) -> Any:
        got = await real(conn, *args)
        if not closed:
            closed.append(1)
            await env.set_market("80990.00", "80990.50")  # through its stop
            await env.cycle(2)
        return got

    monkeypatch.setattr(context_builder, "mark_price", then_stopped)
    async with env.db.connect() as conn:
        account = await get_account(conn, alias="paper-main")
        before = await context_builder.account_state(conn, account, env.clock.now())
        after = await context_builder.account_state(conn, account, env.clock.now())
    assert before.positions and before.realized_pnl_today == 0  # open: its result is not there yet
    assert not after.positions and after.realized_pnl_today is not None
    assert after.realized_pnl_today < -5 and after.unrealized_pnl == 0


async def test_robot_b_s_size_is_taken_of_one_moment_of_its_books(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Robot B's own sizing (its share of its balance): the cash from before a buy beside the
    ounces from after it would make its balance a whole trade larger, and its next trade too."""
    p = await env.propose()
    await env.approve(p.intent_id)
    booked: list[int] = []

    def then_a_fill(real: Any) -> Any:
        async def read(conn: Any, *args: Any) -> Any:
            got = await real(conn, *args)
            if not booked:
                booked.append(1)
                await env.cycle(2)  # the buy is filled and booked just after the cash was read
            return got

        return read

    monkeypatch.setattr(ledger, "cash_and_size", then_a_fill(ledger.cash_and_size))
    monkeypatch.setattr(ledger, "book_balance", then_a_fill(ledger.book_balance))
    async with env.db.connect() as conn:
        account = await get_account(conn, alias="paper-main")
        base = await hfm_demo.balance_base(conn, account, env.clock.now())
    assert booked and base is not None and D(9990) < base <= D(10000)  # not 10,332
