"""Trades the owner makes by hand in MT5 are theirs (S59, the owner's choice of 2026-11-04).

On 2026-11-04 the owner traded gold by hand from the MT5 app on the demo the system manages. The
check with HFM failed (fills unknown to the account), a CRITICAL incident that blocks every
account's trades. Now a trade made by hand (no magic number) is booked as the owner's, outside the
system's money; the check stays exact; the system never touches it, while "Is my money
protected?" still counts it. A hand close of the system's own trade is still a disagreement."""

from __future__ import annotations

from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select

from cosmic.audit.service import Actor
from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema import incidents, notifications
from cosmic.db.schema_execution import fills, orders, post_trade_reviews
from cosmic.db.schema_trading import positions
from cosmic.market import data as md
from cosmic.notify.alerts import Alert
from cosmic.ops.incidents import Category, raise_incident
from cosmic.reporting import hfm_home
from cosmic.reporting.daily import daily_report
from cosmic.trading import hfm_test_trade, reconcile
from cosmic.trading import orders as order_book
from cosmic.trading.accounts import get_account
from cosmic.trading.brokers.mt5_bridge import by_hand
from cosmic.trading.context_builder import NON_TERMINAL
from cosmic.trading.exits import propose_close
from cosmic.trading.review import create_review_if_closed
from cosmic.web.app import create_app
from tests.helpers import client_for, full_login
from tests.mt5_emulator import MT5Emulator
from tests.trading.test_hfm import XAU, Hfm, bridge_running, build, open_account
from tests.trading.test_hfm_test_trade import _cycles, _refusal, _snapshot_until, _weekday


async def _home(h: Hfm) -> hfm_home.HfmHome:
    async with h.env.db.connect() as conn:
        return await hfm_home.build(conn, h.env.clock.now())


async def _system_buy(h: Hfm) -> int:
    """The test trade, approved and filled; HFM's position ticket."""
    async with h.env.db.transaction() as conn:
        r = await hfm_test_trade.propose(
            conn, actor=Actor.user(h.env.owner.user_id), now=h.env.clock.now()
        )
    assert r.status == "PROPOSED", r.problems
    await h.env.approve(r.intent_id)
    await _cycles(h)
    (ticket,) = [t for t, p in h.emu.positions.items() if p.magic != 0]
    return ticket


async def _system_close(h: Hfm) -> None:
    async with h.env.db.transaction() as conn:
        exit_ = await propose_close(
            conn,
            account=await get_account(conn, account_id=h.env.account_id),
            inst=await md.instrument_by_key(conn, XAU),
            reason="closed from the home page",
            actor=Actor.user(h.env.owner.user_id),
            now=h.env.clock.now(),
        )
    await h.env.approve(exit_.intent_id)
    await _cycles(h)


async def _settled(h: Hfm) -> None:
    """Until the bridge reports the emulator as it is now."""
    tickets = set(h.emu.positions)
    deals = len(h.emu.deals)
    await _snapshot_until(
        h,
        lambda s: (
            {p["ticket"] for p in s.get("positions") or []} == tickets
            and len(s.get("deals") or []) == deals
        ),
    )


async def test_trades_by_hand_are_the_owners_and_the_check_stays_exact(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        await _weekday(h)
        # As on 2026-11-04: a buy and a sell by hand, then a buy left open with its stop.
        first = emu.by_hand("BUY", "0.05")
        emu.move("XAUUSD", "4103.00", "4103.30")
        emu.by_hand("SELL", "0.05", position=first)
        emu.by_hand("BUY", "0.02", sl="4090.00")
        await _settled(h)
        assert await h.reconcile() == ()  # was: 3 unknown fills, a cash gap and a position
        hand = emu.balance - D(100_000)  # what the owner's trades did to HFM's balance
        assert hand != 0
        assert await h.book("CASH", "USD") == D(20_000)  # the system's money, untouched
        assert await h.book("UNMANAGED", "USD") == D(80_000) + hand
        assert await h.reconcile() == ()  # booked once: checked again, nothing new
        assert await h.book("UNMANAGED", "USD") == D(80_000) + hand

        home = await _home(h)
        (pos,) = home.positions
        assert pos.own and home.own_open == 1 and home.own_result == hand
        assert not home.gold_held  # no close is offered for the owner's trade
        protected = next(a for a in home.answers if a.question == "Is my money protected?")
        assert protected.ok is True  # it has its stop at HFM
        assert await _refusal(h) is None  # the owner's open trade does not stop a test

        # The system trades beside it, and only its own trade is its.
        ticket = await _system_buy(h)
        await _settled(h)
        assert await h.reconcile() == ()
        home = await _home(h)
        assert home.gold_held and sorted(p.own for p in home.positions) == [False, True]
        app = create_app(settings, db=db, clock=h.env.clock)
        async with client_for(app) as c:
            await full_login(c, h.env.owner, h.env.clock)
            await _snapshot_until(h, lambda s: True)
            page = (await c.get("/")).text
        assert "(yours, by hand)" in page and "Your own trades, made by hand in MT5:" in page
        assert "Close the gold trade" in page
        await _system_close(h)
        assert ticket not in emu.positions and len(emu.positions) == 1  # the owner's stays
        await _settled(h)
        assert await h.reconcile() == ()
        # HFM's balance to the cent: the owner's open trade is in it only once it closes.
        assert await h.book("CASH", "USD") + await h.book("UNMANAGED", "USD") == emu.balance
        # The dashboard and Telegram's daily report split today the same way (S65).
        home = await _home(h)
        async with h.env.db.connect() as conn:
            report = await daily_report(conn, h.env.clock.now())
        assert home.today is not None and home.today_own is not None
        own, system = home.today_own, home.today - home.today_own
        assert own == hand and system != 0  # the owner's round trip, and the system's
        assert (
            f"the broker's deals today (UTC), after costs: {home.today:+,.2f} — yours by hand "
            f"{own:+,.2f}, the system's {system:+,.2f}"
        ) in report


async def test_a_hand_close_of_the_systems_trade_is_booked_from_hfms_deal(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """S71 (the owner closed the system's 4-Nov test trade from the phone on 2026-11-05, and the
    disagreement blocked every new HFM order): HFM's own deal is booked once as that trade's
    exit, at its price and costs; the books match HFM, nothing is blocked, the owner is told."""
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        await _weekday(h)
        ticket = await _system_buy(h)
        emu.by_hand("SELL", "0.01", position=ticket)  # closed from the phone
        deal = str(emu.deals[-1]["ticket"])
        await _settled(h)
        assert await h.reconcile() == ()  # booked from HFM's deal: no disagreement
        assert await h.reconcile() == ()  # once: never booked twice
        async with db.connect() as conn:
            held = await conn.scalar(
                select(positions.c.quantity).where(positions.c.account_id == h.env.account_id)
            )
            closed = (
                await conn.execute(
                    select(orders).where(
                        orders.c.account_id == h.env.account_id,
                        orders.c.client_order_id.like("%-H1"),
                    )
                )
            ).one()
            told = await conn.scalar(
                select(func.count())
                .select_from(notifications)
                .where(notifications.c.kind == "closed_by_hand")
            )
        assert held == 0 and (closed.purpose, closed.side, closed.status) == (
            "EXIT",
            "SELL",
            "FILLED",
        )
        assert told >= 1
        async with db.connect() as conn:
            fid = await conn.scalar(
                select(fills.c.broker_fill_id).where(fills.c.order_id == closed.id)
            )
        assert fid == deal  # HFM's own deal number
        assert (await _home(h)).own_deals == 0  # the system's trade, not the owner's
        assert await h.book("CASH", "USD") + await h.book("UNMANAGED", "USD") == emu.balance


async def test_a_hand_close_is_booked_at_once_and_raises_no_false_alarm(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """S86 (the owner closed the 11-Nov test trade from the phone: the stop-loss vanished with
    the position, three replacement stops were sent and refused, and a CRITICAL "protective
    order failed" stood for three minutes, until the next reconciliation): HFM's own deal is read
    the moment the stop is seen gone, and booked as the exit. No stop is sent for a position
    that no longer exists, no alarm is raised, and the trade gets its result."""
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        await _weekday(h)
        ticket = await _system_buy(h)
        sent = len(emu.sent)
        emu.by_hand("SELL", "0.01", position=ticket)  # closed from the phone
        deal = str(emu.deals[-1]["ticket"])
        await _settled(h)
        await _cycles(h)  # the execution's own cycles: no reconciliation has run yet
        async with db.connect() as conn:
            alarms = [
                r.title
                for r in await conn.execute(
                    select(incidents.c.title).where(
                        incidents.c.dedup_key.like("trading.protection_%")
                    )
                )
            ]
            mine = list(
                await conn.execute(select(orders).where(orders.c.account_id == h.env.account_id))
            )
            held = await conn.scalar(
                select(positions.c.quantity).where(positions.c.account_id == h.env.account_id)
            )
            reviews = await conn.scalar(select(func.count()).select_from(post_trade_reviews))
            told = await conn.scalar(
                select(func.count())
                .select_from(notifications)
                .where(notifications.c.kind == "closed_by_hand")
            )
        assert alarms == []  # was: "protective order CANCELLED at the venue" and "... failed"
        stops = [o for o in mine if o.purpose == "STOP_LOSS"]
        assert [o.status for o in stops] == ["CANCELLED"]  # was: three more, each REJECTED
        assert len(emu.sent) == sent  # nothing was sent to HFM after the owner's close
        (closed,) = [o for o in mine if o.purpose == "EXIT"]
        assert closed.client_order_id.endswith("-H1") and closed.status == "FILLED"
        async with db.connect() as conn:
            fid = await conn.scalar(
                select(fills.c.broker_fill_id).where(fills.c.order_id == closed.id)
            )
        assert fid == deal and held == 0
        assert reviews == 1 and told == 1  # the trade has its result; the owner is told once
        assert await h.reconcile() == ()  # and the reconciliation finds nothing left to book
        assert await h.book("CASH", "USD") + await h.book("UNMANAGED", "USD") == emu.balance


async def test_a_hand_close_booked_while_its_stop_is_settled_still_gets_its_result(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S141b's review: one job books the owner's close while another settles that trade's stop.
    Each saw the other's half unfinished and left the result to it, so the trade had none: it
    never counted in the losses in a row, nor in the robot's day."""
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        await _weekday(h)
        ticket = await _system_buy(h)
        emu.by_hand("SELL", "0.01", position=ticket)
        await _settled(h)
        real = reconcile.record
        left: list[bool] = []

        async def then_the_stop_is_settled(conn: Any, **kw: Any) -> Any:
            if kw["action"] == "trade.closed_by_hand" and not left:
                async with db.transaction() as other:
                    (stop,) = [
                        o
                        for o in await order_book.list_orders(
                            other, account_id=h.env.account_id, statuses=NON_TERMINAL
                        )
                        if o.purpose == "STOP_LOSS"
                    ]
                    now = h.env.clock.now()
                    await order_book.transition(
                        other,
                        stop,
                        order_book.S.CANCELLED,
                        source=order_book.Source.BROKER,
                        now=now,
                    )
                    assert stop.intent_id is not None
                    left.append(
                        await create_review_if_closed(other, intent_id=stop.intent_id, now=now)
                    )
            return await real(conn, **kw)

        monkeypatch.setattr(reconcile, "record", then_the_stop_is_settled)
        (closed,) = await h.adapter.hand_closes(h.env.account_id)  # the stop still open here
        async with db.connect() as conn:
            account = await get_account(conn, account_id=h.env.account_id)
        assert await reconcile.adopt_venue_close(db, h.env.clock, account, closed)
        assert left == [False]  # the close was not booked yet when its stop was settled
        async with db.connect() as conn:
            assert await conn.scalar(select(func.count()).select_from(post_trade_reviews)) == 1


async def _stop_alarm(db: Database, h: Hfm, key: str) -> None:
    """A CRITICAL stop alarm under ``key``, as the protection step writes it."""
    async with db.transaction() as conn:
        await raise_incident(
            conn,
            dedup_key=key,
            category=Category.TRADING,
            alert=Alert(
                title="protective order blocked by risk checks",
                severity="CRITICAL",
                what_happened="The approved protective order could not be placed.",
                verified="The position exists; the protective order was not sent.",
                uncertain="Whether the blocking condition clears by itself.",
                risk_now="The position is NOT protected by an active stop.",
                action_taken="Protection marked DEGRADED.",
                owner_action="Check the failed check on the order page.",
            ),
            now=h.env.clock.now(),
        )


async def _alarm_status(db: Database, key: str) -> tuple[str, str | None]:
    async with db.connect() as conn:
        row = (
            await conn.execute(
                select(incidents.c.status, incidents.c.resolution).where(
                    incidents.c.dedup_key == key
                )
            )
        ).one()
    return row.status, row.resolution


async def test_a_stop_alarm_of_a_trade_that_is_closed_ends_by_itself(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """S88. Production, 2026-11-12 14:25 UTC: the owner closed their test trade by hand; a
    CRITICAL "protective order blocked by risk checks" was written a moment after HFM's deal
    was booked, so the booking never ended it, and the portal can only acknowledge an alarm.
    It stood, saying the position was unprotected, for a trade that was closed. Such an alarm
    now ends once the trade holds nothing; one for a trade still open stays."""
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        await _weekday(h)
        ticket = await _system_buy(h)
        async with db.connect() as conn:
            (first,) = list(
                await conn.scalars(select(orders.c.intent_id).where(orders.c.purpose == "ENTRY"))
            )
        open_key = f"trading.protection_blocked:{first}"
        await _stop_alarm(db, h, open_key)
        await _cycles(h)
        assert (await _alarm_status(db, open_key))[0] == "OPEN"  # the trade is open: it stays
        emu.by_hand("SELL", "0.01", position=ticket)  # closed from the phone
        await _settled(h)
        await _cycles(h)  # HFM's deal is booked, and that ends the alarm (S71)
        assert (await _alarm_status(db, open_key))[0] == "RESOLVED"
        # The alarm written just after the booking: nothing else would ever end it.
        for kind in ("protection_blocked", "protection_degraded", "unprotected_remainder"):
            await _stop_alarm(db, h, f"trading.{kind}:{first}")
        await _cycles(h, 1)
        for kind in ("protection_blocked", "protection_degraded", "unprotected_remainder"):
            status, why = await _alarm_status_latest(db, f"trading.{kind}:{first}")
            assert status == "RESOLVED", kind
            assert why == "the trade is closed: nothing of it is held any more"
        assert await h.reconcile() == ()


async def _alarm_status_latest(db: Database, key: str) -> tuple[str, str | None]:
    async with db.connect() as conn:
        row = (
            await conn.execute(
                select(incidents.c.status, incidents.c.resolution)
                .where(incidents.c.dedup_key == key)
                .order_by(incidents.c.opened_at.desc(), incidents.c.id.desc())
                .limit(1)
            )
        ).one()
    return row.status, row.resolution


async def test_the_systems_stop_out_tagged_by_hand_stays_the_systems(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """HFM may tag the deal of a stop-out with magic 0, as it tagged the owner's stop-out."""
    emu = MT5Emulator(sl_deal_magic_zero=True)
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        await _weekday(h)
        await _system_buy(h)
        emu.move("XAUUSD", "3950.00", "3950.30")  # below the stop 3 % down
        assert not emu.positions and emu.deals[-1]["magic"] == 0
        await _settled(h)
        await _cycles(h)
        async with db.connect() as conn:
            stop = await conn.scalar(
                select(orders.c.status).where(
                    orders.c.account_id == h.env.account_id, orders.c.purpose == "STOP_LOSS"
                )
            )
        assert stop == "FILLED"
        assert await h.reconcile() == ()
        home = await _home(h)
        assert home.own_deals == 0 and home.own_open == 0


# HFM's real report of 2026-11-04 07:10 UTC (the owner's trades from the MT5 app; prices and
# results as HFM reported them, no account details): every deal and the open sell are theirs.
REPORT_2026_11_04 = {
    "deals": [
        {"ticket": t, "position_id": pid, "type": ty, "entry": e, "magic": 0, "reason": r}
        for t, pid, ty, e, r in (
            (1236348936, 1434268512, 0, 0, 1),
            (1236353428, 1434282494, 0, 0, 1),
            (1236355660, 1434282494, 1, 1, 1),
            (1236358902, 1434268512, 1, 1, 4),  # its stop-loss, tagged magic 0
            (1236360366, 1434308629, 0, 0, 1),
            (1236363720, 1434308629, 1, 1, 4),
            (1236364693, 1434325206, 0, 0, 1),
            (1236366107, 1434325206, 1, 1, 4),
            (1236366943, 1434336834, 1, 0, 1),  # a sell that opens a short
        )
    ],
    "positions": [{"ticket": 1434336834, "type": 1, "magic": 0, "sl": "0.0"}],
}


def test_hfms_real_report_of_the_owners_trades_is_all_theirs() -> None:
    deals, positions = by_hand(REPORT_2026_11_04)
    assert len(deals) == 9 and positions == {1434336834}
    # A system position beside them stays the system's, its magic-0 stop-out too.
    report = {
        "deals": [
            *REPORT_2026_11_04["deals"],
            {"ticket": 1, "position_id": 9, "type": 0, "entry": 0, "magic": 77, "reason": 3},
            {"ticket": 2, "position_id": 9, "type": 1, "entry": 1, "magic": 0, "reason": 4},
        ],
        "positions": REPORT_2026_11_04["positions"],
    }
    deals, _ = by_hand(report)
    assert 1 not in deals and 2 not in deals and len(deals) == 9


async def test_a_trade_by_hand_without_a_stop_is_said_and_where_to_fix_it(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    emu = MT5Emulator()
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        await _weekday(h)
        emu.by_hand("BUY", "0.02")  # no stop-loss
        await _settled(h)
        assert await h.reconcile() == ()
        home = await _home(h)
    protected = next(a for a in home.answers if a.question == "Is my money protected?")
    assert protected.ok is False and home.status == "PROBLEM"
    (alert,) = [a for a in home.attention if a.startswith("Your manual BUY 0.02 lot of XAUUSD")]
    assert "(ticket " in alert and alert.endswith(
        "has NO stop-loss at HFM: set one in MT5, or close it. The system does not touch it."
    )
    protection = next(a for a in home.statuses if a.question == "RISK PROTECTION VERIFIED")
    assert protection.ok is False and home.headline == "NEEDS ATTENTION"
    assert not any("see Portfolio" in t for t in home.attention)  # Portfolio is the system's
