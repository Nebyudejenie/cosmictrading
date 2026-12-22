"""S141e: the System health page. Green or red for each part with the time of its last good
signal; the owner gives it, with their code, the outside watchdog's ping address (sealed, shown
afterwards by its last four characters only) and the access token's expiry date; a viewer reads
the page and changes nothing."""

from __future__ import annotations

import html
import re
from typing import Any

import pytest
from sqlalchemy import func, select, update

from cosmic.core.clock import FrozenClock
from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema import audit_events, ops_watchdog, users
from cosmic.identity.capabilities import Role
from cosmic.notify import watchdog as adapter
from cosmic.ops import heartbeat, watchdog
from cosmic.web.app import create_app
from tests.helpers import client_for, csrf_from, full_login, make_user

ADDRESS = "https://hc-ping.com/0f4d3c4a-8a5e-4a51-9a8e-1b2c3d4e5f60"
ROW = re.compile(
    r'<tr><th scope="row">([^<]+)</th><td><span class="pill [^"]+">'
    r'<span class="dot" aria-hidden="true"></span>(GREEN|RED)</span></td>'
    r"<td>([^<]*)</td><td>([^<]*)</td></tr>"
)


def parts(page: str) -> dict[str, tuple[str, str]]:
    """Each part's name: its GREEN or RED, and its detail."""
    return {
        html.unescape(name): (state, html.unescape(detail))
        for name, state, _, detail in ROW.findall(page)
    }


async def _beats(db: Database, clock: FrozenClock, *processes: str) -> None:
    async with db.transaction() as conn:
        for process in processes:
            await heartbeat.beat(
                conn,
                worker_id=f"{process}-1",
                process=process,
                started_at=clock.now(),
                now=clock.now(),
                info={},
            )


@pytest.mark.exness_market  # Robot B's card is shown only with Exness's market data
async def test_each_part_is_green_or_red_and_the_owner_sets_the_watchdog(
    settings: Settings, db: Database, clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def taken(url: str, *, failure: str | None = None, client: Any = None) -> str | None:
        assert url == ADDRESS and failure is None
        return None

    monkeypatch.setattr(adapter, "ping", taken)
    owner = await make_user(db, clock)
    await _beats(db, clock, "worker", "bot")
    app = create_app(settings, db=db, clock=clock)
    async with client_for(app) as c:
        await full_login(c, owner, clock)
        unlinked = parts((await c.get("/health")).text)["Telegram messages"]
        assert unlinked == ("RED", "no owner is linked to Telegram here")
        async with db.transaction() as conn:
            await conn.execute(
                update(users).where(users.c.id == owner.user_id).values(telegram_user_id=4242)
            )
        page = (await c.get("/health")).text
        nav = page.split('<nav aria-label="Main">', 1)[1].split("</nav>", 1)[0]
        assert '<a href="/health">System health</a>' in nav
        assert '<a href="/ops">Operations</a>' in nav.split("<summary>More</summary>")[1]
        seen = parts(page)
        assert seen["Website"][0] == seen["Database"][0] == "GREEN"
        assert seen["Worker (decisions, checks, reports)"][0] == "GREEN"
        assert seen["Telegram messages"][0] == "GREEN"
        assert seen["Alarms"] == ("GREEN", "0 open, 0 critical")
        assert (
            seen["Outside watchdog"][0] == "RED" and "not set up yet" in seen["Outside watchdog"][1]
        )
        assert seen["Disk space"] == ("RED", "not measured yet (within the hour)")
        assert seen["Backups"][0] == "RED" and seen["Restore drill (monthly)"][0] == "RED"
        assert seen["The Cloudflare access token"] == ("RED", "not known yet")
        assert {"Terminal 1 · Robot B's demo", "Robot A", "Robot B"} <= set(seen)
        # Two minutes on, the worker's heartbeat is too old: red, and why.
        clock.advance(minutes=2)
        page = (await c.get("/health")).text
        worker = parts(page)["Worker (decisions, checks, reports)"]
        assert worker == ("RED", "its heartbeat 2 min ago: it has stopped")
        token = csrf_from(page)
        wrong = await c.post(
            "/health/watchdog",
            data={"csrf_token": token, "address": "https://example.com/0f4d3c4a-8a5e"},
        )
        assert wrong.status_code == 422 and "https://hc-ping.com/" in html.unescape(wrong.text)
        r = await c.post("/health/watchdog", data={"csrf_token": token, "address": ADDRESS})
        assert r.status_code == 303 and r.headers["location"] == "/health?watchdog=set"
        page = (await c.get("/health?watchdog=set")).text
        assert "Your outside watchdog is set" in page and "ending …5f60" in page
        assert ADDRESS not in page and ADDRESS.rsplit("/", 1)[1][:-4] not in page
        assert parts(page)["Outside watchdog"][0] == "RED"  # no alive signal taken yet
        assert await watchdog.tick(db, settings, clock.now()) == "alive"
        page = (await c.get("/health")).text
        assert parts(page)["Outside watchdog"] == (
            "GREEN",
            "address …5f60; last alive signal 0 s ago",
        )
        # The access token's date: 21 days left is red; a year is green; a wrong date refused.
        for day, status in (("2026-13-01", 422), ("2040-01-01", 422), ("2026-11-01", 303)):
            r = await c.post("/health/access-token", data={"csrf_token": token, "expires": day})
            assert r.status_code == status, (day, r.text)
        token_part = parts((await c.get("/health")).text)["The Cloudflare access token"]
        assert token_part == ("RED", "expires 01 Nov 2026 (21 days)")
        clock.advance(seconds=1)  # one date a moment: the samples are kept by their time
        r = await c.post(
            "/health/access-token", data={"csrf_token": token, "expires": "2027-10-01"}
        )
        assert r.status_code == 303 and r.headers["location"] == "/health?token=set"
        token_part = parts((await c.get("/health")).text)["The Cloudflare access token"]
        assert token_part == ("GREEN", "expires 01 Oct 2027 (355 days)")
        r = await c.post("/health/watchdog/remove", data={"csrf_token": token})
        assert r.status_code == 303 and r.headers["location"] == "/health?watchdog=removed"
        page = (await c.get("/health?watchdog=removed")).text
        assert "address is removed" in page
        assert "not set up yet" in parts(page)["Outside watchdog"][1]
    async with db.connect() as conn:
        said = list(
            await conn.execute(
                select(audit_events.c.action, audit_events.c.payload)
                .where(audit_events.c.action.like("ops.watchdog%"))
                .order_by(audit_events.c.seq)
            )
        )
        kept = list(await conn.execute(select(ops_watchdog.c.last4, ops_watchdog.c.removed_at)))
    assert [(a, p) for a, p in said] == [
        ("ops.watchdog_set", {"ends_with": "5f60"}),
        ("ops.watchdog_removed", {}),
    ]
    assert len(kept) == 1 and kept[0].last4 == "5f60" and kept[0].removed_at is not None


async def test_a_viewer_reads_the_page_and_sets_nothing(
    settings: Settings, db: Database, clock: FrozenClock
) -> None:
    viewer = await make_user(db, clock, username="viewer", roles=[Role.VIEWER])
    app = create_app(settings, db=db, clock=clock)
    async with client_for(app) as c:
        token = await full_login(c, viewer, clock)
        page = (await c.get("/health")).text
        assert "Outside watchdog" in page and 'action="/health/watchdog"' not in page
        assert 'action="/health/access-token"' not in page
        for path, form in (
            ("/health/watchdog", {"address": ADDRESS}),
            ("/health/watchdog/remove", {}),
            ("/health/access-token", {"expires": "2027-10-01"}),
        ):
            r = await c.post(path, data={"csrf_token": token, **form})
            assert r.status_code == 403, (path, r.status_code)
    async with db.connect() as conn:
        assert await conn.scalar(select(func.count()).select_from(ops_watchdog)) == 0
