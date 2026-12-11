"""S141b: Robot B's two trades open at once, bought or sold: the second one is let in, each
trade's review holds its own result and its own exit price, and the training page shows them. One
against the other is never opened: the books hold one direction at a time."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema_execution import post_trade_reviews, trade_intents
from cosmic.db.schema_gold import gold_hfm_decisions
from cosmic.gold import hfm_demo, robot_setup
from cosmic.reporting import gold_training
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_1
from cosmic.web.app import create_app
from tests.helpers import client_for, full_login
from tests.trading.test_gold_m1 import _setup
from tests.trading.test_robots_on_exness import _exness_world, _later, _start, _terminals

pytestmark = [pytest.mark.keeps_binance_paused, pytest.mark.exness_market]


@dataclass(frozen=True)
class Case:
    side: str
    first: str  # the first trade's price
    moved: tuple[str, str]  # then Exness's bid and ask: in its favour, short of its target
    second: str  # the second trade's price
    stopped: tuple[str, str]  # the second one's stop is reached
    closed: tuple[str, str]  # the first one is closed by hand
    exits: tuple[str, str]  # the second's price, the first's


BUYS = Case(
    side="BUY",
    first="4100.30",
    moved=("4103.60", "4103.90"),
    second="4103.90",
    stopped=("4102.00", "4102.30"),
    closed=("4101.00", "4101.30"),
    exits=("4102.00", "4101.00"),
)
SELLS = Case(
    side="SELL",
    first="4100.00",
    moved=("4096.40", "4096.70"),
    second="4096.40",
    stopped=("4098.00", "4098.30"),
    closed=("4099.00", "4099.30"),
    exits=("4098.30", "4099.30"),
)


@pytest.mark.parametrize("case", [BUYS, SELLS], ids=["bought", "sold"])
async def test_two_trades_open_at_once_each_keep_their_own_result_and_exit(
    settings: Settings, db: Database, tmp_path: Path, case: Case
) -> None:
    """The second trade closes at its stop, 1.90 lost; then the first by hand, 0.70 won; each
    costs 0.06 in commission. The books hold both at their average price and say 0.10 and 1.10
    lost: the same total, and neither trade's own. Until S141b a second BUY was refused: the
    books hold the first as paid in full, some 4,000 USD below zero in cash."""
    h, emus, adapters, w = await _exness_world(settings, db)
    t1 = emus[BRIDGE_EXNESS_1]
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)

        async def opened() -> Any:
            """The robot takes its setup on the newest candle: its new position."""
            before = set(t1.positions)
            await _setup(w, 1 if case.side == "BUY" else -1)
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
                            select(
                                post_trade_reviews,
                                trade_intents.c.side,
                                trade_intents.c.limit_price,
                            )
                            .join(trade_intents)
                            .order_by(post_trade_reviews.c.created_at)
                        )
                    )
                if len(found) == n:
                    return found
                await _later(h, emus, 1)
            raise AssertionError(f"{len(found)} review(s), not {n}")

        first = await opened()
        t1.move("XAUUSD", *case.moved)
        await _later(h, emus, 60)
        second = await opened()  # beside the first
        assert (first.price_open, second.price_open) == (D(case.first), D(case.second))
        t1.move("XAUUSD", *case.stopped)
        await _later(h, emus, 1)
        await reviews(1)
        t1.move("XAUUSD", *case.closed)
        t1.by_hand("SELL" if case.side == "BUY" else "BUY", "0.01", position=first.ticket)
        await _later(h, emus, 1)
        lost, won = await reviews(2)
        assert [D(str(r.realized_pnl)) for r in (lost, won)] == [D("-1.96"), D("0.64")]
        books = [D(r.actual["realized_in_the_books"]) for r in (lost, won)]
        assert books == [D("-0.16"), D("-1.16")]
        assert [r.assessment["outcome"] for r in (lost, won)] == ["LOSS", "GAIN"]
        assert [D(r.actual["exit_avg_price"]) for r in (lost, won)] == [D(x) for x in case.exits]
        for r in (lost, won):
            assert r.side == case.side and r.assessment["stayed_within_authorisation"] is True
            assert D(r.actual["entry_slippage_vs_limit_bps"]) < 0  # better than its limit price
            parts = r.actual["attribution"]
            if parts["complete"]:
                assert D(parts["residual"]) == 0
        # The page of the robots' closed trades: each trade's own entry, exit, result and the
        # furthest it went each way, from Exness's own candles.
        async with db.connect() as conn:
            listed = {t.entry: t for t in await gold_training.trades(conn)}
        for pos, out, net in ((second, case.exits[0], "-1.96"), (first, case.exits[1], "0.64")):
            t = listed[pos.price_open]
            assert (t.side, t.exit, t.net) == (case.side, D(out), D(net))
            assert t.slippage_bps is not None and t.slippage_bps < 0
        assert listed[first.price_open].mae is not None
        assert listed[first.price_open].mfe is not None
        # The trade's own page: the parts of its result. A SELL reviewed before S141b had them
        # worked out as a BUY's: not shown, and said.
        app = create_app(settings, db=db, clock=h.env.clock)
        async with client_for(app) as c:
            await full_login(c, h.env.owner, h.env.clock)

            async def page() -> tuple[bool, bool]:
                text = (await c.get(f"/approvals/{lost.intent_id}")).text
                return "(parts add up to the result)" in text, "a SELL reviewed before" in text

            assert await page() == (True, False)
            before = {k: v for k, v in lost.actual.items() if k != "realized_in_the_books"}
            async with db.transaction() as conn:
                await conn.execute(
                    update(post_trade_reviews)
                    .where(post_trade_reviews.c.id == lost.id)
                    .values(actual=before)
                )
            assert await page() == ((True, False) if case.side == "BUY" else (False, True))


@pytest.mark.parametrize("case", [BUYS, SELLS], ids=["bought", "sold"])
async def test_no_trade_is_opened_against_an_open_one(
    settings: Settings,
    db: Database,
    tmp_path: Path,
    case: Case,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The setup turns while a trade is open. Exness's demo would hold a SELL beside a BUY; the
    books could not, so the fill would stay out of them and every account would be blocked. Robot B
    waits and says so; and if it did ask, the risk check refuses it."""
    h, emus, adapters, w = await _exness_world(settings, db)
    t1 = emus[BRIDGE_EXNESS_1]
    sign = 1 if case.side == "BUY" else -1
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)

        async def said(setup: int) -> tuple[list[str], str]:
            await _setup(w, setup)
            await _later(h, emus, 1)
            done = await hfm_demo.decide(db, h.env.clock.now())
            for _ in range(4):
                await h.env.svc.execution.run_cycle()
            async with db.connect() as conn:
                reasons = await conn.scalar(
                    select(gold_hfm_decisions.c.reasons)
                    .order_by(gold_hfm_decisions.c.at.desc())
                    .limit(1)
                )
            return done, " | ".join(reasons)

        assert (await said(sign))[0] == [f"{m.id}:PROPOSED"]
        (held,) = t1.positions
        await _later(h, emus, 60)
        done, why = await said(-sign)
        assert done == [f"{m.id}:WAIT"]
        assert f"WAIT — a {case.side} is open: it holds one direction at a time" in why
        assert list(t1.positions) == [held]
        # Were the robot not to see its open trade, the risk check still does.

        async def none_open(*_: Any) -> list[Any]:
            return []

        monkeypatch.setattr(hfm_demo, "_held_entries", none_open)
        await _later(h, emus, 60)
        done, why = await said(-sign)
        assert done == [f"{m.id}:REFUSED"]
        assert "an account holds one direction at a time" in why
        assert list(t1.positions) == [held]
