"""S141c, the owner's request of 2026-12-11: they closed Robot A's trade T-20261209-AEKW by hand in
MT5, on purpose, to see what the robot makes of it. A trade the owner closes by hand is
detected at once, booked from the broker's own deal, marked as theirs, and told once in their
words. It counts in the money and the limits, not in the robot's record, and the robot trades
on."""

from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

import pytest
from sqlalchemy import select, update

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema import incidents, notifications, users
from cosmic.db.schema_execution import fills, orders, post_trade_reviews, trade_intents
from cosmic.db.schema_gold import gold_hfm_decisions
from cosmic.db.schema_trading import accounts
from cosmic.gold import controls, edge, hfm_demo, learning, robot_setup
from cosmic.notify.telegram.runner import notification_text
from cosmic.reporting import autotrader, daily, gold_training, morning, periodic
from cosmic.trading import ledger
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_1, BRIDGE_EXNESS_2
from cosmic.trading.context_builder import loss_history
from cosmic.trading.hand_close import closed_by_owner
from cosmic.web.app import create_app
from tests.helpers import client_for, csrf_from, full_login
from tests.trading.test_gold_m1 import _setup
from tests.trading.test_hfm import paxg
from tests.trading.test_robots_on_exness import (
    _decided,
    _exness_world,
    _later,
    _reported,
    _start,
    _terminals,
)

pytestmark = [pytest.mark.keeps_binance_paused, pytest.mark.exness_market]


async def test_a_trade_the_owner_closes_by_hand_counts_in_the_money_not_in_the_robots_record(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    h, emus, adapters, w = await _exness_world(settings, db)
    t1, t2 = emus[BRIDGE_EXNESS_1], emus[BRIDGE_EXNESS_2]
    spec = robot_setup.ROBOT_A
    async with db.transaction() as conn:  # the owner reads Telegram
        await conn.execute(
            update(users).where(users.c.id == h.env.owner.user_id).values(telegram_user_id=4242)
        )
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, spec, adapters[BRIDGE_EXNESS_2], settings)
        assert await _decided(h, w, emus) == [f"{m.id}:PROPOSED"]
        for _ in range(4):
            await h.env.svc.execution.run_cycle()
        ((ticket, pos),) = t2.positions.items()
        assert not t1.positions
        # The owner closes it in MT5, halfway to its stop: a loss, so it must count in the limits.
        half = (D(str(pos.price_open)) + D(str(pos.sl))) / 2
        t2.move(
            "XAUUSD", str(half.quantize(D("0.001"))), str((half + D("0.3")).quantize(D("0.001")))
        )
        t2.by_hand("SELL", str(pos.volume), position=ticket)
        assert not t2.positions
        await _later(h, emus, 1)  # its terminal reports the close
        closed_at = h.env.clock.now()  # what is told from here on is about the close
        # 1. Detected in the very next order cycle (the protection step reads the broker's deals).
        await h.env.svc.execution.run_cycle()
        async with db.connect() as conn:
            account_id = await conn.scalar(
                select(accounts.c.id).where(accounts.c.alias == spec.alias)
            )
            intent = (
                await conn.execute(
                    select(trade_intents).where(
                        trade_intents.c.details["mandate_id"].astext == str(m.id)
                    )
                )
            ).one()
            (exit_,) = list(
                await conn.execute(
                    select(orders).where(
                        orders.c.intent_id == intent.id, orders.c.purpose == "EXIT"
                    )
                )
            )
            mine = await conn.scalar(select(closed_by_owner(intent.id)))
        assert exit_.status == "FILLED" and mine is True
        for _ in range(3):  # its stop's own settlement, if it came second
            async with db.connect() as conn:
                review = (
                    await conn.execute(
                        select(post_trade_reviews).where(
                            post_trade_reviews.c.intent_id == intent.id
                        )
                    )
                ).first()
            if review is not None:
                break
            await h.env.svc.execution.run_cycle()
        assert review is not None
        # 2. Booked from Exness's own deal: the trade's result is the broker's, its books equal
        # the broker's balance, and it counts in the day and in the losses in a row.
        deals = [d for d in t2.deals if d.get("position_id") == ticket]
        broker_net = sum(
            (D(str(d["profit"])) + D(str(d["commission"])) + D(str(d["swap"])) for d in deals), D(0)
        )
        net = D(str(review.realized_pnl))
        assert net == broker_net < 0
        async with db.connect() as conn:
            (fill,) = list(await conn.execute(select(fills).where(fills.c.order_id == exit_.id)))
            cash = await ledger.book_balance(conn, account_id, "CASH", "USD")
            mt5 = await ledger.book_balance(conn, account_id, "UNMANAGED", "USD")
        assert fill.broker_fill_id == str(deals[-1]["ticket"])  # the broker's own deal number
        assert cash + mt5 == t2.balance
        assert (await h.env.svc.reconciler.reconcile(account_id, trigger="test")).passed
        async with db.connect() as conn:
            rules = await controls.get(conn, m.id)
            assert rules is not None
            res = await controls.results(conn, m, rules, h.env.clock.now(), [], D(0), D(0))
            _, streak = await loss_history(conn, account_id)
        assert res.today == net and res.losses_in_a_row == 1 and streak == 1
        # 3. Marked as the owner's, and no part of the robot's record.
        assert review.actual["closed_by_owner"] is True
        edge.forget()
        async with db.connect() as conn:
            measured = await edge.robot_a(conn, h.env.clock.now())
            card = await learning.card(conn, m)
            listed = await gold_training.trades(conn)
            lines, each = await morning.robot(conn, h.env.clock.now(), spec)
        assert measured.stats is None  # the edge that sizes it: no trade of its own yet
        assert card is not None and card.trades == 0 and card.filled == 1
        assert not listed  # the training page lists Robot B's rule and the older ones, not A's
        assert any("0 won, 0 lost, 1 closed by you in MT5" in line for line in lines), lines
        assert not any(line.lstrip().startswith("Record since START") for line in lines)
        assert any("closed by you in MT5" in line for line in each), each
        # The Auto-trader board and the weekly report count its money, not a win or a loss of
        # the robot's (the independent review of 2026-12-13); each list of results says whose exit
        # it was. The same for a review written before S141c, which has no such field: the mark is
        # the exit's own (Qodo's review of PR #12; the owner's trade of 2026-12-09 is one).
        now = h.env.clock.now()
        older = {k: v for k, v in review.actual.items() if not k.startswith("closed_by_owner")}
        assert len(older) == len(review.actual) - 2
        app = create_app(settings, db=db, clock=h.env.clock)
        for actual in (review.actual, older):
            async with db.transaction() as conn:
                await conn.execute(
                    update(post_trade_reviews)
                    .where(post_trade_reviews.c.intent_id == intent.id)
                    .values(actual=actual)
                )
            async with db.connect() as conn:
                board = await autotrader.build(conn, now, "exness-demo-2")
                week = await periodic.account_period(
                    conn,
                    account_id,
                    periodic.Period(
                        "weekly", now - timedelta(days=7), now + timedelta(minutes=1), "week"
                    ),
                )
                last_day = await daily._closed(conn, now)
            (mine_closed,) = board.closed
            assert mine_closed.how == "closed by you in MT5" and mine_closed.outcome == "BY OWNER"
            t = board.totals
            assert (t.closed, t.wins, t.losses, t.by_owner, t.win_rate) == (0, 0, 0, 1, None)
            assert t.total == net  # its money counts
            said_board = autotrader.telegram_lines(board, now)
            assert any("0 closed (0 won, 0 lost) · 1 closed by you in MT5" in x for x in said_board)
            assert (week.trades, week.won, week.lost, week.by_owner) == (1, 0, 0, 1)
            assert week.realised == net
            assert len(last_day) == 2 and last_day[1].endswith(" USD (closed by you in MT5)")
            async with client_for(app) as c:
                await full_login(c, h.env.owner, h.env.clock)
                for path in ("/portfolio", f"/approvals/{intent.id}"):
                    assert "closed by you in MT5" in (await c.get(path)).text, path
        # 4. Told once, in the owner's words; the learning card says nothing of it.
        async with db.transaction() as conn:
            assert await learning.tell_closed(conn, m, h.env.clock.now()) == 0
        async with db.connect() as conn:
            told = [
                notification_text(r.kind, r.payload)
                for r in await conn.execute(
                    select(notifications.c.kind, notifications.c.payload).where(
                        notifications.c.channel == "TELEGRAM",
                        notifications.c.created_at >= closed_at,
                    )
                )
            ]
            portal = list(
                await conn.scalars(
                    select(notifications.c.kind).where(
                        notifications.c.channel == "PORTAL",
                        notifications.c.created_at >= closed_at,
                    )
                )
            )
        said = [text for text in told if text]
        assert len(said) == 1, said
        assert said[0].startswith(
            f"✋ Robot A: trade closed by the owner in MT5, result {net:+,.2f} USD."
        ), said
        assert "closed_by_hand" in portal  # the alert stays in the portal
        # 5. The robot trades on: the next signal is taken.
        await _later(h, emus, int(timedelta(minutes=15).total_seconds()))
        # what the worker does meanwhile in production: the account checked, the reference fresh
        await paxg(db, h.env.clock, "4100.10", "4100.40")
        assert (await h.env.svc.reconciler.reconcile(account_id, trigger="test")).passed
        decided = await _decided(h, w, emus)
        async with db.connect() as conn:
            last = await conn.scalar(
                select(gold_hfm_decisions.c.reasons)
                .where(gold_hfm_decisions.c.mandate_id == m.id)
                .order_by(gold_hfm_decisions.c.at.desc())
                .limit(1)
            )
        assert decided == [f"{m.id}:PROPOSED"], last


async def _told(db: Database, since: datetime) -> list[str]:
    """What the owner was told on Telegram from ``since`` on, oldest first."""
    async with db.connect() as conn:
        rows = await conn.execute(
            select(notifications.c.kind, notifications.c.payload)
            .where(
                notifications.c.channel == "TELEGRAM",
                notifications.c.created_at >= since,
            )
            .order_by(notifications.c.created_at)
        )
        return [text for r in rows if (text := notification_text(r.kind, r.payload))]


@pytest.mark.parametrize("together", [False, True], ids=["part-first", "both-in-one-report"])
async def test_a_trade_closed_in_part_by_hand_gets_its_result_when_its_stop_closes_the_rest(
    settings: Settings, db: Database, tmp_path: Path, together: bool
) -> None:
    """A close only in part (Qodo's review of PR #12). The part is told as the owner closes it, with
    what is still open; then, when the broker's stop closes the rest, the trade's result is told
    once, as the broker booked it, and counts in the robot's day. The stop had been placed for the
    whole position: it ends with what it filled. (It stayed "partly filled" for ever, so the trade
    never got its result.) ``together``: the part and the stop in one report of the terminal."""
    h, emus, adapters, w = await _exness_world(settings, db)
    t2 = emus[BRIDGE_EXNESS_2]
    spec = robot_setup.ROBOT_A
    async with db.transaction() as conn:  # the owner reads Telegram
        await conn.execute(
            update(users).where(users.c.id == h.env.owner.user_id).values(telegram_user_id=4242)
        )
    async with _terminals(h, emus, tmp_path):
        first = await _start(h, spec, adapters[BRIDGE_EXNESS_2], settings)
        t2.balance = D(10_000)  # its learning run's demo: trades of more than 1 ounce (S138)
        await _reported(t2)
        assert not (await h.env.svc.reconciler.reconcile(first.account_id, trigger="test")).passed
        async with client_for(create_app(settings, db=db, clock=h.env.clock)) as c:
            await full_login(c, h.env.owner, h.env.clock)
            page = (await c.get("/gold/sim")).text
            r = await c.post("/gold/test/start", data={"csrf_token": csrf_from(page)})
            assert r.status_code == 303
        async with db.connect() as conn:
            (m,) = await robot_setup.running(conn, h.env.clock.now(), spec)
        assert (await h.env.svc.reconciler.reconcile(m.account_id, trigger="test")).passed
        assert await _decided(h, w, emus) == [f"{m.id}:PROPOSED"]
        for _ in range(4):
            await h.env.svc.execution.run_cycle()
        ((ticket, pos),) = t2.positions.items()
        opened, stop = pos.volume, pos.sl
        assert opened > D("0.01") and stop > 0
        # The owner closes 1 ounce of it by hand; the rest stays open with its stop at the broker.
        t2.by_hand("SELL", "0.01", position=ticket)
        rest = t2.positions[ticket]
        assert (rest.volume, rest.sl) == (opened - D("0.01"), stop)
        part: list[str] = []
        if not together:
            await _later(h, emus, 1)  # its terminal reports the close
            since = h.env.clock.now()  # what is told from here on is about it
            for _ in range(2):
                await h.env.svc.execution.run_cycle()
            part = await _told(db, since)
            assert len(part) == 1 and "a part of the system's trade" in part[0], part
            ounces = f"{(opened * 100).normalize():f}"
            assert f"1 of the system's buy of {ounces} was closed in MT5 by hand" in part[0]
            assert "is still open and still the system's" in part[0]
            async with db.connect() as conn:
                assert not list(await conn.execute(select(post_trade_reviews)))  # not over yet
        # Its own stop closes the rest at the broker: the trade is over.
        t2.move("XAUUSD", str(stop - 1), str(stop - 1 + D("0.3")))
        assert not t2.positions
        if together:
            await _later(h, emus, 1)
            since = h.env.clock.now()
        review = None
        for _ in range(5):
            await h.env.svc.execution.run_cycle()
            async with db.connect() as conn:
                review = (await conn.execute(select(post_trade_reviews))).first()
            if review is not None:
                break
            await _later(h, emus, 1)
        assert review is not None
        assert review.actual["closed_by_owner"] is True
        assert review.actual["closed_by_owner_in_part"] is True
        deals = [d for d in t2.deals if d.get("position_id") == ticket]
        net = D(str(review.realized_pnl))
        assert net < 0 and net == sum(
            (D(str(d["profit"])) + D(str(d["commission"])) + D(str(d["swap"])) for d in deals), D(0)
        )
        async with db.connect() as conn:
            (its_stop,) = list(
                await conn.execute(select(orders).where(orders.c.purpose == "STOP_LOSS"))
            )
            rules = await controls.get(conn, m.id)
            assert rules is not None
            res = await controls.results(conn, m, rules, h.env.clock.now(), [], D(0), D(0))
            card = await learning.card(conn, m)
            alarms = list(
                await conn.scalars(
                    select(incidents.c.title).where(incidents.c.status != "RESOLVED")
                )
            )
        assert (its_stop.status, its_stop.quantity, its_stop.filled_qty) == (
            "CANCELLED",
            opened * 100,
            opened * 100 - 1,
        )
        assert res.today == net and res.losses_in_a_row == 1  # it counts in the robot's day
        assert card is not None and card.trades == 0  # and not in its record
        assert not alarms  # nothing unexplained about its stop
        assert (await h.env.svc.reconciler.reconcile(m.account_id, trigger="test")).passed
        told = await _told(db, since)
        assert told[:-1] == part, told  # the part, if it came first; then the trade, once
        assert told[-1].startswith(
            "✋ Robot A: trade closed in part by the owner in MT5 and the rest by its own exit, "
            f"result {net:+,.2f} USD."
        ), told


async def test_robot_b_s_trade_closed_by_hand_is_listed_for_training_without_an_r(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """The training page and its CSV keep the trade and its money, and show no result in R: the
    robot did not choose that exit (Qodo's review of PR #12)."""
    h, emus, adapters, w = await _exness_world(settings, db)
    t1 = emus[BRIDGE_EXNESS_1]
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        await _setup(w, -1)
        await _later(h, emus, 1)
        assert await hfm_demo.decide(db, h.env.clock.now()) == [f"{m.id}:PROPOSED"]
        for _ in range(4):
            await h.env.svc.execution.run_cycle()
        ((ticket, _),) = t1.positions.items()
        t1.move("XAUUSD", "4099.00", "4099.30")
        t1.by_hand("BUY", "0.01", position=ticket)
        listed: list[gold_training.Trade] = []
        for _ in range(20):
            await _later(h, emus, 1)
            await h.env.svc.execution.run_cycle()
            async with db.connect() as conn:
                listed = await gold_training.trades(conn)
            if listed:
                break
        (trade,) = listed
        assert trade.by_owner and trade.planned_risk and trade.net != 0
        assert trade.r_multiple is None and trade.outcome == "CLOSED BY OWNER"
        async with client_for(create_app(settings, db=db, clock=h.env.clock)) as c:
            await full_login(c, h.env.owner, h.env.clock)
            page = (await c.get("/gold/training")).text
            exported = (await c.get("/gold/training.csv")).text
        assert "closed by you in MT5" in page
        (row,) = csv.DictReader(io.StringIO(exported))
        assert row["r_multiple"] == "" and row["outcome"] == "CLOSED BY OWNER"
        assert D(row["net"]) == trade.net


def test_a_trade_closed_in_part_by_hand_says_the_rest_was_its_own_exit() -> None:
    """A part closed by the owner by hand and the rest by the robot's own stop or target: the
    message says both, never that the owner closed it all (the independent review of
    2026-12-13). It stays out of the robot's record either way (ADR-055)."""
    base = {
        "trade_code": "T-1",
        "realized_pnl": "-1.00",
        "by_owner": True,
        "account": "exness-demo-2",
    }
    whole = notification_text("trade_closed", base)
    part = notification_text("trade_closed", {**base, "by_owner_in_part": True})
    assert "Robot A: trade closed by the owner in MT5" in whole and "in part" not in whole
    assert "in part" in part and "its own exit" in part
