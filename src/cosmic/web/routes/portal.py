"""Command center, readiness, risk policy and internal metrics."""

from __future__ import annotations

import hmac
import re
import uuid
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from sqlalchemy import select

from cosmic.ai.admin import provider_overview
from cosmic.core import exness_only
from cosmic.core.errors import ConflictError, NotFoundError, ValidationFailedError
from cosmic.core.logs import get_logger
from cosmic.core.redaction import scrub_text
from cosmic.db.migrate import head_revision
from cosmic.db.schema_trading import accounts
from cosmic.identity.capabilities import Capability
from cosmic.notify import inbox
from cosmic.ops import metrics
from cosmic.ops.integrations import integration_view
from cosmic.reporting import (
    autotrader,
    combined,
    command_center,
    hfm_home,
    ready,
    road,
    robot_panel,
)
from cosmic.trading import golive, hfm_ready, live, mandates, measured, real_book
from cosmic.trading.accounts import list_accounts
from cosmic.trading.brokers import binance_live
from cosmic.trading.policy import ALLOWLISTS, LIMIT_SEMANTICS, active_policy, change_policy
from cosmic.web.deps import authorize, authorize_form, state
from cosmic.web.views import render

router = APIRouter()
log = get_logger(__name__)
EDITABLE = (
    "max_order_notional",
    "max_position_notional",
    "max_gross_exposure",
    "max_concentration_pct",
    "max_daily_loss",
    "max_drawdown_pct",
    "max_loss_streak",
    "max_open_positions",
    "max_open_risk_pct",
    "max_price_age_seconds",
    "max_spread_bps",
    "max_cross_source_deviation_bps",
    "max_slippage_bps",
    "max_cost_bps",
    "fee_bps_assumption",
    "approval_ttl_seconds",
    "intent_ttl_seconds",
    "risk_per_trade_pct",
    "uncertainty_haircut_pct",
)


@router.get("/", include_in_schema=False)
async def home(request: Request) -> Response:
    st = state(request)
    principal = await authorize(request, Capability.VIEW)
    now = st.clock.now()
    async with st.db.connect() as conn:
        integrations = await integration_view(conn, st.settings, now)
        providers = await provider_overview(conn, st.settings, now, integrations)
        ai_status = (
            "AVAILABLE"
            if any(p["status"] == "AVAILABLE" for p in providers)
            else (
                "NOT_CONFIGURED"
                if all(p["status"] in ("NOT_CONFIGURED", "DISABLED") for p in providers)
                else "DEGRADED"
            )
        )
        cc = await command_center.build(conn, now, ai_status=ai_status)
        unread = await inbox.unread_count(conn, principal.user_id)
        # The auto-trader at a glance (its own page has everything); account data only.
        trader = (
            await autotrader.build(conn, now) if principal.has(Capability.READ_ACCOUNT) else None
        )
        running = await autotrader.running(conn, now) if trader is not None else []
        # Is the simulated gold auto-trader ready? (S52): the owner's first panel, for whoever
        # may take its steps (as Start with $100's start form). It never stops the page (nor
        # spoils its connection); if it fails, the page says so in one line.
        # The HFM gold account first (S55): HFM's own report and the five answers, for whoever
        # may read the account; as the panel below, it never stops the page.
        hfm, hfm_failed = None, False
        # S125 (ADR-046): once the robots moved to their own Exness demos, the HFM demo account
        # is disabled and its sections are not shown (its books are kept).
        hfm_status = await conn.scalar(
            select(accounts.c.status).where(accounts.c.alias == hfm_home.ACCOUNT)
        )
        # S139: and only while HFM's dormant code is on (``exness_only.HFM``)
        if (
            principal.has(Capability.READ_ACCOUNT)
            and hfm_status != "DISABLED"
            and exness_only.hfm()
        ):
            try:
                async with conn.begin_nested():
                    hfm = await hfm_home.build(conn, now, unread=unread)
            except Exception as exc:
                hfm_failed = True
                log.warning("hfm_home_failed", error=scrub_text(str(exc))[:300])
        robots = None  # the robot cockpit (S82); it never stops the page either
        if principal.has(Capability.READ_ACCOUNT):
            try:
                async with conn.begin_nested():
                    robots = await robot_panel.build(conn, now)
            except Exception as exc:
                log.warning("robot_panel_failed", error=scrub_text(str(exc))[:300])
        # Robots A, C and D side by side while two of them hold gold (CE-1); as the cockpit
        together, together_failed = None, False
        if principal.has(Capability.READ_ACCOUNT):
            try:
                async with conn.begin_nested():
                    together = await combined.read(conn, now)
            except Exception as exc:
                together_failed = True
                log.warning("combined_failed", error=scrub_text(str(exc))[:300])
        gold, gold_failed = None, False
        if principal.has(Capability.APPROVE_TRADE) and principal.has(Capability.ADMINISTER_SYSTEM):
            try:
                async with conn.begin_nested():
                    gold = await ready.build(conn, now)
            except Exception as exc:
                gold_failed = True
                log.warning("gold_ready_failed", error=scrub_text(str(exc))[:300])
    return await render(
        request,
        "home.html",
        principal,
        cc=cc,
        trader=trader,
        trader_running=running,
        hfm=hfm,
        hfm_failed=hfm_failed,
        robots=robots,
        together=together,
        together_failed=together_failed,
        together_said=combined.told(together, combined.utc) if together is not None else "",
        # the auto-trader card says what the HFM panel says when it is the HFM account's
        trader_is_hfm=hfm is not None
        and trader is not None
        and trader.account is not None
        and trader.account.alias == hfm_home.ACCOUNT,
        hfm_addis=hfm_home.addis,
        hfm_age=lambda t: hfm_home.age(t, now),
        gold=gold,
        gold_failed=gold_failed,
        unread_alerts=unread,
        schema_head=head_revision(),
        env=st.settings.env.value,
        integrations=integrations,
    )


@router.get("/alerts", include_in_schema=False)
async def alerts_page(request: Request) -> Response:
    st = state(request)
    principal = await authorize(request, Capability.VIEW)
    async with st.db.connect() as conn:
        rows = await inbox.portal_alerts(conn, principal.user_id)
    unread = sum(1 for r in rows if r["unread"])
    return await render(request, "alerts.html", principal, alerts=rows, unread=unread)


@router.post("/alerts/read", include_in_schema=False)
async def alerts_read(request: Request) -> Response:
    st = state(request)
    principal, form = await authorize_form(request, Capability.VIEW)
    raw = str(form.get("alert_id", "")).strip()
    try:
        alert_id = uuid.UUID(raw) if raw else None
    except ValueError:
        raise NotFoundError("unknown alert") from None
    async with st.db.transaction() as conn:
        await inbox.mark_read(conn, principal.user_id, st.clock.now(), alert_id)
    return RedirectResponse("/alerts", status_code=303)


@router.get("/golive", include_in_schema=False)
async def golive_page(request: Request) -> Response:
    st = state(request)
    principal = await authorize(request, Capability.VIEW)
    now = st.clock.now()
    async with st.db.connect() as conn:
        gates = await golive.readiness(conn, now)
        # The HFM real-account checklist (S58): its evidence is the account's own trades.
        hfm_real = (
            await hfm_ready.checklist(conn, now) if principal.has(Capability.READ_ACCOUNT) else None
        )
        locks = await live.locks(conn, st.settings, now, live_venues=st.settings.live_venues)
        way = await road.build(conn, st.settings, now, gates=gates, locks=locks)
        history = await live.activations(conn)
        live_accounts = [
            a for a in await list_accounts(conn) if a.kind == "LIVE" and a.status == "ACTIVE"
        ]
        active_ids = {a.account_id for a in await live.active_activations(conn, now)}
        asking = {
            m.account_id: m
            for m in await mandates.active_mandates(conn, now)
            if m.account_id in {a.id for a in live_accounts}
        }
    return await render(
        request,
        "golive.html",
        principal,
        gates=gates,
        hfm_real=hfm_real,
        locks=locks,
        road=way,
        activations=history,
        now=now,
        live_accounts=live_accounts,
        inactive_accounts=[a for a in live_accounts if a.id not in active_ids],
        activated_accounts=[a for a in live_accounts if a.id in active_ids],
        asking=asking,
        daily_rules=[
            (k, mandates.AUTO_RULES[k]) for k in mandates.RULES_BY_TIMEFRAME[mandates.DAILY]
        ],
        care_levels=mandates.CARE_LEVELS,
        server_locks_open=binance_live.server_locks_open(st.settings),
        default_cap=live.ACTIVATION_DEFAULT_CAP,
        cap_limit=live.ACTIVATION_CAP_LIMIT,
        max_days=live.ACTIVATION_MAX_DAYS,
    )


def parse_venue_fees(raw: str) -> list[dict[str, str]]:
    """``BINANCE=10, HFM=0`` → venue fee entries; ``none`` removes them all. The policy model
    validates venues and amounts; change_policy rejects venues that do not exist."""
    if raw.strip().lower() == "none":
        return []
    out: list[dict[str, str]] = []
    for part in re.split(r"[\s,]+", raw.strip()):
        if not part:
            continue
        venue, sep, bps = part.partition("=")
        if not sep or not venue or not bps:
            raise ValidationFailedError(f"venue_fees: write each as VENUE=BPS, not {part!r}")
        out.append({"venue": venue.upper(), "bps": bps})
    return out


_NAMED_BY = ("venue", "instrument", "instrument_key", "alias", "account", "key")


def _without_hfm(value: Any) -> Any:
    """S139: the risk policy as the page shows it while HFM's code is dormant: without its HFM
    entries (instruments, venues, fees, margins, accounts). They stay in the policy, unchanged,
    and a change made on the page keeps them (``_keep_hfm``)."""
    if isinstance(value, dict):
        return {k: _without_hfm(v) for k, v in value.items() if not exness_only.hidden(str(k))}
    if isinstance(value, list | tuple):
        kept = [
            _without_hfm(v)
            for v in value
            if not (isinstance(v, str) and exness_only.hidden(v))
            and not (
                isinstance(v, dict)
                and any(exness_only.hidden(str(v.get(n) or "")) for n in _NAMED_BY)
            )
        ]
        return type(value)(kept) if isinstance(value, tuple) else kept
    return value


def _keep_hfm(new: tuple[Any, ...], current: Sequence[Any], name_of: Any = None) -> tuple[Any, ...]:
    """The entries of HFM's the page did not show, kept where they stood (S139): each after the
    entry it followed, so the form sent back unchanged is the policy unchanged, its order too
    (Qodo's S139 re-review: a reordered list was a new version, and an order approved under the
    one before would no longer be sent). One the owner typed themselves (by its name: a venue's
    fee, an instrument) replaces the kept one."""

    def name(x: Any) -> str:
        return str(name_of(x) if name_of else x).upper()

    typed = {name(x) for x in new}
    out = list(new)
    for i, x in enumerate(current):
        if not exness_only.hidden(name(x)) or name(x) in typed:
            continue
        at = 0  # first, unless an entry it followed is still there
        for before in reversed(current[:i]):
            found = next((k for k, y in enumerate(out) if name(y) == name(before)), None)
            if found is not None:
                at = found + 1
                break
        out.insert(at, x)
    return tuple(out)


@router.get("/settings/risk", include_in_schema=False)
async def risk_page(request: Request) -> Response:
    st = state(request)
    principal = await authorize(request, Capability.READ_ACCOUNT)
    async with st.db.connect() as conn:
        try:
            version, policy = await active_policy(conn)
        except ConflictError as exc:  # missing/invalid/tampered: show the fail-closed state
            return await render(request, "risk.html", principal, policy_error=exc.message)
        fees = await measured.measured_fees(conn)
        since = st.clock.now() - measured.RECENT
        quality = measured.fill_quality(await measured.fill_slips(conn, since=since))
        book = await real_book.summary(conn, now=st.clock.now())
    rows = [
        {
            "m": f,
            "policy_bps": policy.fee_bps_for(f.venue),
            "advice": measured.advice(f, policy.fee_bps_for(f.venue)),
        }
        for f in sorted(fees.values(), key=lambda f: f.venue)
    ]
    return await render(
        request,
        "risk.html",
        principal,
        version=version,
        measured_fees=rows,
        fill_quality=[{"q": q, "advice": measured.slippage_advice(q)} for q in quality],
        replay_slippage=measured.REPLAY_SLIPPAGE_BPS,
        recent_days=measured.RECENT.days,
        book=book,
        book_min=real_book.MIN_CHECKS,
        book_kinder=real_book.KINDER_LIMIT_BPS,
        book_cautious=real_book.CAUTIOUS_LIMIT_BPS,
        policy=_without_hfm(policy.model_dump()),
        editable=EDITABLE,
        allowlists=ALLOWLISTS,
        semantics=LIMIT_SEMANTICS,
    )


@router.post("/settings/risk", include_in_schema=False)
async def risk_change(request: Request) -> Response:
    st = state(request)
    principal, form = await authorize_form(request, Capability.CHANGE_RISK_LIMITS)
    async with st.db.transaction() as conn:
        _, policy = await active_policy(conn)
        params = policy.model_dump(mode="python")
        for key in EDITABLE:
            raw = str(form.get(key, "")).strip()
            if not raw:
                continue
            try:
                params[key] = int(raw) if isinstance(params[key], int) else Decimal(raw)
            except (ValueError, InvalidOperation):
                raise ValidationFailedError(f"{key} must be a number") from None
        for key in ALLOWLISTS:  # comma-separated; the form shows the current list to edit
            raw = str(form.get(key, "")).strip()
            if raw:
                params[key] = tuple(dict.fromkeys(x for x in re.split(r"[\s,]+", raw) if x))
        raw_fees = str(form.get("venue_fees", "")).strip()
        if raw_fees:  # like the lists: shown filled in; empty leaves it unchanged
            params["venue_fees"] = parse_venue_fees(raw_fees)
        raw_shorts = str(form.get("short_venues", "")).strip()
        if raw_shorts:  # "none" removes them all
            params["short_venues"] = (
                ()
                if raw_shorts.lower() == "none"
                else tuple(x for x in re.split(r"[\s,]+", raw_shorts) if x)
            )
        current = policy.model_dump(mode="python")
        for key in ALLOWLISTS:  # S139: HFM's entries, not shown, are kept as they were
            params[key] = _keep_hfm(tuple(params[key]), current[key])
        params["venue_fees"] = _keep_hfm(
            tuple(params["venue_fees"]),
            current["venue_fees"],
            lambda f: f["venue"] if isinstance(f, dict) else f.venue,
        )
        params["short_venues"] = _keep_hfm(tuple(params["short_venues"]), current["short_venues"])
        await change_policy(
            conn,
            principal=principal,
            new_params=params,
            reason=str(form.get("reason", "")),
            now=st.clock.now(),
            settings=st.settings,
        )
    return RedirectResponse("/settings/risk", status_code=303)


@router.get("/internal/metrics", include_in_schema=False)
async def internal_metrics(request: Request) -> Response:
    st = state(request)
    token = st.settings.metrics_token
    supplied = request.headers.get("authorization", "")
    expected = f"Bearer {token.get_secret_value()}" if token is not None else None
    if expected is None or not hmac.compare_digest(supplied, expected):
        raise NotFoundError("not found")  # indistinguishable from a missing route
    async with st.db.connect() as conn:
        body = await metrics.collect(conn, st.clock.now())
    return PlainTextResponse(body, media_type="text/plain; version=0.0.4")
