"""S141e: the trading alarms that had no test (the reliability report of 2026-12-13), on the paper
venue: a fill that does not fit our records (an oversell, the wrong way, a fee as large as the
fill), a protective stop that cannot be placed, a remainder too small for one, and an order state
that cannot be. Each reaches the portal and Telegram at once; nothing doubtful is booked."""

from __future__ import annotations

import uuid
from dataclasses import replace
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import func, select, update

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema_execution import fills, orders, paper_fills, paper_orders
from cosmic.db.schema_market import instruments
from cosmic.db.schema_trading import positions
from cosmic.market import data as md
from cosmic.trading.accounts import get_account
from cosmic.trading.brokers.base import VenueFill
from cosmic.trading.brokers.paper import PaperConfig
from cosmic.trading.fills import FillAnomalyError, apply_fill
from cosmic.trading.orders import get_order
from tests.alarms import Alarm, alarm, on_telegram, told
from tests.trading_env import BTC, Env, build_env

D = Decimal
REF = "paper-main [SIMULATED · PAPER]"  # how every alert names the account (DIR-02)


@pytest.fixture
async def env(settings: Settings, db: Database) -> Env:
    env = await build_env(settings, db)
    await on_telegram(db)
    return env


async def _traded(env: Env, **kw: Any) -> uuid.UUID:
    """A trade the owner approved, two cycles later: filled at the market, with its stop; or,
    below the market, waiting at the venue. Its intent."""
    p = await env.propose(**kw)
    assert p.status == "PROPOSED" and p.intent_id is not None, p.problems
    await env.approve(p.intent_id)
    await env.cycle(2)
    return p.intent_id


async def _order(env: Env, purpose: str) -> Any:
    async with env.db.connect() as conn:
        return (
            await conn.execute(
                select(orders)
                .where(orders.c.purpose == purpose)
                .order_by(orders.c.created_at.desc(), orders.c.id.desc())
                .limit(1)
            )
        ).first()


async def _position(env: Env) -> Any:
    async with env.db.connect() as conn:
        return (await conn.execute(select(positions))).first()


async def _venue_reports(env: Env, order: Any, **kw: Any) -> None:
    """A fill the venue reports for this order, as it stands in the venue's own list."""
    async with env.db.transaction() as conn:
        po = await conn.scalar(
            select(paper_orders.c.id).where(paper_orders.c.client_order_id == order.client_order_id)
        )
        values: dict[str, Any] = {
            "quantity": D("0.004"),
            "price": D("82700.00"),
            "fee": D(0),
            "fee_asset": "USD",
            "liquidity": "TAKER",
            "filled_at": env.clock.now(),
        }
        await conn.execute(
            paper_fills.insert().values(
                id=uuid.uuid4(),
                paper_order_id=po,
                venue_fill_id=f"reported-{uuid.uuid4()}",
                **{**values, **kw},
            )
        )


async def _refused(env: Env, key: str, title: str) -> Alarm:
    """What every fill that does not fit leaves: a critical alarm on both channels that names the
    account, the account marked as failed, and no new trade on it."""
    said = await alarm(env.db, key)
    assert said is not None
    assert (said.severity, said.category, said.status) == ("CRITICAL", "ACCOUNTING", "OPEN")
    assert said.title == f"{REF}: {title}" and said.sent == told("CRITICAL")
    assert "The fill was NOT applied" in said.says["action_taken"]
    async with env.db.connect() as conn:
        account = await get_account(conn, account_id=env.account_id)
    assert account.reconciliation_status == "FAILED"
    again = await env.propose(quantity=D("0.001"))
    assert again.status == "NON_EXECUTABLE"
    assert any(p.startswith("R15") for p in again.problems), again.problems
    return said


async def test_a_sale_larger_than_the_recorded_position_is_never_booked(env: Env) -> None:
    """Our records lost half of what was bought; then the stop sells all of it at the venue."""
    await _traded(env)
    stop = await _order(env, "STOP_LOSS")
    async with env.db.transaction() as conn:
        await conn.execute(update(positions).values(quantity=D("0.002")))
    await _venue_reports(env, stop, price=D("80950.00"))
    await env.svc.execution.sync_order(stop.id)
    said = await _refused(
        env, f"accounting.oversell:{stop.id}", "Sell fill exceeds the recorded position"
    )
    assert "Recorded position 0.002" in said.says["verified"]
    assert (await _position(env)).quantity == D("0.002")
    assert (await _order(env, "STOP_LOSS")).filled_qty == 0


async def test_a_fee_as_large_as_its_fill_is_never_booked(env: Env) -> None:
    await _traded(env, limit_price=D("82700.00"))  # below the market: it waits at the venue
    entry = await _order(env, "ENTRY")
    assert entry.status == "ACKNOWLEDGED"
    await _venue_reports(env, entry, fee=D("0.004"), fee_asset="BTC")
    await env.svc.execution.sync_order(entry.id)
    await _refused(
        env,
        f"accounting.fee_exceeds_fill:{entry.id}",
        "A fill's fee is not smaller than the quantity received",
    )
    assert await _position(env) is None
    assert (await _order(env, "ENTRY")).filled_qty == 0


@pytest.mark.parametrize(
    ("side", "purpose", "held", "asset_class", "why"),
    [
        ("BUY", "ENTRY", "-0.002", "CFD", "a long while a short is held"),
        ("BUY", "STOP_LOSS", "-0.002", "CFD", "buys back more than the short"),
        ("SELL", "ENTRY", "0.004", "CFD", "a short while a long is held"),
        ("SELL", "ENTRY", "0.004", "CRYPTO_SPOT", "a short on spot"),
    ],
)
async def test_a_fill_that_would_turn_the_position_the_wrong_way_is_never_booked(
    env: Env, side: str, purpose: str, held: str, asset_class: str, why: str
) -> None:
    await _traded(env)
    entry = await _order(env, "ENTRY")
    async with env.db.transaction() as conn:
        # A short is held only on a CFD of a simulated account (the guard of migration 0022).
        await conn.execute(
            update(instruments)
            .where(instruments.c.id == entry.instrument_id)
            .values(asset_class=asset_class)
        )
        await conn.execute(update(positions).values(quantity=D(held)))
        booked = await conn.scalar(select(func.count()).select_from(fills))
        row = replace(await get_order(conn, entry.id), side=side, purpose=purpose, filled_qty=D(0))
        inst = replace(
            await md.instrument_by_id(conn, entry.instrument_id), asset_class=asset_class
        )
        with pytest.raises(FillAnomalyError):  # as the sync meets it: it keeps the alarm (above)
            await apply_fill(
                conn,
                order=row,
                fill=VenueFill(
                    venue_fill_id="the-wrong-way",
                    client_order_id=entry.client_order_id,
                    quantity=D("0.004"),
                    price=D("83000.00"),
                    fee=D(0),
                    fee_asset="USD",
                    liquidity="TAKER",
                    filled_at=env.clock.now(),
                ),
                inst=inst,
                source="BROKER",
                now=env.clock.now(),
            )
    said = await alarm(env.db, f"accounting.direction:{entry.id}")
    assert said is not None
    assert (said.severity, said.category, said.status) == ("CRITICAL", "ACCOUNTING", "OPEN")
    assert said.title == f"{REF}: A fill would turn the position the wrong way: {why}"
    assert said.sent == told("CRITICAL") and why in said.says["what_happened"]
    assert (await _position(env)).quantity == D(held)
    async with env.db.connect() as conn:
        assert await conn.scalar(select(func.count()).select_from(fills)) == booked


async def test_a_stop_the_checks_refuse_is_said_at_once_and_placed_once_they_pass(
    env: Env,
) -> None:
    """The venue changes its price step between the order and its fill: the approved stop is on no
    step of it, so R16 refuses it. The owner hears at once that the position has no stop; it is
    tried again every cycle, and the alarm ends when the stop is in place."""
    p = await env.propose()
    assert p.status == "PROPOSED" and p.intent_id is not None, p.problems
    await env.approve(p.intent_id)
    await env.cycle(1)  # sent; the venue fills it in the next cycle

    async def step(tick: str) -> None:
        async with env.db.transaction() as conn:
            await conn.execute(
                update(instruments)
                .where(instruments.c.canonical_key == BTC)
                .values(tick_size=D(tick))
            )

    await step("7")
    await env.cycle(2)  # tried twice, said once
    key = f"trading.protection_blocked:{p.intent_id}"
    said = await alarm(env.db, key)
    assert said is not None
    assert (said.severity, said.category, said.status) == ("CRITICAL", "TRADING", "OPEN")
    assert "protective order blocked by risk checks" in said.title
    assert said.sent == told("CRITICAL") and "R16" in said.says["what_happened"]
    assert "NOT protected by an active stop" in said.says["risk_now"]
    position = await _position(env)
    assert (position.quantity, position.protection_state) == (D("0.004"), "DEGRADED")
    assert await _order(env, "STOP_LOSS") is None
    await step("0.01")
    await env.cycle(1)
    stop = await _order(env, "STOP_LOSS")
    assert (stop.status, stop.quantity) == ("ACKNOWLEDGED", D("0.004"))
    assert (await _position(env)).protection_state == "ACTIVE"
    ended = await alarm(env.db, key)
    assert ended is not None and ended.status == "RESOLVED"


async def test_a_remainder_too_small_for_a_stop_is_said_until_a_stop_covers_it(
    settings: Settings, db: Database
) -> None:
    """The first partial fill is worth 0.81 USD at its stop, under the venue's 1 USD minimum: no
    stop can be placed for it, and the owner is told. The rest fills: one stop covers everything,
    and the alarm ends with it."""
    env = await build_env(settings, db, paper_config=PaperConfig(max_fill_fraction=D(0)))
    await on_telegram(db)
    intent = await _traded(env, limit_price=D("82700.00"))
    entry = await _order(env, "ENTRY")
    await _venue_reports(env, entry, quantity=D("0.00001"))
    await env.svc.execution.run_cycle()
    key = f"trading.unprotected_remainder:{intent}"
    said = await alarm(db, key)
    assert said is not None
    assert (said.severity, said.category, said.status) == ("WARNING", "TRADING", "OPEN")
    assert "unprotected (below venue minimum)" in said.title and said.sent == told("WARNING")
    assert (await _position(env)).protection_state == "DEGRADED"
    assert await _order(env, "STOP_LOSS") is None
    await _venue_reports(env, entry, quantity=D("0.00399"))
    async with db.transaction() as conn:  # the reported fills reach the venue's own balances
        await env.svc.paper.fund(conn, env.account_id, "BTC", D("0.004"))
    await env.svc.execution.run_cycle()
    stop = await _order(env, "STOP_LOSS")
    assert (stop.status, stop.quantity) == ("ACKNOWLEDGED", D("0.004"))
    ended = await alarm(db, key)
    assert ended is not None and ended.status == "RESOLVED"


async def test_an_order_state_that_cannot_be_is_said_and_ours_is_kept(env: Env) -> None:
    """The venue confirmed a cancel; later its own list says the order was filled. The fill is
    booked (it is real money), the order's recorded end is not rewritten, and the owner is told."""
    await _traded(env, limit_price=D("82700.00"))
    entry = await _order(env, "ENTRY")
    await env.svc.execution.request_cancel(entry.id, reason="cancelled by the test")
    await env.cycle(1)
    assert (await _order(env, "ENTRY")).status == "CANCELLED"
    async with env.db.transaction() as conn:
        await conn.execute(
            update(paper_orders)
            .where(paper_orders.c.client_order_id == entry.client_order_id)
            .values(status="FILLED", filled_qty=D("0.004"))
        )
    await _venue_reports(env, entry)
    await env.svc.reconciler.reconcile(env.account_id, trigger="test")
    said = await alarm(env.db, f"trading.illegal_transition:{entry.id}")
    assert said is not None
    assert (said.severity, said.category, said.status) == ("CRITICAL", "TRADING", "OPEN")
    assert said.title == f"{REF}: Venue state FILLED cannot follow CANCELLED"
    assert said.sent == told("CRITICAL")
    after = await _order(env, "ENTRY")
    assert (after.status, after.filled_qty) == ("CANCELLED", D("0.004"))
    assert (await _position(env)).quantity == D("0.004")
