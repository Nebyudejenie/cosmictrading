"""S141b: Robot B's two trades open at once, bought or sold: the second one is let in, each
trade's review holds its own result and its own exit price, and the training page shows them. One
against the other is never opened: the books hold one direction at a time."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select, text, update

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema_execution import fills, orders, post_trade_reviews, trade_intents
from cosmic.db.schema_gold import gold_hfm_decisions
from cosmic.gold import hfm_demo, loss_lock, robot_setup
from cosmic.reporting import gold_training, race
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_1
from cosmic.web.app import create_app
from tests.helpers import client_for, full_login
from tests.trading.test_gold_m1 import _setup
from tests.trading.test_robot_b_cap import _streak_lock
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
    settings: Settings,
    db: Database,
    tmp_path: Path,
    case: Case,
    monkeypatch: pytest.MonkeyPatch,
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

        async def shown() -> tuple[race.Racer, loss_lock.Locked | None]:
            """What the daily race and the account's lock say of it now."""
            now = h.env.clock.now()
            async with db.connect() as conn:
                return (
                    await race.racer(conn, now, robot_setup.ROBOT_B, m.account_id, m.granted_at),
                    await loss_lock.of(conn, m.account_id),
                )

        money = t1.balance
        first = await opened()
        t1.move("XAUUSD", *case.moved)
        await _later(h, emus, 60)
        second = await opened()  # beside the first
        assert (first.price_open, second.price_open) == (D(case.first), D(case.second))
        t1.move("XAUUSD", *case.stopped)
        await _streak_lock(h, settings, 1)
        await _later(h, emus, 1)
        await reviews(1)
        # One lost, one still open: what it began with is not moved by the books' average price
        # (a review of 2026-12-29). Its account is locked, and the open one may still end that.
        r, lock = await shown()
        assert r.began is not None and round(r.began, 9) == money
        assert (r.made, r.lost, r.open_now is None) == (D("-1.96"), 1, False)
        assert lock is not None and lock.words.endswith("on this demo unless its open trade wins")
        assert r.note == lock.words
        async with db.transaction() as conn:
            assert await loss_lock.tell(conn, m.account_id, "Robot B", h.env.clock.now()) > 0
        t1.move("XAUUSD", *case.closed)
        t1.by_hand("SELL" if case.side == "BUY" else "BUY", "0.01", position=first.ticket)
        await _later(h, emus, 1)
        lost, won = await reviews(2)
        r, lock = await shown()  # it won: the account is open again, by itself
        assert r.began is not None and round(r.began, 9) == money
        assert (r.made, r.lost, r.by_hand, r.open_now) == (D("-1.32"), 1, 1, None)
        assert (r.note, lock) == (None, None)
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
        asked: list[tuple[Any, ...]] = []
        went = gold_training._excursion

        async def noted(conn: Any, *args: Any) -> Any:
            asked.append(args)
            return await went(conn, *args)

        monkeypatch.setattr(gold_training, "_excursion", noted)
        async with db.connect() as conn:
            listed = {t.entry: t for t in await gold_training.trades(conn)}
            moments = {
                r.intent_id: (r.first, r.last)
                for r in await conn.execute(
                    select(
                        orders.c.intent_id,
                        func.min(fills.c.filled_at).label("first"),
                        func.max(fills.c.filled_at).label("last"),
                    )
                    .join(fills, fills.c.order_id == orders.c.id)
                    .group_by(orders.c.intent_id)
                )
            }
        # How far each went is taken between its own fills, with the spread at its decision.
        assert {args[-3:-1] for args in asked} == set(moments.values())
        assert {args[-1] for args in asked} == {D("0.30")}
        for pos, out, net in ((second, case.exits[0], "-1.96"), (first, case.exits[1], "0.64")):
            t = listed[pos.price_open]
            assert (t.side, t.exit, t.net) == (case.side, D(out), D(net))
            assert t.slippage_bps is not None and t.slippage_bps < 0
        # No whole clock minute inside it: how far it went is not known from 1-minute candles.
        assert listed[first.price_open].mae is None and listed[first.price_open].mfe is None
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


async def test_how_far_a_trade_went_is_taken_while_it_was_open_at_the_price_it_closes_at(
    settings: Settings, db: Database
) -> None:
    """Qodo's review of PR #10: the candles are the bid's, and a SELL closes at the ask. A minute
    before the trade, or after it, does not count."""
    h, _, _, w = await _exness_world(settings, db)
    await w.candles("1m", [4100.0] * 8, half=1.0)
    key = "CFD:XAU/USD@EXNESS"
    last = h.env.clock.now().replace(second=0, microsecond=0) - timedelta(minutes=1)
    minute = [last - timedelta(minutes=7 - k) for k in range(8)]
    far = {2: ("3900", "4300"), 3: ("4098", "4103"), 4: ("4097", "4101"), 5: ("3900", "4300")}
    async with db.transaction() as conn:
        for k, (low, high) in far.items():
            done = await conn.execute(
                text(
                    "UPDATE bars SET low = :l, high = :h WHERE timeframe = '1m' AND open_time = :t"
                ),
                {"l": D(low), "h": D(high), "t": minute[k]},
            )
            assert done.rowcount == 1, k
    # It entered in minute 3 and left in minute 5: their extremes may come from before it and
    # after it (Qodo's second review). Minute 4 is all its own, and its own exit price is.
    a, b = minute[3] + timedelta(seconds=5), minute[5] + timedelta(seconds=5)
    short = minute[4] + timedelta(seconds=50)
    async with db.connect() as conn:

        async def went(
            side: str,
            entry: str,
            out: str,
            spread: D | None,
            start: Any = a,
            end: Any = b,
        ) -> Any:
            return await gold_training._excursion(
                conn, key, side, D(1), D(entry), D(out), start, end, spread
            )

        assert await went("BUY", "4100.30", "4100.80", D("0.30")) == (D("-3.30"), D("0.70"))
        # Closed at its stop in minute 5, beyond all of minute 4: that price was reached.
        assert await went("BUY", "4100.30", "4096.00", D("0.30")) == (D("-4.30"), D("0.70"))
        assert await went("SELL", "4100.00", "4100.20", D("0.30")) == (D("-1.30"), D("2.70"))
        assert await went("SELL", "4100.00", "4102.00", D("0.30")) == (D("-2.00"), D("2.70"))
        assert await went("SELL", "4100.00", "4100.20", None) == (None, None)  # the ask unknown
        assert await went("BUY", "4100.30", "4100.80", None) == (D("-3.30"), D("0.70"))
        # Less than a whole minute open, or no entry fill: unknown, never a minute not its own.
        assert await went("BUY", "4100.30", "4100.80", D("0.30"), end=short) == (None, None)
        assert await went("BUY", "4100.30", "4100.80", D("0.30"), None) == (None, None)
