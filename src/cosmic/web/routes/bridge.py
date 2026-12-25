"""The MetaTrader 5 bridge's endpoints (ADR-028).

The bridge on the Windows computer calls ``POST /bridge/v1/sync`` every second or so: it sends
its snapshot and command results and receives new commands. From bridge 8 it also keeps
``POST /bridge/v1/fast`` open all the time (S87): HFM's newest prices up, and an order down the
moment one waits. It is a machine client: no session, no form, a bearer token compared in
constant time. Without a configured token the endpoints do not exist (404).
"""

from __future__ import annotations

import hmac

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import SecretStr, ValidationError

from cosmic.core.config import Settings
from cosmic.core.errors import (
    AuthenticationError,
    NotFoundError,
    PermissionDeniedError,
    ValidationFailedError,
)
from cosmic.trading.bridge_fast import OFFER, BridgeFast, apply_fast
from cosmic.trading.bridge_sync import BridgeSync, apply_sync
from cosmic.trading.brokers.mt5_bridge import (
    BRIDGE,
    BRIDGE_2,
    BRIDGE_EXNESS,
    BRIDGE_EXNESS_1,
    BRIDGE_EXNESS_2,
    BRIDGE_EXNESS_4,
    BRIDGE_EXNESS_5,
    BRIDGE_REAL,
    BRIDGES,
)
from cosmic.web.deps import state

router = APIRouter()
MAX_BODY = 2_000_000


# Each terminal's token, and the bridges it may sync as (S74: one token per MT5 terminal). S125
# (ADR-046): terminals 1 and 2 hold the robots' own Exness demos now, each through a bridge bound
# to its demo; until a terminal's bridge is set up so, it is still the HFM demo's bridge it was.
# Either way the token is that one terminal's.
TERMINALS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("hfm_bridge_token", (BRIDGE_EXNESS_1, BRIDGE)),  # terminal 1: Robot B
    ("hfm_bridge2_token", (BRIDGE_EXNESS_2, BRIDGE_2)),  # terminal 2: Robot A
    ("hfm_bridge3_token", (BRIDGE_REAL,)),  # S83: the read-only terminal (the real account)
    ("exness_demo_token", (BRIDGE_EXNESS,)),  # S119: terminal 3's Exness demo bridge
    ("exness_demo4_token", (BRIDGE_EXNESS_4,)),  # S151a: terminal 4: Robot C
    ("exness_demo5_token", (BRIDGE_EXNESS_5,)),  # S151a: terminal 5: Robot D
)


def _tokens(settings: Settings) -> list[tuple[tuple[str, ...], SecretStr]]:
    """Each configured terminal's token, with the bridges it may sync as."""
    found = [(names, getattr(settings, key)) for key, names in TERMINALS]
    return [(names, t) for names, t in found if t is not None and t.get_secret_value()]


async def _bridge(request: Request) -> tuple[tuple[str, ...], bytes]:
    """The bridges this request's token may sync as (one terminal's), and its body."""
    tokens = _tokens(state(request).settings)
    if not tokens:
        raise NotFoundError("no bridge is configured")
    given = request.headers.get("authorization", "").encode()
    matched: tuple[str, ...] | None = None
    for names, token in tokens:  # every comparison runs, in constant time each
        if hmac.compare_digest(given, f"Bearer {token.get_secret_value()}".encode()):
            matched = names
    if matched is None:
        raise AuthenticationError("bridge token required")
    body = await request.body()
    if len(body) > MAX_BODY:
        raise ValidationFailedError("sync too large")
    return matched, body


@router.post("/bridge/v1/sync", include_in_schema=False)
async def bridge_sync(request: Request) -> Response:
    st = state(request)
    matched, body = await _bridge(request)
    try:
        sync = BridgeSync.model_validate_json(body)
    except ValidationError as exc:
        raise ValidationFailedError(f"invalid sync: {exc.error_count()} problem(s)") from None
    if sync.bridge not in matched:  # a token is one terminal's, never another's
        raise PermissionDeniedError("this token belongs to another bridge")
    commands = await apply_sync(st.db, st.clock, sync, st.settings)
    answer: dict[str, object] = {
        "commands": commands,
        "server_time_ms": int(st.clock.now().timestamp() * 1000),
    }
    if sync.bridge in BRIDGES:
        # This server has the fast lane (S87), for the terminals that trade; a bridge before
        # version 8 ignores it. The read-only terminal is never offered it.
        answer["fast"] = OFFER
    return JSONResponse(answer)


@router.post("/bridge/v1/fast", include_in_schema=False)
async def bridge_fast(request: Request) -> Response:
    """The fast lane (S87): prices and order results up; orders down, at once or the moment one
    waits within the request's hold. The two times let the bridge measure its clock against
    the server's and the round trip, whatever the hold was."""
    st = state(request)
    matched, body = await _bridge(request)
    received_ms = int(st.clock.now().timestamp() * 1000)
    try:
        fast = BridgeFast.model_validate_json(body)
    except ValidationError as exc:
        raise ValidationFailedError(f"invalid request: {exc.error_count()} problem(s)") from None
    if fast.bridge not in matched:
        raise PermissionDeniedError("this token belongs to another bridge")
    commands = await apply_fast(st.db, st.clock, fast, st.settings)
    replied_ms = int(st.clock.now().timestamp() * 1000)
    return JSONResponse(
        {"commands": commands, "received_ms": received_ms, "replied_ms": replied_ms}
    )
