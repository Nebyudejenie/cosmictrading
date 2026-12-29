"""The owner's morning report (S140, their request of 2026-12-06): each robot's last 24 hours at
the top of the 05:00 UTC daily report — its trades in R and in USD, wins and losses, its balance at
its broker, what kept its entries from the market, a terminal that is silent — then the SIMULATED
100 USD Cent book. The robots on their Exness demos, as production runs them. With Qodo's review of
PR #6: an open trade's protection as checked, a trade a mandate's end or an exit on its way does
not hide, a close dated by its fill, and one part that fails never hiding the others."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
import structlog
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.audit.service import Actor
from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema_execution import fills, orders, post_trade_reviews, trade_intents
from cosmic.db.schema_gold import robot_controls
from cosmic.db.schema_trading import bridge_state, positions
from cosmic.gold import board, cent_book, hfm_demo, robot_setup
from cosmic.notify.alerts import Alert
from cosmic.ops.incidents import Category, raise_incident
from cosmic.reporting import daily, morning
from cosmic.trading import authority, mandates
from cosmic.trading.brokers import mt5_bridge
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_1, BRIDGE_EXNESS_2, OTHER_ACCOUNT
from cosmic.trading.modes import Mode
from tests.trading.test_gold_m1 import _setup
from tests.trading.test_robots_on_exness import _exness_world, _later, _start, _terminals

pytestmark = [pytest.mark.keeps_binance_paused, pytest.mark.exness_market]


async def test_the_morning_report_opens_with_each_robot_its_trades_in_r_and_what_blocks_it(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h, emus, adapters, w = await _exness_world(settings, db)
    t1 = emus[BRIDGE_EXNESS_1]
    async with _terminals(h, emus, tmp_path) as (_, silent):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        await _setup(w)
        await _later(h, emus, 1)
        assert await hfm_demo.decide(db, h.env.clock.now()) == [f"{m.id}:PROPOSED"]
        for _ in range(4):
            await h.env.svc.execution.run_cycle()
        (pos,) = t1.positions.values()
        # Exness closes it at its stop: the bid reaches it, without a gap past it
        sl = D(str(pos.sl))
        t1.move("XAUUSD", str(sl), str(sl + D("0.30")))
        await _later(h, emus, 1)
        review = None
        for _ in range(20):
            await h.env.svc.execution.run_cycle()
            await h.env.svc.reconciler.reconcile(m.account_id, trigger="test")
            async with db.connect() as conn:
                intent = (
                    await conn.execute(
                        select(trade_intents).where(
                            trade_intents.c.details["mandate_id"].astext == str(m.id)
                        )
                    )
                ).one()
                review = (
                    await conn.execute(
                        select(
                            post_trade_reviews.c.realized_pnl, post_trade_reviews.c.created_at
                        ).where(post_trade_reviews.c.intent_id == intent.id)
                    )
                ).first()
                entry = (
                    await conn.execute(
                        select(orders.c.filled_qty, orders.c.avg_fill_price).where(
                            orders.c.intent_id == intent.id, orders.c.purpose == "ENTRY"
                        )
                    )
                ).one()
            if review is not None:
                break
            await _later(h, emus, 1)
        assert review is not None and not t1.positions
        async with db.connect() as conn:
            exit_at = await conn.scalar(
                select(func.max(fills.c.filled_at))
                .join(orders, orders.c.id == fills.c.order_id)
                .where(orders.c.intent_id == intent.id, orders.c.purpose != "ENTRY")
            )
        assert exit_at is not None
        net = D(str(review.realized_pnl))
        stop = D(str(intent.management_plan["stop_loss"]["stop_price"]))
        r = (net / (entry.filled_qty * abs(entry.avg_fill_price - stop))).quantize(D("0.01"))
        assert D("-1.5") < r < D("-0.9")  # a loss at its stop: about one R, after costs
        async with db.connect() as conn:
            text = await daily.daily_report(conn, h.env.clock.now())
            first, second = await daily.daily_reports(conn, h.env.clock.now())
        # S151d: two messages, the robots' first, neither cut
        assert first.split("\n")[1] == morning.HEADING and morning.DETAILS in first
        assert not any(x.startswith("Mode ") for x in first.split("\n"))
        assert second.split("\n")[1].startswith("Mode ") and "🤖" not in second
        assert all(len(m_) <= daily.LIMIT and daily.CUT not in m_ for m_ in (first, second))
        shown = [x.split(" · ")[0] for x in first.split("\n") if x.startswith("🤖 Robot ")]
        assert shown == ["🤖 Robot A", "🤖 Robot B", "🤖 Robot C", "🤖 Robot D"]
        assert "🤖 Robot C · Exness demo · WAITING: terminal 4" in first
        assert "🤖 Robot D · Exness demo · WAITING: terminal 5" in first
        lines = text.split("\n")
        assert lines[1] == morning.HEADING  # first, under the report's own heading
        b = lines.index("🤖 Robot B · Exness demo · RUNNING")
        balance = D(str(t1.balance)).quantize(D("0.01"))
        assert lines[b + 1].startswith(f"  Balance {balance} USD at Exness · since START -")
        assert lines[b + 2] == (
            f"  Closed 1 trade(s): 0 won, 1 lost · {r:+.2f} R · net {net:+,.2f} USD"
        )
        # each trade one by one, after both robots and the Cent book, at its exit's fill
        d = lines.index(morning.DETAILS)
        assert lines[d + 1 : d + 3] == [
            "  Robot B:",
            f"   • {exit_at:%H:%M} BUY {r:+.2f} R ({net:+,.2f} USD)",
        ]
        assert f"  Record since START: 1 trade(s) · won 0 · lost 1 · net {net:+,.2f} USD" in text
        # S141: the governor in SHADOW, after its record (one loss, a small fall: full size)
        record = next(i for i, x in enumerate(lines) if x.startswith("  Record since START"))
        assert lines[record + 1] == (
            "  Governor v3 (SHADOW, not acting yet): its next trade at full size"
        )
        assert "  Entries: 1 tried, 1 filled" in lines
        assert not any(x.startswith("  BLOCKED") for x in lines)  # both terminals report
        assert not any(x.startswith("  Open:") for x in lines)
        # Robot A has not started: its setup stage, and nothing else about it
        assert any(x.startswith("🤖 Robot A · Exness demo · CHECKING") for x in lines)
        # the SIMULATED Cent book after them
        cent = lines.index(
            "Your 100 USD real account, SIMULATED (Robots A's and B's demo trades on a 100 USD Cent book):"
        )
        assert b < cent < d and "(SIMULATED 100 USD Cent book)" in lines[cent + 1]
        # reported once: a later report's window no longer holds it
        async with db.connect() as conn:
            later = h.env.clock.now() + morning.DAY + morning.DAY
            assert await morning.closed_trades(conn, m.account_id, later - morning.DAY) == []
        mode = next(i for i, x in enumerate(lines) if x.startswith("Mode "))
        assert mode > cent  # the health lines after the robots
        # terminal 1 falls silent: said, as the thing that blocks Robot B
        silent.add(BRIDGE_EXNESS_1)
        await asyncio.sleep(0.1)  # its loops see it
        h.env.clock.advance(seconds=180)
        async with db.connect() as conn:
            robot_b, _ = await morning.robot(conn, h.env.clock.now(), robot_setup.ROBOT_B)
        assert robot_b[1] == (  # under its name, before anything else
            "  BLOCKED: terminal 1 has not reported for 3 min: it opens nothing until its "
            "terminal reports"
        )
        assert robot_b[2].startswith(f"  Balance {balance} USD at Exness (last reported 3 min ago)")
        # Losses in a row never stop it (the owner's decision of 2026-12-14): its old pause set to
        # one loss stops nothing.
        async with db.transaction() as conn:
            await conn.execute(
                update(robot_controls)
                .where(robot_controls.c.mandate_id == m.id)
                .values(pause_after_losses=1)
            )
        async with db.connect() as conn:
            robot_b, _ = await morning.robot(conn, h.env.clock.now(), robot_setup.ROBOT_B)
        assert robot_b[0] == "🤖 Robot B · Exness demo · RUNNING"
        # its day's stop needs no price: said though its terminal is silent (S140, Qodo's second
        # review of PR #6: it fell back to "RUNNING"); since 2026-12-14 only its daily loss limit
        # stops its day: here set just under today's loss
        monkeypatch.setitem(mandates.RULE_DAILY_LOSS_LIMIT, mandates.GOLD_M1, D("0.01"))
        async with db.connect() as conn:
            robot_b, _ = await morning.robot(conn, h.env.clock.now(), robot_setup.ROBOT_B)
            card = await board.robot_b_setup(conn, h.env.clock.now())
        assert robot_b[0].startswith(
            "🤖 Robot B · Exness demo · RUNNING, stopped for today: today's net realized result "
        )
        assert "reached the daily loss limit of 0.01" in robot_b[0]
        # its card on My Gold Auto-Trader says so too (S141a), not only that it runs
        assert card is not None and card.stage == "RUNNING" and card.stopped is None
        assert card.text.startswith("stopped for today: today's net realized result ")
        assert robot_b[1].startswith("  BLOCKED: terminal 1 has not reported for 3 min")
        # terminal 1 reports another account (terminal 2's login): never its figures, never
        # ready (S140, Qodo's second review of PR #6)
        async with db.transaction() as conn:
            other = await conn.scalar(
                select(bridge_state.c.snapshot).where(bridge_state.c.bridge == BRIDGE_EXNESS_2)
            )
            snap = await conn.scalar(
                select(bridge_state.c.snapshot).where(bridge_state.c.bridge == BRIDGE_EXNESS_1)
            )
            assert other["account"]["fingerprint"] != snap["account"]["fingerprint"]
            wrong = {
                **snap,
                "account": {
                    **snap["account"],
                    "fingerprint": other["account"]["fingerprint"],
                    "balance": 12345.67,
                    "equity": 12345.67,
                },
            }
            await conn.execute(
                update(bridge_state)
                .where(bridge_state.c.bridge == BRIDGE_EXNESS_1)
                .values(snapshot=wrong, received_at=h.env.clock.now())
            )
        async with db.connect() as conn:
            robot_b, _ = await morning.robot(conn, h.env.clock.now(), robot_setup.ROBOT_B)
        assert robot_b[1] == (
            f"  BLOCKED: terminal 1 reports another account than this robot's ({OTHER_ACCOUNT}): "
            "it opens nothing, and its figures are not shown"
        )
        assert robot_b[2].startswith(
            "  Balance: not shown (terminal 1 reports another account) · since START -"
        )
        said = "\n".join(robot_b)
        assert "12,345.67" not in said and "12345.67" not in said
        # its own demo with no currency yet: MT5 is reconnecting, not another account (S141a)
        async with db.transaction() as conn:
            loading = {**snap, "account": {**snap["account"], "currency": "", "balance": 12345.67}}
            await conn.execute(
                update(bridge_state)
                .where(bridge_state.c.bridge == BRIDGE_EXNESS_1)
                .values(snapshot=loading, received_at=h.env.clock.now())
            )
        async with db.connect() as conn:
            robot_b, _ = await morning.robot(conn, h.env.clock.now(), robot_setup.ROBOT_B)
        assert robot_b[1] == (
            "  BLOCKED: terminal 1: MT5 is reconnecting and has not loaded the account yet: it "
            "opens nothing until then, and its figures are not shown"
        )
        assert robot_b[2].startswith("  Balance: not shown (terminal 1 is reconnecting) · since")
        said = "\n".join(robot_b)
        assert "another account" not in said and "12345.67" not in said
        # silent since then: said as silent, never as a reconnect still going on
        async with db.transaction() as conn:
            await conn.execute(
                update(bridge_state)
                .where(bridge_state.c.bridge == BRIDGE_EXNESS_1)
                .values(received_at=h.env.clock.now() - timedelta(hours=3))
            )
        async with db.connect() as conn:
            robot_b, _ = await morning.robot(conn, h.env.clock.now(), robot_setup.ROBOT_B)
        assert robot_b[1] == (
            "  WARNING: terminal 1's last report was not complete (MT5 was reconnecting then): its "
            "figures are not shown"
        )
        assert robot_b[2].startswith("  BLOCKED: terminal 1 has not reported for 3 h")
        assert "not shown (terminal 1's last report was not complete)" in robot_b[3]
        said = "\n".join(robot_b)
        assert "is reconnecting" not in said and "another account" not in said
        assert "12345.67" not in said
        async with db.transaction() as conn:  # the other account's report again, for what follows
            await conn.execute(
                update(bridge_state)
                .where(bridge_state.c.bridge == BRIDGE_EXNESS_1)
                .values(snapshot=wrong, received_at=h.env.clock.now())
            )
        # the login its account was opened on is not on record: its terminal's report cannot be
        # checked, so nothing of it is shown (S140, Qodo's third review of PR #6)

        async def not_on_record(conn: AsyncConnection, adapter: str = "") -> None:
            return None

        monkeypatch.setattr(mt5_bridge, "opened_on", not_on_record)
        async with db.connect() as conn:
            robot_b, _ = await morning.robot(conn, h.env.clock.now(), robot_setup.ROBOT_B)
        assert robot_b[1] == (
            "  WARNING: terminal 1's login cannot be verified (the login its account was opened "
            "on is not on record): its figures are not shown, and its trades' protection is not "
            "checked"
        )
        assert robot_b[2].startswith(
            "  Balance: not shown (terminal 1's login cannot be verified) · since START -"
        )
        said = "\n".join(robot_b)
        assert "12,345.67" not in said and "12345.67" not in said
        # an unverifiable login hides the report's figures, never its terminal's outage (S140a,
        # Qodo's fourth review of PR #6): silent for 3 minutes, both are said
        h.env.clock.advance(seconds=180)
        async with db.connect() as conn:
            robot_b, _ = await morning.robot(conn, h.env.clock.now(), robot_setup.ROBOT_B)
        assert robot_b[1].startswith("  WARNING: terminal 1's login cannot be verified")
        assert robot_b[2] == (
            "  BLOCKED: terminal 1 has not reported for 3 min: it opens nothing until its "
            "terminal reports"
        )
        assert robot_b[3].startswith("  Balance: not shown (terminal 1's login cannot be verified)")
        # reporting again, but off its broker: said too
        async with db.transaction() as conn:
            await conn.execute(
                update(bridge_state)
                .where(bridge_state.c.bridge == BRIDGE_EXNESS_1)
                .values(
                    snapshot={**wrong, "terminal": {**wrong["terminal"], "connected": False}},
                    received_at=h.env.clock.now(),
                )
            )
        async with db.connect() as conn:
            robot_b, _ = await morning.robot(conn, h.env.clock.now(), robot_setup.ROBOT_B)
        assert robot_b[1].startswith("  WARNING: terminal 1's login cannot be verified")
        assert robot_b[2] == (
            "  BLOCKED: terminal 1: MT5 has lost its link to the broker: it opens nothing until "
            "then"
        )
        assert robot_b[3].startswith("  Balance: not shown (terminal 1's login cannot be verified)")
        said = "\n".join(robot_b)
        assert "12,345.67" not in said and "12345.67" not in said and "check OK" not in said


async def test_an_open_trade_is_shown_with_its_protection_as_checked_whatever_its_mandate(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    h, emus, adapters, w = await _exness_world(settings, db)
    t1 = emus[BRIDGE_EXNESS_1]
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        await _setup(w)
        await _later(h, emus, 1)
        assert await hfm_demo.decide(db, h.env.clock.now()) == [f"{m.id}:PROPOSED"]
        for _ in range(6):
            await h.env.svc.execution.run_cycle()
        assert len(t1.positions) == 1  # filled at Exness, its stop and target with it

        async def robot_b() -> list[str]:
            async with db.connect() as conn:
                lines, _ = await morning.robot(conn, h.env.clock.now(), robot_setup.ROBOT_B)
            return lines

        async with db.connect() as conn:
            intent = (
                await conn.execute(
                    select(trade_intents).where(
                        trade_intents.c.details["mandate_id"].astext == str(m.id)
                    )
                )
            ).one()
        ok = "  Open: BUY 1 oz, its stop and target with Exness (protection check OK)"
        lines = await robot_b()
        assert ok in lines
        assert not any(x.startswith(("  WARNING", "  BLOCKED")) for x in lines)  # a demo mode
        # Exness's own record of this trade loses its stop, no incident yet: the account's one
        # position state still says ACTIVE, and never vouches for it (S140, Qodo's second review)
        (pos,) = t1.positions.values()
        kept, pos.sl = pos.sl, D(0)
        await _later(h, emus, 1)
        async with db.connect() as conn:
            state = await conn.scalar(
                select(positions.c.protection_state).where(positions.c.account_id == m.account_id)
            )
        assert state == "ACTIVE"
        lines = await robot_b()
        assert lines[1] == (
            "  WARNING: its open BUY of 1 oz: its stop and target not confirmed: the broker's "
            "record shows another stop-loss, or none"
        )
        assert "  Open: BUY 1 oz, see the warning above" in lines
        pos.sl = kept
        await _later(h, emus, 1)
        assert ok in await robot_b()
        # MT5 loses its link to Exness, its bridge still reporting: its cached positions confirm
        # nothing, and that is what blocks it (S140, Qodo's third review of PR #6)
        t1.linked = False
        await _later(h, emus, 1)
        lines = await robot_b()
        assert lines[1] == (
            "  BLOCKED: terminal 1: MT5 has lost its link to the broker: it opens nothing until "
            "then"
        )
        assert lines[2] == (
            "  WARNING: its open BUY of 1 oz: its stop and target not confirmed: its terminal has "
            "lost its link to the broker"
        )
        assert "  Open: BUY 1 oz, see the warning above" in lines
        assert not any("protection check OK" in x for x in lines)
        (money,) = [x for x in lines if x.startswith("  Balance")]
        assert "(last known: its terminal has lost its link to the broker)" in money
        t1.linked = True
        await _later(h, emus, 1)
        assert ok in await robot_b()
        # the execution's protection step finds the stop-loss not held: said first, never "OK"
        async with db.transaction() as conn:
            await raise_incident(
                conn,
                dedup_key=f"trading.protection_degraded:{intent.id}",
                category=Category.TRADING,
                alert=Alert(
                    title="test: protective order failed",
                    severity="CRITICAL",
                    what_happened="The stop was refused.",
                    verified="The position is NOT protected by an active stop.",
                    uncertain="-",
                    risk_now="-",
                    action_taken="-",
                    owner_action="-",
                ),
                now=h.env.clock.now(),
                telegram=False,
            )
        lines = await robot_b()
        assert lines[1] == "  WARNING: its open BUY of 1 oz: Exness does NOT hold its stop-loss"
        assert "  Open: BUY 1 oz, see the warning above" in lines
        assert not any("protection check OK" in x for x in lines)
        # protection only: said as what blocks it, its open trade still shown (S140, Qodo)
        async with db.transaction() as conn:
            await authority.system_restrict(
                conn,
                target=Mode.PROTECTION_ONLY,
                reason="test",
                now=h.env.clock.now(),
                actor=Actor.system("test"),
            )
        lines = await robot_b()
        assert lines[1] == (
            "  BLOCKED by the trading mode: PROTECTION_ONLY: new exposure is blocked"
        )
        assert lines[2] == "  WARNING: its open BUY of 1 oz: Exness does NOT hold its stop-loss"
        assert "  Open: BUY 1 oz, see the warning above" in lines
        # its mandate ends while the trade is open: the robot is not running, the trade is shown
        async with db.transaction() as conn:
            assert await mandates.end(
                conn,
                mandate_id=m.id,
                status="STOPPED",
                by=Actor.system("test"),
                reason="test",
                now=h.env.clock.now(),
                quiet=True,
            )
        lines = await robot_b()
        assert lines[0].startswith("🤖 Robot B · Exness demo · NOT RUNNING")
        assert "  Open: BUY 1 oz, see the warning above" in lines

        # an exit for all of it on its way, not filled yet: still open, and said
        async def nothing_free(conn: AsyncConnection, intent_id: Any, **_: Any) -> D:
            return D(0)

        monkeypatch.setattr(morning, "entry_available", nothing_free)
        lines = await robot_b()
        assert "  Open: BUY 1 oz, see the warning above; an exit of 1 oz on its way" in lines


async def test_one_part_that_fails_never_hides_the_others_or_the_rest_of_the_report(
    settings: Settings, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    h, _emus, _adapters, _w = await _exness_world(settings, db)
    real_robot = morning.robot

    async def robot_a_fails(
        conn: AsyncConnection, now: Any, spec: robot_setup.Spec
    ) -> tuple[list[str], list[str]]:
        if spec.name == robot_setup.ROBOT_A.name:
            await conn.execute(text("SELECT 1/0"))  # a failed statement on the report's connection
        return await real_robot(conn, now, spec)

    monkeypatch.setattr(morning, "robot", robot_a_fails)
    with structlog.testing.capture_logs() as logs:
        async with db.connect() as conn:
            lines = (await daily.daily_report(conn, h.env.clock.now())).split("\n")
    assert "🤖 Robot A: not available this time (ask /robots)" in lines
    assert any(x.startswith("🤖 Robot B · Exness demo") for x in lines)
    assert morning.CENT in lines and any(x.startswith("Mode ") for x in lines)
    failed = [e for e in logs if e["event"] == "morning_robot_failed"]
    assert failed and failed[0]["exc_info"] and failed[0]["robot"] == "Robot A"
    monkeypatch.setattr(morning, "robot", real_robot)

    async def book_fails(conn: AsyncConnection, now: Any) -> list[cent_book.Book]:
        await conn.execute(text("SELECT 1/0"))
        return []

    monkeypatch.setattr(cent_book, "books", book_fails)
    async with db.connect() as conn:
        lines = (await daily.daily_report(conn, h.env.clock.now())).split("\n")
    assert sum(x.startswith("🤖 Robot ") for x in lines) == 4  # every robot still there
    assert (
        "Your 100 USD real account, SIMULATED (Robots A's and B's demo trades on a 100 USD Cent book): "
        "not available this time (see the portal)"
    ) in lines
    assert any(x.startswith("Mode ") for x in lines)


async def test_the_report_still_goes_out_when_the_robots_section_cannot_be_built(
    settings: Settings, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    h, _emus, _adapters, _w = await _exness_world(settings, db)

    async def broken(conn: AsyncConnection, now: object) -> list[str]:
        await conn.execute(text("SELECT 1/0"))  # Postgres aborts the transaction: the savepoint
        raise AssertionError("not reached")

    monkeypatch.setattr(morning, "morning_lines", broken)
    with structlog.testing.capture_logs() as logs:
        async with db.connect() as conn:
            report = await daily.daily_report(conn, h.env.clock.now())
    assert report.split("\n")[1] == "Your robots: not available this time (ask /robots)"
    assert any(x.startswith("Mode ") for x in report.split("\n"))  # the rest still goes out
    (failed,) = [e for e in logs if e["event"] == "morning_failed"]
    assert failed["exc_info"] is True and failed["log_level"] == "error"  # its traceback kept
