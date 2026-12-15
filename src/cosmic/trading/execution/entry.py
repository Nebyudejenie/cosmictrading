"""Entry execution: authorise, persist SUBMITTING, transmit, record the outcome (V6 §1809)."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.audit.service import record
from cosmic.core.errors import ConflictError, NotFoundError
from cosmic.core.money import ZERO
from cosmic.db.schema import users
from cosmic.db.schema_execution import approvals
from cosmic.db.schema_execution import orders as orders_t
from cosmic.identity.capabilities import Capability, capabilities_for_roles
from cosmic.market import data as md
from cosmic.notify.alerts import Alert, notify_alert
from cosmic.notify.outbox import notify_owners
from cosmic.ops.incidents import Category, raise_incident
from cosmic.trading import orders
from cosmic.trading.accounts import Account, get_account, set_reconciliation_status
from cosmic.trading.authority import get_state
from cosmic.trading.brokers.base import (
    BrokerAmbiguousError,
    BrokerUnavailableError,
    SubmitRequest,
    VenueQuote,
)
from cosmic.trading.context_builder import build_context
from cosmic.trading.execution.base import ExecutionBase
from cosmic.trading.execution.common import (
    ACTIVE_STATES,
    ACTOR,
    PROTECTIVE,
    Outcome,
    S,
    StepErrors,
    account_audit,
    log,
)
from cosmic.trading.modes import (
    SIMULATED_ACCOUNT_KINDS,
    Operation,
    account_fields,
    account_ref,
    mode_permits,
)
from cosmic.trading.orders import TERMINAL, OrderRow, Source
from cosmic.trading.policy import RiskPolicyParams, active_policy, policy_at, versions_after
from cosmic.trading.proposals import (
    ManagementPlan,
    entry_available,
    get_intent,
    latest_packet,
    record_risk_run,
    set_intent_status,
)
from cosmic.trading.risk.checks import Status, live_price_too_old, next_blackout, r13_blackout
from cosmic.trading.risk.context import (
    AuthorizationState,
    Effect,
    OrderRequest,
    RiskContext,
    Stage,
)
from cosmic.trading.risk.engine import evaluate


def _stop_limit(plan: Any) -> Decimal | None:
    stop = ManagementPlan.model_validate(plan).stop_loss
    return stop.limit_price if stop is not None else None


async def _same_rules(
    conn: AsyncConnection,
    approval: Any,
    version: int,
    policy: RiskPolicyParams,
    account: Account,
) -> bool:
    """Whether the approval was given under the rules that check its account now: the same
    policy version, or every version since it checked this account exactly as then (S139a,
    Qodo's reviews: a change to another account's own limits alone leaves it valid; a change
    to this account's rules voids it even when a later version puts them back). A version that
    cannot be read back, or fails its integrity check, never matches (fail closed)."""
    if approval is None:
        return False
    if approval.policy_version == version:
        return True
    then = await policy_at(conn, int(approval.policy_version))
    if then is None:
        return False
    for v in await versions_after(conn, int(approval.policy_version), version - 1):
        between = await policy_at(conn, v)
        if between is None or not then.same_for_account(between, account.alias, account.kind):
            return False
    return then.same_for_account(policy, account.alias, account.kind)


class EntryExecution(ExecutionBase):
    async def _operator_can_approve(self, conn: AsyncConnection, user_id: uuid.UUID) -> bool:
        row = (
            await conn.execute(
                select(users.c.roles, users.c.is_active).where(users.c.id == user_id)
            )
        ).first()
        return bool(
            row and row.is_active and Capability.APPROVE_TRADE in capabilities_for_roles(row.roles)
        )

    async def _venue_quote(self, intent_id: uuid.UUID) -> VenueQuote | None:
        """For a real-money account, the venue's own book read now, outside any transaction (a
        network call never holds a lock). None for simulated accounts (ADR-034)."""
        async with self.db.connect() as conn:
            try:
                intent = await get_intent(conn, intent_id)
            except NotFoundError:
                return None  # the transaction below reports it as before
            account = await get_account(conn, account_id=intent.account_id)
            if account.kind in SIMULATED_ACCOUNT_KINDS or intent.effect not in ("OPEN", "INCREASE"):
                return None  # simulated money, or an exit: no venue price is needed
            inst = await md.instrument_by_id(conn, intent.instrument_id)
        return await self.brokers.venue_quote(account, inst.canonical_key)

    async def execute_intent(self, intent_id: uuid.UUID) -> Outcome:
        venue_quote = await self._venue_quote(intent_id)  # read first: the check's time is after
        # ---- Tx A: consume approval + revalidate + create order (AUTHORIZED) ----
        async with self.db.transaction() as conn:
            authority = await get_state(conn, lock="share")
            intent = await get_intent(conn, intent_id, lock=True)
            if intent.status != "APPROVED":
                return Outcome("SKIPPED", f"intent is {intent.status}")
            if intent.effect in ("OPEN", "INCREASE"):
                # One entry at a time per account (S141b, Qodo's review of PR #10): the cycle and a
                # robot's own sending (``execute_approved``) may each hold another approved entry
                # of this account at the same moment. The second waits here until the first one's
                # order is committed, so its checks see it (R12's direction, R07's margin).
                await conn.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                    {"k": f"entry-authority:{intent.account_id}"},
                )
            approval = (
                await conn.execute(
                    select(approvals)
                    .where(approvals.c.intent_id == intent_id, approvals.c.decision == "APPROVED")
                    .order_by(approvals.c.decided_at.desc())
                    .limit(1)
                    .with_for_update()
                )
            ).first()
            # The check is timed after every wait above (Qodo's second review of PR #10): an
            # approval or an intent that expired, or a news window that opened, while it waited
            # for the other entry is judged as it is now; and a real book's age includes the wait.
            now = self.clock.now()
            packet = await latest_packet(conn, intent_id)
            account = await get_account(conn, account_id=intent.account_id)
            inst = await md.instrument_by_id(conn, intent.instrument_id)
            try:
                policy_version, policy = await active_policy(conn)
                self.brokers.for_account(account)
            except ConflictError as exc:
                return await self._block(
                    conn, intent, approval, str(exc), "BLOCKED", now, account=account
                )
            request = OrderRequest(
                account_alias=account.alias,
                instrument_key=inst.canonical_key,
                side=intent.side,
                effect=Effect(intent.effect),
                quantity=intent.quantity,
                order_type=intent.order_type,
                limit_price=intent.limit_price,
                time_in_force=intent.time_in_force,
                price_band_low=intent.price_band_low,
                price_band_high=intent.price_band_high,
                max_slippage_bps=intent.max_slippage_bps,
                closes=tuple(str(x) for x in (intent.details or {}).get("closes", [])),
                stop_limit_price=_stop_limit(intent.management_plan),
            )
            authz = AuthorizationState(
                approval_status=None if approval is None else approval.status,
                approval_expires_at=None if approval is None else approval.expires_at,
                intent_expires_at=intent.intent_expires_at,
                packet_hash_matches=approval is not None
                and approval.packet_id == packet.id
                and approval.packet_hash == packet.packet_hash,
                policy_version_matches=await _same_rules(
                    conn, approval, policy_version, policy, account
                ),
                operator_can_approve=approval is not None
                and await self._operator_can_approve(conn, approval.operator_user_id),
            )
            ctx = await build_context(
                conn,
                account=account,
                inst=inst,
                request=request,
                stage=Stage.PRE_SUBMISSION,
                mode=authority.mode,
                policy_version=policy_version,
                policy=policy,
                now=now,
                authorization=authz,
                venue_quote=venue_quote,
            )
            # Judged as of after the account was read (Qodo's third review of PR #10): the read
            # may take several tries, and a blackout that began meanwhile has begun.
            ctx = replace(ctx, now=self.clock.now())
            decision = evaluate(ctx, policy)
            await record_risk_run(  # dated as judged (Qodo's fourth review of PR #10)
                conn,
                ctx=ctx,
                decision=decision,
                account_id=account.id,
                intent_id=intent_id,
                order_id=None,
                now=ctx.now,
            )
            if not decision.passed:
                codes = {r.code for r in decision.blocking}
                if codes == {"R17"} and ctx.account.positions is None:
                    # An exit, and the account kept changing while it was read (``books_now``):
                    # what it holds is not known for a moment. It keeps its approval, and the
                    # next cycle tries it again, until that ends.
                    return Outcome("SKIPPED", decision.plain_summary())
                # Real money is never re-priced under an old approval: a refused send ends the
                # proposal (the venue's price moved, say), and a new one is needed (ADR-034).
                ended = codes & {"R01", "R15"} or account.kind not in SIMULATED_ACCOUNT_KINDS
                status = "BLOCKED" if ended else "REQUIRES_REAPPROVAL"
                return await self._block(
                    conn,
                    intent,
                    approval,
                    decision.plain_summary(),
                    status,
                    ctx.now,
                    account=account,
                )
            if approval is None:  # unreachable while R15 holds; never rely on that
                return await self._block(
                    conn, intent, approval, "no approval on record", "BLOCKED", now, account=account
                )
            exit_plan: list[tuple[uuid.UUID, Decimal]] | None = None
            if intent.effect in ("REDUCE", "CLOSE"):  # an exit: a sell, or a buy closing a short
                exit_plan = await self._exit_allocation(conn, intent)
                if exit_plan is None:
                    return await self._block(
                        conn,
                        intent,
                        approval,
                        "the position changed since approval: the entries this exit closes no "
                        "longer hold the approved quantity",
                        "REQUIRES_REAPPROVAL",
                        now,
                        account=account,
                    )
            used_at = self.clock.now()  # reading the account may have taken several tries
            if exit_plan is None:  # an entry: a blackout that began just now holds it too
                late = r13_blackout(replace(ctx, now=used_at), policy)
                if late.status is not Status.PASS:
                    # kept in the risk-check history as the last pre-submission run, at the
                    # moment it was found (Qodo's fourth review of PR #10)
                    at_use = replace(ctx, now=used_at)
                    await record_risk_run(
                        conn,
                        ctx=at_use,
                        decision=evaluate(at_use, policy),
                        account_id=account.id,
                        intent_id=intent_id,
                        order_id=None,
                        now=used_at,
                    )
                    simulated = account.kind in SIMULATED_ACCOUNT_KINDS
                    return await self._block(
                        conn,
                        intent,
                        approval,
                        f"Blocked: R13 {late.message}",
                        "REQUIRES_REAPPROVAL" if simulated else "BLOCKED",
                        used_at,
                        account=account,
                    )
            consumed = (
                await conn.execute(
                    update(approvals)
                    .where(
                        approvals.c.id == approval.id,
                        approvals.c.status == "ACTIVE",
                        approvals.c.expires_at > used_at,
                    )
                    .values(status="CONSUMED", consumed_at=used_at)
                    .returning(approvals.c.id)
                )
            ).first()
            if consumed is None:
                return Outcome("RACE_LOST", "approval no longer active")
            if exit_plan is not None:
                await self._authorize_exit(
                    conn, intent, approval, account, exit_plan, policy_version, now
                )
            else:
                # Stamped when its approval was used: after the check that allowed it, so the
                # fill reports find that check's quote (Qodo's fifth review of PR #10).
                now = used_at
                order_id = await orders.create(
                    conn,
                    now=now,
                    detail={"approval_id": approval.id},
                    values={
                        "intent_id": intent_id,
                        "approval_id": approval.id,
                        "purpose": "ENTRY",
                        "account_id": account.id,
                        "instrument_id": inst.id,
                        "client_order_id": f"ct-{intent.trade_code}-E",
                        "side": intent.side,
                        "order_type": intent.order_type,
                        "quantity": intent.quantity,
                        "limit_price": intent.limit_price,
                        # S123: an entry at a level waits for the price to reach its limit
                        "stop_price": intent.limit_price
                        if intent.order_type == "STOP_LIMIT"
                        else None,
                        "time_in_force": intent.time_in_force,
                        "expires_at": intent.intent_expires_at
                        if intent.time_in_force == "GTD"
                        else None,
                        "authority": "APPROVED_EXECUTION",
                        "reduce_only": False,
                        "is_simulated": account.kind in SIMULATED_ACCOUNT_KINDS,
                    },
                )
                o = await orders.get_order(conn, order_id)
                o = await orders.transition(conn, o, S.VALIDATED, source=Source.LOCAL, now=now)
                o = await orders.transition(
                    conn,
                    o,
                    S.AUTHORIZED,
                    source=Source.LOCAL,
                    now=now,
                    detail={"policy_version": policy_version},
                )
                await conn.execute(
                    update(approvals)
                    .where(approvals.c.id == approval.id)
                    .values(consumed_order_id=order_id)
                )
                await set_intent_status(conn, intent_id, "EXECUTING", None, now)
                await record(
                    conn,
                    action="trade.order_authorized",
                    actor=ACTOR,
                    occurred_at=now,
                    entity_type="order",
                    entity_id=order_id,
                    payload={
                        **await account_audit(conn, o.account_id),
                        "intent_id": intent_id,
                        "client_order_id": o.client_order_id,
                        "approval_id": approval.id,
                    },
                )
        if exit_plan is not None:
            await self.release_exits(intent_id)
            return Outcome("AUTHORIZED", "exit authorised; sent once its protection is replaced")

        return await self._transmit(
            order_id,
            account,
            intent_operation=Operation.OPEN_EXPOSURE,
            quote_at=None if venue_quote is None else venue_quote.received_at,
            held_by=(ctx, policy),
        )

    async def _exit_allocation(
        self, conn: AsyncConnection, intent: Any
    ) -> list[tuple[uuid.UUID, Decimal]] | None:
        """Split an exit across the entries it closes (by what each still holds).

        A sell without ``closes`` is a plain reduce: its order lives on the exit intent itself.
        Returns None when the entries no longer hold the approved quantity.
        """
        closes = [uuid.UUID(str(x)) for x in (intent.details or {}).get("closes", [])]
        if not closes:
            return [(intent.id, intent.quantity)]
        remaining: Decimal = intent.quantity
        plan: list[tuple[uuid.UUID, Decimal]] = []
        for entry_id in closes:
            if remaining <= ZERO:
                break
            take = min(await entry_available(conn, entry_id), remaining)
            if take > ZERO:
                plan.append((entry_id, take))
                remaining -= take
        return plan if remaining <= ZERO else None

    async def _authorize_exit(
        self,
        conn: AsyncConnection,
        intent: Any,
        approval: Any,
        account: Account,
        plan: list[tuple[uuid.UUID, Decimal]],
        policy_version: int,
        now: datetime,
    ) -> None:
        """One reduce-only EXIT order per closed entry, AUTHORIZED but not yet sent."""
        created: list[uuid.UUID] = []
        for n, (owner_intent, qty) in enumerate(plan, start=1):
            order_id = await orders.create(
                conn,
                now=now,
                detail={"approval_id": approval.id, "exit_intent_id": intent.id},
                values={
                    "intent_id": owner_intent,
                    "approval_id": approval.id,
                    "purpose": "EXIT",
                    "account_id": account.id,
                    "instrument_id": intent.instrument_id,
                    "client_order_id": f"ct-{intent.trade_code}-X{n}",
                    "side": intent.side,  # a sell closes a long; a buy, a short (S66)
                    "order_type": intent.order_type,
                    "quantity": qty,
                    "limit_price": intent.limit_price,
                    "stop_price": None,
                    "time_in_force": intent.time_in_force,
                    "expires_at": intent.intent_expires_at
                    if intent.time_in_force == "GTD"
                    else None,
                    "authority": "APPROVED_EXECUTION",
                    "reduce_only": True,
                    "is_simulated": account.kind in SIMULATED_ACCOUNT_KINDS,
                },
            )
            o = await orders.get_order(conn, order_id)
            o = await orders.transition(conn, o, S.VALIDATED, source=Source.LOCAL, now=now)
            await orders.transition(
                conn,
                o,
                S.AUTHORIZED,
                source=Source.LOCAL,
                now=now,
                detail={"policy_version": policy_version, "exit_intent_id": str(intent.id)},
            )
            created.append(order_id)
        await conn.execute(
            update(approvals)
            .where(approvals.c.id == approval.id)
            .values(consumed_order_id=created[0])
        )
        await set_intent_status(conn, intent.id, "EXECUTING", None, now)
        await record(
            conn,
            action="trade.exit_authorized",
            actor=ACTOR,
            occurred_at=now,
            entity_type="trade_intent",
            entity_id=intent.id,
            payload={
                **await account_audit(conn, intent.account_id),
                "orders": [str(x) for x in created],
                "closes": [str(e) for e, _ in plan],
                "approval_id": approval.id,
            },
        )

    async def release_exits(self, exit_intent_id: uuid.UUID | None = None) -> int:
        """Send approved exits once the protective orders they replace are gone.

        Cancel requests go first; an exit is only transmitted when no protective order of its
        entry is still active (venue-confirmed), and only if the entry still holds the exit's
        quantity — a stop that filled in between means the exit is never sent. On a venue whose
        stop lives on the position (HFM), the stop stays on and the exit goes at once.
        """
        q = select(orders_t.c.id).where(
            orders_t.c.purpose == "EXIT", orders_t.c.status == "AUTHORIZED"
        )
        if exit_intent_id is not None:
            q = q.where(
                orders_t.c.approval_id.in_(
                    select(approvals.c.id).where(approvals.c.intent_id == exit_intent_id)
                )
            )
        async with self.db.connect() as conn:
            ids = [r.id for r in await conn.execute(q.order_by(orders_t.c.created_at))]
        released = 0
        errors = StepErrors()
        for order_id in ids:  # one exit's failure must not hold back the others
            try:
                released += await self._release_exit(order_id)
            except Exception as exc:
                errors.note("release_exit", exc, order_id=str(order_id))
        errors.raise_first()
        return released

    async def _release_exit(self, order_id: uuid.UUID) -> int:
        async with self.db.connect() as conn:
            o = await orders.get_order(conn, order_id)
            exit_intent = await conn.scalar(
                select(approvals.c.intent_id).where(approvals.c.id == o.approval_id)
            )
            account = await get_account(conn, account_id=o.account_id)
            siblings = await orders.list_orders(conn, intent_id=o.intent_id)
        # A venue that keeps the stop-loss on the position itself (HFM's MT5) closes the position
        # with its stop still on: MT5 removes the stop with the position, and an exit that does
        # not fill leaves the position protected. The stop is never cancelled first, so there is
        # no moment without one (the owner, 2026-11-04: never cancel a protective stop without a
        # verified replacement or a safe closure). Elsewhere a resting stop would reserve the
        # same quantity, so it is cancelled, venue-confirmed, before the exit goes.
        keeps_stop = self.brokers.for_account(account).capabilities().stops_per_position
        if not keeps_stop:
            for p in siblings:
                if p.purpose in PROTECTIVE and p.status in (S.ACKNOWLEDGED, S.PARTIALLY_FILLED):
                    await self.request_cancel(
                        p.id, reason="an approved exit replaces this protective order"
                    )
        async with self.db.connect() as conn:
            siblings = await orders.list_orders(conn, intent_id=o.intent_id)
            if not keeps_stop and any(
                p.purpose in PROTECTIVE and p.status in ACTIVE_STATES for p in siblings
            ):
                return 0  # cancellation not confirmed yet: try again next cycle
            held = (
                await entry_available(conn, o.intent_id, exclude_order_id=o.id)
                if o.intent_id != exit_intent
                else o.quantity  # plain reduce: R17 checked the position moments ago
            )
        if held < o.quantity:
            now = self.clock.now()
            async with self.db.transaction() as conn:
                o = await orders.get_order(conn, order_id, lock=True)
                if o.status is not S.AUTHORIZED:
                    return 0
                reason = (
                    f"never transmitted: the entry now holds {held}, less than this exit's "
                    f"{o.quantity} (a protective order filled first)"
                )
                o = await orders.transition(
                    conn, o, S.REJECTED, source=Source.LOCAL, now=now, detail={"reason": reason}
                )
                await self._exit_settled(conn, o, now)
                await record(
                    conn,
                    action="trade.order_not_transmitted",
                    actor=ACTOR,
                    occurred_at=now,
                    entity_type="order",
                    entity_id=o.id,
                    payload={"reason": reason, **await account_audit(conn, o.account_id)},
                )
            return 0
        await self._transmit(order_id, account, intent_operation=Operation.REDUCE_EXPOSURE)
        return 1

    async def _block(
        self,
        conn: AsyncConnection,
        intent: Any,
        approval: Any,
        reason: str,
        status: str,
        now: datetime,
        *,
        account: Account,
    ) -> Outcome:
        if approval is not None and approval.status == "ACTIVE":
            await conn.execute(
                update(approvals)
                .where(approvals.c.id == approval.id)
                .values(status="SUPERSEDED", status_reason=reason[:500])
            )
        await set_intent_status(conn, intent.id, status, reason, now)
        await record(
            conn,
            action="trade.execution_blocked",
            actor=ACTOR,
            occurred_at=now,
            entity_type="trade_intent",
            entity_id=intent.id,
            payload={"reason": reason, "status": status, **await account_audit(conn, account.id)},
        )
        await notify_alert(
            conn,
            kind="execution_blocked",
            alert=Alert(
                title=f"{intent.trade_code}: approved trade not executed",
                severity="WARNING",
                what_happened=f"The re-check just before submission blocked the approved trade: "
                f"{reason}",
                verified="No order was sent to the venue.",
                uncertain="Whether the blocking condition will clear.",
                risk_now="None from this trade; no exposure was created.",
                action_taken=f"Proposal marked {status}; the approval is no longer usable.",
                owner_action="Read the reason on the approval page; re-propose if the trade is "
                "still wanted (it needs a new approval).",
                account=account_ref(account.alias, account.kind, account.broker_adapter),
            ),
            now=now,
            dedup_key=f"blocked:{intent.id}:{now.isoformat()}",
            context={"trade_code": intent.trade_code, "status": status},
        )
        return Outcome("BLOCKED", reason)

    async def _attached_stop(self, conn: AsyncConnection, o: OrderRow) -> Decimal | None:
        """The approved plan's stop price, for a venue that holds the stop with the entry."""
        intent = await get_intent(conn, o.intent_id)
        plan = ManagementPlan.model_validate(intent.management_plan)
        return plan.stop_loss.stop_price if plan.stop_loss is not None else None

    async def _attached_take_profit(self, conn: AsyncConnection, o: OrderRow) -> Decimal | None:
        """The approved plan's take-profit, for a venue that holds it with the entry (S83)."""
        intent = await get_intent(conn, o.intent_id)
        return ManagementPlan.model_validate(intent.management_plan).take_profit_price

    async def _send_by(
        self, conn: AsyncConnection, o: OrderRow
    ) -> tuple[datetime | None, datetime | None]:
        """When an entry was decided and the time it must have left by, when its proposal set
        them (S87: ``decided_at`` and ``send_within_ms`` in the intent's details)."""
        details = (await get_intent(conn, o.intent_id)).details or {}
        try:
            decided = datetime.fromisoformat(str(details["decided_at"]))
            within = timedelta(milliseconds=int(details["send_within_ms"]))
        except (KeyError, TypeError, ValueError):
            return None, None
        return decided, decided + within

    async def _transmit(
        self,
        order_id: uuid.UUID,
        account: Account,
        *,
        intent_operation: Operation,
        quote_at: datetime | None = None,
        held_by: tuple[RiskContext, RiskPolicyParams] | None = None,
    ) -> Outcome:
        """``quote_at``: when the venue's book a real-money entry was checked on arrived; the
        entry is not sent once that price is more than 5 s old (ADR-034). ``held_by``: the
        entry's own risk check and policy. Its blackouts (R13) are asked again under the order's
        lock just before the broker is called: an entry refused then is never transmitted, its
        refusal kept as the last risk run, dated then; an entry let through must be sent before
        the next blackout begins, or not at all (Qodo's fourth and fifth reviews of PR #10)."""
        now = self.clock.now()
        broker = self.brokers.for_account(account)
        # ---- Tx B: authority re-read under lock, persist SUBMITTING before sending ----
        async with self.db.transaction() as conn:
            authority = await get_state(conn, lock="share")
            o = await orders.get_order(conn, order_id, lock=True)
            if o.status is not S.AUTHORIZED:
                return Outcome("SKIPPED", f"order is {o.status.value}", order_id)
            allowed, why = mode_permits(authority.mode, intent_operation, account_kind=account.kind)
            if allowed and quote_at is not None and o.purpose == "ENTRY":
                stale = live_price_too_old(quote_at, self.clock.now())
                if stale is not None:
                    allowed, why = False, stale
            blackout_starts: datetime | None = None
            if allowed and held_by is not None and o.purpose == "ENTRY":
                at_hand = replace(held_by[0], now=self.clock.now())
                late = r13_blackout(at_hand, held_by[1])
                if late.status is not Status.PASS:
                    allowed, why, now = False, f"R13 {late.message}", at_hand.now
                    await record_risk_run(
                        conn,
                        ctx=at_hand,
                        decision=evaluate(at_hand, held_by[1]),
                        account_id=o.account_id,
                        intent_id=o.intent_id,
                        order_id=o.id,
                        now=at_hand.now,
                    )
                else:
                    blackout_starts = next_blackout(at_hand, held_by[1])
            if not allowed:
                await orders.transition(
                    conn,
                    o,
                    S.REJECTED,
                    source=Source.LOCAL,
                    now=now,
                    detail={"reason": f"never transmitted: {why}"},
                )
                if o.purpose == "ENTRY":
                    await set_intent_status(conn, o.intent_id, "BLOCKED", why, now)
                elif o.purpose == "EXIT":
                    await self._exit_settled(conn, o, now)
                await record(
                    conn,
                    action="trade.order_not_transmitted",
                    actor=ACTOR,
                    occurred_at=now,
                    entity_type="order",
                    entity_id=order_id,
                    payload={"reason": why, **await account_audit(conn, o.account_id)},
                )
                return Outcome("BLOCKED", why, order_id)
            o = await orders.transition(
                conn, o, S.SUBMITTING, source=Source.LOCAL, now=now, extra={"submitted_at": now}
            )
            attached = (
                await self._attached_stop(conn, o)
                if o.purpose == "ENTRY" and broker.capabilities().attached_stop
                else None
            )
            attached_tp = (
                await self._attached_take_profit(conn, o)
                if o.purpose == "ENTRY" and broker.capabilities().attached_take_profit
                else None
            )
            decided_at, send_by = (
                await self._send_by(conn, o) if o.purpose == "ENTRY" else (None, None)
            )
        if blackout_starts is not None:  # sent before the next blackout, or not at all
            send_by = blackout_starts if send_by is None else min(send_by, blackout_starts)
        req = SubmitRequest(
            client_order_id=o.client_order_id,
            instrument_key=await self._key(o),
            side=o.side,
            order_type=o.order_type,
            quantity=o.quantity,
            limit_price=o.limit_price,
            stop_price=o.stop_price,
            time_in_force=o.time_in_force,
            expires_at=o.expires_at,
            attached_stop=attached,
            attached_take_profit=attached_tp,
            send_by=send_by,
            decided_at=decided_at,
        )
        try:
            result = await broker.submit_order(account.id, req)
        except BrokerUnavailableError as exc:
            return await self._record_unavailable(o, str(exc))
        except BrokerAmbiguousError as exc:
            return await self._record_unknown(o, account, str(exc))
        except Exception as exc:  # unexpected: treat as ambiguous (safe)
            log.error("submit_unexpected_error", order=o.client_order_id, error=type(exc).__name__)
            return await self._record_unknown(o, account, f"unexpected {type(exc).__name__}")
        # ---- Tx C: record the venue response ----
        now = self.clock.now()
        async with self.db.transaction() as conn:
            o = await orders.get_order(conn, order_id, lock=True)
            if o.status is not S.SUBMITTING:
                return Outcome("SKIPPED", f"order moved to {o.status.value} meanwhile", order_id)
            o = await orders.transition(
                conn, o, S.SUBMITTED, source=Source.LOCAL, now=now, detail={"transport": "returned"}
            )
            if result.accepted:
                o = await orders.transition(
                    conn,
                    o,
                    S.ACKNOWLEDGED,
                    source=Source.BROKER,
                    now=now,
                    detail={"venue_order_id": result.venue_order_id, **result.raw},
                    extra={
                        "broker_order_id": result.venue_order_id,
                        "acknowledged_at": now,
                        "last_broker_sync_at": now,
                    },
                )
                code = "ACKNOWLEDGED"
            else:
                o = await orders.transition(
                    conn,
                    o,
                    S.REJECTED,
                    source=Source.BROKER,
                    now=now,
                    detail={"reason": result.reject_reason, **result.raw},
                )
                if o.purpose == "ENTRY":
                    await set_intent_status(
                        conn,
                        o.intent_id,
                        "EXECUTION_FAILED",
                        f"venue rejected: {result.reject_reason}",
                        now,
                    )
                elif o.purpose == "EXIT":
                    await self._exit_settled(conn, o, now)
                else:
                    await self._protection_failed(
                        conn, o, f"venue rejected: {result.reject_reason}", now
                    )
                code = "REJECTED"
            await record(
                conn,
                action=f"trade.order_{code.lower()}",
                actor=ACTOR,
                occurred_at=now,
                entity_type="order",
                entity_id=order_id,
                payload={
                    **await account_audit(conn, o.account_id),
                    "client_order_id": o.client_order_id,
                    "venue_order_id": result.venue_order_id,
                    "reason": result.reject_reason,
                    "simulated": o.is_simulated,
                },
            )
            await notify_owners(
                conn,
                kind=f"order_{code.lower()}",
                now=now,
                dedup_key=f"order:{order_id}:{code}",
                # "Acknowledged" stays in the portal: the fill, or the rejection, follows on
                # Telegram (the owner saw "acknowledged" after "filled", 2026-11-04).
                telegram=code != "ACKNOWLEDGED",
                payload={
                    **account_fields(account.alias, account.kind, account.broker_adapter),
                    "client_order_id": o.client_order_id,
                    "status": o.status.value,
                    "purpose": o.purpose,
                    "simulated": o.is_simulated,
                    "basis": "BROKER_CONFIRMED",
                    **({"reason": str(result.reject_reason)[:200]} if not result.accepted else {}),
                },
            )
        return Outcome(code, result.reject_reason or "", order_id)

    async def _key(self, o: OrderRow) -> str:
        async with self.db.connect() as conn:
            return (await md.instrument_by_id(conn, o.instrument_id)).canonical_key

    async def _record_unavailable(self, o: OrderRow, reason: str) -> Outcome:
        now = self.clock.now()
        async with self.db.transaction() as conn:
            o = await orders.get_order(conn, o.id, lock=True)
            o = await orders.transition(
                conn,
                o,
                S.REJECTED,
                source=Source.LOCAL,
                now=now,
                detail={"reason": f"venue unavailable, not accepted: {reason}"},
            )
            if o.purpose == "ENTRY":
                await set_intent_status(
                    conn, o.intent_id, "EXECUTION_FAILED", "venue unavailable", now
                )
            elif o.purpose == "EXIT":
                await self._exit_settled(conn, o, now)
            else:
                await self._protection_failed(conn, o, "venue unavailable", now)
            if o.purpose in ("ENTRY", "EXIT"):  # an approved trade that never went out
                a = await get_account(conn, account_id=o.account_id)
                await notify_owners(
                    conn,
                    kind="order_rejected",
                    now=now,
                    dedup_key=f"order:{o.id}:REJECTED",
                    payload={
                        **account_fields(a.alias, a.kind, a.broker_adapter),
                        "client_order_id": o.client_order_id,
                        "status": o.status.value,
                        "purpose": o.purpose,
                        "reason": f"not sent: the venue was unavailable ({reason[:160]})",
                        "simulated": o.is_simulated,
                        "basis": "LOCAL",
                    },
                )
            await record(
                conn,
                action="trade.order_not_accepted",
                actor=ACTOR,
                occurred_at=now,
                entity_type="order",
                entity_id=o.id,
                payload={"reason": reason, **await account_audit(conn, o.account_id)},
            )
        return Outcome("FAILED", reason, o.id)

    async def _record_unknown(self, o: OrderRow, account: Account, reason: str) -> Outcome:
        now = self.clock.now()
        async with self.db.transaction() as conn:
            o = await orders.get_order(conn, o.id, lock=True)
            if o.status not in TERMINAL and o.status is not S.UNKNOWN_ORDER_STATE:
                o = await orders.transition(
                    conn,
                    o,
                    S.UNKNOWN_ORDER_STATE,
                    source=Source.LOCAL,
                    now=now,
                    detail={"reason": reason},
                )
            await set_reconciliation_status(conn, account_id=account.id, status="REQUIRED", now=now)
            await raise_incident(
                conn,
                dedup_key=f"trading.unknown_order:{o.id}",
                category=Category.TRADING,
                alert=Alert(
                    title=f"Order {o.client_order_id} is in UNKNOWN_ORDER_STATE",
                    severity="WARNING",
                    what_happened=f"The venue's answer for order {o.client_order_id} was lost or "
                    f"ambiguous ({reason}).",
                    verified="The order was persisted as SUBMITTING before it was sent.",
                    uncertain="Whether the venue accepted, filled or rejected it.",
                    risk_now="Exposure may exist that we have not recorded yet.",
                    action_taken="New exposure is blocked; the order is being reconciled by its "
                    "client order ID. It will never be resubmitted automatically.",
                    owner_action="Usually nothing: reconciliation resolves it from venue "
                    "evidence. If it stays UNKNOWN, query the venue and reconcile.",
                    account=account_ref(account.alias, account.kind, account.broker_adapter),
                ),
                now=now,
                detail={"reason": reason, "account": account.alias},
                notify_kind="order_unknown",
                context={"client_order_id": o.client_order_id, "status": "UNKNOWN"},
            )
            await record(
                conn,
                action="trade.order_unknown",
                actor=ACTOR,
                occurred_at=now,
                entity_type="order",
                entity_id=o.id,
                payload={"reason": reason, **await account_audit(conn, o.account_id)},
            )
        return Outcome("UNKNOWN", reason, o.id)
