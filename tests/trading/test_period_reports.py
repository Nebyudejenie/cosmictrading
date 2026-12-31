"""Weekly and monthly reports (directive Phase 10): whole periods, each account apart, the period
before for comparison, and the definitions spelled out."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import select

from cosmic.core.config import Settings
from cosmic.core.ids import uuid7
from cosmic.db.engine import Database
from cosmic.db.schema import notifications
from cosmic.db.schema_trading import equity_snapshots
from cosmic.reporting import periodic
from cosmic.reporting.periodic import (
    MONTHLY,
    WEEKLY,
    due_periods,
    last_month,
    last_week,
    period_report,
)
from cosmic.trading import ledger
from cosmic.worker.context import WorkerContext
from cosmic.worker.jobs import build_registry
from tests.trading_env import CAPTURE, Env, build_env


def test_periods_are_whole_weeks_and_months_in_utc() -> None:
    monday = datetime(2026, 10, 12, 6, 0, tzinfo=UTC)
    w = last_week(monday)
    assert (w.start, w.end) == (
        datetime(2026, 10, 5, tzinfo=UTC),
        datetime(2026, 10, 12, tzinfo=UTC),
    )
    assert w.label == "2026-W41 (Mon 05 Oct – Sun 11 Oct)"
    m = last_month(datetime(2026, 11, 1, 5, 30, tzinfo=UTC))
    assert (m.start, m.end) == (
        datetime(2026, 10, 1, tzinfo=UTC),
        datetime(2026, 11, 1, tzinfo=UTC),
    )
    assert m.label == "October 2026"
    assert [p.kind for p in due_periods(monday, 5)] == [WEEKLY]
    assert due_periods(monday.replace(hour=4), 5) == []  # before the report hour
    assert due_periods(datetime(2026, 10, 13, 6, tzinfo=UTC), 5) == []  # a Tuesday
    first = datetime(2026, 6, 1, 6, tzinfo=UTC)  # a Monday and the 1st
    assert [p.kind for p in due_periods(first, 5)] == [WEEKLY, MONTHLY]


@pytest.fixture
async def env(settings: Settings, db: Database) -> Env:
    return await build_env(settings, db)


async def sample(env: Env, at: datetime, equity: str) -> None:
    async with env.db.transaction() as conn:
        await conn.execute(
            equity_snapshots.insert().values(
                id=uuid7(),
                account_id=env.account_id,
                taken_at=at,
                equity=D(equity),
                cash=D(equity),
                positions_value=D(0),
                price_label="DELAYED",
                is_simulated=True,
            )
        )


async def test_the_weekly_report_compares_each_account_with_the_week_before(env: Env) -> None:
    p = await env.propose()
    await env.approve(p.intent_id)
    await env.cycle(2)
    env.clock.advance(seconds=5)
    await env.set_market("80990.00", "80990.50")  # the stop sells: one losing trade
    await env.cycle(2)
    await sample(env, CAPTURE - timedelta(days=7), "9900")  # the week before
    await sample(env, CAPTURE - timedelta(days=6, hours=23), "9950")
    await sample(env, CAPTURE - timedelta(hours=1), "10000")
    await sample(env, CAPTURE, "10050")  # the week's peak
    await sample(env, CAPTURE + timedelta(hours=1), "9987")
    week = last_week(datetime(2026, 10, 12, 6, 0, tzinfo=UTC))  # CAPTURE is Sat 10 Oct
    async with env.db.connect() as conn:
        text = await period_report(conn, week, env.clock.now())
    lines = text.splitlines()
    assert lines[0] == "COSMICTRADING weekly report · 2026-W41 (Mon 05 Oct – Sun 11 Oct), UTC"
    assert (
        "• paper-main [SIMULATED · PAPER] USD: equity 10,000.00 → 9,987.00 (-0.13 %; the period before: "
        "+0.51 %) · max drawdown 0.63 %"
    ) in lines
    trades = next(x for x in lines if "trade(s) closed" in x)
    assert "1 trade(s) closed (0 won, 1 lost) · realised -" in trades
    assert re.search(r"fees \d+\.\d\d USD", trades)  # cents for dollars
    assert lines[-1].startswith("Definitions: equity = cash + holdings")
    assert "NO QUALIFIED STRATEGY" in text and len(text) < 4096


async def moved(env: Env, at: datetime, amount: str) -> None:
    """Money the owner added to what the account trades with, or took out of it, as
    ``venue_balance`` books it."""
    async with env.db.transaction() as conn:
        await ledger.post(
            conn,
            account_id=env.account_id,
            kind="ADJUSTMENT_RECONCILE",
            ref_type=ledger.BALANCE_ACCEPTED,
            ref_id=f"{env.account_id}:{at.isoformat()}",
            description="the owner's own change of its money",
            entries=[
                ledger.Entry("CASH", "USD", D(amount)),
                ledger.Entry("CAPITAL", "USD", -D(amount)),
            ],
            now=at,
            is_simulated=True,
        )


async def test_money_added_is_no_profit_and_money_taken_out_is_no_loss(env: Env) -> None:
    """MR-1. Production, December 2026: Robot A's demo went from 100 to 10,000 USD on the 6th and
    its trades made 89.91 USD; the month's report would have said +9,989.91 %."""
    october = last_month(datetime(2026, 11, 1, 5, 30, tzinfo=UTC))
    sixth = october.start + timedelta(days=5, hours=15)
    for at, equity in (
        (october.start, "100"),
        (sixth, "100"),
        (sixth + timedelta(minutes=5), "10000"),
        (sixth + timedelta(days=9), "9900"),  # 1 % below its best
        (october.end - timedelta(minutes=5), "10089.91"),
    ):
        await sample(env, at, equity)
    await moved(env, sixth + timedelta(minutes=3), "9900")
    async with env.db.connect() as conn:
        lines = (await period_report(conn, october, october.end)).splitlines()
    assert (
        "• paper-main [SIMULATED · PAPER] USD: equity 100.00 → 10,089.91 (+0.90 %; the period "
        "before: UNKNOWN) · max drawdown 1.00 %"
    ) in lines
    at = lines.index("   9,900.00 USD added on 06 Oct: not counted as profit or loss")
    assert lines[at - 1].startswith("• paper-main") and lines[at + 1] == "   no trade closed"
    assert "without money added or taken out" in lines[-1]

    # November: 9,989.91 of it is taken out. Its report says no loss, and shows October's own
    # change beside it, still without the money added then.
    november = last_month(datetime(2026, 12, 1, 5, 30, tzinfo=UTC))
    for at_, equity in (
        (november.start, "10089.91"),
        (november.start + timedelta(days=1), "10089.91"),
        (november.start + timedelta(days=1, minutes=5), "100"),
        (november.end - timedelta(minutes=5), "101"),
    ):
        await sample(env, at_, equity)
    await moved(env, november.start + timedelta(days=1, minutes=3), "-9989.91")
    async with env.db.connect() as conn:
        lines = (await period_report(conn, november, november.end)).splitlines()
    assert (
        "• paper-main [SIMULATED · PAPER] USD: equity 10,089.91 → 101.00 (+1.00 %; the period "
        "before: +0.90 %) · max drawdown 0.00 %"
    ) in lines
    assert "   9,989.91 USD taken out on 02 Nov: not counted as profit or loss" in lines


async def test_money_moved_at_the_edge_of_a_period_is_no_change_in_it(env: Env) -> None:
    """A sample taken as the money is booked may hold the other money: seconds after midnight still
    the old, seconds before it already the new. The move itself belongs to the month beside."""
    november = last_month(datetime(2026, 12, 1, 5, 30, tzinfo=UTC))
    for at, equity in (
        (november.start + timedelta(seconds=10), "100"),
        (november.start + timedelta(minutes=5), "10000"),
        (november.end - timedelta(minutes=5), "10100"),
        (november.end - timedelta(seconds=10), "500"),
    ):
        await sample(env, at, equity)
    await moved(env, november.start - timedelta(seconds=20), "9900")
    await moved(env, november.end + timedelta(seconds=20), "-9600")
    async with env.db.connect() as conn:
        e = (await periodic.account_period(conn, env.account_id, november)).equity
    assert (e.first, e.last, e.change_pct, e.max_drawdown_pct) == (10_000, 10_100, 1, 0)
    assert e.moves == ()


T0 = datetime(2026, 12, 6, 15, 0, tzinfo=UTC)


def _at(minutes: float, amount: str) -> tuple[datetime, D]:
    return T0 + timedelta(minutes=minutes), D(amount)


@pytest.mark.parametrize(
    ("samples", "moves", "change", "fall"),
    [
        # no money moved: the last against the first, as before
        ([(0, "100"), (5, "110"), (10, "99")], [], "-1", "10"),
        # each stretch from the money it began with: 1 % made on 100, then 2 % on 10,000
        ([(0, "100"), (5, "101"), (10, "10000"), (15, "10200")], [(8, "9899")], "3.02", "0"),
        # a trade that lost 5 between the last sample and the move still counts
        ([(0, "100"), (5, "995")], [(3, "900")], "-5", "5"),
        # a sample beside a move may hold the money of before it, or of after it: not used
        ([(0, "100"), (5.5, "100"), (10, "10000")], [(5, "9900")], "0", "0"),
        ([(0, "10000"), (4.9, "100"), (10, "100")], [(5, "-9900")], "0", "0"),
        # two moves between two samples
        ([(0, "100"), (5, "5000")], [(2, "9900"), (3, "-5000")], "0", "0"),
        # all of it lost, then new money: what that made wins nothing of it back
        ([(0, "100"), (5, "0"), (10, "100"), (15, "150")], [(8, "100")], "-100", "100"),
        # a move before the first sample, or after the last, changes nothing in between
        ([(0, "100"), (5, "101")], [(-3, "50"), (9, "50")], "1", "0"),
        # nothing to count from
        ([(0, "0"), (5, "100")], [(3, "100")], None, "0"),
        ([], [(3, "100")], None, None),
    ],
)
def test_the_change_and_the_fall_leave_out_money_that_was_moved(
    samples: list[tuple[float, str]],
    moves: list[tuple[float, str]],
    change: str | None,
    fall: str | None,
) -> None:
    got = periodic.measured([_at(*s) for s in samples], [_at(*m) for m in moves])
    assert got.change_pct == (None if change is None else D(change))
    assert got.max_drawdown_pct == (None if fall is None else D(fall))


async def test_reports_are_sent_once_on_their_day(env: Env) -> None:
    ctx = WorkerContext(settings=env.settings, db=env.db, clock=env.clock, worker_id="t")
    job = build_registry(ctx).handlers["notify.period_reports"]
    # CAPTURE is Saturday 2026-10-10 21:06 UTC: nothing is due.
    await job(ctx, {})
    assert await env.count(notifications, notifications.c.kind.in_([WEEKLY, MONTHLY])) == 0
    env.clock.advance(seconds=int(timedelta(days=1, hours=8, minutes=24).total_seconds()))
    await job(ctx, {})  # Monday 2026-10-12 05:30 UTC: the weekly report
    await job(ctx, {})  # again the same Monday: nothing new
    async with env.db.connect() as conn:
        rows = list(await conn.execute(select(notifications).where(notifications.c.kind == WEEKLY)))
    assert len(rows) == 1 and rows[0].payload["text"].startswith("COSMICTRADING weekly report")
