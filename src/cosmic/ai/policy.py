"""Eligibility of a provider/model route under FREE_CLOUD_AI_ONLY (fail closed)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.ai import performance
from cosmic.ai.registry import ProviderConfig
from cosmic.core.config import Settings
from cosmic.db.schema_ai import ai_model_approvals, ai_provider_attestations, ai_provider_state

PRICE_CHECK_MAX_AGE = timedelta(hours=24)


@dataclass(frozen=True)
class Route:
    provider: ProviderConfig
    model_id: str
    tier: str
    approval_id: Any
    record: performance.Record = field(default_factory=performance.Record)


@dataclass
class Eligibility:
    ok: bool
    reasons: list[str] = field(default_factory=list)


async def active_attestation(conn: AsyncConnection, provider_key: str, now: datetime) -> Any:
    return (
        await conn.execute(
            select(ai_provider_attestations)
            .where(
                ai_provider_attestations.c.provider_key == provider_key,
                ai_provider_attestations.c.revoked_at.is_(None),
                ai_provider_attestations.c.expires_at > now,
            )
            .order_by(desc(ai_provider_attestations.c.attested_at))
            .limit(1)
        )
    ).first()


async def provider_state(conn: AsyncConnection, provider_key: str) -> Any:
    return (
        await conn.execute(
            select(ai_provider_state).where(ai_provider_state.c.provider_key == provider_key)
        )
    ).first()


async def provider_eligibility(
    conn: AsyncConnection,
    p: ProviderConfig,
    settings: Settings,
    now: datetime,
    *,
    key_present: bool | None = None,
) -> Eligibility:
    """``key_present`` lets a process without the key (the web portal) use the presence
    reported by the worker; the worker itself always checks the key it holds."""
    reasons: list[str] = []
    if settings.ai_policy != "FREE_CLOUD_AI_ONLY":
        reasons.append("AI policy is not FREE_CLOUD_AI_ONLY")
    if not p.enabled:
        reasons.append(p.disabled_reason or "provider disabled in the registry")
    has_key = p.api_key(settings) is not None if key_present is None else key_present
    if not has_key:
        reasons.append("no API key configured (NOT_CONFIGURED)")
    if p.requires_attestation and await active_attestation(conn, p.key, now) is None:
        reasons.append("no valid owner attestation that the account is on a free plan")
    st = await provider_state(conn, p.key)
    if st is not None:
        if st.disabled_reason:
            reasons.append(f"disabled: {st.disabled_reason}")
        if st.rate_limited_until and st.rate_limited_until > now:
            reasons.append("rate limited by the provider")
        if st.circuit == "OPEN" and st.opened_until and st.opened_until > now:
            reasons.append("circuit breaker open after repeated failures")
    return Eligibility(not reasons, reasons)


def model_eligibility(p: ProviderConfig, approval: Any, now: datetime) -> Eligibility:
    reasons: list[str] = []
    if approval is None:
        return Eligibility(False, ["model is not approved"])
    if approval.revoked_at is not None:
        reasons.append("model approval revoked")
    if approval.review_expires_at <= now:
        reasons.append("model approval review expired")
    if not p.model_allowed_by_pattern(approval.model_id):
        reasons.append("model ID is not allowed for this provider (e.g. not a ':free' model)")
    if p.runtime_price_check:
        if (
            approval.price_checked_at is None
            or now - approval.price_checked_at > PRICE_CHECK_MAX_AGE
        ):
            reasons.append("live price check missing or older than 24 h")
        elif approval.price_check_result == "NOT_LISTED":
            reasons.append(
                "not one of the provider's chat models (an embedding model, or no longer "
                "offered): it can do no task here"
            )
        elif approval.price_check_result != "ZERO":
            reasons.append(f"live price check result: {approval.price_check_result}")
    return Eligibility(not reasons, reasons)


async def eligible_routes(
    conn: AsyncConnection,
    providers: dict[str, ProviderConfig],
    settings: Settings,
    now: datetime,
    tiers: tuple[str, ...],
    *,
    key_present: dict[str, bool] | None = None,
) -> tuple[list[Route], list[str]]:
    """The routes a task may use, in the order it asks them: tier by tier as the task lists
    them, and within a tier by each model's measured record (S131, ``performance``).
    ``key_present`` lets the web portal, which holds no keys, use what the worker reported."""
    routes: list[Route] = []
    why: list[str] = []
    record = await performance.records(conn, now)
    resting = await performance.resting(conn, now)
    for tier in tiers:
        approvals = list(
            await conn.execute(
                select(ai_model_approvals)
                .where(ai_model_approvals.c.tier == tier, ai_model_approvals.c.revoked_at.is_(None))
                .order_by(ai_model_approvals.c.approved_at)
            )
        )
        found: list[Route] = []
        for a in approvals:
            p = providers.get(a.provider_key)
            if p is None:
                why.append(f"{a.provider_key}/{a.model_id}: provider not in registry")
                continue
            pe = await provider_eligibility(
                conn,
                p,
                settings,
                now,
                key_present=None if key_present is None else key_present.get(p.key, False),
            )
            me = model_eligibility(p, a, now)
            until = resting.get((p.key, a.model_id))
            if until is not None:
                me = Eligibility(
                    False,
                    [
                        *me.reasons,
                        f"{p.name} said it is not there (HTTP 404): it rests until "
                        f"{until:%Y-%m-%d %H:%M} UTC",
                    ],
                )
            if pe.ok and me.ok:
                found.append(
                    Route(
                        p,
                        a.model_id,
                        tier,
                        a.id,
                        record.get((p.key, a.model_id), performance.Record()),
                    )
                )
            else:
                why.append(f"{p.key}/{a.model_id}: " + "; ".join(pe.reasons + me.reasons))
        found.sort(key=lambda r: r.record.sort_key())  # stable: the order approved breaks ties
        routes.extend(found)
    if not routes and not why:
        why.append("no model has been approved for this task")
    return routes, why
