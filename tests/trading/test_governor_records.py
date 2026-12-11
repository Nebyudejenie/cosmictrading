"""What the governor's shadow (S141) is rebuilt from: each trade's own result, on the UTC day it
closed, in the order the trades closed (Qodo's review of PR #8), whatever its review says: one
written before S141b holds what the books realized, at the average entry price."""

from __future__ import annotations

import dataclasses
import uuid
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema_execution import post_trade_reviews
from cosmic.gold import controls, hfm_demo, robot_setup
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_1
from tests.trading.test_gold_m1 import _setup
from tests.trading.test_robots_on_exness import _exness_world, _later, _start, _terminals

pytestmark = [pytest.mark.keeps_binance_paused, pytest.mark.exness_market]


async def test_two_trades_open_at_once_are_each_counted_by_their_own_fills_on_the_day_they_closed(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """Robot B sells 1 ounce at 4100.00 and, with it still open, another at 4096.40 (two SELLs,
    as on its demo on 2026-12-08). The second closes at its stop, 1.90 higher; then the first at
    4099.30, 0.70 won; each costs 0.06 in commission. The account's average entry, 4098.20, makes
    of them a loss of 0.10 and a loss of 1.10: right in total, but neither is the trade's own. On
    25 USD, the 1.96 lost passed the governor's 6 % of the day."""
    h, emus, adapters, w = await _exness_world(settings, db)
    t1 = emus[BRIDGE_EXNESS_1]
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)

        async def sold() -> Any:
            """The robot takes a SELL setup on the newest candle: its new position."""
            before = set(t1.positions)
            await _setup(w, -1)
            await _later(h, emus, 1)
            assert await hfm_demo.decide(db, h.env.clock.now()) == [f"{m.id}:PROPOSED"]
            for _ in range(4):
                await h.env.svc.execution.run_cycle()
            (new,) = set(t1.positions) - before
            return t1.positions[new]

        async def reviews(n: int) -> list[Any]:
            for _ in range(20):
                await h.env.svc.execution.run_cycle()
                await h.env.svc.reconciler.reconcile(m.account_id, trigger="test")
                async with db.connect() as conn:
                    found = list(
                        await conn.execute(
                            select(post_trade_reviews).order_by(post_trade_reviews.c.created_at)
                        )
                    )
                if len(found) == n:
                    return found
                await _later(h, emus, 1)
            raise AssertionError(f"{len(found)} review(s), not {n}")

        first = await sold()
        t1.move("XAUUSD", "4096.40", "4096.70")  # above the first one's target
        await _later(h, emus, 60)
        second = await sold()
        assert (first.price_open, second.price_open) == (D("4100.00"), D("4096.40"))
        assert not (first.long or second.long) and second.sl == D("4098.30")
        t1.move("XAUUSD", "4098.00", "4098.30")  # the second one's stop
        await _later(h, emus, 1)
        await reviews(1)
        t1.move("XAUUSD", "4099.00", "4099.30")
        t1.by_hand("BUY", "0.01", position=first.ticket)  # the owner closes it from the phone
        await _later(h, emus, 1)
        lost, won = await reviews(2)

        async def rewrite(review_id: uuid.UUID, **values: Any) -> None:
            async with db.transaction() as conn:
                await conn.execute(
                    update(post_trade_reviews)
                    .where(post_trade_reviews.c.id == review_id)
                    .values(**values)
                )

        books = [D(r.actual["realized_in_the_books"]) for r in (lost, won)]
        assert books == [D("-0.16"), D("-1.16")]
        for review, net in zip((lost, won), books, strict=True):  # as before S141b
            await rewrite(review.id, realized_pnl=net)

        async def results(at: Any) -> controls.Results:
            async with db.connect() as conn:
                ctl = await controls.get(conn, m.id)
                assert ctl is not None
                small = dataclasses.replace(m, capital=D(25))
                return await controls.results(conn, small, ctl, at, [], D(0), D(0))

        now = h.env.clock.now()
        r = await results(now)
        assert r.total == D("-1.32") and r.last_size == D(1)  # the same total either way
        assert r.governor is not None and r.governor.halted is not None
        assert "today's loss reached the breaker (now 5.28 % of the day's" in r.governor.halted

        # Reviewed after midnight: the loss stays on the day it was made, and the new day trades.
        tomorrow = now + timedelta(days=1)
        for review in (lost, won):
            await rewrite(review.id, created_at=tomorrow)
        r = await results(tomorrow)
        assert r.governor is not None and r.governor.halted is None
        # Two reviews of the same moment: counted in the order their trades closed, whatever
        # their ids.
        last = uuid.UUID(int=(1 << 128) - 1)
        await rewrite(lost.id, id=last)
        for results_of, in_a_row in (((D(-1), D(1)), 0), ((D(1), D(-1)), 1)):
            for review_id, net in zip((last, won.id), results_of, strict=True):
                await rewrite(review_id, realized_pnl=net)
            assert (await results(tomorrow)).losses_in_a_row == in_a_row
