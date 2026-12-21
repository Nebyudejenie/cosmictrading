"""An HFM demo account's balance changed outside the system (S99; the owner, 2026-11-17, set their
demo's balance to 100 USD in myHF and chose to keep it): the owner accepts HFM's balance, and the
books follow it.

HFM's balance deals (a deposit, a withdrawal, a demo's balance set by hand) never reach the
system: the bridge reports gold's deals only. So the books still hold the old money, every
reconciliation fails on the balance, and new exposure stays blocked. Accepting it:

- only for an HFM demo account (a SANDBOX on an HFM adapter), and only while nothing is open
  there, at HFM or in the books: positions and orders cannot be mistaken for the difference;
- only when the account's latest reconciliation failed on its money alone;
- the money the system manages becomes HFM's balance when that is lower (a withdrawal from it),
  and stays as it was when HFM holds more (the rest is the owner's, outside the system's money:
  UNMANAGED); either way the books then equal HFM's balance exactly;
- one balanced ledger transaction (``ADJUSTMENT_RECONCILE``), audited, with the owner's code
  (the route); a reconciliation follows at once.
- when the money the system manages changes, R08's high-water mark counts from then (S100):
  the old money's best is not a loss of the new money (``context_builder.loss_history``).
- S139b (Qodo's review of S137+S138): accepting and giving all the money lock the account first,
  so two presses at once move the money once; giving all of it trusts only a fresh report of the
  account's own MT5 login (``broker_balance(now=)``).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.audit.service import Actor, record
from cosmic.core.clock import Clock
from cosmic.core.errors import ConflictError
from cosmic.core.money import ZERO
from cosmic.db.schema_execution import fills, orders, reconciliation_items, reconciliation_runs
from cosmic.db.schema_trading import accounts, bridge_state
from cosmic.trading import ledger
from cosmic.trading.accounts import Account
from cosmic.trading.brokers.mt5_bridge import (
    BY_ADAPTER,
    VENUE_EXNESS,
    opening_login,
    report_problem,
)

STEP = "BALANCES"


@dataclass(frozen=True)
class Gap:
    """What HFM holds against what the books hold, for one demo account."""

    account_id: uuid.UUID
    alias: str
    currency: str
    hfm: Decimal  # the broker's balance (nothing open)
    managed: Decimal  # the money the system manages (CASH)
    outside: Decimal  # the owner's money outside it (UNMANAGED)
    broker: str = "HFM"  # whose demo it is, as the owner knows it (S138: Exness's too)

    @property
    def books(self) -> Decimal:
        return self.managed + self.outside

    @property
    def managed_after(self) -> Decimal:
        return min(self.managed, self.hfm)

    @property
    def outside_after(self) -> Decimal:
        return self.hfm - self.managed_after

    @property
    def changes(self) -> bool:
        """Accepting it would change the books (S139b: once accepted, the next check has not yet
        passed, and accepting again changes nothing)."""
        return self.managed_after != self.managed or self.outside_after != self.outside


async def _lock(conn: AsyncConnection, account: Account) -> None:
    """One change of this account's money at a time (S139b: two presses at once)."""
    await conn.execute(select(accounts.c.id).where(accounts.c.id == account.id).with_for_update())


async def _dated(conn: AsyncConnection, account: Account, now: datetime) -> datetime:
    """The time of an entry that makes the books equal the broker's balance: ``now``, or that of
    the last fill the books hold when that is later (the worker recorded it while this press
    waited). What was recorded until then is in it (``reconcile.books_equal_since``)."""
    last: datetime | None = await conn.scalar(
        select(func.max(fills.c.recorded_at))
        .join(orders, orders.c.id == fills.c.order_id)
        .where(orders.c.account_id == account.id)
    )
    return now if last is None else max(now, last)


async def gap(conn: AsyncConnection, account: Account) -> Gap | None:
    """The gap the owner may accept, or None (not an HFM demo account, something open, or the
    latest reconciliation did not fail on the money alone)."""
    bridge = BY_ADAPTER.get(account.broker_adapter or "")
    if bridge is None or account.kind != "SANDBOX" or account.status != "ACTIVE":
        return None
    # The latest check: two checks in one millisecond (a test's frozen clock, 2026-11-25: three
    # full checks failed when the earlier, passed one came back first) are told apart by their
    # IDs, which only increase.
    run = (
        await conn.execute(
            select(reconciliation_runs.c.id, reconciliation_runs.c.status)
            .where(reconciliation_runs.c.account_id == account.id)
            .order_by(desc(reconciliation_runs.c.started_at), desc(reconciliation_runs.c.id))
            .limit(1)
        )
    ).first()
    if run is None or run.status != "FAILED":
        return None
    wrong = list(
        await conn.execute(
            select(reconciliation_items.c.step, reconciliation_items.c.subject).where(
                reconciliation_items.c.run_id == run.id,
                reconciliation_items.c.status != "MATCH",
            )
        )
    )
    quote = account.base_currency
    if [(w.step, w.subject) for w in wrong] != [(STEP, quote)]:
        return None
    snap = await conn.scalar(
        select(bridge_state.c.snapshot).where(bridge_state.c.bridge == bridge.name)
    )
    acct = (snap or {}).get("account") or {}
    if acct.get("currency") != quote or acct.get("balance") is None:
        return None
    if acct.get("positions_total") or acct.get("orders_total") or (snap or {}).get("positions"):
        return None  # something open at HFM: its money is not only the balance
    books = await ledger.balances(conn, account.id)
    if any(book == "POSITION" and amount != ZERO for (book, _), amount in books.items()):
        return None  # something open in the books
    hfm = Decimal(str(acct["balance"]))
    if hfm < ZERO:
        return None
    return Gap(
        account.id,
        account.alias,
        quote,
        hfm,
        books.get(("CASH", quote), ZERO),
        books.get(("UNMANAGED", quote), ZERO),
        "Exness" if bridge.venue.upper() == VENUE_EXNESS else "HFM",
    )


async def accept(conn: AsyncConnection, account: Account, *, actor: Actor, now: datetime) -> Gap:
    """Book HFM's balance for this demo account (see the module's description). Refuses when
    there is nothing the owner may accept."""
    found = await _accept(conn, account, actor=actor, now=now, if_needed=False)
    assert found is not None  # refused otherwise
    return found


async def accept_if_needed(
    conn: AsyncConnection, account: Account, *, actor: Actor, now: datetime
) -> Gap | None:
    """As ``accept`` for a learning run's START (S139b, Qodo's review of PR #4), decided under
    the account's lock: an acceptance that committed just before, or while this waited for the
    lock, is found done rather than refused. None when nothing is left to accept."""
    return await _accept(conn, account, actor=actor, now=now, if_needed=True)


async def _accept(
    conn: AsyncConnection, account: Account, *, actor: Actor, now: datetime, if_needed: bool
) -> Gap | None:
    await _lock(conn, account)
    found = await gap(conn, account)
    if if_needed and (found is None or not found.changes):
        return None
    if found is None:
        raise ConflictError(
            "there is no balance difference to accept: the account is not a demo account, "
            "something is open, or its latest check did not fail on its money alone"
        )
    cash = found.managed_after - found.managed
    outside = found.outside_after - found.outside
    if cash == ZERO and outside == ZERO:
        raise ConflictError("the books already hold the broker's balance")
    entries = [
        e
        for e in (
            ledger.Entry("CASH", found.currency, cash),
            ledger.Entry("UNMANAGED", found.currency, outside),
            ledger.Entry("CAPITAL", found.currency, -(cash + outside)),
        )
        if e.amount != ZERO
    ]
    await ledger.post(
        conn,
        account_id=account.id,
        kind="ADJUSTMENT_RECONCILE",
        ref_type=ledger.BALANCE_ACCEPTED,
        ref_id=f"{account.id}:{now.isoformat()}",
        description=(
            f"The broker's balance {found.hfm} {found.currency}, changed outside the system, "
            "accepted by "
            f"the owner: the system manages {found.managed_after}, the rest is outside its money"
        ),
        entries=entries,
        now=await _dated(conn, account, now),
        is_simulated=True,  # a demo account's money
    )
    await record(
        conn,
        action="account.venue_balance_accepted",
        actor=actor,
        occurred_at=now,
        entity_type="account",
        entity_id=account.id,
        payload={
            "alias": account.alias,
            "currency": found.currency,
            "hfm_balance": str(found.hfm),
            "books_before": str(found.books),
            "managed_before": str(found.managed),
            "managed_after": str(found.managed_after),
            "outside_after": str(found.outside_after),
        },
    )
    return found


async def amounts(conn: AsyncConnection, account: Account) -> tuple[Decimal, Decimal]:
    """The money the system manages (CASH) and the owner's money kept apart (UNMANAGED)."""
    books = await ledger.balances(conn, account.id)
    quote = account.base_currency
    return books.get(("CASH", quote), ZERO), books.get(("UNMANAGED", quote), ZERO)


async def broker_balance(
    conn: AsyncConnection, account: Account, now: datetime | None = None
) -> Decimal | None:
    """The balance the account's own terminal reports, in its currency; None when unknown. With
    ``now`` (S139b: before money is moved on it), only from a fresh report of the MT5 login the
    account was opened on (``opening_login``, never inferred), as an order would need
    (``mt5_bridge.report_problem``); None when that login is not recorded."""
    bridge = BY_ADAPTER.get(account.broker_adapter or "")
    if bridge is None:
        return None
    row = (
        await conn.execute(
            select(bridge_state.c.snapshot, bridge_state.c.received_at).where(
                bridge_state.c.bridge == bridge.name
            )
        )
    ).first()
    snap = (row.snapshot if row is not None else None) or {}
    if now is not None:
        login = await opening_login(conn, account.id)
        if row is None or login is None or report_problem(snap, row.received_at, now, login):
            return None
    return _balance(snap, account)


def _balance(snap: Mapping[str, Any], account: Account) -> Decimal | None:
    acct = snap.get("account") or {}
    if acct.get("currency") != account.base_currency or acct.get("balance") is None:
        return None
    return Decimal(str(acct["balance"]))


async def manage_all(
    conn: AsyncConnection,
    account: Account,
    *,
    actor: Actor,
    now: datetime,
    clock: Clock,
    why: str,
) -> Decimal:
    """The owner gives the system all of their demo's money (S138: Robot A's learning run on its
    demo at 10,000 USD, the owner's decision of 2026-12-06): the money kept apart as theirs
    (UNMANAGED) joins the money the system manages (CASH). Only on a robot's demo account, only
    while nothing is open there or in the books, and only when the books hold the broker's
    balance (accept it first). R08's best counts from here, as after an acceptance. Audited; the
    owner's code is the route's. Returns the money the system then manages.

    ``now`` dates the transfer and its record; ``clock`` is read again once the report is read,
    after any wait for the account's lock, to judge that report's freshness (Qodo's second
    review of PR #4: a report fresh when START began may have expired while it waited)."""
    bridge = BY_ADAPTER.get(account.broker_adapter or "")
    if bridge is None or account.kind != "SANDBOX" or account.status != "ACTIVE":
        raise ConflictError("only a robot's own demo account can be given all its money")
    await _lock(conn, account)
    books = await ledger.balances(conn, account.id)
    if any(book == "POSITION" and amount != ZERO for (book, _), amount in books.items()):
        raise ConflictError("a trade is open in the books: wait until it closes")
    quote = account.base_currency
    managed, outside = books.get(("CASH", quote), ZERO), books.get(("UNMANAGED", quote), ZERO)
    login = await opening_login(conn, account.id)
    if login is None:
        raise ConflictError(
            "the MT5 login this account was opened on is not recorded: its money is never moved"
        )
    # One report, read after the books, answers everything (S139b, Qodo's review of PR #4): its
    # login and freshness, nothing open there, and its balance. Two reads could disagree.
    row = (
        await conn.execute(
            select(bridge_state.c.snapshot, bridge_state.c.received_at).where(
                bridge_state.c.bridge == bridge.name
            )
        )
    ).first()
    snap = (row.snapshot if row is not None else None) or {}
    if row is None or report_problem(snap, row.received_at, clock.now(), login) is not None:
        raise ConflictError(
            "its terminal has not reported this account's own MT5 login just now: wait a minute "
            "and press again"
        )
    acct = snap.get("account") or {}
    if acct.get("positions_total") or acct.get("orders_total") or snap.get("positions"):
        raise ConflictError("a trade or an order is open at the broker: wait until it closes")
    broker = _balance(snap, account)
    if broker is None:
        raise ConflictError("its terminal has not reported this account's balance in its currency")
    if broker != managed + outside:
        raise ConflictError(
            "the books do not hold the broker's balance yet: accept the broker's balance first"
        )
    if outside <= ZERO:
        return managed
    await ledger.post(
        conn,
        account_id=account.id,
        kind="ADJUSTMENT_RECONCILE",
        ref_type=ledger.BALANCE_ACCEPTED,
        ref_id=f"{account.id}:{now.isoformat()}:all",
        description=(
            f"the owner gives the system all of the demo's {broker} {quote}: {outside} more "
            f"managed ({why})"
        )[:500],
        entries=[ledger.Entry("CASH", quote, outside), ledger.Entry("UNMANAGED", quote, -outside)],
        now=await _dated(conn, account, now),
        is_simulated=True,  # a demo account's money
    )
    await record(
        conn,
        action="account.venue_balance_managed",
        actor=actor,
        occurred_at=now,
        entity_type="account",
        entity_id=account.id,
        payload={
            "alias": account.alias,
            "currency": quote,
            "broker_balance": str(broker),
            "managed_before": str(managed),
            "managed_after": str(managed + outside),
            "why": why,
        },
    )
    return managed + outside
