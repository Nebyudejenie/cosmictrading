"""S151f (ADR-061): the daily "Robot race" on the real robots, books and jobs: from the day Robot C
or D first started, once a day, after the day's report. Emulated MT5 terminals."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy import select

from cosmic.core.config import Settings
from cosmic.core.ids import uuid7
from cosmic.db.schema import notifications
from cosmic.db.schema_trading import equity_snapshots
from cosmic.notify.telegram import race_chart
from cosmic.reporting import morning, race
from cosmic.trading import mandates, venue_balance
from cosmic.trading.accounts import get_account
from cosmic.worker import jobs as worker_jobs
from cosmic.worker.registry import Registry
from tests.helpers import principal_for
from tests.mt5_emulator import COMMISSION_PER_LOT
from tests.trading.test_robots_c_d_step import (
    TERMINAL,
    Four,
    four,  # noqa: F401  (the fixture)
    start_cd,
)
from tests.trading.test_robots_on_exness import _later

pytestmark = [
    pytest.mark.keeps_binance_paused,
    pytest.mark.exness_market,
    pytest.mark.hfm_dormant,
]


async def sent(f: Four, kind: str = race.KIND) -> list[Any]:
    """The race messages written, oldest first (this owner has no Telegram linked: the portal's)."""
    n = notifications.c
    async with f.db.connect() as conn:
        rows = await conn.execute(
            select(n.payload).where(n.kind == kind).order_by(n.created_at, n.id)
        )
        return list(rows)


async def sample(f: Four, key: str, at: datetime, equity: str) -> None:
    """One of the books' 5-minute equity samples."""
    async with f.db.transaction() as conn:
        await conn.execute(
            equity_snapshots.insert().values(
                id=uuid7(),
                account_id=f.runs[key].account_id,
                taken_at=at,
                equity=D(equity),
                cash=D(equity),
                positions_value=D(0),
                price_label="DELAYED",
                is_simulated=False,
            )
        )


async def racers(f: Four) -> dict[str, race.Racer]:
    async with f.db.connect() as conn:
        return {r.robot: r for r in await race.racers(conn, f.h.env.clock.now())}


async def test_once_a_day_after_the_report_from_the_first_start_of_c_or_d(
    four: Any,  # noqa: F811
    settings: Settings,
) -> None:
    f = await four("AB")
    registry = Registry()
    worker_jobs._register_reports(registry)
    assert ("notify.robot_race", 300) in {(p.kind, p.interval_seconds) for p in registry.periodic}

    async def run(name: str) -> None:
        await registry.handlers[f"notify.{name}"](f.h.ctx, {})

    await run("daily_report")
    await run("robot_race")
    assert await racers(f) == {} and await sent(f) == []  # neither C nor D has started

    f.runs["C"] = await start_cd(f.h, settings, f.adapters, "C")
    began = f.runs["C"].granted_at
    await f.quarter()
    await f.tick("A", "C")
    await f.booked()
    for e in f.emus.values():
        e.move("XAUUSD", "4160.00", "4160.30")  # their target
        e.now_ms -= 1000
    await _later(f.h, f.emus, 2)
    await f.booked()
    await _later(f.h, f.emus, 20)
    for m in f.runs.values():
        await f.h.env.svc.reconciler.reconcile(m.account_id, trigger="closed")

    row = await racers(f)
    assert list(row) == ["A", "B", "C"]  # D never started
    for key in "AC":
        r = row[key]
        async with f.db.connect() as conn:
            (closed,) = await morning.closed_trades(conn, f.runs[key].account_id, began)
        assert closed.net > 0 and r.since == began  # A's own START was earlier: from the race's
        assert (r.won, r.lost, r.best, r.worst, r.made) == (1, 0, closed.net, None, closed.net)
        assert r.balance == D(10_000) + closed.net and r.moves == () and r.began == D(10_000)
        assert r.change == closed.net / 100 and r.open_now is None and r.note is None
    assert (row["B"].won, row["B"].lost, row["B"].made) == (0, 0, 0)
    assert row["C"].made > row["A"].made > 0  # the same signal, a larger share

    # the same day's report went out before the race began: the message still follows it, once
    await run("robot_race")
    await run("robot_race")
    (told,) = await sent(f)
    text = told.payload["text"].split("\n")
    first, last = told.payload["table"]
    assert text[1].startswith("First now: Robot C, +") and text[first + 1].startswith("C ")
    assert text[last].startswith("B ")
    assert any(x.startswith("Trades closed: A 1 · B 0 · C 1.") for x in text)

    # the next day: not before that day's report
    clock = f.h.env.clock
    f.silent.add(TERMINAL["C"])
    clock.advance(seconds=int((_tomorrow(clock.now(), 4) - clock.now()).total_seconds()))
    await run("robot_race")
    assert len(await sent(f)) == 1  # 04:00 UTC
    clock.advance(hours=2)
    await run("robot_race")
    assert len(await sent(f)) == 1  # 06:00, but no report yet
    await run("daily_report")
    await run("robot_race")
    await run("robot_race")
    assert len(await sent(f)) == 2
    # C's terminal has been silent since: its last figures are kept, and said to be old
    text = (await sent(f))[1].payload["text"].split("\n")
    assert [x for x in text if "last reported" in x] and text[first + 1].startswith("C ")


def _tomorrow(now: datetime, hour: int) -> datetime:
    return (now + timedelta(days=1)).replace(hour=hour, minute=0, second=0, microsecond=0)


async def test_the_deepest_fall_and_money_put_in(
    four: Any,  # noqa: F811
    settings: Settings,
) -> None:
    f = await four("C")
    clock, m = f.h.env.clock, f.runs["C"]
    began = m.granted_at
    actor = principal_for(f.h.env.owner, clock).actor

    async def at(after_s: int, equity: str) -> None:
        await sample(f, "C", began + timedelta(seconds=after_s), equity)

    async def now() -> int:
        return int((clock.now() - began).total_seconds())

    async def line(minutes: int) -> list[tuple[int, D]]:
        """Its line in the weekly picture, a point each so many minutes: [minute, %]."""
        r = (await racers(f))["C"]
        async with f.db.connect() as conn:
            points = await race._line(conn, r, timedelta(minutes=minutes))
        return [(int((when - began).total_seconds() // 60), pct) for when, pct in points]

    for after, equity in ((-60, "99999"), (60, "10000"), (120, "9000"), (180, "11000")):
        await at(after, equity)
    await at(240, "9350")  # 15 % below 11,000: the deepest, not the 10 % before it
    await at(300, "10500")
    assert (await racers(f))["C"].fall == D(15)
    assert await line(1) == [(1, D(0)), (2, D(-10)), (3, D(10)), (4, D("-6.5")), (5, D(5))]
    assert await line(3) == [(2, D(-10)), (5, D(5))]  # the last of each three minutes

    # 4,000 USD put in at Exness while it runs: before the owner accepts it and after, no gain,
    # no step, and no new best to fall from: it is kept apart, as R08 counts it too
    await _later(f.h, f.emus, 600)
    f.emus[TERMINAL["C"]].balance += D(4_000)
    await _later(f.h, f.emus, 10)
    await f.h.env.svc.reconciler.reconcile(m.account_id, trigger="put in")
    said = (
        "4,000.00 USD of its balance is not the robot's own money (put in, or made by your own "
        "trades there): not counted"
    )
    for accepted in (False, True):
        if accepted:
            async with f.db.transaction() as conn:
                account = await get_account(conn, account_id=m.account_id)
                await venue_balance.accept(conn, account, actor=actor, now=clock.now())
            await f.h.env.svc.reconciler.reconcile(m.account_id, trigger="accepted")
        r = (await racers(f))["C"]
        assert (r.balance, r.began, r.made, r.change) == (14_000, 10_000, 0, 0), accepted
        assert (r.note, r.moves) == (said, ()), accepted
    await at(await now() + 60, "8800")  # what it trades with: 20 % below its best of 11,000
    assert (await racers(f))["C"].fall == D(20)
    assert (await line(1))[-1][1] == D(-12)

    # a new START gives it those 4,000: no gain and no step; its fall counts from its new money
    await _later(f.h, f.emus, 600)
    async with f.db.transaction() as conn:
        account = await get_account(conn, account_id=m.account_id)
        await venue_balance.manage_all(
            conn, account, actor=actor, now=clock.now(), clock=clock, why="a new START"
        )
    then = await now()
    await at(then + 60, "14000")
    await at(then + 120, "13300")  # 5 % below the best since
    r = (await racers(f))["C"]
    assert (r.balance, r.began, r.change, r.note) == (14_000, 10_000, 0, None)
    assert [amount for _, amount in r.moves] == [D(4_000)] and r.fall == D(20)
    assert [pct for _, pct in (await line(1))[-2:]] == [D(0), D(-7)]  # of the 10,000 it began with


async def test_money_taken_out_and_the_owner_s_own_are_no_result_of_the_robot(
    four: Any,  # noqa: F811
    settings: Settings,
) -> None:
    f = await four("C")
    clock, m = f.h.env.clock, f.runs["C"]
    emu = f.emus[TERMINAL["C"]]
    emu.balance -= D(6_000)
    await _later(f.h, f.emus, 10)
    await f.h.env.svc.reconciler.reconcile(m.account_id, trigger="taken out")
    r = (await racers(f))["C"]
    assert (r.balance, r.began, r.change) == (4_000, 10_000, 0)
    assert r.note == (
        "its demo holds 6,000.00 USD less than the robot's own money (taken out, or lost by your "
        "own trades there): not counted"
    )
    await _later(f.h, f.emus, 600)  # not one of its START's own bookings any more
    async with f.db.transaction() as conn:
        account = await get_account(conn, account_id=m.account_id)
        actor = principal_for(f.h.env.owner, clock).actor
        await venue_balance.accept(conn, account, actor=actor, now=clock.now())
    await _later(f.h, f.emus, 120)
    r = (await racers(f))["C"]
    assert (r.balance, r.began, r.change, r.note) == (4_000, 10_000, 0, None)
    assert [amount for _, amount in r.moves] == [D(-6_000)]

    # MT5 off its broker still reports: its figures are the last it knew, and said to be
    emu.linked = False
    await _later(f.h, f.emus, 5)
    r = (await racers(f))["C"]
    assert r.balance == 4_000
    assert r.note == ("terminal 4 has lost its link to Exness: these are its last known figures")


async def test_a_trade_closed_in_part_by_hand_moves_nothing_until_it_is_over(
    four: Any,  # noqa: F811
) -> None:
    """The books book the part at once, the trade's own result comes with its end: what the robot
    began with, and so its change, was wrong between the two (a review of 2026-12-29)."""
    f = await four("D")
    emu, account = f.emus[TERMINAL["D"]], f.runs["D"].account_id
    await f.quarter()
    await f.tick("D")
    await f.booked()
    ((ticket, pos),) = emu.positions.items()
    entry, whole = pos.price_open, pos.volume
    half = (whole / 2).quantize(D("0.01"))

    async def after(bid: str, by_hand: D | None = None) -> race.Racer:
        for e in f.emus.values():
            e.move("XAUUSD", bid, str(D(bid) + D("0.30")))
            e.now_ms -= 1000
        if by_hand is not None:
            emu.by_hand("SELL", str(by_hand), position=ticket)
        await _later(f.h, f.emus, 2)
        await f.booked()
        await f.h.env.svc.reconciler.reconcile(account, trigger="test")
        r = (await racers(f))["D"]
        assert r.began is not None and round(r.began, 9) == 10_000
        return r

    def won(lots: D, bid: str) -> D:
        """What these lots made, sold at this price: their part of both commissions paid."""
        return lots * 100 * (D(bid) - entry) + 2 * COMMISSION_PER_LOT * lots

    r = await after("4110.00", by_hand=half)
    assert (r.made, r.change, r.by_hand) == (0, 0, 0)  # not over yet
    floating = (whole - half) * 100 * (D("4110.00") - entry)
    assert r.open_now is not None and round(r.open_now, 9) == won(half, "4110.00") + floating
    assert r.note is None

    # 4,000 USD put in while it holds the rest: said, and no gain
    emu.balance += D(4_000)
    r = await after("4111.00")
    assert (r.made, r.change) == (0, 0) and r.note is not None
    assert r.note.startswith("4,000.00 USD of its balance is not the robot's own money")

    # its target closes the rest: the whole trade counts, once, as the owner's own close
    r = await after("4160.00")
    assert not emu.positions
    total = won(half, "4110.00") + won(whole - half, "4160.00")
    assert total == emu.balance - 14_000  # as its terminal has it
    assert round(r.made, 9) == total and (r.by_hand, r.won, r.open_now) == (1, 0, None)
    assert r.change is not None and round(r.change, 9) == total / 100


async def test_monday_s_message_brings_the_week_s_picture(
    four: Any,  # noqa: F811
    settings: Settings,
) -> None:
    f = await four("CD")
    clock = f.h.env.clock
    registry = Registry()
    worker_jobs._register_reports(registry)
    began = min(m.granted_at for m in f.runs.values())
    assert began.weekday() < 6  # the race's first morning is not a Monday
    hours = ((1, "10000", "10000"), (3, "10150", "9400"), (30, "10099.60", "11250"))
    for hour, c, d in hours:
        await sample(f, "C", began + timedelta(hours=hour), c)
        await sample(f, "D", began + timedelta(hours=hour), d)

    async def morning_of(day: datetime) -> tuple[int, int]:
        """The messages and the pictures so far, after that day's jobs ran, each more than once."""
        clock.advance(seconds=int((day + timedelta(hours=6) - clock.now()).total_seconds()))
        for name in ("daily_report", "robot_race", "robot_race"):
            await registry.handlers[f"notify.{name}"](f.h.ctx, {})
        return len(await sent(f)), len(await sent(f, race.CHART_KIND))

    assert await morning_of(race.today(began) + timedelta(days=1)) == (1, 0)
    week = race.monday(began)
    assert await morning_of(week + timedelta(days=7)) == (2, 1)
    assert await morning_of(week + timedelta(days=8)) == (3, 1)
    assert await morning_of(week + timedelta(days=14)) == (4, 2)

    first = (await sent(f, race.CHART_KIND))[0].payload
    lines = {s["robot"]: s["points"] for s in first["chart"]["series"]}
    assert lines == {  # minutes since the race began, %
        "C": [[60, "0.00"], [180, "1.50"], [1800, "1.00"]],
        "D": [[60, "0.00"], [180, "-6.00"], [1800, "12.50"]],
    }
    assert first["chart"]["began"] == began.isoformat()
    assert "D +12.50% · C +1.00%." in first["text"] and "table" not in first
    assert race_chart.png(first["chart"])[:4] == b"\x89PNG"


async def test_a_robot_switched_off_stays_in_the_race(four: Any) -> None:  # noqa: F811
    f = await four("CD")
    clock = f.h.env.clock
    async with f.db.transaction() as conn:
        await mandates.revoke(
            conn,
            principal=principal_for(f.h.env.owner, clock),
            mandate_id=f.runs["D"].id,
            reason="test",
            now=clock.now(),
        )
    r = await racers(f)
    assert list(r) == ["C", "D"] and (r["C"].note, r["D"].note) == (None, "switched off")
    assert r["D"].balance == D(10_000) and r["D"].change == 0
