"""The owner's START, OFF, PAUSE and RESUME for Robots C and D (S151e, ADR-061) and for Robot B's
Gold's Clock (GC-2, ADR-065), each in its caller's one transaction: a refusal anywhere undoes all of
it.

- **START** (their code, the route's) takes its demo's whole balance, writes that demo's own limits,
  its mandate and its rules (``trend_cd.start``), and counts its best from now. It is refused while
  the robots decide (``near_a_close``): it writes a new risk policy and holds the audit chain until
  it commits, which an entry of Robot A or B would wait for, or be refused by, in its own second.
- **After a stop for good** START ends the stopped run and begins a new one. Any other run has to be
  switched OFF first: a repeated START would restart the best its stop for good counts from.
- **PAUSE and OFF** (no code: they only take risk away) withdraw an entry not sent yet before
  anything audited is written, the order a send takes its locks in (``trend_test.latch``).
- **Gold's Clock** is refused a START while its demo is too small for its smallest trade, and its
  first START begins the count of losing trades in a row again (``context_builder.counted``).

``refusal`` says why START would be refused now: its card shows it, START asks it again under its
locks. Robot A, and Robot B's 1-minute rule, are never read or touched here."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime

from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.clock import Clock
from cosmic.core.config import Settings
from cosmic.core.errors import ConflictError
from cosmic.core.money import ZERO
from cosmic.db.schema_execution import trade_intents
from cosmic.db.schema_trading import accounts, bridge_state
from cosmic.gold import controls, golds_clock_step, hfm_demo, robot_setup, trend_cd
from cosmic.gold.robot_setup import Spec
from cosmic.identity.service import Principal
from cosmic.market import data as md
from cosmic.trading import connections, context_builder, ledger, mandates, venue_balance
from cosmic.trading.accounts import get_account
from cosmic.trading.authority import get_state
from cosmic.trading.policy import active_policy
from cosmic.worker import queue

LOCK_WAIT = text("SELECT set_config('lock_timeout', '3000ms', true)")  # START's transaction only
LOCK_REFUSED = "55P03"  # PostgreSQL's lock_not_available
OFF_WHY = "switched off by the owner"
AT_A_CLOSE = (
    "the robots decide at this moment (a candle closes at each full minute): nothing was started; "
    "press START again in about ten seconds"
)
NEW_CODE = ", with a new code"  # refused inside START: the one typed is used up


def near_a_close(now: datetime) -> bool:
    """The last seconds before a candle's close and the first after it."""
    return now.second >= 57 or now.second < 6


def _profile(spec: Spec) -> trend_cd.RobotProfile:
    if spec.profile is None:
        raise ConflictError(f"{spec.name} has no START of its own card")
    return spec.profile


async def refusal(conn: AsyncConnection, now: datetime, spec: Spec) -> str | None:
    """Why START would be refused now, in the owner's words, or None. Read only, no locks. What
    START alone can judge (``near_a_close``) is not here."""
    p, name = _profile(spec), spec.name
    if spec not in robot_setup.robots():
        return f"{name} starts only while the gold prices are Exness's"
    found = await robot_setup.own_account(conn, spec)
    if found is None:
        return f"{name}'s own Exness demo account is not open yet"
    account = await get_account(conn, account_id=found)
    runs = await robot_setup.running(conn, now, spec)
    for m in runs:
        ctl = await controls.get(conn, m.id)
        if ctl is not None and ctl.status == controls.RUNNING:
            return f"{name} is running already"
        if ctl is not None and ctl.status == controls.PAUSED:
            return f"{name} is paused: press RESUME, or press OFF first for a new START"
        if ctl is None or ctl.status != controls.LOSS_LIMIT:
            return f"{name} has a run that has not ended: press OFF first"
    inst = await md.instrument_by_key(conn, spec.gold)
    if await hfm_demo._in_flight(conn, account, inst.id):
        return f"a trade of {name} is on its way: wait until it is done"
    books = await ledger.balances(conn, account.id)
    if any(book == "POSITION" and amount != ZERO for (book, _), amount in books.items()):
        return (
            f"a trade of {name} is still open: it keeps the stop-loss and target Exness holds, "
            "and START works once it is closed"
            + ("" if runs else f" (after OFF its {p.way_out} no longer runs)")
        )
    problem = await connections.entry_problem(conn, spec.bridge, now)
    if problem is not None:
        return problem
    balance = await venue_balance.broker_balance(conn, account, now)
    if balance is None:
        return (
            f"{spec.terminal} has not reported {name}'s own demo just now: wait a minute and "
            "press again"
        )
    snap = await conn.scalar(
        select(bridge_state.c.snapshot).where(bridge_state.c.bridge == spec.bridge)
    )
    at_broker = (snap or {}).get("account") or {}
    if at_broker.get("positions_total") or at_broker.get("orders_total"):
        return f"a trade or an order is open on {name}'s demo at Exness: wait until it closes"
    if p.clock:  # first: it names the balance to set
        small = await golds_clock_step.too_small(conn, inst, balance, now)
        if small is not None:
            return small
    try:
        trend_cd.terms_for(p, balance)
        _, policy = await active_policy(conn)
    except ConflictError as exc:
        return str(exc)
    fresh = context_builder.fresh_count(account)
    _, streak = await context_builder.loss_history(conn, account.id, fresh=fresh)
    if await context_builder.counts_afresh(conn, account.id, p.key):
        streak = 0  # this START begins the count again
    if streak >= policy.max_loss_streak:
        return (
            f"{streak} losing trades in a row: the account's lock (your limit is "
            f"{policy.max_loss_streak}) stays on this demo, so a new START could not trade"
        )
    quote = account.base_currency
    held = books.get(("CASH", quote), ZERO) + books.get(("UNMANAGED", quote), ZERO)
    if balance != held and await venue_balance.gap(conn, account) is None:
        return (  # START takes over a balance the owner changed once that check has seen it
            f"{name}'s demo holds {balance:,.2f} {quote} at Exness and {held:,.2f} in the books: "
            "they are compared every 5 minutes, and START works after the next comparison"
        )
    return None


async def withdraw_first(
    conn: AsyncConnection, ms: Sequence[mandates.Mandate], why: str, now: datetime
) -> None:
    """Every OFF's first step, before anything audited is written: the entries of the robots started
    here among these runs that are not sent yet are withdrawn. Other runs are left as they are.
    All of them before the first run ends: an audit record written in between would be held while
    waiting for an entry being sent, which waits for the audit chain (a deadlock)."""
    mine = [m for m in ms if m.strategy_key in mandates.SHARE_ROBOTS]
    for m in mine:
        await controls.decision_locks(conn, m.id)
    if len(mine) > 1:  # both robots' entries in one pass by id, as the expiry sweep locks them
        waiting = select(trade_intents.c.id).where(
            trade_intents.c.account_id.in_([m.account_id for m in mine]),
            trade_intents.c.status.in_(controls.WAITING),
        )
        await conn.execute(waiting.order_by(trade_intents.c.id).with_for_update())
    for m in mine:
        await controls.withdraw_entries(conn, m, why, now)


async def start(
    conn: AsyncConnection,
    *,
    spec: Spec,
    principal: Principal,
    now: datetime,
    settings: Settings,
    clock: Clock,
) -> uuid.UUID:
    """START, with the owner's code (the route's): its new run."""
    if near_a_close(now):
        raise ConflictError(f"{AT_A_CLOSE}{NEW_CODE}")
    await conn.execute(LOCK_WAIT)
    try:
        started = await _start(
            conn, spec=spec, principal=principal, now=now, settings=settings, clock=clock
        )
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == LOCK_REFUSED:
            raise ConflictError(
                f"the robots were busy: {spec.name} was not started; press START again{NEW_CODE}"
            ) from None
        raise
    if near_a_close(clock.now()):  # it waited into a close: undone, never committed there
        raise ConflictError(f"{AT_A_CLOSE}{NEW_CODE}")
    return started


async def _start(
    conn: AsyncConnection,
    *,
    spec: Spec,
    principal: Principal,
    now: datetime,
    settings: Settings,
    clock: Clock,
) -> uuid.UUID:
    p = _profile(spec)
    before = [m.id for m in await robot_setup.running(conn, now, spec)]
    for mandate_id in before:
        await controls.decision_locks(conn, mandate_id)
    if not before:
        await get_state(conn, lock="share")  # the authority state before any audit record
    found = await robot_setup.own_account(conn, spec)
    if found is not None:  # locks the account: a second START waits here, then finds the first's
        account = await get_account(conn, account_id=found)
        await venue_balance.accept_if_needed(conn, account, actor=principal.actor, now=now)
    why = await refusal(conn, now, spec)
    if why is not None:
        raise ConflictError(why)
    assert found is not None  # refused otherwise
    runs = await robot_setup.running(conn, now, spec)
    if [m.id for m in runs] != before:
        raise ConflictError(f"{spec.name}'s run changed at this moment: press START again")
    money = await venue_balance.manage_all(
        conn,
        account,
        actor=principal.actor,
        now=now,
        clock=clock,
        why=f"{spec.name}'s START, {p.decided}",
    )
    for m in runs:  # stopped for good (``refusal``): it ends, so its successor counts afresh
        ctl = await controls.get(conn, m.id)
        await mandates.end(
            conn,
            mandate_id=m.id,
            status="STOPPED",
            by=principal.actor,
            reason=(ctl.status_reason if ctl is not None else None) or "stopped for good",
            now=now,
        )
    # the worker checks the account against its broker again at once
    await queue.enqueue(
        conn,
        kind="trading.reconcile",
        now=now,
        payload={"account_id": str(account.id), "trigger": f"{spec.name}'s START"},
        priority=queue.PRIORITY_SAFETY,
    )
    return await trend_cd.start(
        conn, p=p, account=account, principal=principal, money=money, now=now, settings=settings
    )


async def _to_end(
    conn: AsyncConnection,
    read: Callable[[], Awaitable[list[mandates.Mandate]]],
    homes: Sequence[uuid.UUID],
    why: str,
    now: datetime,
    again: str,
) -> list[mandates.Mandate]:
    """The runs a stop ends, read again under their locks until those of the robots started here no
    longer change (their entries not sent yet withdrawn): a START committing meanwhile is waited, by
    its old run's locks or, with no run on that account (``homes``), by the account's row. So no
    stop answers as done while the robot runs on in a new run.

    The authority state comes before those rows, as everywhere: the emergency stop takes it, then
    the audit chain, then every account's row, so holding a row without it could deadlock with the
    emergency stop. The row's lock leaves other writers' references to the account alone (the
    equity snapshot's)."""
    if homes:
        await get_state(conn, lock="share")
    before: list[uuid.UUID] | None = None
    for _ in range(3):
        runs = await read()
        mine = [m for m in runs if m.strategy_key in mandates.SHARE_ROBOTS]
        if [m.id for m in mine] == before:
            return runs
        before = [m.id for m in mine]
        await withdraw_first(conn, mine, why, now)
        for home in homes:
            if home not in {m.account_id for m in mine}:
                row = select(accounts.c.id).where(accounts.c.id == home)
                await conn.execute(row.with_for_update(key_share=True))
    raise ConflictError(again)


async def off(conn: AsyncConnection, *, spec: Spec, principal: Principal, now: datetime) -> None:
    """OFF: its run ends, an entry not sent yet is withdrawn. An open trade keeps the stop-loss and
    target Exness holds; its rule's own close (``RobotProfile.way_out``) no longer runs."""
    _profile(spec)
    home = await robot_setup.own_account(conn, spec)
    again = f"{spec.name}'s run changed at this moment: press OFF again"
    for m in await _to_end(
        conn,
        lambda: robot_setup.running(conn, now, spec),
        [home] if home is not None else [],
        OFF_WHY,
        now,
        again,
    ):
        await mandates.end(
            conn, mandate_id=m.id, status="REVOKED", by=principal.actor, reason=OFF_WHY, now=now
        )


async def runs_to_stop(
    conn: AsyncConnection, now: datetime, why: str, account_id: uuid.UUID | None = None
) -> list[mandates.Mandate]:
    """For the auto-trader page's "Stop" of one account, or of every one: the active runs to end,
    every robot's; those of the robots started here as OFF finds them. The others are only read."""
    homes = [
        home
        for s in robot_setup.robots()
        if s.profile is not None
        and (home := await robot_setup.own_account(conn, s)) is not None
        and account_id in (None, home)
    ]

    async def read() -> list[mandates.Mandate]:
        return [
            m
            for m in await mandates.active_mandates(conn, now)
            if account_id in (None, m.account_id)
        ]

    again = "a robot's run changed at this moment: press Stop again"
    return await _to_end(conn, read, homes, why, now, again)


async def _locked_run(
    conn: AsyncConnection, now: datetime, spec: Spec
) -> tuple[mandates.Mandate, controls.Controls]:
    """Its run and rules, under its decision's own locks."""
    _profile(spec)
    for m in await robot_setup.running(conn, now, spec):
        await controls.decision_locks(conn, m.id)
        ctl = await controls.get(conn, m.id)
        if ctl is not None and (await mandates.get_mandate(conn, m.id)).active(now):
            return m, ctl
    raise ConflictError(f"{spec.name} is not running")


async def pause(conn: AsyncConnection, *, spec: Spec, principal: Principal, now: datetime) -> None:
    """PAUSE: no new entry, and one not sent yet is withdrawn; its rule's own close still runs. One
    paused or stopped for good already keeps its status and its reason."""
    m, ctl = await _locked_run(conn, now, spec)
    if ctl.status != controls.RUNNING:
        return
    await controls.withdraw_entries(conn, m, controls.BY_THE_OWNER, now)
    changed = await controls.set_status(
        conn,
        m.id,
        controls.PAUSED,
        controls.BY_THE_OWNER,
        now=now,
        actor=principal.actor,
        only_from=controls.RUNNING,
    )
    if not changed:  # undo the withdrawal with it
        raise ConflictError(f"{spec.name}'s status changed at this moment: press PAUSE again")


async def resume(conn: AsyncConnection, *, spec: Spec, principal: Principal, now: datetime) -> None:
    """RESUME, with the owner's code (the route's), only of a paused run."""
    m, ctl = await _locked_run(conn, now, spec)
    if ctl.status == controls.LOSS_LIMIT:
        raise ConflictError(f"{spec.name} stopped for good: a new START is needed")
    changed = await controls.set_status(
        conn,
        m.id,
        controls.RUNNING,
        "resumed by the owner",
        now=now,
        actor=principal.actor,
        new_session=True,
        only_from=controls.PAUSED,
    )
    if not changed:
        raise ConflictError(f"{spec.name} is not paused")
