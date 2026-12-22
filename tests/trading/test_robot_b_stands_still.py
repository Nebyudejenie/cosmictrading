"""S141e: a robot whose money is too small for its smallest trade says so. On 2026-12-18 at 12:25
UTC Robot B's 65.29 USD fell under what its own size rule needs (66.67: one ounce loses 2.00 USD at
its stop, and it may be at most 3 % of its money). It refused every setup from then on, with nothing
open to change its money, and no line said more than "the robot's own size". Since S141l (2026-12-21)
a demo allows its smallest trade up to 5 % of its money: one ounce at 2.00 USD needs 40.00."""

from __future__ import annotations

from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from cosmic.core.config import Settings
from cosmic.core.errors import ConflictError
from cosmic.db.engine import Database
from cosmic.db.schema import notifications
from cosmic.gold import board, hfm_demo, robot_setup
from cosmic.reporting import morning, system_health
from cosmic.trading.accounts import get_account
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_1
from cosmic.web.app import create_app
from tests.helpers import client_for, full_login, principal_for
from tests.trading.test_robot_b_cap import _decide
from tests.trading.test_robots_on_exness import Hfm, _exness_world, _start, _terminals

pytestmark = [pytest.mark.keeps_binance_paused, pytest.mark.exness_market]

SAYS = (
    "it has 39.99 USD and needs 40.00: its smallest trade would lose 2.00 USD at its stop, more "
    "than the 5 % of its money that its own size rule allows. It opens nothing until then"
)
# what each START of Robot B says of its smallest trade (the review of S141k, START-1)
NEEDS = (
    "Its smallest trade, 1 ounce, loses about 2.00 USD at its stop now, and its own size rule "
    "allows that only on at least 40.00 USD (5 % of its money at most)"
)


async def _page(h: Hfm, settings: Settings, db: Database) -> str:
    app = create_app(settings, db=db, clock=h.env.clock)
    async with client_for(app) as c:
        await full_login(c, h.env.owner, h.env.clock)
        return " ".join((await c.get("/gold/sim")).text.split())


async def _started(db: Database) -> str:
    async with db.connect() as conn:
        (said,) = [
            str(p["text"])
            for p in await conn.scalars(
                select(notifications.c.payload).where(notifications.c.channel == "PORTAL")
            )
            if "ROBOT B STARTED" in str((p or {}).get("text"))
        ]
    return said


@pytest.mark.parametrize(("money", "still"), [("39.99", SAYS), ("40.00", None)])
async def test_robot_b_says_when_its_money_is_too_small_for_its_smallest_trade(
    settings: Settings, db: Database, tmp_path: Path, money: str, still: str | None
) -> None:
    """One cent under what its smallest trade needs: no trade, and the owner is told once a day by
    a message, and by the morning report, System health and its card. At that cent: it trades, and
    none of them says it. The question and the decision read the same rule."""
    h, emus, adapters, w = await _exness_world(settings, db)
    emus[BRIDGE_EXNESS_1].balance = D(money)
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        decided = [await _decide(h, w, emus)]
        now = h.env.clock.now()
        async with db.connect() as conn:
            account = await get_account(conn, account_id=m.account_id)
            if still is not None:
                assert await hfm_demo.stands_still(conn, m, account, now) == still
            lines, _ = await morning.robot(conn, now, robot_setup.ROBOT_B)
            parts = {p.name: p for p in await system_health.parts(conn, settings, now)}
            rb = await board.robot_b_setup(conn, now)
        # its page knows what its smallest trade needs, and its money (at most 100 USD)
        assert rb is not None and rb.smallest is not None and rb.smallest.needs == D("40.00")
        assert rb.money == D(money) and rb.stands_still is (still is not None)
        # the STARTED message gives the run it was granted, of its money (PAGE-3): 10 % and 60 %
        per_trade, total = (D("4.00"), D("24.00")) if money == "40.00" else (D("3.99"), D("23.99"))
        assert (m.capital, m.max_loss_per_trade, m.total_limit) == (D(money), per_trade, total)
        assert (
            f": {m.capital:.2f} USD, 10 % of its balance a trade, BUY or SELL at its signal, at "
            f"most {m.max_loss_per_trade:.2f} USD at risk a trade, 30.00 a day, a stop after "
            f"{m.total_limit:.2f} USD lost." in await _started(db)
        )
        app = create_app(settings, db=db, clock=h.env.clock)
        async with client_for(app) as c:
            await full_login(c, h.env.owner, h.env.clock)
            home = (await c.get("/")).text
        if still is not None:
            decided.append(await _decide(h, w, emus))  # a second setup, the same day
        async with db.connect() as conn:
            told = [
                str(p["text"])
                for p in await conn.scalars(
                    select(notifications.c.payload).where(notifications.c.channel == "PORTAL")
                )
                if "stands still" in str((p or {}).get("text"))
            ]
    part = parts[robot_setup.ROBOT_B.name]
    if still is None:
        assert decided == [[f"{m.id}:PROPOSED"]] and not told
        assert not any("smallest trade" in line for line in lines)
        assert part.ok and "stands still" not in home
        return
    for (said,) in decided:
        assert said.startswith(f"{m.id}:WAIT (WAIT — the robot's own size: ")
        assert "the smallest trade would risk 5.00 %, over 5.00 %" in said
    assert told == [f"⚠️ Robot B (Exness demo 1) stands still: {still}."]
    assert f"  BLOCKED: {still}" in lines
    assert not part.ok and part.detail == f"stands still: {still}"
    assert f"<strong>Robot B stands still:</strong> {still}." in home


async def test_an_unreadable_risk_policy_is_said_and_the_pages_still_show(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review: with its risk policy unreadable, the card, the morning report and System
    health failed. Its decision reads the same policy and opens nothing; now they say why."""
    h, emus, adapters, _ = await _exness_world(settings, db)
    emus[BRIDGE_EXNESS_1].balance = D("39.99")
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)

        async def unreadable(conn: Any) -> Any:
            raise ConflictError("the active risk policy failed its integrity check")

        monkeypatch.setattr(hfm_demo, "active_policy", unreadable)
        now = h.env.clock.now()
        async with db.connect() as conn:
            account = await get_account(conn, account_id=m.account_id)
            assert await hfm_demo.stands_still(conn, m, account, now) == hfm_demo.UNREADABLE
            lines, _ = await morning.robot(conn, now, robot_setup.ROBOT_B)
            parts = {p.name: p for p in await system_health.parts(conn, settings, now)}
    assert f"  BLOCKED: {hfm_demo.UNREADABLE}" in lines
    part = parts[robot_setup.ROBOT_B.name]
    assert not part.ok and part.detail == f"stands still: {hfm_demo.UNREADABLE}"
    assert "Prices and robots" not in parts  # its group was read, not replaced by an error


async def test_its_start_says_what_its_smallest_trade_needs_and_its_run_s_own_amounts(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """The review of S141k: since S141k a START below 50 USD is granted, yet below what its smallest
    trade needs (66.67 USD then, 40.00 since S141l's 5 %) such a run opens nothing (START-1); and START WHEN READY was worded, and its
    STARTED message sent, for 100 USD (PAGE-3). Now its START says what its smallest trade needs and
    that it would stand still, the approval says its terms in %, and STARTED gives the run's own
    amounts. No rule changes: the run is granted and fails closed as before."""
    h, emus, adapters, _ = await _exness_world(settings, db)
    emus[BRIDGE_EXNESS_1].balance = D("35")
    spec, adapter = robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1]
    async with _terminals(h, emus, tmp_path):
        done = await robot_setup.tick(h.env.db, h.env.clock, settings, adapter, spec)
        assert done == "account opened"  # no approval yet: it waits for the owner's START
        page = await _page(h, settings, db)
        assert (
            f"learning mode: every setup by itself. {NEEDS}: it has 35.00, so it would start but "
            "open nothing until its money reaches that. Its demo's own limits" in page
        )
        p = principal_for(h.env.owner, h.env.clock)
        async with db.transaction() as conn:
            now = h.env.clock.now()
            await hfm_demo.own_limits(
                conn, principal=p, alias=spec.alias, now=now, settings=settings
            )
            await robot_setup.arm(conn, principal=p, now=now, spec=spec)
        page = await _page(h, settings, db)
        assert (
            "with 10 % of its balance a trade, at most 30 USD lost a day and a stop after 60 % of "
            "its money lost, of its balance then, at most 100 USD (on 100 USD: at most 10.00 at the "
            "stop a trade, a stop after 60.00 lost)" in page
        )
        assert f"with its run's own amounts. {NEEDS}: it has 35.00, so it would start" in page
        assert await robot_setup.tick(h.env.db, h.env.clock, settings, adapter, spec) == "started"
        async with db.connect() as conn:
            (m,) = await robot_setup.running(conn, h.env.clock.now(), spec)
    assert (m.capital, m.max_loss_per_trade, m.total_limit) == (D(35), D("3.50"), D("21.00"))
    assert (
        ": 35.00 USD, 10 % of its balance a trade, BUY or SELL at its signal, at most 3.50 USD at "
        "risk a trade, 30.00 a day, a stop after 21.00 USD lost." in await _started(db)
    )
