"""Reconciliation (V6 §1818): BROKER_ORDERS → FILLS → POSITIONS → BALANCES → LEDGER →
ACCOUNT_STATE. Broker-confirmed facts are imported (audited); anything unexplained is a
MISMATCH that fails the run, marks the account FAILED and blocks new exposure. Internal
records are never overwritten with guesses."""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import ColumnElement, func, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.audit.service import Actor, record
from cosmic.core.clock import Clock
from cosmic.core.ids import uuid7
from cosmic.core.jsonutil import to_jsonable
from cosmic.core.money import ZERO
from cosmic.db.engine import Database
from cosmic.db.schema import incidents
from cosmic.db.schema_execution import fills, reconciliation_items, reconciliation_runs
from cosmic.db.schema_execution import orders as orders_t
from cosmic.db.schema_market import instruments
from cosmic.db.schema_trading import ledger_txns, positions
from cosmic.market import data as md
from cosmic.notify.alerts import Alert, notify_alert
from cosmic.ops.incidents import Category, raise_incident, resolve_by_key
from cosmic.trading import ledger, orders
from cosmic.trading.accounts import get_account, set_reconciliation_status
from cosmic.trading.brokers import mt5_bridge
from cosmic.trading.brokers.base import (
    BrokerAmbiguousError,
    BrokerOrderNotFoundError,
    BrokerUnavailableError,
    VenueFill,
    VenueOrderStatus,
)
from cosmic.trading.brokers.registry import BrokerRegistry
from cosmic.trading.execution import ACTIVE_STATES, NOT_FOUND_GRACE, ExecutionService
from cosmic.trading.fills import apply_fill
from cosmic.trading.hand_close import MARK as CLOSED_BY_HAND
from cosmic.trading.modes import SIMULATED_ACCOUNT_KINDS, account_fields, account_ref
from cosmic.trading.orders import OrderStatus, Source, list_orders
from cosmic.trading.orders import OrderStatus as S
from cosmic.trading.proposals import entry_held, sellable
from cosmic.trading.review import create_review_if_closed
from cosmic.trading.sandbox import tracked_assets

ACTOR = Actor.system("reconciliation")
CENT = Decimal("0.01")  # a broker books money in whole cents (S121)
# Venue and server clocks differ slightly; a trade this close before opening is still counted
# (and then fails as unknown, which is the safe direction).
OPENING_SKEW = timedelta(minutes=5)
# Accounts that speak for a venue account which may hold more than they manage (ADR-026,
# ADR-034): only the tracked assets are compared, and fills from before the opening are not
# theirs.
SHARED_VENUE_ACCOUNT_KINDS = frozenset({"SANDBOX", "LIVE"})


@dataclass
class Item:
    step: str
    subject: str
    status: str  # MATCH | MISMATCH | IMPORTED | RESOLVED
    internal: str | None = None
    broker: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ReconResult:
    run_id: uuid.UUID
    passed: bool
    mismatches: tuple[str, ...]
    imported: int


IN_FLIGHT = NOT_FOUND_GRACE  # an order created or sent this recently may still be on its way


# the venue-unreachable incident's own causes
RECONNECTING = ":reconnecting"
CAUSES = ("", ":money", ":other-account", RECONNECTING)
CAUSE_CHANGED = "the reason changed"  # its resolution when another cause takes its place


async def _open(conn: AsyncConnection, key: str) -> bool:
    found = await conn.scalar(
        select(incidents.c.id).where(incidents.c.dedup_key == key, incidents.c.status != "RESOLVED")
    )
    return found is not None


def _cause(error: str) -> str:
    if mt5_bridge.MONEY_NOT_HANDLED in error:
        return ":money"
    if mt5_bridge.OTHER_ACCOUNT in error:
        return ":other-account"
    if mt5_bridge.NOT_LOADED in error:  # its advice is to wait: a silence after it is told apart
        return RECONNECTING
    return ""


def _advice(error: str) -> str:
    """What the owner should do when the venue cannot be read for reconciliation."""
    if mt5_bridge.MONEY_NOT_HANDLED in error:
        return (
            "Log MetaTrader 5 on the Windows VM back into the USD demo account: this server does "
            "not handle an account kept in another currency (a Cent account's cents) yet."
        )
    if mt5_bridge.OTHER_ACCOUNT in error:
        return (
            "Log MetaTrader 5 on the Windows VM back into the account this account was "
            "opened on; nothing is traded or reconciled on another account."
        )
    if mt5_bridge.NOT_LOADED in error:
        return (
            "Nothing: MetaTrader 5 reconnects by itself, usually within a minute, and the account "
            "is checked again within 5 minutes."
        )
    return (
        "Restore the connection to the venue (the computer, MetaTrader 5 and the bridge). "
        "Nothing needs doing at the venue."
    )


class Reconciler:
    def __init__(
        self, db: Database, clock: Clock, brokers: BrokerRegistry, execution: ExecutionService
    ) -> None:
        self.db = db
        self.clock = clock
        self.brokers = brokers
        self.execution = execution

    async def reconcile(self, account_id: uuid.UUID, *, trigger: str) -> ReconResult:
        started = self.clock.now()
        run_id = uuid7()
        async with self.db.transaction() as conn:
            account = await get_account(conn, account_id=account_id)
            await conn.execute(
                reconciliation_runs.insert().values(
                    id=run_id,
                    account_id=account_id,
                    trigger=trigger[:100],
                    started_at=started,
                    status="RUNNING",
                )
            )
        broker = self.brokers.for_account(account)
        items: list[Item] = []
        try:
            items += await self._orders(account_id)
            venue_open = await broker.list_open_orders(account_id)
            venue_fills = await broker.get_fills(account_id, since=None)
            venue_balances = await broker.get_balances(account_id)
            if account.kind in SHARED_VENUE_ACCOUNT_KINDS:
                # A venue key can carry trades from before this account existed (manual tests,
                # an earlier account, the owner's own trading): they are not this account's.
                opened = account.created_at - OPENING_SKEW
                venue_fills = [f for f in venue_fills if f.filled_at >= opened]
            # Trades the owner made by hand in MT5 are theirs, outside the system's money (S59).
            own = (
                await broker.own_deals(account_id, account.created_at - OPENING_SKEW)
                if isinstance(broker, mt5_bridge.HfmBridgeAdapter)
                else []
            )
            # The system's own trades the owner closed by hand in MT5 (S71).
            hand = (
                await broker.hand_closes(account_id)
                if isinstance(broker, mt5_bridge.HfmBridgeAdapter)
                else []
            )
            # What the broker booked for each of the system's closing deals (S141i).
            roundings = (
                await broker.deal_roundings(account_id)
                if isinstance(broker, mt5_bridge.HfmBridgeAdapter)
                else []
            )
        except (BrokerUnavailableError, BrokerAmbiguousError) as exc:
            items.append(
                Item(
                    "ACCOUNT_STATE",
                    "venue",
                    "MISMATCH",
                    detail={"error": f"venue unreachable: {exc}"},
                )
            )
            return await self._finish(run_id, account_id, items, trigger)
        if own:
            await self._book_own(account, own)
        for hc in hand:
            await self._adopt_hand_close(account, hc)
        async with self.db.connect() as conn:
            internal = {
                o.client_order_id: o for o in await list_orders(conn, account_id=account_id)
            }
            final_but_listed = []
            for vo in venue_open:
                o = internal.get(vo.client_order_id)
                if o is None:
                    items.append(
                        Item(
                            "BROKER_ORDERS",
                            vo.client_order_id,
                            "MISMATCH",
                            None,
                            vo.status.value,
                            {"problem": "order open at venue but unknown internally"},
                        )
                    )
                elif o.status not in ACTIVE_STATES:
                    final_but_listed.append((vo, o))
            # FILLS
            unique = {f.venue_fill_id: f for f in venue_fills}
            known = {
                r.broker_fill_id: r
                for r in await conn.execute(
                    select(fills.c.broker_fill_id, fills.c.quantity, fills.c.price)
                    .join(orders_t, orders_t.c.id == fills.c.order_id)
                    .where(orders_t.c.account_id == account_id)
                )
            }
        for vo, o in final_but_listed:
            # The open-orders list was read a moment ago; an order settled since (a concurrent
            # cancel) is no mismatch. Only a venue that still reports it open is one.
            if await self._still_open(broker, account_id, vo.client_order_id):
                items.append(
                    Item(
                        "BROKER_ORDERS",
                        vo.client_order_id,
                        "MISMATCH",
                        o.status.value,
                        vo.status.value,
                        {"problem": "venue still has an order we consider final"},
                    )
                )
            else:
                items.append(
                    Item(
                        "BROKER_ORDERS",
                        vo.client_order_id,
                        "MATCH",
                        o.status.value,
                        o.status.value,
                        {"note": "finished at the venue while this reconciliation ran"},
                    )
                )
        missing_orders: set[str] = set()
        for fid, vf in unique.items():
            if fid in known:
                k = known[fid]
                same = k.quantity == vf.quantity and k.price == vf.price
                items.append(
                    Item(
                        "FILLS",
                        fid,
                        "MATCH" if same else "MISMATCH",
                        f"{k.quantity}@{k.price}",
                        f"{vf.quantity}@{vf.price}",
                    )
                )
            elif vf.client_order_id in internal:
                missing_orders.add(vf.client_order_id)
            else:
                items.append(
                    Item(
                        "FILLS",
                        fid,
                        "MISMATCH",
                        None,
                        f"{vf.quantity}@{vf.price}",
                        {"problem": "fill for an order unknown internally"},
                    )
                )
        for coid in sorted(missing_orders):
            await self.execution.sync_order(internal[coid].id, source=Source.RECONCILE)
            items.append(
                Item("FILLS", coid, "IMPORTED", detail={"note": "broker-confirmed fills imported"})
            )
        for fid in known:
            if fid not in unique:
                items.append(
                    Item(
                        "FILLS",
                        fid,
                        "MISMATCH",
                        "recorded internally",
                        None,
                        {"problem": "internal fill not reported by the venue"},
                    )
                )
        if isinstance(broker, mt5_bridge.HfmBridgeAdapter):
            await self._book_deal_roundings(account, roundings)
            await self._book_cent_rounding(account, venue_balances)
        async with self.db.connect() as conn:
            tracked = (
                await tracked_assets(conn, account.venue_key)
                if account.kind in SHARED_VENUE_ACCOUNT_KINDS
                else None
            )
            items += await self._balances(
                conn, account_id, account.base_currency, venue_balances, tracked
            )
        return await self._finish(run_id, account_id, items, trigger)

    async def _book_deal_roundings(
        self, account: Any, found: list[mt5_bridge.DealRounding]
    ) -> None:
        """S141i (the owner's decision of 2026-12-18): Exness books each closed trade's profit in
        whole cents, the books hold it exactly. On 2026-12-18 two of Robot B's trades closed and
        a third opened within one 5-minute check: the two roundings added up to a cent, the check
        failed and Robot B was stopped (R03) until the owner accepted Exness's balance.

        So each closing deal's rounding is booked here, once, as Exness reports it (the profit it
        booked against the exact result of its own prices), open trades or not. Only for a deal
        the books hold as a fill recorded after they last equalled the broker's balance (a check
        that passed, a rounding booked the S121 way, the owner's acceptance; a fill from before
        that has its rounding in the books already), and only a difference under a cent from a
        profit in whole cents. Anything else stays for the check to show."""
        small = bookable(found)
        if not small:
            return
        quote = account.base_currency
        now = self.clock.now()
        async with self.db.transaction() as conn:
            entry, check = await books_equal_since(conn, account.id)
            unbooked: list[ColumnElement[bool]] = []
            if entry is not None:  # it holds every fill recorded until then
                unbooked.append(fills.c.recorded_at > entry)
            if check is not None:  # a fill of that very instant may have come after it began
                unbooked.append(fills.c.recorded_at >= check)
            held = set(
                (
                    await conn.execute(
                        select(fills.c.broker_fill_id)
                        .join(orders_t, orders_t.c.id == fills.c.order_id)
                        .where(
                            orders_t.c.account_id == account.id,
                            fills.c.broker_fill_id.in_([r.ticket for r in small]),
                            *unbooked,
                        )
                    )
                ).scalars()
            )
            for r in small:
                if r.ticket not in held:
                    continue
                await ledger.post(
                    conn,
                    account_id=account.id,
                    kind="ADJUSTMENT_RECONCILE",
                    ref_type=ledger.DEAL_ROUNDING,
                    ref_id=f"{account.id}:deal:{r.ticket}",
                    description=(
                        f"The broker booked {r.booked} {quote} for its deal {r.ticket}, whose "
                        f"prices make {r.exact}: whole cents; {r.rounding:+} {quote} of rounding "
                        "booked"
                    ),
                    entries=[
                        ledger.Entry("CASH", quote, r.rounding),
                        ledger.Entry("CAPITAL", quote, -r.rounding),
                    ],
                    now=now,
                    is_simulated=account.kind in SIMULATED_ACCOUNT_KINDS,
                )

    async def _book_cent_rounding(self, account: Any, venue_balances: list[Any]) -> None:
        """S121 (the owner's Exness demo, 2026-11-26): a broker that prices gold to 3 decimals
        books each closed trade's profit in whole cents (17.79 for a move worth 17.789); our
        books hold it exactly, so they were 0.001 away and the check failed. With nothing open,
        here or at the venue, a difference under one cent from a venue balance in whole cents is
        that rounding: booked here, labelled, so the books equal the venue's to the cent.
        Anything of a cent or more, or with anything open, stays a mismatch. Since S141i each
        closing deal's rounding is booked first, deal by deal (``_book_deal_roundings``): this
        sum is then only what that could not tell, as before."""
        quote = account.base_currency
        venue = {b.asset: b.total for b in venue_balances}
        v_cash = venue.get(quote)
        if v_cash is None or v_cash != v_cash.quantize(CENT):
            return
        if any(asset != quote and amount != ZERO for asset, amount in venue.items()):
            return  # something open at the venue: its cash is not only closed trades
        async with self.db.transaction() as conn:
            books = await ledger.balances(conn, account.id)
            if any(book == "POSITION" and amount != ZERO for (book, _), amount in books.items()):
                return
            held = await conn.scalar(
                select(func.count())
                .select_from(positions)
                .where(positions.c.account_id == account.id, positions.c.quantity != ZERO)
            )
            if held:
                return
            mine = books.get(("CASH", quote), ZERO) + books.get(("UNMANAGED", quote), ZERO)
            diff = v_cash - mine
            if diff == ZERO or abs(diff) >= CENT:
                return
            now = self.clock.now()  # after every fill it holds (``books_equal_since``)
            await ledger.post(
                conn,
                account_id=account.id,
                kind="ADJUSTMENT_RECONCILE",
                ref_type=ledger.CENT_ROUNDING,
                ref_id=f"{account.id}:{now.isoformat()}",
                description=(
                    f"The broker books each closed trade's profit in whole cents: its balance "
                    f"{v_cash} {quote}, ours {mine}; {diff:+} {quote} of rounding booked"
                ),
                entries=[
                    ledger.Entry("CASH", quote, diff),
                    ledger.Entry("CAPITAL", quote, -diff),
                ],
                now=now,
                is_simulated=account.kind in SIMULATED_ACCOUNT_KINDS,
            )

    async def _book_own(self, account: Any, own: list[mt5_bridge.OwnDeal]) -> None:
        """Each deal of a trade the owner made by hand, once: what it did to the venue's balance,
        booked as UNMANAGED (theirs, outside the system's money), so the comparison stays exact
        while equity, positions and risk keep counting only the system's own trades."""
        quote = account.base_currency
        async with self.db.transaction() as conn:
            for d in own:
                if d.result == ZERO:
                    continue
                await ledger.post(
                    conn,
                    account_id=account.id,
                    kind="ADJUSTMENT_RECONCILE",
                    ref_type="venue_own_trade",
                    ref_id=f"{account.id}:{d.ticket}",
                    description=(
                        f"Your own trade at the venue, made by hand (deal {d.ticket}, {d.symbol}): "
                        f"{d.result} {quote}, outside the system's money"
                    ),
                    entries=[
                        ledger.Entry("UNMANAGED", quote, d.result),
                        ledger.Entry("CAPITAL", quote, -d.result),
                    ],
                    now=self.clock.now(),
                    is_simulated=account.kind in SIMULATED_ACCOUNT_KINDS,
                )

    async def _adopt_hand_close(self, account: Any, hc: mt5_bridge.HandClose) -> None:
        await adopt_venue_close(self.db, self.clock, account, hc)

    async def _still_open(self, broker: Any, account_id: uuid.UUID, client_order_id: str) -> bool:
        """Asked again: a venue that cannot answer, or no longer knows the order it just
        listed as open, still counts as open (fail closed)."""
        try:
            again = await broker.get_order(account_id, client_order_id)
        except (BrokerOrderNotFoundError, BrokerUnavailableError, BrokerAmbiguousError):
            return True
        return again.status in (VenueOrderStatus.OPEN, VenueOrderStatus.PARTIALLY_FILLED)

    async def _orders(self, account_id: uuid.UUID) -> list[Item]:
        out: list[Item] = []
        async with self.db.connect() as conn:
            active = await list_orders(conn, account_id=account_id, statuses=ACTIVE_STATES)
        for o in active:
            before = o.status
            after = await self.execution.sync_order(o.id, source=Source.RECONCILE)
            if after.status is OrderStatus.UNKNOWN_ORDER_STATE:
                out.append(
                    Item(
                        "BROKER_ORDERS",
                        o.client_order_id,
                        "MISMATCH",
                        before.value,
                        "unresolved",
                        {"problem": "order state still unknown; waiting for venue evidence"},
                    )
                )
            elif after.status in (OrderStatus.AUTHORIZED, OrderStatus.SUBMITTING):
                # An order being sent right now (the stop pressed mid-send, a scheduled run
                # meeting a submission) is no disagreement yet; an old one is.
                fresh = self.clock.now() - (after.submitted_at or after.created_at) < IN_FLIGHT
                out.append(
                    Item(
                        "BROKER_ORDERS",
                        o.client_order_id,
                        "MISMATCH",
                        after.status.value,
                        None,
                        {
                            "problem": "being sent now"
                            if fresh
                            else "order transmission state unresolved",
                            "in_flight": fresh,
                        },
                    )
                )
            elif before is OrderStatus.UNKNOWN_ORDER_STATE:
                out.append(
                    Item(
                        "BROKER_ORDERS",
                        o.client_order_id,
                        "RESOLVED",
                        before.value,
                        after.status.value,
                    )
                )
            else:
                out.append(
                    Item(
                        "BROKER_ORDERS",
                        o.client_order_id,
                        "MATCH",
                        after.status.value,
                        after.status.value,
                    )
                )
        return out

    async def _balances(
        self,
        conn: AsyncConnection,
        account_id: uuid.UUID,
        quote: str,
        venue_balances: list[Any],
        tracked: set[str] | None = None,
    ) -> list[Item]:
        """Venue holdings = what the account manages + what it records as UNMANAGED. A SANDBOX
        or LIVE account compares only its ``tracked`` assets (the venue account may hold many
        others: test funds, or the owner's own coins)."""
        out: list[Item] = []
        venue = {b.asset: b.total for b in venue_balances}
        unmanaged = {
            asset: amount
            for (book, asset), amount in (await ledger.balances(conn, account_id)).items()
            if book == "UNMANAGED"
        }
        # POSITIONS: internal positions per base asset vs venue holdings of that asset.
        rows = await conn.execute(
            select(positions.c.quantity, instruments.c.canonical_key)
            .join(instruments, instruments.c.id == positions.c.instrument_id)
            .where(positions.c.account_id == account_id)
        )
        internal_pos: dict[str, Decimal] = defaultdict(lambda: ZERO)
        for r in rows:
            base = r.canonical_key.split(":", 1)[1].split("/", 1)[0]
            internal_pos[base] += r.quantity
        others = (tracked if tracked is not None else set(venue)) - {quote}
        for asset in sorted(set(internal_pos) | others):
            held, outside = internal_pos.get(asset, ZERO), unmanaged.get(asset, ZERO)
            i, b = held + outside, venue.get(asset, ZERO)
            out.append(
                Item(
                    "POSITIONS",
                    asset,
                    "MATCH" if i == b else "MISMATCH",
                    str(i),
                    str(b),
                    {"position": held, "unmanaged": outside} if outside else {},
                )
            )
        # BALANCES: ledger cash (+ unmanaged) vs venue cash.
        cash = await ledger.book_balance(conn, account_id, "CASH", quote)
        outside = unmanaged.get(quote, ZERO)
        v_cash = venue.get(quote, ZERO)
        out.append(
            Item(
                "BALANCES",
                quote,
                "MATCH" if cash + outside == v_cash else "MISMATCH",
                str(cash + outside),
                str(v_cash),
                {"cash": cash, "unmanaged": outside} if outside else {},
            )
        )
        # LEDGER: positions table vs ledger POSITION book (internal consistency).
        for asset, qty in sorted(internal_pos.items()):
            book = await ledger.book_balance(conn, account_id, "POSITION", asset)
            out.append(
                Item(
                    "LEDGER",
                    asset,
                    "MATCH" if book == qty else "MISMATCH",
                    str(qty),
                    f"ledger {book}",
                )
            )
        return out

    async def _finish(
        self, run_id: uuid.UUID, account_id: uuid.UUID, items: list[Item], trigger: str
    ) -> ReconResult:
        now = self.clock.now()
        mismatches = tuple(
            f"{i.step} {i.subject}: internal={i.internal} venue={i.broker} "
            f"{i.detail.get('problem', '')}".strip()
            for i in items
            if i.status == "MISMATCH"
        )
        passed = not mismatches
        imported = sum(1 for i in items if i.status == "IMPORTED")
        async with self.db.transaction() as conn:
            for it in items:
                await conn.execute(
                    reconciliation_items.insert().values(
                        id=uuid7(),
                        run_id=run_id,
                        step=it.step,
                        subject=it.subject[:200],
                        internal_value=it.internal,
                        broker_value=it.broker,
                        status=it.status,
                        detail=to_jsonable(it.detail),
                    )
                )
            items_summary = {
                "items": len(items),
                "mismatches": len(mismatches),
                "imported": imported,
            }
            await conn.execute(
                update(reconciliation_runs)
                .where(reconciliation_runs.c.id == run_id)
                .values(
                    finished_at=now, status="PASSED" if passed else "FAILED", summary=items_summary
                )
            )
            account = await get_account(conn, account_id=account_id)
            ref = account_ref(account.alias, account.kind, account.broker_adapter)
            key = f"accounting.reconciliation_failed:{account.alias}"
            failed = [i for i in items if i.status == "MISMATCH"]
            # Each cause its own incident, so the owner is told when the cause (and so the
            # advice) changes: a silent bridge, money it cannot read, another MT5 account, MT5
            # reconnecting (S141a).
            base = f"accounting.venue_unreachable:{account.alias}"
            cause = _cause(str(failed[0].detail.get("error", ""))) if failed else ""
            unreachable_key = base + cause
            # S141a, Qodo's review of PR #9: MT5 reconnecting in the middle of an outage that
            # began as a silence is that same outage: one incident, told once, its words the
            # latest. A reconnect on its own is said in the portal only: its advice is to wait,
            # and the bridge's own alert tells the owner once it lasts (``bridge_sync``).
            waiting = cause == RECONNECTING
            merged = waiting and await _open(conn, base)
            if merged:
                unreachable_key = base
            quiet = waiting and not merged
            unreachable = bool(failed) and all(
                i.step == "ACCOUNT_STATE"
                and str(i.detail.get("error", "")).startswith("venue unreachable")
                for i in failed
            )
            in_flight = bool(failed) and all(i.detail.get("in_flight") for i in failed)
            if passed:
                await set_reconciliation_status(
                    conn, account_id=account_id, status="OK", now=now, reconciled=True
                )
                for k in (key, *(base + c for c in CAUSES)):
                    await resolve_by_key(
                        conn, dedup_key=k, now=now, resolution=f"reconciliation {run_id} passed"
                    )
            elif in_flight:  # only orders on their way: not reconciled yet, nothing disagrees
                await set_reconciliation_status(
                    conn, account_id=account_id, status="REQUIRED", now=now
                )
            elif unreachable:  # nothing was compared: say so, and weigh what is at stake
                await set_reconciliation_status(
                    conn, account_id=account_id, status="FAILED", now=now
                )
                for c in CAUSES:
                    if base + c != unreachable_key:
                        await resolve_by_key(
                            conn, dedup_key=base + c, now=now, resolution=CAUSE_CHANGED
                        )
                held, active = await _exposure(conn, account_id)
                critical = bool(held or active) and not quiet
                at_stake = (
                    f" It holds {held} position(s) and {active} active order(s)."
                    if held or active
                    else " It holds no position and no active order."
                )
                await raise_incident(
                    conn,
                    dedup_key=unreachable_key,
                    category=Category.ACCOUNTING,
                    alert=Alert(
                        title="venue unreachable, account not reconciled",
                        severity="CRITICAL" if critical else "WARNING",
                        what_happened=f"Reconciliation could not reach the venue for "
                        f"{account.alias}: {failed[0].detail['error']}.",
                        verified="Nothing is known to disagree; the account could not be "
                        "checked." + at_stake,
                        uncertain="What happened at the venue meanwhile (fills, stop-outs) "
                        "until it can be reached.",
                        risk_now="New exposure on this account is blocked until it reconciles. "
                        "Positions keep the protective orders the venue holds.",
                        action_taken="Account marked reconciliation FAILED; reconciliation is "
                        "retried every 5 minutes.",
                        owner_action=_advice(str(failed[0].detail["error"])),
                        account=ref,
                    ),
                    now=now,
                    detail={"run_id": run_id, "error": failed[0].detail["error"]},
                    # A warning stays in the portal: the bridge's own "offline" alert already
                    # reaches Telegram; held positions make it critical, and it goes there too.
                    telegram=critical,
                )
            else:
                await set_reconciliation_status(
                    conn, account_id=account_id, status="FAILED", now=now
                )
                await raise_incident(
                    conn,
                    dedup_key=key,
                    category=Category.ACCOUNTING,
                    alert=Alert(
                        title="Reconciliation failed",
                        severity="CRITICAL",
                        what_happened=f"Our records and the venue disagree for {account.alias} "
                        f"({len(mismatches)} mismatch(es)).",
                        verified="The venue's orders, fills, positions or balances differ from "
                        "ours (details on the reconciliation run).",
                        uncertain="Which side is wrong until the items are reviewed.",
                        risk_now="New exposure on this account is blocked; existing positions "
                        "and protective orders stay as they are.",
                        action_taken="Account marked reconciliation FAILED; nothing was "
                        "changed at the venue.",
                        owner_action="Open the reconciliation run on the Portfolio page, review "
                        "each mismatch, then reconcile again. Do not resubmit orders manually.",
                        account=ref,
                    ),
                    now=now,
                    detail={"run_id": run_id, "mismatches": list(mismatches)[:20]},
                )
            await record(
                conn,
                action="reconciliation.passed" if passed else "reconciliation.failed",
                actor=ACTOR,
                occurred_at=now,
                entity_type="account",
                entity_id=account_id,
                payload={
                    "run_id": run_id,
                    "trigger": trigger,
                    **items_summary,
                    **account_fields(account.alias, account.kind, account.broker_adapter),
                },
            )
        return ReconResult(run_id, passed, mismatches, imported)


async def _exposure(conn: AsyncConnection, account_id: uuid.UUID) -> tuple[int, int]:
    """(positions held, active orders) of an account, from our own records."""
    held = int(
        await conn.scalar(
            select(func.count())
            .select_from(positions)
            .where(positions.c.account_id == account_id, positions.c.quantity != 0)  # shorts too
        )
        or 0
    )
    active = len(await list_orders(conn, account_id=account_id, statuses=ACTIVE_STATES))
    return held, active


def bookable(found: list[mt5_bridge.DealRounding]) -> list[mt5_bridge.DealRounding]:
    """The deals whose difference is a broker's rounding to the cent (S141i): a profit booked in
    whole cents, less than a cent from the exact result of its prices. Nothing else is booked as
    a rounding; a cent or more is a real difference, for the check to show."""
    return [
        r for r in found if r.booked == r.booked.quantize(CENT) and ZERO < abs(r.rounding) < CENT
    ]


async def books_equal_since(
    conn: AsyncConnection, account_id: uuid.UUID
) -> tuple[datetime | None, datetime | None]:
    """When the books last equalled the broker's balance (S141i), None for never: when an entry
    last made them equal (the S121 rounding, the owner's acceptance), and when the account's
    latest check that passed began. A fill from before has its rounding in the books already.

    By time alone: two programs' IDs of one instant do not say which came first (Qodo's reviews
    of PR #15). Such an entry holds every fill recorded until its own time, that instant
    included: it is never dated before a fill it holds. A check that passed holds what was
    recorded before it began; a fill of that very instant may have come after, so it is looked
    at again, and its rounding is booked once (the deal's number is its reference)."""
    entry: datetime | None = await conn.scalar(
        select(func.max(ledger_txns.c.created_at)).where(
            ledger_txns.c.account_id == account_id,
            ledger_txns.c.kind == "ADJUSTMENT_RECONCILE",
            ledger_txns.c.ref_type.in_((ledger.CENT_ROUNDING, ledger.BALANCE_ACCEPTED)),
        )
    )
    check: datetime | None = await conn.scalar(
        select(func.max(reconciliation_runs.c.started_at)).where(
            reconciliation_runs.c.account_id == account_id,
            reconciliation_runs.c.status == "PASSED",
        )
    )
    return entry, check


async def latest_run(conn: AsyncConnection, account_id: uuid.UUID) -> Any:
    return (
        await conn.execute(
            select(reconciliation_runs)
            .where(reconciliation_runs.c.account_id == account_id)
            .order_by(reconciliation_runs.c.started_at.desc())
            .limit(1)
        )
    ).first()


async def instrument_key(conn: AsyncConnection, instrument_id: uuid.UUID) -> str:
    return (await md.instrument_by_id(conn, instrument_id)).canonical_key


async def adopt_venue_close(
    db: Database, clock: Clock, account: Any, hc: mt5_bridge.HandClose
) -> bool:
    """HFM's own deal that closed the system's trade, booked once as that trade's exit: closed by
    hand in MT5 (S71; the owner, 2026-11-05: no technical steps, the books must match HFM), or
    by HFM at the take-profit the entry carried (S83). Its quantity, price and costs, so our
    books equal HFM's and trading is not blocked; the stop alarms are resolved and the owner is
    told. A deal already booked, or on an entry that holds nothing, is left alone: False.
    Called by the reconciliation, and by the protection step in every cycle (S86), so a close
    HFM records is in the books before anything is decided about that position's stop."""
    now = clock.now()
    async with db.transaction() as conn:
        booked = await conn.scalar(
            select(fills.c.id)
            .join(orders_t, orders_t.c.id == fills.c.order_id)
            .where(orders_t.c.account_id == account.id, fills.c.broker_fill_id == hc.ticket)
        )
        entry = (
            await conn.execute(
                select(orders_t).where(
                    orders_t.c.account_id == account.id,
                    orders_t.c.client_order_id == hc.entry_coid,
                    orders_t.c.purpose == "ENTRY",
                )
            )
        ).first()
        if booked is not None or entry is None or entry.intent_id is None:
            return False
        held = await entry_held(conn, entry.intent_id)
        if held <= ZERO:
            return False
        qty = min(hc.quantity, held)
        inst = await md.instrument_by_id(conn, entry.instrument_id)
        base = entry.client_order_id.rsplit("-", 1)[0]
        n = await conn.scalar(  # this trade's earlier closes only (a code may contain "-H")
            select(func.count())
            .select_from(orders_t)
            .where(
                orders_t.c.intent_id == entry.intent_id,
                orders_t.c.client_order_id.like(f"{base}-H%"),
            )
        )
        at_tp = hc.by == "TAKE_PROFIT"
        why = (
            f"closed by the broker at its take-profit (the broker's deal {hc.ticket})"
            if at_tp
            else f"closed by hand in MT5 (the broker's deal {hc.ticket})"
        )
        order_id = await orders.create(
            conn,
            now=now,
            detail={"closed_at_take_profit" if at_tp else CLOSED_BY_HAND: hc.ticket},
            values={
                "intent_id": entry.intent_id,
                "approval_id": entry.approval_id,
                "purpose": "EXIT",
                "account_id": account.id,
                "instrument_id": entry.instrument_id,
                "client_order_id": f"{base}-H{int(n or 0) + 1}",
                "side": "BUY" if entry.side == "SELL" else "SELL",
                "order_type": "LIMIT",
                "quantity": qty,
                "limit_price": hc.price,
                "stop_price": None,
                "time_in_force": "IOC",
                "expires_at": None,
                "authority": "PROTECTIVE_MANAGEMENT",
                "reduce_only": True,
                "is_simulated": account.kind in SIMULATED_ACCOUNT_KINDS,
            },
        )
        o = await orders.get_order(conn, order_id)
        for step in (S.VALIDATED, S.AUTHORIZED, S.SUBMITTING, S.SUBMITTED):
            o = await orders.transition(
                conn, o, step, source=Source.RECONCILE, now=now, detail={"reason": why}
            )
        o, _ = await apply_fill(
            conn,
            order=o,
            fill=VenueFill(
                venue_fill_id=hc.ticket,
                client_order_id=o.client_order_id,
                quantity=qty,
                price=hc.price,
                fee=hc.fee,
                fee_asset=account.base_currency,
                liquidity="TAKER",
                filled_at=hc.filled_at,
            ),
            inst=inst,
            source="RECONCILE",
            now=now,
        )
        await orders.transition(
            conn, o, S.FILLED, source=Source.RECONCILE, now=now, detail={"reason": why}
        )
        for stop in await list_orders(conn, intent_id=entry.intent_id):
            if stop.purpose in ("STOP_LOSS", "TAKE_PROFIT"):
                await resolve_by_key(
                    conn,
                    dedup_key=f"trading.protection_ended_at_venue:{stop.id}",
                    now=now,
                    resolution=f"the position was {why}",
                )
        for key in ("protection_degraded", "protection_blocked"):
            await resolve_by_key(
                conn,
                dedup_key=f"trading.{key}:{entry.intent_id}",
                now=now,
                resolution=f"the position was {why}",
            )
        await record(
            conn,
            action="trade.closed_at_take_profit" if at_tp else "trade.closed_by_hand",
            actor=ACTOR,
            occurred_at=now,
            entity_type="order",
            entity_id=order_id,
            payload={
                "deal": hc.ticket,
                "quantity": qty,
                "price": hc.price,
                **account_fields(account.alias, account.kind, account.broker_adapter),
            },
        )
        # The trade's result, once nothing of it is open or on its way (S85): without it a trade
        # HFM closed (its take-profit, or the owner by hand) never reached the robot's results.
        # While its stop order is still being settled this does nothing; the order's own
        # settlement then writes it. After the audit record, as that settlement does (S141b's
        # review): the audit chain lets one of the two in at a time, so the later sees the other's
        # work, and the result is written once and never missed.
        await create_review_if_closed(conn, intent_id=entry.intent_id, now=now)
        if at_tp:
            await notify_alert(
                conn,
                kind="closed_at_take_profit",
                alert=Alert(
                    title=f"the system's trade {entry.client_order_id[3:-2]} reached its "
                    "take-profit at the broker",
                    severity="INFO",
                    what_happened=f"The broker closed the system's {entry.side.lower()} of "
                    f"{qty.normalize():f} at its take-profit: deal {hc.ticket} at {hc.price}.",
                    verified="The broker's own deal record (reason: take-profit), from the bridge.",
                    uncertain="Nothing about the close: it is the broker's record.",
                    risk_now="None from it: the position is closed at the broker.",
                    action_taken="Booked from the broker's deal as the trade's exit.",
                    owner_action="Nothing.",
                    account=account_ref(account.alias, account.kind, account.broker_adapter),
                ),
                now=now,
                dedup_key=f"closed_at_take_profit:{hc.ticket}",
            )
            return True
        # S141c: when this deal closed the whole trade, the trade's own close message tells it
        # ("closed by the owner in MT5, result …"), so this alert stays in the portal; a part
        # closed by hand, the rest still the robot's, is told here.
        rest = held - qty
        everything = sellable(rest, inst.lot_size) <= ZERO
        code = entry.client_order_id[3:-2]
        await notify_alert(
            conn,
            telegram=not everything,
            kind="closed_by_hand",
            alert=Alert(
                title=f"the system's trade {code} was closed by hand"
                if everything
                else f"a part of the system's trade {code} was closed by hand",
                severity="WARNING",
                what_happened=f"The system's {entry.side.lower()} of {qty.normalize():f} "
                f"was closed in MT5 by hand: the broker's deal {hc.ticket} at {hc.price}."
                if everything
                else f"{qty.normalize():f} of the system's {entry.side.lower()} of "
                f"{held.normalize():f} was closed in MT5 by hand: the broker's deal {hc.ticket} "
                f"at {hc.price}.",
                verified="The broker's own deal record, read from the bridge's report.",
                uncertain="Nothing about the close: it is the broker's record.",
                risk_now="None from it: the position is closed at the broker."
                if everything
                else f"The other {rest.normalize():f} is still open and still the system's: its "
                "stop-loss is watched as before, and its result comes when it closes.",
                action_taken="Booked from the broker's deal as the trade's exit; our books match "
                "the broker's again and trading continues.",
                owner_action="Nothing. Please leave the system's trades to it rather than close "
                "them by hand in MT5.",
                account=account_ref(account.alias, account.kind, account.broker_adapter),
            ),
            now=now,
            dedup_key=f"closed_by_hand:{hc.ticket}",
        )
    return True
