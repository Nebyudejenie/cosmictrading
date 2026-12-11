"""Apply broker-confirmed fills: fill row, position (average cost), ledger, order totals.

Idempotent per (order, venue fill id): duplicate fill reports change nothing (AT-09).
Callers must hold the order row lock.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.ids import uuid7
from cosmic.core.money import ZERO
from cosmic.db.schema_execution import fills
from cosmic.db.schema_trading import positions
from cosmic.market.data import InstrumentView
from cosmic.notify.alerts import Alert
from cosmic.ops.incidents import Category, raise_incident
from cosmic.trading import ledger
from cosmic.trading.accounts import get_account
from cosmic.trading.brokers.base import VenueFill
from cosmic.trading.modes import account_ref
from cosmic.trading.orders import OrderRow, get_order, update_fill_totals

# The books keep 18 decimals (NUMERIC(38,18)), rounded half up by PostgreSQL.
STORED = Decimal("1E-18")


class FillAnomalyError(Exception):
    """A broker fill contradicts internal state (overfill, oversell). Never auto-repaired."""


@dataclass(frozen=True)
class Booked:
    """What is held after a fill, its average cost, and what the fill realized."""

    held: Decimal  # negative for a short
    avg_cost: Decimal | None
    realized: Decimal | None  # None for a fill that opens or adds


def book(
    held: Decimal,
    avg: Decimal | None,
    *,
    side: str,
    entry: bool,
    quantity: Decimal,
    price: Decimal,
    base_fee: Decimal,
    quote_fee: Decimal,
) -> Booked:
    """One fill on a holding at its average cost. A fee in the base asset changes the quantity
    held (Binance takes a buy's commission from the asset received); a quote fee is part of the
    cost. The caller has checked that the fill fits what is held (``apply_fill``)."""
    cost = avg or ZERO
    if side == "BUY" and held < ZERO:  # covering a short (S66)
        after = held + quantity
        realized = quantity * (cost - price) - quote_fee - base_fee * cost
        return Booked(after, avg if after < ZERO else None, realized)
    if side == "BUY":
        after = held + quantity - base_fee
        return Booked(after, (held * cost + quantity * price + quote_fee) / after, None)
    if entry:
        # Opening or adding to a short (S66): the average sale price, net of the fee (a fee
        # lowers what the sale brought in).
        after = held - quantity - base_fee
        return Booked(after, (-held * cost + quantity * price - quote_fee) / -after, None)
    after = held - quantity - base_fee
    realized = quantity * (price - cost) - quote_fee - base_fee * cost
    return Booked(after, avg if after > ZERO else None, realized)


def own_result(trade: Iterable[Any], *, base: str, quote: str) -> Decimal | None:
    """A trade's own net result (S141b): its own fills alone (``side``, ``purpose``,
    ``quantity``, ``price``, ``fee``, ``fee_currency``), in the order they were applied, booked as
    ``apply_fill`` books them, to the decimal the books keep. A trade that was alone in its market
    has the very result the books realized; with another open beside it, the books hold one
    average cost for both, and a part of one's result is written to the other.

    The order comes from the fills' ids, and an id from the clock of the process that booked it:
    after a clock step an exit may sort before its own entry (Qodo's review of PR #10). Its
    entries are then taken first, which is right for a trade that ended with nothing left: any
    order gives it the same result. One that left dust (a fee taken in its own asset) keeps a cost
    on it that depends on the order, so its result is not known this way (Qodo's second review).

    None when its exits do not fit its own entry, or when its ids show that their order is not the
    true one and it left dust: the books' figure, booked in the true order, then stands."""
    booked = list(trade)
    got = _replay(booked, base=base, quote=quote)
    if got is None:
        entries_first = sorted(booked, key=lambda f: f.purpose != "ENTRY")  # stable: order kept
        got = _replay(entries_first, base=base, quote=quote)
        if got is not None and got[1] != ZERO:
            return None
    return None if got is None else got[0]


def _replay(trade: Iterable[Any], *, base: str, quote: str) -> tuple[Decimal, Decimal] | None:
    """``own_result``'s arithmetic over the fills in this order: its result and what it left."""
    held, avg, total = ZERO, None, ZERO
    for f in trade:
        entry = f.purpose == "ENTRY"
        base_fee = f.fee if f.fee_currency == base else ZERO
        if not entry:
            closes = held < ZERO if f.side == "BUY" else held > ZERO
            if not closes or avg is None or f.quantity + base_fee > abs(held):
                return None
        b = book(
            held,
            avg,
            side=f.side,
            entry=entry,
            quantity=f.quantity,
            price=f.price,
            base_fee=base_fee,
            quote_fee=f.fee if f.fee_currency == quote else ZERO,
        )
        held = b.held
        avg = None if b.avg_cost is None else b.avg_cost.quantize(STORED, ROUND_HALF_UP)
        if b.realized is not None:
            total += b.realized.quantize(STORED, ROUND_HALF_UP)
    return total, held


async def _account_ref(conn: AsyncConnection, order: OrderRow) -> str:
    """The order's account with its environment, for the alerts below (DIR-02)."""
    a = await get_account(conn, account_id=order.account_id)
    return account_ref(a.alias, a.kind, a.broker_adapter)


async def apply_fill(
    conn: AsyncConnection,
    *,
    order: OrderRow,
    fill: VenueFill,
    inst: InstrumentView,
    source: str,
    now: datetime,
) -> tuple[OrderRow, bool]:
    exists = (
        await conn.execute(
            select(fills.c.id).where(
                fills.c.order_id == order.id, fills.c.broker_fill_id == fill.venue_fill_id
            )
        )
    ).first()
    if exists is not None:
        return order, False
    if order.filled_qty + fill.quantity > order.quantity:
        await raise_incident(
            conn,
            dedup_key=f"accounting.overfill:{order.id}",
            category=Category.ACCOUNTING,
            alert=Alert(
                title="Broker reported more fills than the order quantity",
                severity="CRITICAL",
                what_happened=f"A fill for order {order.client_order_id} would take the filled "
                "quantity above the order quantity.",
                verified=f"Recorded {order.filled_qty} of {order.quantity}; the new fill is "
                f"{fill.quantity}.",
                uncertain="Whether the venue double-reported or our records are incomplete.",
                risk_now="The position and cash for this account may be wrong.",
                action_taken="The fill was NOT applied; the account is marked reconciliation "
                "FAILED, which blocks new exposure.",
                owner_action="Compare the venue's fills with the Orders page and reconcile; "
                "contact the venue if the report is wrong.",
                account=await _account_ref(conn, order),
            ),
            now=now,
            detail={"order": order.client_order_id, "fill": fill.venue_fill_id},
        )
        raise FillAnomalyError("overfill")
    pos = (
        await conn.execute(
            select(positions)
            .where(
                positions.c.account_id == order.account_id,
                positions.c.instrument_id == order.instrument_id,
            )
            .with_for_update()
        )
    ).first()
    qty, avg, realized_total = (
        (pos.quantity, pos.avg_cost, pos.realized_pnl) if pos else (ZERO, None, ZERO)
    )
    # A fee in the base asset changes the quantity held, a quote fee is part of the cost
    # (``book``); any other asset is outside the position and P&L and is reported (ADR-026 §4).
    base_fee = fill.fee if fill.fee_asset == inst.base else ZERO
    quote_fee = fill.fee if fill.fee_asset == inst.quote else ZERO
    short_entry = order.side == "SELL" and order.purpose == "ENTRY"
    if order.side == "BUY" and qty < ZERO:
        # Covering a short (S66): only by an exit or a stop, never past it into a long.
        if order.purpose == "ENTRY":
            await _direction_anomaly(conn, order, fill, qty, "a long while a short is held", now)
            raise FillAnomalyError("long")
        if fill.quantity > -qty or avg is None:
            await _direction_anomaly(conn, order, fill, qty, "buys back more than the short", now)
            raise FillAnomalyError("overbuy")
    elif order.side == "BUY":
        if base_fee >= fill.quantity:
            await _fee_anomaly(conn, order, fill, now)
    elif short_entry:
        # Opening or adding to a short (S66): only a CFD, and never while a long is held.
        if inst.asset_class != "CFD" or qty > ZERO:
            why = "a short on spot" if inst.asset_class != "CFD" else "a short while a long is held"
            await _direction_anomaly(conn, order, fill, qty, why, now)
            raise FillAnomalyError("short")
    else:
        if fill.quantity + base_fee > qty or avg is None:
            await raise_incident(
                conn,
                dedup_key=f"accounting.oversell:{order.id}",
                category=Category.ACCOUNTING,
                alert=Alert(
                    title="Sell fill exceeds the recorded position",
                    severity="CRITICAL",
                    what_happened=f"A sell fill for order {order.client_order_id} is larger than "
                    "the position we hold.",
                    verified=f"Recorded position {qty}; the sell fill is {fill.quantity}.",
                    uncertain="Whether a buy fill is missing from our records or the venue "
                    "sold more than we asked.",
                    risk_now="The account may hold a position we do not know about (or none).",
                    action_taken="The fill was NOT applied; the account is marked reconciliation "
                    "FAILED, which blocks new exposure.",
                    owner_action="Check the venue's balances against the Portfolio page and "
                    "reconcile before resuming.",
                    account=await _account_ref(conn, order),
                ),
                now=now,
                detail={"order": order.client_order_id, "held": qty},
            )
            raise FillAnomalyError("oversell")
    booked = book(
        qty,
        avg,
        side=order.side,
        entry=order.purpose == "ENTRY",
        quantity=fill.quantity,
        price=fill.price,
        base_fee=base_fee,
        quote_fee=quote_fee,
    )
    new_qty, new_avg, realized = booked.held, booked.avg_cost, booked.realized
    realized_total += realized or ZERO
    fill_id = uuid7()
    await conn.execute(
        fills.insert().values(
            id=fill_id,
            order_id=order.id,
            broker_fill_id=fill.venue_fill_id,
            quantity=fill.quantity,
            price=fill.price,
            fee=fill.fee,
            fee_currency=fill.fee_asset,
            liquidity=fill.liquidity,
            realized_pnl=realized,
            filled_at=fill.filled_at,
            source=source,
            is_simulated=order.is_simulated,
            recorded_at=now,
        )
    )
    if pos is None:
        await conn.execute(
            positions.insert().values(
                account_id=order.account_id,
                instrument_id=order.instrument_id,
                quantity=new_qty,
                avg_cost=new_avg,
                realized_pnl=realized_total,
                updated_at=now,
            )
        )
    else:
        await conn.execute(
            positions.update()
            .where(
                positions.c.account_id == order.account_id,
                positions.c.instrument_id == order.instrument_id,
            )
            .values(quantity=new_qty, avg_cost=new_avg, realized_pnl=realized_total, updated_at=now)
        )
    await ledger.post(
        conn,
        account_id=order.account_id,
        kind="FILL",
        ref_type="fill",
        ref_id=str(fill_id),
        description=f"{order.side} {fill.quantity} {inst.canonical_key} @ {fill.price}",
        entries=ledger.fill_entries(
            side=order.side,
            base=inst.base,
            quote=inst.quote,
            quantity=fill.quantity,
            price=fill.price,
            fee=fill.fee,
            fee_asset=fill.fee_asset,
        ),
        now=now,
        is_simulated=order.is_simulated,
    )
    if fill.fee > ZERO and fill.fee_asset not in (inst.base, inst.quote):
        await _foreign_fee(conn, order, fill, inst, now)
    filled = order.filled_qty + fill.quantity
    avg_fill = (
        (order.avg_fill_price or ZERO) * order.filled_qty + fill.price * fill.quantity
    ) / filled
    updated = await update_fill_totals(
        conn,
        order,
        filled_qty=filled,
        avg_price=avg_fill,
        fees=order.fees_paid + fill.fee,
        fee_currency=fill.fee_asset,
        now=now,
    )
    return updated, True


async def _direction_anomaly(
    conn: AsyncConnection,
    order: OrderRow,
    fill: VenueFill,
    held: Decimal,
    why: str,
    now: datetime,
) -> None:
    """A fill that would turn a position the wrong way (S66): never applied."""
    await raise_incident(
        conn,
        dedup_key=f"accounting.direction:{order.id}",
        category=Category.ACCOUNTING,
        alert=Alert(
            title=f"A fill would turn the position the wrong way: {why}",
            severity="CRITICAL",
            what_happened=f"A {order.side} fill of {fill.quantity} for order "
            f"{order.client_order_id} ({order.purpose}) does not fit the recorded position "
            f"{held}: {why}.",
            verified=f"Recorded position {held}; the fill is {fill.quantity} at {fill.price}.",
            uncertain="Whether a fill is missing from our records or the venue did more than "
            "we asked.",
            risk_now="The account may hold a position we do not know about.",
            action_taken="The fill was NOT applied; the account is marked reconciliation FAILED, "
            "which blocks new exposure.",
            owner_action="Compare the venue's positions with the Portfolio page and reconcile "
            "before resuming.",
            account=await _account_ref(conn, order),
        ),
        now=now,
        detail={"order": order.client_order_id, "held": held},
    )


async def _fee_anomaly(
    conn: AsyncConnection, order: OrderRow, fill: VenueFill, now: datetime
) -> None:
    await raise_incident(
        conn,
        dedup_key=f"accounting.fee_exceeds_fill:{order.id}",
        category=Category.ACCOUNTING,
        alert=Alert(
            title="A fill's fee is not smaller than the quantity received",
            severity="CRITICAL",
            what_happened=f"Order {order.client_order_id} reported a fee of {fill.fee} "
            f"{fill.fee_asset} on a fill of {fill.quantity}.",
            verified="The venue's fill report as received.",
            uncertain="Whether the report is wrong or our parsing of it is.",
            risk_now="The position for this account may be wrong.",
            action_taken="The fill was NOT applied; the account is marked reconciliation "
            "FAILED, which blocks new exposure.",
            owner_action="Compare the venue's trade history with the Orders page and reconcile.",
            account=await _account_ref(conn, order),
        ),
        now=now,
        detail={"order": order.client_order_id, "fill": fill.venue_fill_id},
    )
    raise FillAnomalyError("fee exceeds fill")


async def _foreign_fee(
    conn: AsyncConnection, order: OrderRow, fill: VenueFill, inst: InstrumentView, now: datetime
) -> None:
    await raise_incident(
        conn,
        dedup_key=f"accounting.foreign_fee:{order.account_id}:{fill.fee_asset}",
        category=Category.ACCOUNTING,
        alert=Alert(
            title=f"Fees are being charged in {fill.fee_asset}",
            severity="WARNING",
            what_happened=f"A fill on {inst.canonical_key} paid its fee in {fill.fee_asset}, "
            f"which is neither {inst.base} nor {inst.quote}.",
            verified=f"Fee {fill.fee} {fill.fee_asset} on order {order.client_order_id}.",
            uncertain="The fee's value in the account currency (not converted).",
            risk_now="Realised P&L leaves these fees out, so it is better than the truth.",
            action_taken=f"The fill was applied; the fee was booked against unmanaged "
            f"{fill.fee_asset} holdings.",
            owner_action=f"Turn off paying fees in {fill.fee_asset} at the venue if you can, "
            "and treat P&L as excluding these fees.",
            account=await _account_ref(conn, order),
        ),
        now=now,
        detail={"order": order.client_order_id, "fee": fill.fee, "asset": fill.fee_asset},
    )


async def reload(conn: AsyncConnection, order: OrderRow) -> OrderRow:
    return await get_order(conn, order.id, lock=True)
