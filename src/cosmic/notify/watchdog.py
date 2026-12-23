"""The outside watchdog's adapter (S141e): the server's "alive" signal to a dead man's switch
outside it, the owner's free Healthchecks.io check. If the signal stops (the server, its worker,
its database, the home internet or the power is down), Healthchecks.io tells the owner by email
(and by Telegram if they connected it there): the one alarm that needs nothing of this system.

The only outbound call of this module, to one host: the owner's own ping address. Its body is
"alive" or a short failure reason (a Telegram delivery that stopped, say), never a secret; the
address itself is never logged or shown again (``ops.watchdog`` keeps it sealed)."""

from __future__ import annotations

from urllib.parse import urlsplit

import httpx

HOST = "hc-ping.com"  # Healthchecks.io's ping host (its docs: https://hc-ping.com/<uuid>)
TIMEOUT = 10.0
MAX_REASON = 1000


def problem(url: str) -> str | None:
    """Why ``url`` is not a Healthchecks.io ping address, or None: https, its own host, a path,
    nothing else (no other host, port, query or fragment)."""
    url = url.strip()
    if any(c.isspace() or not c.isprintable() for c in url):  # S141e2 (the review's P3)
        return "it has spaces or hidden characters inside: paste the address alone"
    try:
        parts = urlsplit(url)
        port = parts.port  # raises for a port that is not a number (the review): never logged
    except ValueError:
        return "it is not a web address"
    if parts.scheme != "https" or parts.hostname != HOST or port not in (None, 443):
        return f"it must start with https://{HOST}/ (your check's ping address)"
    if len(parts.path.strip("/")) < 8 or parts.query or parts.fragment or parts.username:
        return "it is not a check's ping address (https://hc-ping.com/ and the check's code)"
    if len(url) > 300:
        return "it is too long for a ping address"
    return None


async def ping(
    url: str, *, failure: str | None = None, client: httpx.AsyncClient | None = None
) -> str | None:
    """Send "alive", or a failure with its reason (``failure``), to the check: None when it took
    it, else why not, in words without the address."""
    if problem(url) is not None:
        return "the watchdog's address is not a ping address"
    target = url.strip().rstrip("/") + ("/fail" if failure is not None else "")
    body = (failure if failure is not None else "alive")[:MAX_REASON].encode()
    try:
        if client is not None:
            answer = await client.post(target, content=body, timeout=TIMEOUT)
        else:
            async with httpx.AsyncClient(timeout=TIMEOUT) as own:
                answer = await own.post(target, content=body)
    except httpx.InvalidURL:  # not an HTTPError (S141e2, the review's P3)
        return "the watchdog's address is not a ping address"
    except httpx.HTTPError as exc:
        return f"the watchdog could not be reached ({type(exc).__name__})"
    if 200 <= answer.status_code < 300:
        return None
    return f"the watchdog answered {answer.status_code}"
