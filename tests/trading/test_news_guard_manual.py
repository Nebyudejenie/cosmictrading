"""S141d, the owner's news guard on their own trades by hand from the dashboard (their Exness demo):
inside a window the trade is refused by the risk check, with the window's words."""

from __future__ import annotations

import html
from datetime import timedelta
from pathlib import Path

import pytest

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.trading import exness_demo_trade, news
from cosmic.web.app import create_app
from tests.helpers import client_for, csrf_from, full_login
from tests.trading.test_exness_demo import _demo_bridge, _services, _set_up
from tests.trading.test_exness_demo import _intents as _demo_intents


async def test_a_trade_by_hand_from_the_dashboard_is_refused_in_a_window(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner's own Exness demo, traded from the dashboard: inside a window the trade is
    proposed and refused by the risk check, with the window's words; nothing reaches Exness."""
    h, emu, adapter, _svc = await _services(settings, db)
    async with _demo_bridge(h, emu, tmp_path):
        await _set_up(h, emu, adapter, settings, db)
        release = news.release(news.CPI, h.env.clock.now() + timedelta(minutes=3))
        monkeypatch.setattr(news, "RELEASES", (release,))
        app = create_app(settings, db=db, clock=h.env.clock)
        sent = len(emu.sent)
        async with client_for(app) as c:
            await full_login(c, h.env.owner, h.env.clock)
            page = (await c.get("/manual/demo")).text
            r = await c.post(
                "/manual/demo/trade", data={"csrf_token": csrf_from(page), "side": "SELL"}
            )
            assert r.status_code == 303, r.text
        (entry,) = await _demo_intents(db)
        assert entry.status != "PROPOSED"
        assert f"inside a news window: {release.words}" in (entry.status_reason or "")
        assert len(emu.sent) == sent  # nothing reached Exness


@pytest.mark.parametrize(
    ("hours", "release_in", "refused"),
    [("4", 150, True), ("1", 90, True), ("1", 136, False)],
    ids=["through-the-window", "ends-too-close-to-cancel", "ends-in-time"],
)
async def test_a_pending_order_that_could_open_in_a_window_is_refused(
    settings: Settings,
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hours: str,
    release_in: int,
    refused: bool,
) -> None:
    """A pending order waits at Exness and can fill at any moment of its life, and Exness does not
    know its end: the server cancels it then, which can come late (Qodo's review of PR #13). So one
    whose life, or the hour after it, meets a window is refused before anything is proposed, with
    the window's words; one that ends an hour before the window is proposed as before."""
    h, emu, adapter, _svc = await _services(settings, db)
    async with _demo_bridge(h, emu, tmp_path):
        await _set_up(h, emu, adapter, settings, db)
        release = news.release(news.JOBS, h.env.clock.now() + timedelta(minutes=release_in))
        monkeypatch.setattr(news, "RELEASES", (release,))
        app = create_app(settings, db=db, clock=h.env.clock)
        sent = len(emu.sent)
        async with client_for(app) as c:
            await full_login(c, h.env.owner, h.env.clock)
            page = (await c.get("/manual/demo")).text
            r = await c.post(
                "/manual/demo/pending",
                data={
                    "csrf_token": csrf_from(page),
                    "side": "BUY",
                    "level": "4105",
                    "hours": hours,
                },
            )
        if refused:
            assert r.status_code == 422, r.text
            said = html.unescape(r.text)
            assert f"it could open in a news window ({release.words})" in said
            assert "it must end at least an hour before one" in said
            assert await _demo_intents(db) == []
        else:
            assert r.status_code == 303 and r.headers["location"].startswith("/approvals/")
            (entry,) = await _demo_intents(db)
            assert entry.status == "PROPOSED" and entry.time_in_force == "GTD"
            assert entry.intent_expires_at + exness_demo_trade.CANCEL_ROOM < release.start
        assert len(emu.sent) == sent  # nothing reached Exness
