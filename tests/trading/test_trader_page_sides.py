"""S141e, the owner's request of 2026-12-16: the Auto-trader page was written before shorts and left
out every SELL (for Robot B it listed 27 closed trades where its own card had 37). It shows both
sides: each with its own prices, its result and its place in the totals."""

from __future__ import annotations

from decimal import Decimal as D
from pathlib import Path

import pytest
from sqlalchemy import select, update

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema_execution import post_trade_reviews
from cosmic.gold import hfm_demo, learning, robot_setup
from cosmic.reporting import autotrader
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_1
from cosmic.web.app import create_app
from tests.helpers import client_for, full_login
from tests.trading.test_gold_m1 import _setup
from tests.trading.test_hfm import paxg
from tests.trading.test_robots_on_exness import _exness_world, _later, _start, _terminals

pytestmark = [pytest.mark.keeps_binance_paused, pytest.mark.exness_market]


async def test_the_page_shows_a_sell_open_and_closed_beside_a_buy(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    h, emus, adapters, w = await _exness_world(settings, db)
    t1 = emus[BRIDGE_EXNESS_1]
    alias = robot_setup.ROBOT_B.alias
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)

        async def a_trade(way: int) -> None:
            t1.move("XAUUSD", "4100.00", "4100.30")
            await _later(h, emus, 60)
            await paxg(db, h.env.clock, "4100.10", "4100.40")  # as the worker keeps it
            assert (await h.env.svc.reconciler.reconcile(m.account_id, trigger="test")).passed
            await _setup(w, way)
            await _later(h, emus, 1)
            assert await hfm_demo.decide(db, h.env.clock.now()) == [f"{m.id}:PROPOSED"]
            for _ in range(4):
                await h.env.svc.execution.run_cycle()
            assert len(t1.positions) == 1

        async def closed_at(bid: str, ask: str, n: int) -> None:
            t1.move("XAUUSD", bid, ask)
            for _ in range(20):
                await _later(h, emus, 1)
                await h.env.svc.execution.run_cycle()
                await h.env.svc.reconciler.reconcile(m.account_id, trigger="test")
                async with db.connect() as conn:
                    if len(list(await conn.execute(select(post_trade_reviews.c.id)))) == n:
                        return
            raise AssertionError("not closed")

        async def board() -> autotrader.Board:
            async with db.connect() as conn:
                return await autotrader.build(conn, h.env.clock.now(), alias)

        await a_trade(-1)
        b = await board()
        (o,) = b.open
        ((_, pos),) = t1.positions.items()
        assert (o.side, o.entry, o.stop) == ("SELL", pos.price_open, pos.sl)
        assert o.stop is not None and o.entry is not None and o.stop > o.entry
        assert o.result_now is not None and o.price_now is not None
        assert o.result_now == ((o.entry - o.price_now) * o.quantity).quantize(D("0.01"))
        assert o.loss_if_stopped == ((o.stop - o.entry) * o.quantity).quantize(D("0.01")) > 0
        assert any(x.startswith("Open: SELL ") for x in autotrader.telegram_lines(b, o.opened_at))

        tp = pos.tp
        await closed_at(str(tp - D("0.60")), str(tp - D("0.30")), 1)  # its target, below
        await a_trade(1)
        ((_, buy),) = t1.positions.items()
        await closed_at(str(buy.sl - D("0.10")), str(buy.sl + D("0.20")), 2)  # the buy's stop

        b = await board()
        bought, sold = b.closed  # newest first
        assert (sold.side, sold.outcome) == ("SELL", "WIN")
        assert sold.sold == pos.price_open and sold.bought is not None
        assert sold.bought < sold.sold  # sold first, bought back lower
        assert (bought.side, bought.outcome) == ("BUY", "LOSS")
        assert bought.bought == buy.price_open and bought.sold is not None
        assert (b.totals.closed, b.totals.wins, b.totals.losses) == (2, 1, 1)
        assert b.totals.total == sold.pnl + bought.pnl and not b.open
        async with db.connect() as conn:
            card = await learning.card(conn, m)
        assert (
            card is not None and card.trades == b.totals.closed
        )  # the page says what its card says

        # A SELL's review written before S141b holds its entry price as its exit: the page reads the
        # fills.
        async with db.transaction() as conn:
            r = (
                await conn.execute(
                    select(post_trade_reviews).where(
                        post_trade_reviews.c.intent_id == sold.intent_id
                    )
                )
            ).one()
            await conn.execute(
                update(post_trade_reviews)
                .where(post_trade_reviews.c.intent_id == sold.intent_id)
                .values(actual={**r.actual, "exit_avg_price": str(pos.price_open)})
            )
        assert (await board()).closed[1].bought == sold.bought

        async with client_for(create_app(settings, db=db, clock=h.env.clock)) as c:
            await full_login(c, h.env.owner, h.env.clock)
            page = (await c.get(f"/trader?account={alias}")).text
        assert "<td>SELL</td>" in page and "<td>BUY</td>" in page
        assert sold.code in page and bought.code in page
