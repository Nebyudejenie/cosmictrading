"""Trading control center: approvals, proposals, portfolio, orders, operations, audit.

Handlers are thin: authorise → validate CSRF → call one domain service → redirect.
Broker-touching follow-ups are queued for the worker (single execution authority).
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import desc, select

from cosmic.audit.service import Actor
from cosmic.core import exness_only
from cosmic.core.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitedError,
    StepUpRequiredError,
    ValidationFailedError,
)
from cosmic.db.schema import audit_events
from cosmic.gold import trend_cd_start
from cosmic.identity import service as identity
from cosmic.identity.capabilities import Capability, Role
from cosmic.market import data as md
from cosmic.ops.incidents import acknowledge
from cosmic.ops.integrations import integration_view
from cosmic.reporting import decision, hfm_home, hfm_settings
from cosmic.trading import approvals as approvals_svc
from cosmic.trading import authority, hfm_test_trade, killswitch, live, mandates, queries
from cosmic.trading.accounts import get_account, list_accounts
from cosmic.trading.brokers import binance_live, mt5_bridge
from cosmic.trading.exits import propose_close
from cosmic.trading.modes import DESCRIPTIONS, Mode, selectable_targets
from cosmic.trading.paper_accounts import open_paper_account, paper_venues
from cosmic.trading.policy import ROBOT_DEMOS
from cosmic.trading.proposals import Candidate, create_candidate, repropose
from cosmic.trading.sandbox import ADAPTER as SANDBOX_DEFAULT
from cosmic.trading.sandbox import ALIAS as SANDBOX_ALIAS
from cosmic.trading.sandbox import SANDBOXES, sandbox_status
from cosmic.trading.services import TradingServices
from cosmic.web.charts import line_chart
from cosmic.web.deps import authorize, authorize_form, state, verify_csrf
from cosmic.web.views import render
from cosmic.worker import queue

router = APIRouter()
EQUITY_WINDOW = timedelta(days=7)  # the Portfolio chart

# What the Operations page says about each test venue (ADR-026, ADR-028).
SANDBOX_TEXT = {
    "binance_spot_testnet": {
        "note": "Virtual funds on Binance's Spot Test Network; not real money. Binance resets "
        "it about once a month.",
        "quote": "USDT",
        "example": "binance-test",
        "fingerprint_label": "key",
    },
    "hfm_mt5_demo": {
        "note": "demo account through MetaTrader 5 on the owner's computer; virtual funds. "
        "Buy only, no leverage; stops sit on the position.",
        "quote": "USD",
        "example": "hfm-demo",
        "fingerprint_label": "account",
    },
    "hfm_mt5_demo_2": {  # S74: its own MT5 terminal and bridge, for the daily robot
        "note": "A second demo account, with its own MetaTrader 5 and bridge on the Windows "
        "computer; virtual funds. For the daily gold robot.",
        "quote": "USD",
        "example": "hfm-demo-2",
        "fingerprint_label": "account",
    },
    "exness_mt5_demo": {  # S119: terminal 3's demo bridge, bound to the owner's Exness demo
        "note": "The owner's Exness demo account on terminal 3, through its own bridge (it works "
        "only while that demo is signed in); virtual funds. Tests the portal's BUY and SELL.",
        "quote": "USD",
        "example": "exness-demo",
        "fingerprint_label": "account",
    },
    "exness_mt5_demo_1": {  # S125: terminal 1's bridge, bound to Robot B's own Exness demo
        "note": "Robot B's own Exness demo account on terminal 1, through its own bridge (it "
        "works only while that demo is signed in); virtual funds. It sets itself up.",
        "quote": "USD",
        "example": "exness-demo-1",
        "fingerprint_label": "account",
    },
    "exness_mt5_demo_2": {  # S125: terminal 2's bridge, bound to Robot A's own Exness demo
        "note": "Robot A's own Exness demo account on terminal 2, through its own bridge (it "
        "works only while that demo is signed in); virtual funds. It sets itself up.",
        "quote": "USD",
        "example": "exness-demo-2",
        "fingerprint_label": "account",
    },
    "exness_mt5_demo_4": {  # S151a: terminal 4's bridge, bound to Robot C's own Exness demo
        "note": "Robot C's own Exness demo account on terminal 4, through its own bridge (it "
        "works only while that demo is signed in); virtual funds. It sets itself up; "
        "Robot C trades there only after START on its own card.",
        "quote": "USD",
        "example": "exness-demo-4",
        "fingerprint_label": "account",
    },
    "exness_mt5_demo_5": {  # S151a: terminal 5's bridge, bound to Robot D's own Exness demo
        "note": "Robot D's own Exness demo account on terminal 5, through its own bridge (it "
        "works only while that demo is signed in); virtual funds. It sets itself up; "
        "Robot D trades there only after START on its own card.",
        "quote": "USD",
        "example": "exness-demo-5",
        "fingerprint_label": "account",
    },
}


def _services(request: Request) -> TradingServices:
    svc: TradingServices = request.app.state.trading
    return svc


def _uuid(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise NotFoundError("not found") from None


def _dec(form: Any, name: str, *, required: bool = True) -> Decimal | None:
    raw = str(form.get(name, "")).strip().replace(",", "")
    if not raw:
        if required:
            raise ValidationFailedError(f"{name.replace('_', ' ')} is required")
        return None
    try:
        value = Decimal(raw)
    except InvalidOperation:
        raise ValidationFailedError(f"{name.replace('_', ' ')} must be a number") from None
    if not value.is_finite():
        raise ValidationFailedError(f"{name.replace('_', ' ')} must be a number")
    return value


async def _enqueue(
    request: Request, kind: str, payload: dict[str, Any], key: str | None = None
) -> None:
    st = state(request)
    async with st.db.transaction() as conn:
        await queue.enqueue(
            conn,
            kind=kind,
            now=st.clock.now(),
            payload=payload,
            priority=queue.PRIORITY_SAFETY,
            idempotency_key=key,
        )


# ---- approvals ------------------------------------------------------------------------------


@router.get("/approvals", include_in_schema=False)
async def approvals_page(request: Request) -> Response:
    principal = await authorize(request, Capability.READ_ACCOUNT)
    async with state(request).db.connect() as conn:
        pending = await queries.intent_list(conn, statuses=queries.QUEUE_STATUSES)
        recent = await queries.intent_list(conn, limit=30)
    return await render(request, "approvals.html", principal, pending=pending, recent=recent)


@router.get("/approvals/{intent_id}", include_in_schema=False)
async def approval_detail(request: Request, intent_id: str) -> Response:
    principal = await authorize(request, Capability.READ_ACCOUNT)
    st = state(request)
    async with st.db.connect() as conn:
        detail = await queries.intent_detail(conn, _uuid(intent_id))
        if detail is None:
            raise NotFoundError("unknown proposal")
        packet = detail.packets[0].packet if detail.packets else None
        guide = (
            await decision.guide(conn, packet, st.clock.now(), decision.timeframe_of(detail.intent))
            if packet is not None and detail.intent.status == "PROPOSED"
            else decision.Guide()
        )
    return await render(
        request,
        "approval_detail.html",
        principal,
        d=detail,
        packet=packet,
        guide=guide,
    )


@router.post("/approvals/{intent_id}/review", include_in_schema=False)
async def approval_review(request: Request, intent_id: str) -> Response:
    st = state(request)
    principal = await _approver(request)
    await verify_csrf(request, principal, await request.form())
    async with st.db.transaction() as conn:
        ch = await approvals_svc.issue_challenge(
            conn,
            principal=principal,
            intent_id=_uuid(intent_id),
            channel="PORTAL",
            now=st.clock.now(),
        )
    fresh = principal.step_up_fresh(st.clock.now(), st.settings.step_up_minutes)
    return await render(request, "approval_confirm.html", principal, ch=ch, needs_code=not fresh)


async def _approver(request: Request) -> identity.Principal:
    """Capability check without the step-up gate (the confirm form collects the code)."""
    from cosmic.web.deps import portal_principal

    principal = await portal_principal(request)
    if not principal.has(Capability.APPROVE_TRADE):
        from cosmic.core.errors import PermissionDeniedError

        raise PermissionDeniedError("missing capability APPROVE_TRADE")
    return principal


@router.post("/approvals/{intent_id}/decide", include_in_schema=False)
async def approval_decide(request: Request, intent_id: str) -> Response:
    st = state(request)
    principal = await _approver(request)
    form = await request.form()
    await verify_csrf(request, principal, form)
    now = st.clock.now()
    if not principal.step_up_fresh(now, st.settings.step_up_minutes):
        # Limited as POST /mfa is, on a budget of its own: one who knows only the password
        # cannot use up the owner's approvals (audit 2026-11-03).
        if not st.mfa_limiter.allow(f"step-up:{principal.user_id}"):
            raise RateLimitedError("too many authenticator codes tried; wait a few minutes")
        async with st.db.transaction() as conn:
            ok = await identity.step_up(
                conn,
                principal=principal,
                code=str(form.get("code", "")),
                settings=st.settings,
                now=now,
            )
        if not ok:
            raise StepUpRequiredError(
                "the authenticator code was missing, wrong or already used; review again"
            )
        async with st.db.transaction() as conn:
            refreshed = await identity.load_principal(
                conn,
                token=request.cookies.get(st.settings.cookie_name, ""),
                now=now,
                settings=st.settings,
            )
        if refreshed is None:  # session ended between the step-up and the decision
            raise StepUpRequiredError("your session has ended; sign in and review again")
        principal = refreshed
    decision = str(form.get("decision", ""))
    async with st.db.transaction() as conn:
        await approvals_svc.decide(
            conn,
            principal=principal,
            token=str(form.get("challenge", "")),
            packet_hash=str(form.get("packet_hash", "")),
            decision=decision,  # type: ignore[arg-type]
            now=now,
            settings=st.settings,
            note=str(form.get("note", ""))[:1000] or None,
        )
    return RedirectResponse(f"/approvals/{intent_id}", status_code=303)


@router.post("/approvals/{intent_id}/repropose", include_in_schema=False)
async def approval_repropose(request: Request, intent_id: str) -> Response:
    st = state(request)
    principal = await authorize(request, Capability.PROPOSE_TRADE)
    await verify_csrf(request, principal, await request.form())
    async with st.db.transaction() as conn:
        await repropose(conn, intent_id=_uuid(intent_id), actor=principal.actor, now=st.clock.now())
    return RedirectResponse(f"/approvals/{intent_id}", status_code=303)


@router.post("/approvals/revoke/{approval_id}", include_in_schema=False)
async def approval_revoke(request: Request, approval_id: str) -> Response:
    st = state(request)
    principal = await _approver(request)
    form = await request.form()
    await verify_csrf(request, principal, form)
    async with st.db.transaction() as conn:
        await approvals_svc.revoke(
            conn,
            principal=principal,
            approval_id=_uuid(approval_id),
            reason=str(form.get("reason", "revoked by operator"))[:300] or "revoked",
            now=st.clock.now(),
        )
    return RedirectResponse("/approvals", status_code=303)


# ---- manual proposals -------------------------------------------------------------------------


@router.get("/proposals/new", include_in_schema=False)
async def proposal_form(request: Request) -> Response:
    principal = await authorize(request, Capability.PROPOSE_TRADE)
    st = state(request)
    async with st.db.connect() as conn:
        tradable = [  # S139: HFM's instruments, out of sight while it is dormant
            i
            for i in await md.list_instruments(conn)
            if i.tradable and not exness_only.hidden(i.canonical_key)
        ]
        quotes = {
            i.canonical_key: await md.latest_quote(conn, i.id, st.clock.now()) for i in tradable
        }
        active = [
            a
            for a in await list_accounts(conn)
            if a.status == "ACTIVE" and not exness_only.hidden(a.alias)
        ]
    return await render(
        request,
        "proposal_new.html",
        principal,
        instruments=tradable,
        quotes=quotes,
        accounts=active,  # chosen by name and environment, never typed (DIR-02)
        error=None,
    )


@router.post("/proposals", include_in_schema=False)
async def proposal_create(request: Request) -> Response:
    st = state(request)
    principal, form = await authorize_form(request, Capability.PROPOSE_TRADE)
    now = st.clock.now()
    key = str(form.get("instrument_key", ""))
    if exness_only.hidden(key) or exness_only.hidden(str(form.get("account_alias", ""))):
        raise ValidationFailedError("CosmicTrading uses Exness only: choose an Exness account")
    async with st.db.connect() as conn:
        inst = await md.instrument_by_key(conn, key)
        quote = await md.latest_quote(conn, inst.id, now)
    plan: dict[str, Any] = {}
    stop, stop_limit = (
        _dec(form, "stop_price", required=False),
        _dec(form, "stop_limit_price", required=False),
    )
    if stop is not None:
        plan["stop_loss"] = {"stop_price": stop, "limit_price": stop_limit or stop}
    tp = _dec(form, "take_profit_price", required=False)
    if tp is not None:
        plan["take_profit_price"] = tp
    cancel_after = str(form.get("cancel_unfilled_after_seconds", "")).strip()
    if cancel_after:
        plan["cancel_unfilled_after_seconds"] = int(cancel_after)
    data: dict[str, Any] = {
        "account_alias": str(form.get("account_alias", "")),
        "instrument_key": key,
        "side": "BUY",
        "effect": "OPEN",
        "quantity": _dec(form, "quantity"),
        "limit_price": _dec(form, "limit_price"),
        "price_band_low": _dec(form, "price_band_low"),
        "price_band_high": _dec(form, "price_band_high"),
        "max_slippage_bps": _dec(form, "max_slippage_bps"),
        "time_in_force": str(form.get("time_in_force", "GTC")),
        "horizon": str(form.get("horizon", "")),
        "thesis": str(form.get("thesis", "")),
        "plain_summary": str(form.get("plain_summary", "")),
        "evidence": [
            {
                "kind": "QUOTE",
                "ref": f"{quote.source_key}:{key}",
                "summary": f"latest quote bid {quote.bid} ask {quote.ask} ({quote.label.value})",
                "source_ts": quote.source_ts,
            },
            {"kind": "NOTE", "ref": "operator", "summary": "manual proposal by the operator"},
        ],
        "counterarguments": [str(form.get("counterargument", ""))],
        "red_team": str(form.get("red_team", "")),
        "scenarios": [{"name": "operator", "description": str(form.get("scenario", ""))}],
        "invalidation": [str(form.get("invalidation", ""))],
        "entry_conditions": str(form.get("entry_conditions", "")),
        "management_plan": plan,
    }
    try:
        candidate = Candidate.model_validate(data)
    except ValueError as exc:
        raise ValidationFailedError(f"proposal is incomplete or inconsistent: {exc}") from None
    async with st.db.transaction() as conn:
        result = await create_candidate(conn, candidate=candidate, actor=principal.actor, now=now)
    return RedirectResponse(f"/approvals/{result.intent_id}", status_code=303)


def _hfm_on() -> None:
    """S139: HFM's pages and actions exist only while its dormant code is on
    (``exness_only.HFM``)."""
    if not exness_only.hfm():
        raise NotFoundError("not found")


@router.post("/hfm/test-trade", include_in_schema=False)
async def hfm_test_trade_create(request: Request) -> Response:
    """The home page's test trade on the HFM demo (S57): proposed here, sent only once the owner
    approves it with their code."""
    st = state(request)
    principal, _ = await authorize_form(request, Capability.PROPOSE_TRADE)
    _hfm_on()
    async with st.db.transaction() as conn:
        result = await hfm_test_trade.propose(conn, actor=principal.actor, now=st.clock.now())
    return RedirectResponse(f"/approvals/{result.intent_id}", status_code=303)


# ---- your gold auto-trader (S60) --------------------------------------------------------------


def _gold_choice(q: Any, base: hfm_settings.Choice) -> tuple[hfm_settings.Choice, str | None]:
    """The owner's settings from a form or a query; the reason in words when one is not valid."""
    try:
        mode = str(q.get("mode") or base.mode)
        if mode not in hfm_settings.MODES:
            return base, "choose the internal simulation or the demo"
        raw = str(q.get("amount") or "").strip()
        amount = Decimal(raw) if raw else base.amount
        raw = str(q.get("risk") or "").strip()
        risk = Decimal(raw) if raw else base.risk_pct
        raw = str(q.get("daily_loss") or "").strip()
        daily = Decimal(raw) if raw else (None if q.get("amount") else base.daily_loss)
        raw = str(q.get("open_positions") or "").strip()
        open_positions = int(raw) if raw else base.open_positions
    except (InvalidOperation, ValueError):
        return base, "write the amounts as numbers, for example 50 or 2.5"
    if not amount.is_finite() or amount <= 0 or amount > 1_000_000:
        return base, "the amount must be more than 0 and at most 1,000,000"
    automation = str(q.get("automation") or ("AUTO" if base.automatic else "ASK"))
    return (
        hfm_settings.Choice(
            mode=mode,
            amount=amount.quantize(Decimal("0.01")),
            risk_pct=risk,
            daily_loss=daily,
            open_positions=open_positions,
            automatic=automation == "AUTO",
        ),
        None,
    )


@router.get("/hfm/settings", include_in_schema=False)
async def hfm_demo(request: Request) -> Response:
    """HFM demo (Mode B): HFM's own account, positions and deals, whether HFM would take a trade
    from the owner's amount at their risk, and the execution test. Never the simulation's."""
    principal = await authorize(request, Capability.READ_ACCOUNT)
    _hfm_on()
    st = state(request)
    now = st.clock.now()
    async with st.db.connect() as conn:
        base, _ = await hfm_settings.current(conn, now)
        choice, error = _gold_choice(
            request.query_params, replace(base, mode=hfm_settings.HFM_DEMO)
        )
        choice = replace(choice, mode=hfm_settings.HFM_DEMO)
        pv = await hfm_settings.preview(conn, now, choice) if error is None else None
        hfm = await hfm_home.build(conn, now)
        deals = await hfm_home.recent_deals(conn)
    return await render(
        request,
        "hfm_settings.html",
        principal,
        choice=choice,
        pv=pv,
        error=error,
        hfm=hfm,
        deals=deals,
        exposure=mandates.CFD_EXPOSURE,
    )


# ---- portfolio and orders ---------------------------------------------------------------------


@router.get("/portfolio", include_in_schema=False)
async def portfolio_page(request: Request) -> Response:
    st = state(request)
    principal = await authorize(request, Capability.READ_ACCOUNT)
    now = st.clock.now()
    curves = {}
    async with st.db.connect() as conn:
        views = await queries.portfolio(conn, now)
        reviews = await queries.reviews(conn, limit=20)
        for v in views:
            history = await queries.equity_history(conn, v.account.id, now - EQUITY_WINDOW)
            curves[v.account.alias] = line_chart(
                [t for t, _ in history],
                [float(e) for _, e in history],  # drawing only; the figures stay Decimal
                label=f"{v.account.alias} equity in {v.account.base_currency}, last 7 days",
                empty="Not enough equity samples yet (one every 5 minutes).",
            )
    return await render(
        request, "portfolio.html", principal, views=views, reviews=reviews, curves=curves
    )


@router.post("/portfolio/{alias}/reconcile", include_in_schema=False)
async def portfolio_reconcile(request: Request, alias: str) -> Response:
    st = state(request)
    principal = await authorize(request, Capability.RECONCILE)
    await verify_csrf(request, principal, await request.form())
    from cosmic.trading.accounts import get_account

    async with st.db.connect() as conn:
        acct = await get_account(conn, alias=alias)
    await _enqueue(
        request, "trading.reconcile", {"account_id": str(acct.id), "trigger": "operator"}
    )
    return RedirectResponse("/portfolio", status_code=303)


@router.post("/portfolio/{alias}/exit", include_in_schema=False)
async def portfolio_exit(request: Request, alias: str) -> Response:
    """Propose closing a position: an approved exit that replaces its protective stops."""
    st = state(request)
    principal, form = await authorize_form(request, Capability.PROPOSE_TRADE)
    from cosmic.trading.accounts import get_account

    async with st.db.transaction() as conn:
        account = await get_account(conn, alias=alias)
        inst = await md.instrument_by_key(conn, str(form.get("instrument_key", "")))
        result = await propose_close(
            conn,
            account=account,
            inst=inst,
            reason=str(form.get("reason", "")),
            actor=principal.actor,
            now=st.clock.now(),
        )
    return RedirectResponse(f"/approvals/{result.intent_id}", status_code=303)


@router.get("/orders", include_in_schema=False)
async def orders_page(request: Request) -> Response:
    principal = await authorize(request, Capability.READ_ACCOUNT)
    async with state(request).db.connect() as conn:
        rows = await queries.order_list(conn)
    return await render(request, "orders.html", principal, orders=rows)


@router.get("/orders/{order_id}", include_in_schema=False)
async def order_page(request: Request, order_id: str) -> Response:
    principal = await authorize(request, Capability.READ_ACCOUNT)
    async with state(request).db.connect() as conn:
        detail = await queries.order_detail(conn, _uuid(order_id))
    if detail is None:
        raise NotFoundError("unknown order")
    return await render(request, "order_detail.html", principal, d=detail)


@router.post("/orders/{order_id}/cancel", include_in_schema=False)
async def order_cancel(request: Request, order_id: str) -> Response:
    principal = await authorize(request, Capability.CANCEL_ORDER)
    await verify_csrf(request, principal, await request.form())
    await _enqueue(
        request, "trading.cancel_order", {"order_id": order_id, "user_id": str(principal.user_id)}
    )
    return RedirectResponse(f"/orders/{order_id}", status_code=303)


# ---- operations ---------------------------------------------------------------------------------


@router.get("/ops", include_in_schema=False)
async def ops_page(request: Request) -> Response:
    st = state(request)
    principal = await authorize(request, Capability.VIEW)
    now = st.clock.now()
    async with st.db.connect() as conn:
        overview = await queries.ops_overview(conn, now)
        checklist, items = await killswitch.recovery_status(conn)
        live_unmet = await authority.live_preconditions(
            conn, now, live_venues=st.settings.live_venues
        )
        integrations = await integration_view(conn, st.settings, now)
        sandboxes = [
            {
                **await sandbox_status(conn, adapter),
                **SANDBOX_TEXT[adapter],
                "robot_opened": adapter in mt5_bridge.ROBOT_OPENED,
            }
            for adapter in SANDBOXES
            if not exness_only.hidden(adapter)  # S139: HFM's demos, while it is dormant
        ]
        current = (await authority.get_state(conn)).mode
        auto_trader = await mandates.view(conn, now)
    targets = selectable_targets(
        current, cap=authority.mode_cap(st.settings), live_available=not live_unmet
    )
    return await render(
        request,
        "ops.html",
        principal,
        o=overview,
        checklist=checklist,
        items=items,
        mode_choices=[(m.value, DESCRIPTIONS[m]) for m in targets],
        mode_default=Mode.PAPER_TRADING.value if Mode.PAPER_TRADING in targets else None,
        mode_cap=authority.mode_cap(st.settings).value,
        mode_unavailable=[
            m.value for m in Mode if m not in (*targets, current, Mode.EMERGENCY_STOP)
        ],
        live_unmet=live_unmet,
        integrations=integrations,
        sandboxes=sandboxes,
        auto_trader=auto_trader,
        paper_venues=paper_venues(frozenset(st.settings.retired_venues)),
        job_health=next(  # the freshest worker's record of its scheduled jobs
            (b["info"]["jobs"] for b in overview["heartbeats"] if (b["info"] or {}).get("jobs")),
            None,
        ),
        backups=next(  # the freshest worker's view of the backup directory
            (
                b["info"]["backups"]
                for b in overview["heartbeats"]
                if (b["info"] or {}).get("backups")
            ),
            None,
        ),
    )


@router.post("/ops/emergency-stop", include_in_schema=False)
async def ops_emergency_stop(request: Request) -> Response:
    st = state(request)
    principal, form = await authorize_form(request, Capability.ACTIVATE_EMERGENCY_STOP)
    async with st.db.transaction() as conn:
        act = await killswitch.activate(
            conn,
            actor=principal.actor,
            principal=principal,
            reason=str(form.get("reason", ""))[:300],
            now=st.clock.now(),
        )
    await _enqueue(
        request,
        "trading.emergency_followup",
        {
            "entry_orders": [str(i) for i in act.entry_orders_to_cancel],
            "user_id": str(principal.user_id),
        },
    )
    return RedirectResponse("/ops", status_code=303)


@router.post("/ops/mode", include_in_schema=False)
async def ops_mode(request: Request) -> Response:
    st = state(request)
    principal, form = await authorize_form(request, Capability.VIEW)
    try:
        target = Mode(str(form.get("mode", "")))
    except ValueError:
        raise ValidationFailedError("unknown mode") from None
    async with st.db.transaction() as conn:
        await authority.change_mode(
            conn,
            principal=principal,
            target=target,
            reason=str(form.get("reason", "")),
            now=st.clock.now(),
            settings=st.settings,
        )
    return RedirectResponse("/ops", status_code=303)


@router.post("/ops/resume", include_in_schema=False)
async def ops_resume(request: Request) -> Response:
    st = state(request)
    principal, form = await authorize_form(request, Capability.ADMINISTER_SYSTEM)
    try:
        target = Mode(str(form.get("mode", "")))
    except ValueError:
        raise ValidationFailedError("unknown mode") from None
    async with st.db.transaction() as conn:
        await killswitch.resume(
            conn,
            principal=principal,
            target=target,
            reason=str(form.get("reason", "")),
            positions_reviewed=form.get("positions_reviewed") == "yes",
            now=st.clock.now(),
            settings=st.settings,
        )
    return RedirectResponse("/ops", status_code=303)


@router.post("/ops/incidents/{incident_id}/ack", include_in_schema=False)
async def ops_ack(request: Request, incident_id: str) -> Response:
    st = state(request)
    principal = await authorize(request, Capability.VIEW)
    await verify_csrf(request, principal, await request.form())
    async with st.db.transaction() as conn:
        await acknowledge(
            conn, incident_id=_uuid(incident_id), user_id=principal.user_id, now=st.clock.now()
        )
    return RedirectResponse("/ops", status_code=303)


@router.post("/ops/paper-account", include_in_schema=False)
async def ops_paper_account(request: Request) -> Response:
    st = state(request)
    principal, form = await authorize_form(request, Capability.ADMINISTER_SYSTEM)
    capital = _dec(form, "capital")
    if capital is None:
        raise ValidationFailedError("capital is required")
    choices = paper_venues(frozenset(st.settings.retired_venues))
    venue = str(form.get("venue", "") or next(iter(choices), "")).strip().upper()
    if venue not in choices:
        raise ValidationFailedError(f"paper trading is available on {', '.join(choices)}")
    alias = str(form.get("alias", "")).strip().lower()
    if alias.startswith(mandates.REHEARSAL_PREFIX):
        raise ValidationFailedError("rehearsal accounts are opened only from Start with $100")
    async with st.db.transaction() as conn:
        account_id = await open_paper_account(
            conn,
            broker=_services(request).paper,
            alias=alias,
            initial_capital=capital,
            now=st.clock.now(),
            actor=principal.actor,
            venue_key=venue,
            base_currency=choices[venue],
        )
    await _enqueue(
        request, "trading.reconcile", {"account_id": str(account_id), "trigger": "account_opened"}
    )
    return RedirectResponse("/portfolio", status_code=303)


@router.post("/ops/sandbox-account", include_in_schema=False)
async def ops_sandbox_account(request: Request) -> Response:
    """Queue opening the Binance test-network account: the worker holds the keys, checks the
    contract-run gate and reads the venue's balances (ADR-026)."""
    principal, form = await authorize_form(request, Capability.ADMINISTER_SYSTEM)
    capital = _dec(form, "capital")
    if capital is None or capital <= 0:
        raise ValidationFailedError("the USDT to manage is required and must be positive")
    alias = str(form.get("alias", "")).strip().lower()
    if not SANDBOX_ALIAS.fullmatch(alias):
        raise ValidationFailedError("alias: lower-case letters, digits and dashes (2–41)")
    adapter = str(form.get("adapter", "") or SANDBOX_DEFAULT)
    if adapter not in SANDBOXES or exness_only.hidden(adapter):  # S139: none of HFM's
        raise ValidationFailedError("unknown test venue")
    if adapter in mt5_bridge.ROBOT_OPENED:  # S151a: Robot C's and Robot D's own setups only
        raise ValidationFailedError("this demo is opened only by its robot's own setup")
    if alias in ROBOT_DEMOS:  # S151c: their names too, so no other account takes their limits
        raise ValidationFailedError("this name is kept for a robot's own demo account")
    await _enqueue(
        request,
        "trading.open_sandbox_account",
        {
            "alias": alias,
            "managed_capital": str(capital),
            "user_id": str(principal.user_id),
            "adapter": adapter,
        },
    )
    return RedirectResponse("/ops", status_code=303)


@router.post("/golive/live-account", include_in_schema=False)
async def golive_live_account(request: Request) -> Response:
    """Queue opening the real-money account (ADR-034): the worker holds the live link, checks
    the contract run and the key's check, and reads Binance's balances. Refused here while the
    server's own locks (1 and 3) are shut."""
    st = state(request)
    principal, form = await authorize_form(request, Capability.ADMINISTER_SYSTEM)
    if not binance_live.server_locks_open(st.settings):
        raise ConflictError(
            "the real-money account opens only once the reviewed code registers the live adapter "
            "and COSMIC_LIVE_VENUES names BINANCE (locks 1 and 3)"
        )
    capital = _dec(form, "capital")
    if capital is None or capital <= 0:
        raise ValidationFailedError("the USDT to manage is required and must be positive")
    alias = str(form.get("alias", "")).strip().lower()
    if not live.LIVE_ALIAS.fullmatch(alias):
        raise ValidationFailedError("alias: real- then lower-case letters, digits and dashes")
    await _enqueue(
        request,
        "trading.open_live_account",
        {"alias": alias, "managed_capital": str(capital), "user_id": str(principal.user_id)},
    )
    return RedirectResponse("/golive", status_code=303)


@router.post("/golive/activate", include_in_schema=False)
async def golive_activate(request: Request) -> Response:
    """Gate I: the owner lets one LIVE account trade real money, with a fresh code."""
    st = state(request)
    principal, form = await authorize_form(request, Capability.ADMINISTER_SYSTEM)
    cap = _dec(form, "cap")
    try:
        days = int(str(form.get("days", "")))
    except ValueError:
        raise ValidationFailedError("the number of days is required") from None
    try:
        async with st.db.transaction() as conn:
            account = await get_account(conn, alias=str(form.get("account", "")).strip())
            await live.activate(
                conn,
                principal=principal,
                settings=st.settings,
                account_id=account.id,
                cap=cap or Decimal(0),
                days=days,
                reason=str(form.get("reason", "")),
                now=st.clock.now(),
            )
    except live.ActivationRefused as refused:
        async with st.db.transaction() as conn:  # the refusal is kept; the attempt rolled back
            await live.record_refusal(
                conn,
                principal=principal,
                account_id=account.id,
                refused=refused,
                now=st.clock.now(),
            )
        raise
    return RedirectResponse("/golive", status_code=303)


LIVE_AUTO_MARKET = "SPOT:PAXG/USDT@BINANCE"  # the $100 plan's market (ADR-035)


@router.post("/golive/auto-trader", include_in_schema=False)
async def golive_auto_trader(request: Request) -> Response:
    """Let the auto-trader ask about real-money trades (ADR-034): daily gold, ask first, its
    money within the live activation's cap. The owner still approves each trade with a code."""
    st = state(request)
    principal, form = await authorize_form(request, Capability.APPROVE_TRADE)
    money = _dec(form, "money")
    assert money is not None
    rule = str(form.get("rule", ""))
    if rule not in mandates.RULES_BY_TIMEFRAME[mandates.DAILY]:
        raise ValidationFailedError("choose one of the daily rules")
    care = str(form.get("care", "BOLD"))
    if care not in mandates.CARE_LEVELS:
        raise ValidationFailedError("choose how careful")
    try:
        terms = mandates.terms_from_money(
            account_alias=str(form.get("account", "")).strip(),
            money=money,
            care=care,
            mode="ASK",
            instruments=(LIVE_AUTO_MARKET,),
            strategy_key=rule,
            timeframe=mandates.DAILY,
        )
    except ValueError as exc:  # the terms' own limits (pydantic)
        raise ValidationFailedError(str(exc).splitlines()[0][:200]) from None
    async with st.db.transaction() as conn:
        await mandates.grant(
            conn,
            principal=principal,
            terms=terms,
            now=st.clock.now(),
            settings=st.settings,
            replace=True,
        )
    return RedirectResponse("/golive", status_code=303)


@router.post("/golive/auto-trader/stop", include_in_schema=False)
async def golive_auto_trader_stop(request: Request) -> Response:
    """Stop the real-money auto-trader asking (no fresh code: it only removes authority)."""
    st = state(request)
    principal, form = await authorize_form(request, Capability.VIEW)
    if not principal.has(Capability.APPROVE_TRADE):
        raise PermissionDeniedError("missing capability APPROVE_TRADE")
    now = st.clock.now()
    async with st.db.transaction() as conn:
        account = await get_account(conn, alias=str(form.get("account", "")).strip())
        for m in await mandates.active_mandates(conn, now):
            if m.account_id == account.id:
                await mandates.revoke(
                    conn,
                    principal=principal,
                    mandate_id=m.id,
                    reason="stopped by the owner",
                    now=now,
                )
    return RedirectResponse("/golive", status_code=303)


@router.post("/golive/revoke", include_in_schema=False)
async def golive_revoke(request: Request) -> Response:
    """End real money now. Restricting needs no fresh code, like a mode restriction."""
    st = state(request)
    principal, form = await authorize_form(request, Capability.VIEW)
    if not (
        principal.has(Capability.ADMINISTER_SYSTEM)
        or principal.has(Capability.ACTIVATE_EMERGENCY_STOP)
    ):
        raise PermissionDeniedError("missing capability to end real-money trading")
    try:
        activation_id = uuid.UUID(str(form.get("activation_id", "")))
    except ValueError:
        raise NotFoundError("unknown activation") from None
    async with st.db.transaction() as conn:
        if await live.get_activation(conn, activation_id) is None:
            raise NotFoundError("unknown activation")
        await live.revoke_by_owner(
            conn,
            principal=principal,
            activation_id=activation_id,
            reason=str(form.get("reason", "")),
            now=st.clock.now(),
        )
    return RedirectResponse("/golive", status_code=303)


@router.post("/ops/auto-trader", include_in_schema=False)
async def ops_auto_trader_grant(request: Request) -> Response:
    """Grant the demo auto-trader its mandate (ADR-030): owner, fresh authenticator code."""
    st = state(request)
    principal, form = await authorize_form(request, Capability.APPROVE_TRADE)
    try:
        terms = mandates.MandateTerms(
            account_alias=str(form.get("account", "")).strip(),
            strategy_key=str(form.get("rule", "")),
            instruments=tuple(str(x) for x in form.getlist("instruments")),
            max_loss_per_trade=_dec(form, "max_loss_per_trade") or Decimal(0),
            max_trades_per_day=int(str(form.get("max_trades_per_day", "0")) or 0),
            max_open_positions=int(str(form.get("max_open_positions", "0")) or 0),
            daily_loss_limit=_dec(form, "daily_loss_limit") or Decimal(0),
            days=int(str(form.get("days", "0")) or 0),
            timeframe=str(form.get("timeframe", mandates.HOURLY)),
        )
    except ValueError as exc:  # pydantic errors are ValueErrors
        raise ValidationFailedError(f"the auto-trader terms are not valid: {exc}") from None
    async with st.db.transaction() as conn:
        await mandates.grant(
            conn, principal=principal, terms=terms, now=st.clock.now(), settings=st.settings
        )
    return RedirectResponse("/ops", status_code=303)


@router.post("/ops/auto-trader/{mandate_id}/revoke", include_in_schema=False)
async def ops_auto_trader_revoke(request: Request, mandate_id: str) -> Response:
    """Stopping the auto-trader only removes authority, so no fresh code is asked."""
    st = state(request)
    principal = await authorize(request, Capability.VIEW)
    form = await request.form()
    await verify_csrf(request, principal, form)
    if not principal.has(Capability.APPROVE_TRADE):  # before any lock a robot would wait for
        raise PermissionDeniedError("missing capability APPROVE_TRADE")
    wanted, now = _uuid(mandate_id), st.clock.now()
    why = str(form.get("reason", ""))[:300] or "stopped by the owner"
    async with st.db.transaction() as conn:
        runs = [m for m in await mandates.active_mandates(conn, now) if m.id == wanted]
        await trend_cd_start.withdraw_first(conn, runs, why, now)
        ended = await mandates.revoke(
            conn, principal=principal, mandate_id=wanted, reason=why, now=now
        )
        if not ended and any(m.strategy_key in mandates.SHARE_ROBOTS for m in runs):
            raise ConflictError(
                "this run ended at this moment, and a new one may have started: "
                "look at this page again, and press Stop on what still runs"
            )
    return RedirectResponse("/ops", status_code=303)


@router.get("/audit", include_in_schema=False)
async def audit_page(request: Request) -> Response:
    principal = await authorize(request, Capability.READ_ACCOUNT)
    q = select(audit_events).order_by(desc(audit_events.c.seq)).limit(200)
    entity = request.query_params.get("entity_id")
    if entity:
        q = q.where(audit_events.c.entity_id == entity[:64])
    async with state(request).db.connect() as conn:
        rows = list(await conn.execute(q))
    return await render(request, "audit.html", principal, rows=rows, entity=entity)


def actor_for(user_id: str) -> Actor:
    return Actor.user(user_id)


# ---- Telegram linking ---------------------------------------------------------------------------


@router.get("/settings/telegram", include_in_schema=False)
async def telegram_settings(request: Request) -> Response:
    principal = await authorize(request, Capability.VIEW)
    st = state(request)
    async with st.db.connect() as conn:
        bot = (await integration_view(conn, st.settings, st.clock.now()))["telegram"]
    return await render(request, "telegram.html", principal, code=None, bot=bot)


@router.post("/settings/telegram/code", include_in_schema=False)
async def telegram_code(request: Request) -> Response:
    from cosmic.notify.telegram.linking import create_link_code

    st = state(request)
    principal = await authorize(request, Capability.VIEW)
    await verify_csrf(request, principal, await request.form())
    if Role.OWNER not in principal.roles:  # T1: the bot serves the owner only
        raise PermissionDeniedError("the Telegram bot serves the owner only")
    async with st.db.transaction() as conn:
        code = await create_link_code(conn, principal=principal, now=st.clock.now())
        bot = (await integration_view(conn, st.settings, st.clock.now()))["telegram"]
    return await render(request, "telegram.html", principal, code=code, bot=bot)


@router.post("/settings/telegram/unlink", include_in_schema=False)
async def telegram_unlink(request: Request) -> Response:
    from cosmic.notify.telegram.linking import unlink

    st = state(request)
    principal = await authorize(request, Capability.VIEW)
    await verify_csrf(request, principal, await request.form())
    async with st.db.transaction() as conn:
        await unlink(conn, principal=principal, now=st.clock.now())
    return RedirectResponse("/settings/telegram", status_code=303)
