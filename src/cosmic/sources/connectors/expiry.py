"""Expiry dates read from outside (S141e): the domain's, from its registry's public RDAP record
(rdap.org finds the registry), and the public site's TLS certificate's, from a handshake with it.
Public, read-only, without credentials. None when it cannot be read: never a guessed date."""

from __future__ import annotations

import asyncio
import contextlib
import ssl
from datetime import UTC, datetime
from ipaddress import ip_address
from typing import Any

import httpx

RDAP = "https://rdap.org/domain/{domain}"
TIMEOUT = 15.0


def public_host(hosts: list[str]) -> str | None:
    """The site's public host name among the server's allowed hosts: the first that is a name with
    a dot, not an address and not a local one."""
    for h in hosts:
        name = h.strip().lower()
        if not name or "." not in name or name.endswith((".local", ".internal", "localhost")):
            continue
        with contextlib.suppress(ValueError):
            ip_address(name)
            continue
        return name
    return None


def registered_domain(host: str) -> str:
    """The domain a host name belongs to, its last two labels (``staging.cosmictrading.bond`` is
    ``cosmictrading.bond``): right for the site's own top-level domain."""
    return ".".join(host.split(".")[-2:])


def expiry_in(record: Any) -> datetime | None:
    """The expiration date in an RDAP domain record (its "expiration" event), or None. The record
    comes from outside: any other shape is None, never an error (the review)."""
    events = record.get("events") if isinstance(record, dict) else None
    for event in events if isinstance(events, list) else []:
        if not isinstance(event, dict):
            continue
        if str(event.get("eventAction", "")).lower() == "expiration":
            try:
                return datetime.fromisoformat(str(event["eventDate"]).replace("Z", "+00:00"))
            except (KeyError, ValueError):
                return None
    return None


async def domain_expiry(domain: str, client: httpx.AsyncClient | None = None) -> datetime | None:
    url = RDAP.format(domain=domain)
    try:
        if client is not None:
            answer = await client.get(url, follow_redirects=True, timeout=TIMEOUT)
        else:
            async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True) as own:
                answer = await own.get(url)
        if answer.status_code != 200:
            return None
        found = expiry_in(answer.json())
    except (httpx.HTTPError, ValueError, TypeError, AttributeError):
        return None
    return found.astimezone(UTC) if found is not None and found.tzinfo else None


async def certificate_expiry(host: str, port: int = 443) -> datetime | None:
    """When the certificate the site shows now expires (its notAfter), or None."""
    context = ssl.create_default_context()
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=context, server_hostname=host), TIMEOUT
        )
    except (TimeoutError, OSError, ssl.SSLError):
        return None
    try:
        cert = writer.get_extra_info("peercert") or {}
        not_after = cert.get("notAfter")
        if not not_after:
            return None
        return datetime.fromtimestamp(ssl.cert_time_to_seconds(not_after), UTC)
    except (ValueError, TypeError, OverflowError):
        return None
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
