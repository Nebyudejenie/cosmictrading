"""CE-1, the owner's request of 2026-12-25: what Robots A, C and D hold at once, on the dashboard
and in the bot's /status. Each figure is worked out from the robots' own emulated terminals."""

from __future__ import annotations

import re
from datetime import timedelta
from decimal import Decimal as D
from html import unescape
from typing import Any

import pytest
from sqlalchemy import text

from cosmic.core.config import Settings
from cosmic.notify.telegram.robots import num
from cosmic.notify.telegram.screens.common import clock, signed
from cosmic.reporting import combined, morning
from cosmic.web.app import create_app
from cosmic.web.filters import fmt_signed
from tests.e2e.test_accessibility import audit
from tests.helpers import client_for, full_login
from tests.telegram_screens import said
from tests.trading.test_robots_c_d_step import TERMINAL, Four
from tests.trading.test_robots_c_d_step import four as four
from tests.trading.test_telegram_see import _opened, _reviewed, _wait

pytestmark = [
    pytest.mark.keeps_binance_paused,
    pytest.mark.exness_market,
    pytest.mark.hfm_dormant,
]
QUARTER = timedelta(minutes=15)


async def _read(f: Four) -> combined.Together | None:
    async with f.db.connect() as conn:
        return await combined.read(conn, f.h.env.clock.now())


def _block(told: str) -> list[str]:
    """The bot's lines about them, from its mark to the empty line after it."""
    return told.split("⚖️ ")[1].split("\n\n")[0].split("\n") if "⚖️" in told else []


async def _page(f: Four, settings: Settings) -> str:
    """The dashboard's section about them, in words."""
    server = f.h.env.clock
    before = server.now()
    app = create_app(settings, db=f.db, clock=server)
    async with client_for(app) as c:
        await full_login(c, f.h.env.owner, server)
        r = await c.get("/")
    for e in f.emus.values():  # signing in again waits for the next code: the terminals too
        e.now_ms += int((server.now() - before).total_seconds() * 1000)
    assert r.status_code == 200 and not audit(r.text)
    found = re.search(
        r'<section class="hero" aria-labelledby="together-h">(.*?)</section>', r.text, re.S
    )
    assert found is not None
    return " ".join(re.sub(r"<[^>]+>", " ", unescape(found[1])).split())


async def test_what_robots_a_c_and_d_hold_at_once(
    four: Any, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = await four("ABCD")
    assert await _read(f) is None
    assert "No two of them hold gold now." in await _page(f, settings)
    assert not _block(await said(f.db, f.h.env.clock, settings, "status"))

    # one signal, three trades, each as its own terminal has it
    held = await _opened(f, "A", "C", "D")
    f.emus[TERMINAL["A"]].by_hand("BUY", "0.07", sl="4050.00")  # the owner's own: never counted
    await _wait(f, 2)
    now = f.h.env.clock.now()
    signal = now.replace(minute=now.minute // 15 * 15, second=0, microsecond=0)
    bid = f.emus[TERMINAL["A"]].book["XAUUSD"][0]
    t = await _read(f)
    assert t is not None and t.same and t.names == "Robots A, C and D"
    assert [p.robot[-1] for p in t.parts] == ["A", "C", "D"]
    lost = {}
    for p in t.parts:
        key, pos = p.robot[-1], held[p.robot[-1]]
        ounces = pos.volume * 100
        lost[key] = (pos.sl - pos.price_open) * ounces
        assert (p.signal, p.trade.side, p.trade.ounces) == (signal, "BUY", ounces)
        assert (p.at_stop, p.at_target) == (lost[key], (pos.tp - pos.price_open) * ounces)
        assert p.trade.floating == (bid - pos.price_open) * ounces
        assert p.balance == f.emus[TERMINAL[key]].balance
        most = {"A": D("0.5"), "C": D(2), "D": D(10)}[key]  # what each may risk a trade
        assert p.share is not None and -most <= p.share < -most / 2, (key, p.share)
    ounces = sum((p.volume * 100 for p in held.values()), D(0))
    assert t.sides == {"BUY": ounces} and t.worth == ounces * bid
    assert t.at_stop == sum(lost.values()) < 0

    # the bot says it in the owner's time, once; the page in UTC, with the same figures
    each = ", ".join(f"{k} {signed(v)}" for k, v in lost.items())
    assert _block(await said(f.db, f.h.env.clock, settings, "status")) == [
        f"Robots A, C and D hold the same signal, the BUY of {clock(signal, now)}: "
        f"{num(ounces)} oz BUY together",
        f"   If every stop is hit: {signed(t.at_stop)} USD ({each})",
        f"   Together now: {signed(t.now or D(0))} USD",
    ]
    page = await _page(f, settings)
    assert f"hold the same signal, the BUY of {signal:%d %b %H:%M} UTC. One move of gold" in page
    for figure in (t.at_stop, t.at_target, t.now, *lost.values()):
        assert fmt_signed(figure) in page, figure
    assert "7 oz" not in page and "Robot B is not counted" in page

    # Robot C's stop is hit at its terminal: two of them are left, still on that signal
    emu, stop = f.emus[TERMINAL["C"]], held["C"].sl
    emu.move("XAUUSD", f"{stop - 1}", f"{stop - D('0.7')}")
    for e in f.emus.values():
        e.now_ms = emu.now_ms
    await _wait(f, 5)
    await _reviewed(f, 1)
    t = await _read(f)
    assert t is not None and t.same and t.names == "Robots A and D"
    assert t.at_stop == lost["A"] + lost["D"]

    # it takes the next signal while the others still hold the first: said as different signals
    emu.move("XAUUSD", *(f"{x}" for x in f.emus[TERMINAL["A"]].book["XAUUSD"]))
    for e in f.emus.values():
        e.now_ms = emu.now_ms
    await f.quarter()
    await f.tick("C")
    await f.booked()
    await _wait(f, 2)
    assert [i.status for i in await f.intents("C")] == ["EXECUTED"] * 2
    t = await _read(f)
    assert t is not None and not t.same
    times = {p.robot[-1]: p.signal for p in t.parts}
    assert times["A"] == times["D"] == signal and times["C"] is not None and times["C"] > signal
    first = _block(await said(f.db, f.h.env.clock, settings, "status"))[0]
    now = f.h.env.clock.now()
    assert first.startswith(
        f"Robots A, C and D hold gold at once, from different signals (A the BUY of "
        f"{clock(signal, now)}, C the BUY of {clock(times['C'], now)}, D the BUY of "
    )
    assert "A move against one is a move against all of them." in await _page(f, settings)

    # one that cannot be read is never left out in silence
    real, own = morning.terminal, f.runs["C"].account_id

    async def broken(conn: Any, account: Any) -> Any:
        if account.id == own:
            await conn.execute(text("SELECT 1/0"))
        return await real(conn, account)

    with monkeypatch.context() as patch:
        patch.setattr(morning, "terminal", broken)
        lines = _block(await said(f.db, f.h.env.clock, settings, "status"))
        assert lines[0].startswith("Robots A and D hold the same signal")
        assert lines[-1] == "   Not counted, as it could not be read now: Robot C"
        assert "could not be read just now" in await _page(f, settings)
