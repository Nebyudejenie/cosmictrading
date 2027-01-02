"""GC-1 (Gold's Clock, ADR-065): who may start it, where, and what its first START begins anew.

- It is granted only on Robot B's own demo, only on the terms its START sets, only once Robot B's
  1-minute rule is closed; that demo then takes no other rule; never on a real account.
- Its first START on a demo begins that demo's count of losing trades in a row again (the owner,
  2027-01-01: "lock count starts fresh with the new run"). A later START does not, and no other
  account's count is touched."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy import select, update

from cosmic.core.config import Settings
from cosmic.core.errors import ConflictError, PermissionDeniedError
from cosmic.core.ids import uuid7
from cosmic.db.engine import Database
from cosmic.db.schema import notifications
from cosmic.db.schema_execution import post_trade_reviews, trade_intents, trading_mandates
from cosmic.db.schema_market import instruments
from cosmic.db.schema_trading import accounts
from cosmic.gold import loss_lock, robot_setup, trend_cd
from cosmic.gold.trend_cd import ROBOT_B_CLOCK, ROBOT_C
from cosmic.trading import context_builder, mandates
from cosmic.trading.accounts import get_account
from cosmic.trading.mandates import MandateTerms
from tests.helpers import principal_for
from tests.trading.test_robots_c_d_grant import OTHER_ADAPTERS, _account, _grant, _world

# The product as it ships: Exness's gold is the market data, HFM's code dormant.
pytestmark = [pytest.mark.exness_market, pytest.mark.hfm_dormant]

CLOCK, M1 = mandates.GOLD_CLOCK, mandates.GOLD_M1
NOW = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)
DEMO = ROBOT_B_CLOCK.alias


def _terms(**change: Any) -> MandateTerms:
    return trend_cd.terms_for(ROBOT_B_CLOCK, D(50_000)).model_copy(update=change)


async def _id(db: Database, alias: str) -> uuid.UUID:
    async with db.connect() as conn:
        found = await conn.scalar(select(accounts.c.id).where(accounts.c.alias == alias))
    assert found is not None
    return uuid.UUID(str(found))


async def _closed(
    db: Database, account_id: uuid.UUID, results: list[str], first: datetime, *, rule: str
) -> datetime:
    """Closed trades on an account, one a minute from ``first``; when the last was reviewed."""
    at = first
    async with db.transaction() as conn:
        gold = await conn.scalar(
            select(instruments.c.id).where(instruments.c.canonical_key == "CFD:XAU/USD@EXNESS")
        )
        for n, net in enumerate(results):
            entered, at = first + timedelta(minutes=n), first + timedelta(minutes=n, seconds=30)
            intent = uuid7()
            await conn.execute(
                trade_intents.insert().values(
                    id=intent,
                    trade_code=f"T-{intent.hex[-8:]}",
                    account_id=account_id,
                    instrument_id=gold,
                    side="BUY",
                    effect="OPEN",
                    quantity=D(1),
                    order_type="LIMIT",
                    limit_price=D(3577),
                    price_band_low=D(3570),
                    price_band_high=D(3577),
                    max_slippage_bps=D(15),
                    time_in_force="IOC",
                    management_plan={},
                    thesis="a test's trade",
                    plain_summary="a test's trade",
                    horizon="hours",
                    details={"rule": rule},
                    intent_expires_at=entered + timedelta(minutes=5),
                    created_by_kind="WORKER",
                    created_by="test",
                    status="EXECUTED",
                    is_simulated=True,
                    created_at=entered,
                    updated_at=entered,
                )
            )
            await conn.execute(
                post_trade_reviews.insert().values(
                    id=uuid7(),
                    intent_id=intent,
                    created_at=at,
                    planned={},
                    actual={},
                    assessment={},
                    realized_pnl=D(net),
                    is_simulated=True,
                )
            )
    return at


async def _streak(
    db: Database, account_id: uuid.UUID, before: datetime | None = None
) -> tuple[int, int | None]:
    """R08's count, and the one in the words of the account's lock (None: not locked)."""
    async with db.connect() as conn:
        fresh = context_builder.fresh_count(await get_account(conn, account_id=account_id))
        _, streak = await context_builder.loss_history(conn, account_id, before, fresh=fresh)
        locked = await loss_lock.of(conn, account_id)
    return streak, None if locked is None else locked.losses


# --- its grant ------------------------------------------------------------------------------


async def test_not_while_the_one_minute_rule_is_its_demos(db: Database, settings: Settings) -> None:
    _, owner = await _world(db)
    await _account(db, DEMO, ROBOT_B_CLOCK.adapter, money="50000")
    with pytest.raises(ConflictError, match="Robot B trades Exness gold automatically, on its own"):
        await _grant(db, settings, owner, _terms())


async def test_granted_on_robot_bs_own_demo_with_its_own_words(
    db: Database, settings: Settings, golds_clock: None
) -> None:
    clock, owner = await _world(db)
    await _account(db, DEMO, ROBOT_B_CLOCK.adapter, money="50000")
    async with db.transaction() as conn:
        mandate_id = await mandates.grant(
            conn, principal=principal_for(owner, clock), terms=_terms(), now=NOW, settings=settings
        )
    async with db.connect() as conn:
        row = (
            await conn.execute(select(trading_mandates).where(trading_mandates.c.id == mandate_id))
        ).one()
        told = (await conn.execute(select(notifications.c.payload["text"].astext))).scalars().all()
        assert not await mandates.tell_size_changes(conn, NOW)  # never at half size
    assert (row.strategy_key, row.risk_pct, row.capital) == (CLOCK, D("0.5"), D(50_000))
    assert (row.max_loss_per_trade, row.max_trades_per_day) == (D(500), 1)
    said = " ".join(t for t in told if t)
    assert (
        "Rule Robot B: Gold's Clock, BUY at 11:00 and out at 02:00 New York (EXPERIMENT: no "
        "evidence in the lab), Gold (Exness demo); at most 0.5 % of its balance lost a trade and "
        "never above 500.00, one trade a day, "
        "1 open positions; no new trades in a day after losing 1 % of its balance at 00:00 UTC; it "
        "stops for good 15 % below its best."
    ) in said


async def test_its_demo_takes_no_other_rule_then(
    db: Database, settings: Settings, golds_clock: None
) -> None:
    clock, owner = await _world(db)
    await _account(db, DEMO, ROBOT_B_CLOCK.adapter, money="50000")
    for key in mandates.AUTO_RULES:
        if key == CLOCK:
            continue
        why = "the owner closed this rule" if key == M1 else "this demo account is Robot B's own"
        with pytest.raises(ConflictError, match=why):
            async with db.transaction() as conn:
                await mandates.grant(
                    conn,
                    principal=principal_for(owner, clock),
                    terms=_terms(strategy_key=key),
                    now=NOW,
                    settings=settings,
                )


async def test_the_closed_rule_starts_nowhere(
    db: Database, settings: Settings, golds_clock: None
) -> None:
    _, owner = await _world(db)
    await _account(db, "exness-demo-9", "hfm_mt5_demo", money="100")
    with pytest.raises(ConflictError, match="its record is kept, and no run of it starts again"):
        await _grant(db, settings, owner, _terms(strategy_key=M1, account_alias="exness-demo-9"))


async def test_never_on_another_account(
    db: Database, settings: Settings, golds_clock: None
) -> None:
    _, owner = await _world(db)
    others = {a for a in OTHER_ADAPTERS if a != ROBOT_B_CLOCK.adapter}
    not_its_own = "on its own demo account on terminal 1 only|this demo account is Robot [CD]'s own"
    for n, adapter in enumerate([*sorted(others), ROBOT_C.adapter, trend_cd.ROBOT_D.adapter]):
        alias = f"other-{n}"
        await _account(db, alias, adapter, money="50000")
        with pytest.raises(ConflictError, match=not_its_own):
            await _grant(db, settings, owner, _terms(account_alias=alias))
    await _account(db, "paper-1", "paper", kind="PAPER", money="50000")
    with pytest.raises(ConflictError, match=not_its_own):
        await _grant(db, settings, owner, _terms(account_alias="paper-1"))
    await _account(db, "real-1", "binance_spot_live", kind="LIVE", money="50000")
    with pytest.raises(PermissionDeniedError):
        await _grant(db, settings, owner, _terms(account_alias="real-1"))


@pytest.mark.parametrize(
    "change",
    [
        {"timeframe": "1d"},
        {"mode": "ASK"},
        {"instruments": ("CFD:XAU/USD@HFM",)},
        {"capital": None},
        {"risk_pct": D("0.49")},
        {"max_open_positions": 2},
        {"max_trades_per_day": 2},
        {"total_loss_limit": D(49_999)},
        {"max_loss_per_trade": D("499.99")},
        {"daily_loss_limit": D("499.99")},
        {"days": 30},
    ],
)
async def test_only_on_the_terms_its_start_sets(
    db: Database, settings: Settings, golds_clock: None, change: dict[str, Any]
) -> None:
    _, owner = await _world(db)
    await _account(db, DEMO, ROBOT_B_CLOCK.adapter, money="50000")
    with pytest.raises(ConflictError, match="on the terms its START sets"):
        await _grant(db, settings, owner, _terms(**change))


async def test_it_starts_with_its_demos_whole_balance_only(
    db: Database, settings: Settings, golds_clock: None
) -> None:
    _, owner = await _world(db)
    await _account(db, DEMO, ROBOT_B_CLOCK.adapter, money="50000.37")
    for money in ("10000", "50000.36"):
        with pytest.raises(ConflictError, match="Robot B starts with its demo's whole balance"):
            await _grant(db, settings, owner, trend_cd.terms_for(ROBOT_B_CLOCK, D(money)))
    assert await _grant(db, settings, owner, trend_cd.terms_for(ROBOT_B_CLOCK, D("50000.37")))


# --- its count of losing trades -------------------------------------------------------------


async def test_its_first_start_begins_the_count_again_and_no_later_one(
    db: Database, settings: Settings, golds_clock: None
) -> None:
    _, owner = await _world(db)
    await _account(db, DEMO, ROBOT_B_CLOCK.adapter, money="50000")
    await _account(db, "exness-demo-2", "exness_mt5_demo_2")
    own, other = await _id(db, DEMO), await _id(db, "exness-demo-2")
    async with db.connect() as conn:
        limit = (await trend_cd.active_policy(conn))[1].max_loss_streak
    old = ["5", *["-3"] * limit]
    for account_id in (own, other):  # both demos are locked by the same losses
        await _closed(db, account_id, old, NOW - timedelta(days=3), rule=M1)
        assert await _streak(db, account_id) == (limit, limit)

    mandate_id = await _grant(db, settings, owner, _terms())  # at NOW
    assert await _streak(db, own) == (0, None)
    assert await _streak(db, other) == (limit, limit)  # Robot A's demo keeps its own count
    # as it stood before that START, the old count was the one that held
    assert (await _streak(db, own, before=NOW - timedelta(seconds=1)))[0] == limit
    # an old trade booked late stays an old trade: what counts is when it was entered
    async with db.transaction() as conn:
        late = select(trade_intents.c.id).where(trade_intents.c.account_id == own)
        late = late.order_by(trade_intents.c.created_at.desc()).limit(1)
        await conn.execute(
            update(post_trade_reviews)
            .where(post_trade_reviews.c.intent_id == late.scalar_subquery())
            .values(created_at=NOW + timedelta(minutes=1))
        )
    assert await _streak(db, own) == (0, None)

    await _closed(db, own, ["-180"] * (limit - 1), NOW + timedelta(hours=1), rule=CLOCK)
    assert await _streak(db, own) == (limit - 1, None)
    last = await _closed(db, own, ["-180"], NOW + timedelta(hours=6), rule=CLOCK)
    assert await _streak(db, own) == (limit, limit)
    async with db.connect() as conn:
        locked = await loss_lock.of(conn, own)
    assert locked is not None and locked.since == last  # since its own last trade

    # OFF and a new START: still locked
    async with db.transaction() as conn:
        await mandates.end(
            conn,
            mandate_id=mandate_id,
            status="REVOKED",
            by=robot_setup.ACTOR,
            reason="OFF",
            now=NOW + timedelta(hours=7),
        )
        again = await mandates.grant_approved_in_advance(
            conn,
            owner=owner.user_id,
            actor=robot_setup.ACTOR,
            terms=_terms(),
            now=NOW + timedelta(hours=8),
            settings=settings,
        )
    assert again != mandate_id
    assert await _streak(db, own) == (limit, limit)


async def test_a_trade_that_wins_ends_its_count(
    db: Database, settings: Settings, golds_clock: None
) -> None:
    _, owner = await _world(db)
    await _account(db, DEMO, ROBOT_B_CLOCK.adapter, money="50000")
    own = await _id(db, DEMO)
    await _closed(db, own, ["-3"] * 4, NOW - timedelta(days=3), rule=M1)
    await _grant(db, settings, owner, _terms())
    await _closed(db, own, ["-180", "-90", "40", "-10"], NOW + timedelta(hours=1), rule=CLOCK)
    assert (await _streak(db, own))[0] == 1
