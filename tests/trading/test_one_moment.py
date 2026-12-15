"""S141b, Qodo's reviews of PR #10: a risk check judges one moment of the account, the moment it
authorises. No other entry of it is authorised beside the check, nothing is booked or cancelled in
the middle of what it reads, and what ended while it waited has ended."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
from datetime import timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy import select, text, update

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema_execution import approvals, orders, trade_intents
from cosmic.db.schema_trading import risk_check_runs
from cosmic.gold import hfm_demo
from cosmic.reporting.daily import daily_report
from cosmic.trading import context_builder, queries
from cosmic.trading import orders as order_book
from cosmic.trading.accounts import get_account
from cosmic.trading.brokers.paper import PaperBroker
from cosmic.trading.execution import entry
from cosmic.trading.policy import active_policy, change_policy
from cosmic.web.app import create_app
from tests.helpers import client_for, full_login
from tests.trading.test_approved_exit import open_protected, propose_exit
from tests.trading_env import Env, build_env


@pytest.fixture
async def env(settings: Settings, db: Database) -> Env:
    return await build_env(settings, db)


def _never_settles(monkeypatch: pytest.MonkeyPatch) -> None:
    """The account changes between every two readings of its books."""
    ticks = itertools.count(1)

    async def moved(_conn: Any, _account_id: Any) -> tuple[int, int, int]:
        return -next(ticks), 0, 0  # what no account's stamp is

    monkeypatch.setattr(context_builder, "_stamp", moved)
    monkeypatch.setattr(context_builder, "BOOK_PAUSE", 0)


async def _waiting(env: Env) -> None:
    """Until a session waits for an account's entry lock."""
    for _ in range(200):
        async with env.db.connect() as conn:
            if await conn.scalar(
                text(
                    "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted "
                    "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
                )
            ):
                return
        await asyncio.sleep(0.05)
    raise AssertionError("nothing waits for the account's entry lock")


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
    real = context_builder._opening
    reads: list[D] = []

    async def then_a_fill(conn: Any, *args: Any) -> Any:
        got = await real(conn, *args)
        reads.append(got[1])
        if len(reads) == 1:
            await env.cycle(2)  # the buy is filled and booked just after the cash was read
        return got

    monkeypatch.setattr(context_builder, "_opening", then_a_fill)
    async with env.db.connect() as conn:
        account = await get_account(conn, alias="paper-main")
        state = await context_builder.account_state(conn, account, env.clock.now())
    (held,) = state.positions or ()
    assert held.quantity == D("0.004") and held.mark_price is not None
    assert reads[0] == D(10000) and state.cash_available == reads[-1] < D(9700)  # read again
    assert state.equity == state.cash_available + held.quantity * held.mark_price
    assert D(9990) < state.equity < D(10000)  # the fee and half the spread; not 10,332

    # A change between every two readings: what the account holds is not known, and no check that
    # needs any of it passes.
    monkeypatch.setattr(context_builder, "_opening", real)
    _never_settles(monkeypatch)
    async with env.db.connect() as conn:
        unsure = await context_builder.account_state(conn, account, env.clock.now())
        (view,) = [
            v
            for v in await queries.portfolio(conn, env.clock.now())
            if v.account.alias == "paper-main"
        ]
        report = await daily_report(conn, env.clock.now())
    assert unsure.positions is None and unsure.open_orders is None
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
    assert closed  # while the first was read: both are the account after it
    for state in (before, after):
        assert state.positions == () and state.realized_pnl_today is not None
        assert state.realized_pnl_today < -5 and state.unrealized_pnl == 0
        assert state.equity == state.cash_available


async def test_robot_b_s_size_is_taken_of_one_moment_of_its_books(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Robot B's own sizing (its share of its balance): the cash from before a buy beside the
    ounces from after it would make its balance a whole trade larger, and its next trade too."""
    p = await env.propose()
    await env.approve(p.intent_id)
    booked: list[int] = []

    real = context_builder._opening

    async def then_a_fill(conn: Any, *args: Any) -> Any:
        got = await real(conn, *args)
        if not booked:
            booked.append(1)
            await env.cycle(2)  # the buy is filled and booked just after the cash was read
        return got

    monkeypatch.setattr(context_builder, "_opening", then_a_fill)
    async with env.db.connect() as conn:
        account = await get_account(conn, alias="paper-main")
        base = await hfm_demo.balance_base(conn, account, env.clock.now())
    assert booked and base is not None and D(9990) < base <= D(10000)  # not 10,332


@pytest.mark.parametrize("what", ["approval", "news window"])
async def test_what_ended_or_began_while_an_entry_waited_counts_as_it_is_now(
    env: Env, what: str
) -> None:
    """Qodo's second review of PR #10: an approved entry waits for another one of its account. Its
    approval ended meanwhile, or a news window opened: it was judged by the time before its wait,
    and sent."""
    soon = env.clock.now() + timedelta(seconds=5)
    if what == "news window":
        async with env.db.transaction() as conn:
            _, policy = await active_policy(conn)
            window = {"start": soon, "end": soon + timedelta(minutes=30), "reason": "US jobs data"}
            await change_policy(
                conn,
                principal=env.principal(),
                new_params={**policy.model_dump(), "blackout_windows": [window]},
                reason="a news window for the test",
                now=env.clock.now(),
                settings=env.settings,
            )
    p = await env.propose()
    await env.approve(p.intent_id)
    if what == "approval":
        async with env.db.transaction() as conn:
            await conn.execute(
                update(approvals)
                .where(approvals.c.intent_id == p.intent_id)
                .values(expires_at=soon)
            )
    async with env.db.transaction() as other:  # the account's other entry, not committed yet
        await other.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": f"entry-authority:{env.account_id}"},
        )
        sending = asyncio.create_task(env.svc.execution.execute_intent(p.intent_id))
        await _waiting(env)
        env.clock.advance(seconds=10)  # the prices are still fresh: only what ended decides
    out = await sending
    assert out.code != "ACKNOWLEDGED", out
    assert (
        "approval has expired" if what == "approval" else "inside blackout window: US jobs data"
    ) in out.detail
    assert await env.count(orders) == 0


@pytest.mark.parametrize("when", ["while the account is read", "as it is sent", "at the broker"])
async def test_a_blackout_that_begins_during_the_check_holds_the_entry(
    env: Env, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    """Qodo's third and fourth reviews of PR #10: the account may be read several times; a
    blackout that began meanwhile, just before the approval is used, or after it, at the hand-off
    to the broker, holds the entry. Each refusal is kept as it was found: the risk-check history
    dated at the moment it was judged, and an order refused at the broker never transmitted."""
    start = env.clock.now() + timedelta(seconds=5)
    async with env.db.transaction() as conn:
        _, policy = await active_policy(conn)
        window = {"start": start, "end": start + timedelta(minutes=30), "reason": "FOMC"}
        await change_policy(
            conn,
            principal=env.principal(),
            new_params={**policy.model_dump(), "blackout_windows": [window]},
            reason="a blackout for the test",
            now=env.clock.now(),
            settings=env.settings,
        )
    p = await env.propose()
    await env.approve(p.intent_id)
    name = {
        "while the account is read": "build_context",
        "as it is sent": "record_risk_run",
        "at the broker": "mode_permits",  # asked only in the hand-off's own transaction
    }[when]
    real = getattr(entry, name)
    advanced = False

    def advance() -> None:
        nonlocal advanced
        if not advanced:  # the blackout begins meanwhile, once
            env.clock.advance(seconds=10)
            advanced = True

    if name == "mode_permits":

        def slowly_sync(*args: Any, **kw: Any) -> Any:
            got = real(*args, **kw)
            advance()
            return got

        monkeypatch.setattr(entry, name, slowly_sync)
    else:

        async def slowly(*args: Any, **kw: Any) -> Any:
            got = await real(*args, **kw)
            advance()
            return got

        monkeypatch.setattr(entry, name, slowly)
    out = await env.svc.execution.execute_intent(p.intent_id)
    assert out.code != "ACKNOWLEDGED", out
    assert "inside blackout window: FOMC" in out.detail
    async with env.db.connect() as conn:
        runs = list(
            await conn.execute(
                select(
                    risk_check_runs.c.decision,
                    risk_check_runs.c.results,
                    risk_check_runs.c.created_at,
                )
                .where(
                    risk_check_runs.c.intent_id == p.intent_id,
                    risk_check_runs.c.stage == "PRE_SUBMISSION",
                )
                .order_by(risk_check_runs.c.created_at)
            )
        )
        sent = list(
            await conn.execute(
                select(orders.c.status, orders.c.submitted_at).where(
                    orders.c.intent_id == p.intent_id
                )
            )
        )
    if when == "at the broker":  # authorised, then refused at the hand-off: never transmitted
        assert out.code == "BLOCKED", out
        assert [(o.status, o.submitted_at) for o in sent] == [("REJECTED", None)]
        # passed when the approval was used; the hand-off's refusal kept after it, dated then
        # (Qodo's fifth review of PR #10)
        assert [r.decision for r in runs] == ["PASS", "FAIL"]
        assert runs[-1].created_at >= start
        assert {"code": "R13", "status": "FAIL"}.items() <= next(
            r for r in runs[-1].results if r["code"] == "R13"
        ).items()
        async with env.db.connect() as conn:
            refused_at = await conn.scalar(
                select(trade_intents.c.updated_at).where(trade_intents.c.id == p.intent_id)
            )
        assert refused_at is not None and refused_at >= start  # dated when it was refused
        return
    assert sent == []  # no order at all
    last = runs[-1]  # the refusal is the last pre-submission run, dated when it was found
    assert last.decision == "FAIL"
    assert {"code": "R13", "status": "FAIL"}.items() <= next(
        r for r in last.results if r["code"] == "R13"
    ).items()
    assert last.created_at >= start
    if when == "while the account is read":  # the risk check itself refused it, once
        assert [r.decision for r in runs] == ["FAIL"]
    else:  # passed as judged, then refused at use: both kept
        assert [r.decision for r in runs] == ["PASS", "FAIL"]


async def test_an_entry_is_sent_before_the_next_blackout_or_not_at_all(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Qodo's fifth review of PR #10: an entry let through at the hand-off may still wait in
    the terminal's queue; it carries the next blackout's start as the time it must leave by, so
    past it nothing is sent (the bridge refuses a command past its ``send_by``)."""
    start = env.clock.now() + timedelta(seconds=30)
    async with env.db.transaction() as conn:
        _, policy = await active_policy(conn)
        window = {"start": start, "end": start + timedelta(minutes=30), "reason": "CPI"}
        await change_policy(
            conn,
            principal=env.principal(),
            new_params={**policy.model_dump(), "blackout_windows": [window]},
            reason="a blackout ahead, for the test",
            now=env.clock.now(),
            settings=env.settings,
        )
    p = await env.propose()
    await env.approve(p.intent_id)
    seen: list[Any] = []
    real = PaperBroker.submit_order

    async def watching(self: PaperBroker, account_ref: Any, req: Any) -> Any:
        seen.append(req)
        return await real(self, account_ref, req)

    monkeypatch.setattr(PaperBroker, "submit_order", watching)
    out = await env.svc.execution.execute_intent(p.intent_id)
    assert out.code == "ACKNOWLEDGED", out  # outside the window: sent
    (req,) = seen
    assert req.send_by == start  # but only until the blackout begins


async def test_an_entry_order_is_stamped_after_the_check_that_allowed_it(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Qodo's fifth review of PR #10: the check is dated after the account was read; an order
    stamped before it lost that check's quote in the fill reports (``measured.fill_slips``
    takes the last check at or before the order)."""
    p = await env.propose()
    await env.approve(p.intent_id)
    real = entry.build_context

    async def slowly(*args: Any, **kw: Any) -> Any:
        got = await real(*args, **kw)
        env.clock.advance(seconds=3)  # the account read takes a while
        return got

    monkeypatch.setattr(entry, "build_context", slowly)
    out = await env.svc.execution.execute_intent(p.intent_id)
    assert out.code == "ACKNOWLEDGED", out
    async with env.db.connect() as conn:
        checked = await conn.scalar(
            select(risk_check_runs.c.created_at).where(
                risk_check_runs.c.intent_id == p.intent_id,
                risk_check_runs.c.stage == "PRE_SUBMISSION",
                risk_check_runs.c.decision == "PASS",
            )
        )
        stamped = await conn.scalar(
            select(orders.c.created_at).where(
                orders.c.intent_id == p.intent_id, orders.c.purpose == "ENTRY"
            )
        )
    assert checked is not None and stamped is not None and checked <= stamped


async def test_an_approval_that_ends_while_the_account_is_read_is_not_used(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fixes' own review: the account may be read several times, and an approval that ended
    meanwhile was still used by the time the check began."""
    p = await env.propose()
    await env.approve(p.intent_id)
    async with env.db.transaction() as conn:
        await conn.execute(
            update(approvals)
            .where(approvals.c.intent_id == p.intent_id)
            .values(expires_at=env.clock.now() + timedelta(seconds=5))
        )
    real = entry.build_context

    async def slowly(conn: Any, **kw: Any) -> Any:
        ctx = await real(conn, **kw)
        env.clock.advance(seconds=10)
        return ctx

    monkeypatch.setattr(entry, "build_context", slowly)
    out = await env.svc.execution.execute_intent(p.intent_id)
    assert out.code != "ACKNOWLEDGED" and "approval has expired" in out.detail, out
    assert await env.count(orders) == 0


async def test_a_stop_cancelled_while_the_account_is_read_protects_nothing(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Qodo's second review of PR #10: a stop-loss cancelled after the orders were read, while the
    prices were, still counted in the loss if every stop is hit (R19): a trade was let in beside a
    holding with no stop."""
    first, _ = await open_protected(env)
    async with env.db.transaction() as conn:
        _, policy = await active_policy(conn)
        await change_policy(  # 1 % of 10,000: the holding's 8 USD to its stop, not its 332 without
            conn,
            principal=env.principal(),
            new_params={**policy.model_dump(), "max_open_risk_pct": D(1)},
            reason="a small open risk for the test",
            now=env.clock.now(),
            settings=env.settings,
        )
    second = await env.propose(quantity=D("0.002"))
    await env.approve(second.intent_id)
    real = context_builder.mark_price
    cancelled: list[int] = []

    async def then_cancelled(conn: Any, *args: Any) -> Any:
        got = await real(conn, *args)
        if not cancelled:
            cancelled.append(1)
            async with env.db.transaction() as venue:
                (stop,) = [
                    o
                    for o in await order_book.list_orders(
                        venue,
                        account_id=env.account_id,
                        statuses=context_builder.NON_TERMINAL,
                    )
                    if o.purpose == "STOP_LOSS" and o.intent_id == first.intent_id
                ]
                await order_book.transition(
                    venue,
                    stop,
                    order_book.S.CANCELLED,
                    source=order_book.Source.RECONCILE,
                    now=env.clock.now(),
                    detail={"reason": "cancelled at the venue"},
                )
        return got

    monkeypatch.setattr(context_builder, "mark_price", then_cancelled)
    out = await env.svc.execution.execute_intent(second.intent_id)
    assert cancelled and out.code != "ACKNOWLEDGED", out
    assert "R19 the loss if every stop is hit" in out.detail
    assert await env.count(orders, orders.c.purpose == "ENTRY") == 1  # the first trade's alone


async def test_an_account_that_never_settles_lets_no_exit_sell_more_than_is_left(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Qodo's second review of PR #10: when every reading was overtaken, the last one's holding
    stood beside orders from after a fill, and an exit could be let through for more than was
    left. It is unknown instead: not sent, and tried again by the next cycle."""
    first, qty = await open_protected(env)
    exit_ = await propose_exit(env, qty, (first.intent_id,))
    await env.approve(exit_.intent_id)
    with monkeypatch.context() as moving:
        _never_settles(moving)
        out = await env.svc.execution.execute_intent(exit_.intent_id)
    assert out.code == "SKIPPED" and "position or open orders unknown" in out.detail, out
    assert await env.count(orders, orders.c.purpose == "EXIT") == 0
    await env.cycle()  # it kept its approval: tried again, now that the account is still
    assert await env.count(orders, orders.c.purpose == "EXIT") == 1
