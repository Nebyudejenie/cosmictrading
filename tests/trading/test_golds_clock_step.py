"""GC-2 (Gold's Clock, ADR-065): its one BUY a day at 11:00 New York and its way out at 02:00, on
Robot B's own demo. Through the robots' real loop, the real bridge program and emulated MT5
terminals."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy import select

from cosmic.core.ids import uuid7
from cosmic.db.schema import incidents
from cosmic.db.schema_trading import equity_snapshots
from cosmic.gold import controls, golds_clock_step
from cosmic.gold import golds_clock as rule
from cosmic.gold import jobs as gold_jobs
from cosmic.trading import context_builder, news
from tests.trading.golds_clock_world import (
    BRIDGE_EXNESS_1,
    BRIDGE_EXNESS_2,
    OUNCES,
    STOP,
    TARGET,
    clock_world,  # noqa: F401  (the fixture)
    utc,
)

pytestmark = [
    pytest.mark.keeps_binance_paused,
    pytest.mark.exness_market,
    pytest.mark.hfm_dormant,
]
FAR = D(5)  # past every limit: a deal asked at the old price is requoted


async def test_it_buys_once_at_11_and_closes_at_02_new_york(clock_world: Any) -> None:  # noqa: F811
    f = await clock_world()
    for early in ("2026-10-14 14:59:58", "2026-10-14 15:00:03"):
        await f.look(early)
        assert await f.rows() == [] and await f.orders() == []

    await f.look("2026-10-14 15:00:05")
    (row,) = await f.rows()
    assert (row.bar, row.decision, row.action) == (utc("2026-10-14 15:00:05"), "BUY", "PROPOSED")
    assert (row.ounces, row.stop_distance) == (OUNCES, D(90)), row.reasons
    (order,) = await f.orders()
    (i,) = await f.intents()
    assert (i.side, i.effect, i.quantity) == ("BUY", "OPEN", OUNCES)
    plan = i.management_plan
    assert D(plan["stop_loss"]["stop_price"]) == STOP and D(plan["take_profit_price"]) == TARGET
    (pos,) = f.emu.positions.values()
    assert (pos.volume * 100, pos.sl, pos.tp, pos.long) == (OUNCES, STOP, TARGET, True)
    # handed over inside the second its decision gave it
    decided = datetime.fromisoformat(i.details["decided_at"])
    assert order.expires_at <= decided + timedelta(seconds=1)
    assert D(i.details["share_size"]["risk"]) <= D(250)  # 0.5 % of 50,000
    assert i.details["rule"] == "gold_clock" and i.details["experiment"] == rule.NO_EVIDENCE
    for words in (i.thesis, i.plain_summary):
        assert rule.NO_EVIDENCE in words and "Robot B (Gold's Clock)" in words

    # one a day: nothing more at any later look, whatever the price
    await f.booked()
    for later in ("15:00:20", "15:00:35", "15:00:50", "15:01:20", "19:30:20"):
        await f.look(f"2026-10-14 {later}")
    assert len(await f.orders()) == 1 and len(await f.rows()) == 1

    await f.set(controls.PAUSED, "paused by the owner")  # its close still runs
    for still in ("2026-10-14 22:10:20", "2026-10-15 05:59:59", "2026-10-15 06:00:04"):
        await f.look(still)
        assert f.emu.positions and len(await f.rows()) == 1
    await f.look("2026-10-15 06:00:05")
    assert not f.emu.positions
    await f.booked()
    out = (await f.rows())[-1]
    assert (out.bar, out.decision, out.action) == (utc("2026-10-15 06:00:05"), "WAIT", "EXIT")
    assert out.reasons == ["closing the buy of 2 ounces at 02:00 New York, as the rule says"]
    _, closing = await f.intents()
    assert (closing.side, closing.effect, closing.quantity, closing.status) == (
        "SELL",
        "CLOSE",
        OUNCES,
        "EXECUTED",
    )
    await f.minute("2026-10-15 06:01:00")
    assert len(await f.rows()) == 2 and len(await f.orders()) == 2
    assert golds_clock_step.LATE_ALARM not in str(await f.said())


async def test_friday_s_trade_is_kept_until_monday(clock_world: Any) -> None:  # noqa: F811
    """Over the weekend and New York's change to winter time: bought on Friday 30 October at 15:00
    UTC, out on Monday at 07:00 UTC. Sunday evening's first prices do not close it."""
    f = await clock_world()
    await f.look("2026-10-30 15:00:05")
    await f.booked()
    assert f.emu.positions
    f.shut = True
    for weekend in ("2026-10-31 06:00:05", "2026-10-31 15:00:05", "2026-11-01 16:00:05"):
        await f.look(weekend)
    f.shut = False
    for still in ("2026-11-01 23:10:20", "2026-11-02 06:00:05", "2026-11-02 06:59:59"):
        await f.look(still)
        assert f.emu.positions
    await f.look("2026-11-02 07:00:05")
    assert not f.emu.positions
    await f.booked()
    await f.look("2026-11-02 16:00:05")  # and Monday's own, at 11:00 in winter time
    assert f.emu.positions
    assert await f.acts() == [
        ("30 15:00:05", "BUY", "PROPOSED"),
        ("02 07:00:05", "WAIT", "EXIT"),
        ("02 16:00:05", "BUY", "PROPOSED"),
    ]


async def test_an_order_that_does_not_fill_is_tried_anew_at_the_next_look(
    clock_world: Any,  # noqa: F811
) -> None:
    """Exness asks for a new price (a requote): nothing opened, and the next look asks at it. Four
    looks without a fill are a day without a trade, said once; the next day buys again."""
    f = await clock_world()
    f.emu.moves = [FAR]  # the price leaves between the asking and the broker's server
    await f.look("2026-10-14 15:00:05")
    assert not f.emu.positions
    await f.booked()
    await f.look("2026-10-14 15:00:20")
    await f.booked()
    first, second = await f.intents()
    assert (first.status, second.status) == ("EXECUTION_FAILED", "EXECUTED")
    assert second.limit_price == first.limit_price + FAR
    (pos,) = f.emu.positions.values()
    assert (pos.price_open, pos.sl, pos.tp) == (D("4105.30"), STOP + FAR, TARGET + FAR)
    for later in ("15:00:35", "15:00:50", "15:01:20", "15:02:20"):
        await f.look(f"2026-10-14 {later}")
    assert await f.acts() == [
        ("14 15:00:05", "BUY", "PROPOSED"),
        ("14 15:00:20", "BUY", "PROPOSED"),
    ]
    assert await f.said("no BUY today") == []
    await f.minute("2026-10-15 06:00:00")
    assert not f.emu.positions

    f.emu.moves = [-FAR, FAR, -FAR, FAR]
    await f.minute("2026-10-15 15:00:00")
    for later in ("15:01:20", "15:02:20"):
        await f.look(f"2026-10-15 {later}")
    assert not f.emu.positions and len(await f.intents()) == 7  # two, its close, four
    day = await f.acts()
    assert day[3:] == [
        ("15 15:00:00", "BUY", "WAIT"),  # the day's own row, written after its minute
        *[(f"15 15:00:{s:02d}", "BUY", "PROPOSED") for s in rule.LOOKS],
    ]
    why = (await f.rows())[3].reasons[0]
    assert why.startswith(
        "WAIT — none of its 4 tries in the first minute after 11:00 New York filled: "
    )
    assert "requote" in why.lower() or "10004" in why
    (told,) = await f.said("no BUY today")
    assert told.startswith("ROBOT B (Gold's Clock, demo): no BUY today. None of its 4 tries")
    assert told.endswith("Its next one is due Fri 16 Oct 18:00 your time (15:00 UTC).")

    await f.look("2026-10-16 15:00:05")
    assert f.emu.positions


async def test_what_may_come_right_within_its_minute_is_waited_for(
    clock_world: Any,  # noqa: F811
) -> None:
    f = await clock_world()
    await f.go("2026-10-14 14:59:30")
    f.silent.add(BRIDGE_EXNESS_1)
    for wait in ("15:00:05", "15:00:20", "15:00:34"):
        await f.look(f"2026-10-14 {wait}")
    assert await f.rows() == [] and await f.orders() == []
    f.silent.clear()
    await f.look("2026-10-14 15:00:41")
    assert await f.acts() == [("14 15:00:35", "BUY", "PROPOSED")]
    assert f.emu.positions
    await f.booked()
    await f.minute("2026-10-15 06:00:00")

    await f.go("2026-10-15 14:59:30")
    f.silent.add(BRIDGE_EXNESS_1)
    for wait in ("15:00:05", "15:00:58"):
        await f.look(f"2026-10-15 {wait}")
    f.silent.clear()
    for later in ("15:01:00", "15:01:20", "15:02:20"):
        await f.look(f"2026-10-15 {later}")
    last = (await f.rows())[-1]
    assert (last.bar, last.decision, last.action) == (utc("2026-10-15 15:00:00"), "BUY", "WAIT")
    assert last.reasons == [
        "WAIT — in the whole first minute after 11:00 New York terminal 1 shows no fresh gold "
        "price of its own"
    ]
    assert len(await f.said("no BUY today")) == 1 and len(await f.orders()) == 2
    # the program was not there at 11:00 (its notes are lost with it)
    f.h.ctx.services.pop(gold_jobs.CLOCK_NOTES)
    await f.look("2026-10-16 17:30:20")
    last = (await f.rows())[-1]
    assert "the program did not look in the first minute after 11:00 New York" in last.reasons[0]
    assert len(await f.said("no BUY today")) == 2


async def test_what_no_second_changes_ends_the_day_at_once_with_its_reason(
    clock_world: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = await clock_world()
    told = 0

    async def day(at: str, why: str, *, says: bool) -> None:
        nonlocal told
        before = len(await f.rows())
        await f.look(f"{at} 15:00:05")
        row = (await f.rows())[-1]
        assert (row.decision, row.action) == ("BUY", "WAIT"), row.reasons
        assert why in row.reasons[0], row.reasons
        for later in ("15:00:20", "15:01:20"):
            await f.look(f"{at} {later}")
        assert len(await f.rows()) == before + 1
        told += says
        assert len(await f.said("no BUY today")) == told

    await f.set(controls.PAUSED, "paused by the owner")
    await day("2026-10-14", "WAIT — paused: paused by the owner", says=False)
    await f.set(controls.RUNNING, "resumed by the owner")

    f.missing = {date(2026, 10, 15)}  # of Thursday only the hours are stored in which it looked
    with monkeypatch.context() as patch:
        patch.setattr(news, "window_at", lambda _now: news.RELEASES[0])
        await day("2026-10-15", "WAIT — news window: ", says=True)

    await day("2026-10-16", "Thu 15 Oct", says=True)
    f.missing = set()
    f.stored_to = date(2026, 10, 12)
    await f.store()

    f.ranges = {date(2026, 10, 16): D(4000)}  # one wild day: its stop is 285.50 USD now
    await day("2026-10-19", "one ounce", says=True)
    f.ranges = {}
    f.stored_to = date(2026, 10, 12)
    await f.store()

    real = context_builder.loss_history

    async def ten(*args: Any, **kwargs: Any) -> Any:
        hwm, _ = await real(*args, **kwargs)
        return hwm, 10

    with monkeypatch.context() as patch:
        patch.setattr(context_builder, "loss_history", ten)
        for at in ("2026-10-20", "2026-10-21"):
            await day(at, "the account is locked: 10 losing trades in a row", says=False)
    assert len(await f.said("the account is locked")) == 1

    async with f.db.transaction() as conn:  # its best was 58,824: 15 % below that is 50,000.40
        await conn.execute(
            equity_snapshots.insert().values(
                id=uuid7(),
                account_id=f.run.account_id,
                taken_at=f.now,
                equity=D(58_824),
                cash=D(58_824),
                positions_value=D(0),
                price_label="DELAYED",
                is_simulated=False,
            )
        )
    await day("2026-10-22", "WAIT — stopped for good: ", says=False)
    async with f.db.connect() as conn:
        ctl = await controls.get(conn, f.run.id)
    assert ctl is not None and ctl.status == controls.LOSS_LIMIT
    await day("2026-10-23", "WAIT — ", says=False)
    assert await f.orders() == [] and await f.intents() == []


async def test_a_gap_through_its_stop_ends_the_next_day_too(clock_world: Any) -> None:  # noqa: F811
    """The stop is Exness's own work. A gap can lose more than the day's 1 %: then the next day,
    when it was lost, opens nothing; the day after does."""
    f = await clock_world()
    await f.look("2026-10-14 15:00:05")
    await f.booked()
    await f.go("2026-10-15 01:00:00")
    f.price("3840.00", "3840.30")  # 260 below the entry's bid: about 520 of its 50,000 USD
    await f.go("2026-10-15 01:00:30")
    assert not f.emu.positions
    await f.booked()
    f.price("4100.00", "4100.30")
    await f.look("2026-10-15 06:00:05")  # nothing to close
    await f.look("2026-10-15 15:00:05")
    assert [a for *_, a in await f.acts()] == ["PROPOSED", "WAIT"]
    row = (await f.rows())[-1]
    assert "daily limit" in row.reasons[0] or "loss limit" in row.reasons[0], row.reasons
    await f.look("2026-10-16 15:00:05")
    assert f.emu.positions


async def _alarms(f: Any) -> list[Any]:
    async with f.db.connect() as conn:
        rows = await conn.execute(
            select(incidents)
            .where(incidents.c.dedup_key.like(f"{golds_clock_step.LATE_ALARM}%"))
            .order_by(incidents.c.opened_at)
        )
        return list(rows)


async def test_a_close_is_tried_until_it_works_and_an_alarm_says_that_it_does_not(
    clock_world: Any,  # noqa: F811
) -> None:
    f = await clock_world()
    await f.look("2026-10-14 15:00:05")
    await f.booked()
    f.emu.moves = [-FAR, FAR] * 20  # each try is asked for a new price
    await f.minute("2026-10-15 06:00:00")
    (pos,) = f.emu.positions.values()
    assert (pos.sl, pos.tp) == (STOP, TARGET)  # held by the broker all the time
    assert [a for *_, a in await f.acts()] == ["PROPOSED", *["EXIT"] * 4]
    await f.look("2026-10-15 06:01:10")  # once a minute from here on
    assert len(await f.rows()) == 5
    for minute in ("06:01:20", "06:09:20"):
        await f.look(f"2026-10-15 {minute}")
        await f.booked()
    assert len(await f.rows()) == 7 and await _alarms(f) == []
    for minute in ("06:10:20", "06:11:20"):
        await f.look(f"2026-10-15 {minute}")
        await f.booked()
    (alarm,) = await _alarms(f)
    entry = (await f.intents())[0]
    assert (alarm.severity, alarm.category, alarm.status) == ("CRITICAL", "TRADING", "OPEN")
    assert alarm.dedup_key == f"{golds_clock_step.LATE_ALARM}{entry.id}"
    words = str(alarm.detail)
    assert f"{entry.trade_code}: Robot B's trade is still open past its time" in words
    assert "Thu 15 Oct 09:00 your time (06:00 UTC)" in words and "MT5 on terminal 1" in words
    # at 11:00 it is still there: no second trade, and its close goes on
    await f.look("2026-10-15 15:00:05")
    row = (await f.rows())[-1]
    assert (row.decision, row.action) == ("BUY", "WAIT") and "one is still open" in row.reasons[0]
    f.emu.moves = []
    await f.look("2026-10-15 15:00:20")
    assert not f.emu.positions
    await f.booked()
    await f.booked()
    (alarm,) = await _alarms(f)
    assert alarm.status == "RESOLVED"
    await f.look("2026-10-15 15:01:20")
    assert (await f.rows())[-1].action == "EXIT"  # the day has its row already


async def test_a_silent_terminal_at_its_close(clock_world: Any) -> None:  # noqa: F811
    """Terminal 1 does not answer at 02:00: said once, an alarm after ten minutes, and closed at
    the first look after it is back. While gold itself is closed there is nothing to say."""
    f = await clock_world()
    await f.look("2026-10-14 15:00:05")
    await f.booked()
    await f.go("2026-10-15 05:59:30")
    f.silent.add(BRIDGE_EXNESS_1)
    for at in ("06:00:05", "06:00:20", "06:05:20"):
        await f.look(f"2026-10-15 {at}")
    assert [a for *_, a in await f.acts()] == ["PROPOSED", "WAIT"]
    assert (
        "its time is out, and terminal 1 shows no fresh gold price"
        in (await f.rows())[1].reasons[0]
    )
    assert await _alarms(f) == []
    await f.look("2026-10-15 06:10:20")
    assert len(await _alarms(f)) == 1
    f.silent.clear()
    await f.look("2026-10-15 06:12:20")
    assert not f.emu.positions
    await f.booked()
    assert [a for *_, a in await f.acts()] == ["PROPOSED", "WAIT", "EXIT"]


async def test_over_holidays_it_waits_and_says_so_in_its_record_alone(
    clock_world: Any,  # noqa: F811
) -> None:
    """Christmas 2026, a Friday: Thursday's trade is out on Monday. New Year's Day, with nothing
    open: a day without a BUY for a reason the owner knows, written down and not sent."""
    f = await clock_world()
    await f.look("2026-12-24 16:00:05")
    await f.booked()
    f.shut = True
    for at in ("2026-12-25 07:00:05", "2026-12-25 16:00:05", "2026-12-25 16:01:20"):
        await f.look(at)
    assert f.emu.positions and len(await f.rows()) == 1
    f.shut = False
    await f.look("2026-12-28 07:00:05")
    assert not f.emu.positions
    await f.booked()
    f.shut = True
    for at in ("2027-01-01 16:00:05", "2027-01-01 16:00:50", "2027-01-01 16:01:20"):
        await f.look(at)
    last = (await f.rows())[-1]
    assert (last.bar, last.decision, last.action) == (utc("2027-01-01 16:00:00"), "WAIT", "WAIT")
    assert last.reasons == ["WAIT — gold was closed at 11:00 New York (New Year's Day)"]
    assert await f.said("no BUY today") == [] and await _alarms(f) == []


async def test_a_restart_never_sends_twice_nor_late(
    clock_world: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = await clock_world()
    services, trading = f.h.ctx.services, f.h.env.svc.execution
    real = trading.execute_intent

    async def dies(_intent: Any) -> None:
        raise RuntimeError("the worker stopped here")

    async def late(intent_id: Any) -> Any:
        f.h.env.clock.advance(seconds=1.2)
        return await real(intent_id)

    monkeypatch.setattr(trading, "execute_intent", dies)  # decided, and never handed over
    await f.look("2026-10-14 15:00:05")
    for key in (gold_jobs.CLOCK_DONE, gold_jobs.CLOCK_NOTES):
        services.pop(key)
    await f.tick()
    assert len(await f.rows()) == 1  # the same look decides once
    monkeypatch.setattr(trading, "execute_intent", late)  # handed over after its second
    await f.look("2026-10-14 15:00:20")
    await f.booked()
    assert await f.orders() == [] and not f.emu.positions
    monkeypatch.setattr(trading, "execute_intent", real)
    await f.look("2026-10-14 15:00:35")
    assert len(await f.orders()) == 1 and f.emu.positions
    services.pop(gold_jobs.CLOCK_DONE)
    await f.tick()
    await f.booked()
    await f.look("2026-10-14 15:00:50")
    first, second, third = await f.intents()
    assert third.status == "EXECUTED"
    assert {first.status, second.status}.isdisjoint({"EXECUTED", "EXECUTING", "APPROVED"})
    assert len(await f.orders()) == 1 and len(f.emu.positions) == 1


async def test_its_step_sends_its_own_order_alone_and_its_failure_stops_nothing(
    clock_world: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    f = await clock_world()

    async def everyone(*_: Any, **__: Any) -> None:
        raise AssertionError("it sent every robot's order")

    async def broken(*_: Any) -> None:
        raise RuntimeError("its step raised")

    await f.go("2026-10-14 15:00:05")
    with monkeypatch.context() as patch:
        patch.setattr(golds_clock_step, "step", broken)
        await f.tick()  # the loop goes on
    # another run's Robot A, C or D is at its own step: this one waits for the next second
    f.h.ctx.services[gold_jobs.ROBOT_STEPS] = {99.0: gold_jobs.time.monotonic() + 60}
    await gold_jobs.clock_now(f.h.ctx, 1.0)
    assert await f.rows() == []
    f.h.ctx.services[gold_jobs.ROBOT_STEPS] = {}
    monkeypatch.setattr(f.h.env.svc.execution, "execute_approved", everyone)
    await gold_jobs.clock_now(f.h.ctx, 1.0)
    assert await f.acts() == [("14 15:00:05", "BUY", "PROPOSED")]
    assert len(f.emu.positions) == 1 and not f.emus[BRIDGE_EXNESS_2].positions
