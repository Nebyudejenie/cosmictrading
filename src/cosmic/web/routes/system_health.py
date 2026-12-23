"""The System health page (S141e): green or red for each part, the time of its last good signal,
and the settings the owner gives it with their code: the outside watchdog's ping address, the
Cloudflare access token's expiry date (which cannot be read without its secret) and, since
S141e2, the Backblaze B2 key of the off-site backup copy (checked with B2, then sealed)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Request, Response
from fastapi.responses import RedirectResponse

from cosmic.core.errors import ValidationFailedError
from cosmic.identity.capabilities import Capability
from cosmic.ops import long_run, offsite, watchdog
from cosmic.reporting import system_health
from cosmic.web.deps import authorize, authorize_form, state
from cosmic.web.views import render

router = APIRouter()


@router.get("/health", include_in_schema=False)
async def health_page(request: Request) -> Response:
    st = state(request)
    principal = await authorize(request, Capability.VIEW)
    now = st.clock.now()
    async with st.db.connect() as conn:
        parts = await system_health.parts(conn, st.settings, now)
        dog = await watchdog.current(conn)
        b2key = await offsite.current(conn)
    return await render(
        request,
        "system_health.html",
        principal,
        parts=parts,
        red=sum(1 for p in parts if not p.ok),
        dog=dog,
        b2key=b2key,
        b2warnings=[]
        if b2key is None
        else [words for cap, words in offsite.RISKY.items() if cap in b2key.capabilities],
        now=now,
    )


@router.post("/health/watchdog", include_in_schema=False)
async def health_watchdog(request: Request) -> Response:
    """The owner's ping address at their outside watchdog, with their code; sealed at once."""
    st = state(request)
    principal, form = await authorize_form(request, Capability.ADMINISTER_SYSTEM)
    address = str(form.get("address") or "")
    async with st.db.transaction() as conn:
        await watchdog.set_address(
            conn,
            st.settings,
            address,
            actor=principal.actor,
            user_id=principal.user_id,
            now=st.clock.now(),
        )
    return RedirectResponse("/health?watchdog=set", status_code=303)


@router.post("/health/watchdog/remove", include_in_schema=False)
async def health_watchdog_remove(request: Request) -> Response:
    """Stop the signal, with the owner's code: the watchdog then tells them it stopped."""
    st = state(request)
    principal, _ = await authorize_form(request, Capability.ADMINISTER_SYSTEM)
    async with st.db.transaction() as conn:
        await watchdog.remove(
            conn, actor=principal.actor, user_id=principal.user_id, now=st.clock.now()
        )
    return RedirectResponse("/health?watchdog=removed", status_code=303)


@router.post("/health/access-token", include_in_schema=False)
async def health_access_token(request: Request) -> Response:
    """The Cloudflare access token's expiry date, as the owner reads it in Cloudflare."""
    st = state(request)
    _principal, form = await authorize_form(request, Capability.ADMINISTER_SYSTEM)
    raw = str(form.get("expires") or "").strip()
    try:
        day = datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError:
        raise ValidationFailedError("the date as year-month-day, for example 2027-10-12") from None
    now = st.clock.now()
    if not now - timedelta(days=366) < day < now + timedelta(days=5 * 366):
        raise ValidationFailedError("that date is not a token's expiry")
    async with st.db.transaction() as conn:
        await long_run.set_access_token_expiry(conn, day, now)
    return RedirectResponse("/health?token=set", status_code=303)


@router.post("/health/offsite", include_in_schema=False)
async def health_offsite(request: Request) -> Response:
    """The owner's B2 key, with their code: checked with B2 (one bucket; write, list and read;
    a small test upload), then sealed. Never shown again but the last four of its key ID."""
    st = state(request)
    principal, form = await authorize_form(request, Capability.ADMINISTER_SYSTEM)
    key_id = str(form.get("key_id") or "")
    key = str(form.get("key") or "")
    now = st.clock.now()
    check = await asyncio.to_thread(offsite.check_key, key_id, key, now)
    async with st.db.transaction() as conn:
        await offsite.set_key(
            conn,
            st.settings,
            key_id,
            key,
            check,
            actor=principal.actor,
            user_id=principal.user_id,
            now=now,
        )
    return RedirectResponse("/health?offsite=set", status_code=303)


@router.post("/health/offsite/remove", include_in_schema=False)
async def health_offsite_remove(request: Request) -> Response:
    """Stop the off-site copy, with the owner's code (the copies already in B2 stay)."""
    st = state(request)
    principal, _ = await authorize_form(request, Capability.ADMINISTER_SYSTEM)
    async with st.db.transaction() as conn:
        await offsite.remove(
            conn, actor=principal.actor, user_id=principal.user_id, now=st.clock.now()
        )
    return RedirectResponse("/health?offsite=removed", status_code=303)
