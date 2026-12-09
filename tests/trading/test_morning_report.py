"""The owner's morning report (S140, their request of 2026-12-06): each robot's last 24 hours at
the top of the 05:00 UTC daily report — its trades in R and in USD, wins and losses, its balance at
its broker, what kept its entries from the market, a terminal that is silent — then the SIMULATED
100 USD Cent book. The robots on their Exness demos, as production runs them."""

from __future__ import annotations

import asyncio
from decimal import Decimal as D
from pathlib import Path

import pytest
from sqlalchemy import select

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema_execution import orders, post_trade_reviews, trade_intents
from cosmic.gold import hfm_demo, robot_setup
from cosmic.reporting import daily, morning
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_1
from tests.trading.test_gold_m1 import _setup
from tests.trading.test_robots_on_exness import _exness_world, _later, _start, _terminals

pytestmark = [pytest.mark.keeps_binance_paused, pytest.mark.exness_market]


async def test_the_morning_report_opens_with_each_robot_its_trades_in_r_and_what_blocks_it(
    settings: Settings, db: Database, tmp_path: Path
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
        net = D(str(review.realized_pnl))
        stop = D(str(intent.management_plan["stop_loss"]["stop_price"]))
        r = (net / (entry.filled_qty * abs(entry.avg_fill_price - stop))).quantize(D("0.01"))
        assert D("-1.5") < r < D("-0.9")  # a loss at its stop: about one R, after costs
        async with db.connect() as conn:
            text = await daily.daily_report(conn, h.env.clock.now())
        lines = text.split("\n")
        assert lines[1] == morning.HEADING  # first, under the report's own heading
        b = lines.index("🤖 Robot B · Exness demo · RUNNING")
        balance = D(str(t1.balance)).quantize(D("0.01"))
        assert lines[b + 1].startswith(f"  Balance {balance} USD at Exness · since START -")
        assert lines[b + 2] == (
            f"  Closed 1 trade(s): 0 won, 1 lost · {r:+.2f} R · net {net:+,.2f} USD"
        )
        assert lines[b + 3] == f"   • {review.created_at:%H:%M} BUY {r:+.2f} R ({net:+,.2f} USD)"
        assert f"  Record since START: 1 trade(s) · won 0 · lost 1 · net {net:+,.2f} USD" in text
        assert "  Entries: 1 tried, 1 filled" in lines
        assert not any(x.startswith("  BLOCKED") for x in lines)  # both terminals report
        assert not any(x.startswith("  Open:") for x in lines)
        # Robot A has not started: its setup stage, and nothing else about it
        assert any(x.startswith("🤖 Robot A · Exness demo · CHECKING") for x in lines)
        # the SIMULATED Cent book after them
        cent = lines.index(
            "Your 100 USD real account, SIMULATED (the demos' trades on a 100 USD Cent book):"
        )
        assert cent > b and "(SIMULATED 100 USD Cent book)" in lines[cent + 1]
        mode = next(i for i, x in enumerate(lines) if x.startswith("Mode "))
        assert mode > cent  # the health lines after the robots
        assert len(text) <= daily.LIMIT
        # terminal 1 falls silent: said, as the thing that blocks Robot B
        silent.add(BRIDGE_EXNESS_1)
        await asyncio.sleep(0.1)  # its loops see it
        h.env.clock.advance(seconds=180)
        async with db.connect() as conn:
            robot_b = await morning.robot(conn, h.env.clock.now(), robot_setup.ROBOT_B)
        assert robot_b[-1] == (
            "  BLOCKED: terminal 1 has not reported for 3 min: its orders wait for it"
        )


async def test_the_report_still_goes_out_when_the_robots_section_cannot_be_built(
    settings: Settings, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    h, _emus, _adapters, _w = await _exness_world(settings, db)

    async def broken(conn: object, now: object) -> list[str]:
        raise RuntimeError("no robots today")

    monkeypatch.setattr(morning, "morning_lines", broken)
    async with db.connect() as conn:
        text = await daily.daily_report(conn, h.env.clock.now())
    assert text.split("\n")[1] == "Your robots: not available this time (ask /robots)"
    assert any(x.startswith("Mode ") for x in text.split("\n"))  # the rest still goes out
