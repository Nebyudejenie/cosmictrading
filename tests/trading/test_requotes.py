"""The requote slice (the owner, 2026-12-22): Exness Pro fills a robot's order at the price it asked
for, within its limit, or answers "10004 requote" and fills nothing. What the system does then, end
to end: the real robots' step, the real bridge program and an emulated terminal on instant
execution.

- An entry that is requoted is over: never sent again; the robot's next signal is a new decision.
- A close that is requoted leaves the trade as it was, its stop and target at the broker all the
  time; the robot decides its close anew on its next candle.
- A trade held as several positions, of which one closes and the next is requoted: the part that
  closed is booked at once (before, only when the accounts were next compared)."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy import select

from cosmic.db.schema import notifications
from cosmic.db.schema_execution import orders as orders_t
from cosmic.db.schema_execution import post_trade_reviews
from cosmic.db.schema_trading import positions
from cosmic.notify.telegram.runner import notification_text
from cosmic.reporting import autopsy
from tests.mt5_emulator import MT5Emulator
from tests.trading.test_autopsy import _cards, _net, _price, _reviewed, _wait
from tests.trading.test_robots_c_d_step import TERMINAL, Four
from tests.trading.test_robots_c_d_step import four as four

pytestmark = [
    pytest.mark.keeps_binance_paused,
    pytest.mark.exness_market,
    pytest.mark.hfm_dormant,
]
FAR = D(5)  # past every limit: a deal asked at the old price is requoted
ASKED_ANEW = "the broker asked for a new price (a requote)"


def _deals(emu: MT5Emulator) -> list[dict[str, Any]]:
    """The deals asked of Exness, in order."""
    return [r for r in emu.sent if r["action"] == emu.TRADE_ACTION_DEAL]


async def _orders(f: Four, key: str, purpose: str) -> list[Any]:
    async with f.db.connect() as conn:
        rows = await conn.execute(
            select(orders_t)
            .where(orders_t.c.account_id == f.runs[key].account_id, orders_t.c.purpose == purpose)
            .order_by(orders_t.c.created_at, orders_t.c.id)
        )
        return list(rows)


async def _told(f: Four, kind: str) -> list[str]:
    """What the owner read on Telegram of this kind, in order."""
    async with f.db.connect() as conn:
        rows = await conn.execute(
            select(notifications.c.payload)
            .where(notifications.c.kind == kind, notifications.c.channel == "PORTAL")
            .order_by(notifications.c.created_at, notifications.c.id)
        )
    return [notification_text(kind, r.payload) for r in rows]


async def _held(f: Four, key: str) -> D:
    """What the books hold on this robot's demo."""
    async with f.db.connect() as conn:
        held = await conn.scalar(
            select(positions.c.quantity).where(positions.c.account_id == f.runs[key].account_id)
        )
    return D(held or 0)


async def _checked(f: Four, key: str) -> int:
    """The account compared with Exness's records: it agrees; how many orders' fills only this
    comparison found."""
    done = await f.h.env.svc.reconciler.reconcile(f.runs[key].account_id, trigger="test")
    assert done.passed, done.mismatches
    return done.imported


async def _opened(f: Four) -> tuple[MT5Emulator, Any]:
    """Robot A's BUY, filled and booked, 24 hours old, on a new candle."""
    emu = f.emus[TERMINAL["A"]]
    await f.quarter()
    await f.tick("A")
    await f.booked()
    (entry,) = await _orders(f, "A", "ENTRY")
    assert entry.status == "FILLED"
    await _wait(f, 24 * 3600)
    await f.quarter()
    return emu, entry


async def test_a_requoted_entry_is_over_and_the_next_signal_is_a_new_decision(four: Any) -> None:
    f = await four("A")
    emu = f.emus[TERMINAL["A"]]
    await f.quarter()
    emu.moved = FAR
    await f.tick("A")
    emu.moved = D(0)
    _price(f, D("4101.00"), *f.runs)
    await _wait(f, 1)
    (first,) = await f.intents("A")
    assert first.status == "EXECUTION_FAILED" and "10004" in first.status_reason
    (order,) = await _orders(f, "A", "ENTRY")
    assert (order.status, order.filled_qty) == ("REJECTED", 0)
    assert len(_deals(emu)) == 1 and not emu.positions
    assert await _told(f, "order_rejected") == [
        f"⛔ Robot A: its order was not placed: {ASKED_ANEW}. Nothing opened, nothing lost."
    ]
    # nothing is sent again: not on the same candle, nor by the books' own work or a check
    for _ in range(3):
        await f.tick("A")
        await f.booked()
        assert await _checked(f, "A") == 0
    assert [i.id for i in await f.intents("A")] == [first.id] and len(_deals(emu)) == 1

    # its next candle with a signal: everything anew, at the price of that moment
    for e in f.emus.values():
        e.move("XAUUSD", "4102.00", "4102.30")
    await f.quarter()
    await f.tick("A")
    await f.booked()
    _, second = await f.intents("A")
    assert second.status == "EXECUTED"
    assert second.trade_code != first.trade_code and second.limit_price > first.limit_price
    failed, filled = await _orders(f, "A", "ENTRY")
    assert (failed.status, filled.status) == ("REJECTED", "FILLED")
    assert failed.approval_id != filled.approval_id  # the first one's approval is used up
    assert failed.client_order_id != filled.client_order_id
    (pos,) = emu.positions.values()
    plan = second.management_plan
    assert (pos.price_open, pos.sl) == (D("4102.30"), D(str(plan["stop_loss"]["stop_price"])))
    assert pos.tp == D(str(plan["take_profit_price"]))
    assert pos.volume * 100 == second.quantity and len(_deals(emu)) == 2


async def test_a_requoted_close_keeps_its_stop_and_is_decided_again(four: Any) -> None:
    f = await four("A")
    emu, entry = await _opened(f)
    ((ticket, pos),) = emu.positions.items()
    before = (pos.volume, pos.sl, pos.tp)
    assert pos.sl and pos.tp
    sent = len(emu.sent)
    emu.moved = -FAR
    await f.tick("A")
    emu.moved = D(0)
    _price(f, D("4100.00"), *f.runs)
    await _wait(f, 1)
    # requoted: nothing closed, and its stop and target never left the position
    (asked,) = emu.sent[sent:]
    assert asked["action"] == emu.TRADE_ACTION_DEAL and asked["position"] == ticket
    assert (pos.volume, pos.sl, pos.tp) == before and list(emu.positions) == [ticket]
    (close,) = await _orders(f, "A", "EXIT")
    assert (close.status, close.filled_qty) == ("REJECTED", 0)
    _, exit_ = await f.intents("A")
    assert exit_.status == "EXECUTION_FAILED"
    assert await _told(f, "order_rejected") == [
        f"⛔ Robot A: its close was not done: {ASKED_ANEW}. The trade is as it was, its "
        "stop-loss untouched."
    ]
    # the books still hold it, and nothing more is sent for this candle
    for _ in range(3):
        await f.tick("A")
        await f.booked()
        assert await _checked(f, "A") == 0
    assert await _held(f, "A") == entry.filled_qty and len(emu.sent) == sent + 1
    assert (pos.volume, pos.sl, pos.tp) == before

    # its next candle: a new close, at the new price
    await f.quarter()
    await f.tick("A")
    await _reviewed(f, 1)
    assert not emu.positions and await _held(f, "A") == 0
    refused, done = await _orders(f, "A", "EXIT")
    assert (refused.status, done.status) == ("REJECTED", "FILLED")
    assert refused.client_order_id != done.client_order_id
    async with f.db.connect() as conn:
        assert await conn.scalar(select(post_trade_reviews.c.realized_pnl)) == _net(emu, ticket)
    card = (await _cards(f))["A"]
    assert (card.label, card.facts.requotes) == (autopsy.EXECUTION, 1)


def _in_two(emu: MT5Emulator, first: D) -> None:
    """The next new trade fills as two positions, ``first`` lots in one of them, each with the
    trade's stop and target (as an order filled in parts can stand on some brokers)."""
    real: Callable[[dict[str, Any]], Any] = emu._execute

    def execute(r: dict[str, Any]) -> Any:
        if r["action"] != emu.TRADE_ACTION_DEAL or r.get("position"):
            return real(r)
        emu._execute = real  # type: ignore[method-assign]
        whole = D(repr(r["volume"]))
        answer = real({**r, "volume": float(first)})
        real({**r, "volume": float(whole - first)})
        answer.volume = float(whole)
        return answer

    emu._execute = execute  # type: ignore[method-assign]


async def test_the_part_that_closed_before_a_requote_is_booked_at_once(four: Any) -> None:
    f = await four("A")
    _in_two(f.emus[TERMINAL["A"]], D("0.01"))
    emu, entry = await _opened(f)
    one, two = emu.positions.values()
    assert (one.volume, (one.volume + two.volume) * 100) == (D("0.01"), entry.filled_qty)
    rest = (two.volume, two.sl, two.tp)
    assert two.sl and two.tp
    emu.moves = [D(0), -FAR]  # the price leaves between the two closes
    await f.tick("A")
    _price(f, D("4100.00"), *f.runs)
    await _wait(f, 1)
    # the first position closed, the second was requoted: it stands with its stop and target
    assert list(emu.positions) == [two.ticket] and (two.volume, two.sl, two.tp) == rest
    # booked by the order's own answer: the accounts were not compared since
    await f.booked()
    (close,) = await _orders(f, "A", "EXIT")
    assert (close.status, close.filled_qty) == ("EXPIRED", 1)
    _, exit_ = await f.intents("A")
    assert exit_.status == "EXECUTED"
    assert exit_.status_reason == f"partially filled: closed 1 of {entry.filled_qty.normalize():f}"
    assert await _held(f, "A") == entry.filled_qty - 1 == two.volume * 100
    assert await _checked(f, "A") == 0  # nothing was left for the comparison to find
    at = D(str(emu.deals[-1]["price"])).normalize()
    assert (await _told(f, "order_fill"))[-1] == (
        f"✅ Robot A: closed (part) 1 oz at {at:,f} · Exness demo"
    )

    # its next candle closes the rest; the trade's result is both parts'
    await f.quarter()
    await f.tick("A")
    await _reviewed(f, 1)
    assert not emu.positions and await _held(f, "A") == 0
    async with f.db.connect() as conn:
        assert await conn.scalar(select(post_trade_reviews.c.realized_pnl)) == (
            _net(emu, one.ticket) + _net(emu, two.ticket)
        )
    card = (await _cards(f))["A"]
    assert (card.label, card.facts.requotes) == (autopsy.EXECUTION, 1)
