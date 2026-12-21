"""S141k (Qodo's sixth review of PR #10): an order the portal has recorded as not sent is never
sent afterwards, however long the terminal stays away and however far ahead the next news window
is. Since the news guard an entry carries that window's start as the latest moment it may leave;
on its own that kept an order the terminal had not fetched waiting for days. And an order is
judged at the moment it is handed to its terminal, never by when the report that carries it came
(an independent review of S141k)."""

from __future__ import annotations

import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema import notifications
from cosmic.db.schema_execution import orders
from cosmic.db.schema_trading import bridge_commands
from cosmic.trading import bridge_sync, news
from cosmic.trading.bridge_sync import _claim
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS, COMMAND_TTL, HfmBridgeAdapter
from cosmic.web.app import create_app
from tests.helpers import client_for, csrf_from, full_login
from tests.trading.test_exness_demo import (
    _demo_bridge,
    _intents,
    _later,
    _reported,
    _services,
    _set_up,
)
from tests.trading.test_hfm import Hfm

NOT_TAKEN = "not sent: the venue was unavailable (the bridge did not take the request in time)"


async def _entry_orders(db: Database, intent_id: uuid.UUID) -> list[Any]:
    async with db.connect() as conn:
        return list(
            await conn.execute(
                select(orders).where(orders.c.intent_id == intent_id, orders.c.purpose == "ENTRY")
            )
        )


async def _submit(db: Database, client_order_id: str) -> Any:
    """The order's one SUBMIT command to terminal 3's bridge."""
    async with db.connect() as conn:
        (command,) = list(
            await conn.execute(
                select(bridge_commands).where(
                    bridge_commands.c.bridge == BRIDGE_EXNESS,
                    bridge_commands.c.kind == "SUBMIT",
                    bridge_commands.c.payload["client_order_id"].astext == client_order_id,
                )
            )
        )
    return command


async def _approved_by_hand(h: Hfm, settings: Settings, db: Database) -> Any:
    """The owner's SELL on the Manual Trading page, approved with their code; not sent yet."""
    async with client_for(create_app(settings, db=db, clock=h.env.clock)) as c:
        await full_login(c, h.env.owner, h.env.clock)
        page = (await c.get("/manual/demo")).text
        r = await c.post("/manual/demo/trade", data={"csrf_token": csrf_from(page), "side": "SELL"})
        assert r.status_code == 303, r.text
    (entry,) = await _intents(db)
    await h.env.approve(entry.id)
    return entry


@pytest.mark.parametrize("back_after", [5, 40], ids=["within-its-20-s", "40-s-later"])
async def test_an_order_recorded_as_not_sent_never_reaches_exness_later(
    settings: Settings,
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    back_after: int,
) -> None:
    """Back within the order's own 20 seconds, only its withdrawal keeps it from the terminal;
    40 seconds later its time is over as well."""
    h, emu, adapter, svc = await _services(settings, db)
    async with _demo_bridge(h, emu, tmp_path):
        await _set_up(h, emu, adapter, settings, db)
        # the next news is four days ahead, as on 2026-12-19
        release = news.release(news.GDP_PCE, h.env.clock.now() + timedelta(days=4))
        monkeypatch.setattr(news, "RELEASES", (release,))
        entry = await _approved_by_hand(h, settings, db)
    # The terminal has just reported, and now stops: the owner's trade is asked for and waits.
    adapter.wait = timedelta(milliseconds=300)
    sent = len(emu.sent)
    await svc.execution.run_cycle()
    (order,) = await _entry_orders(db, entry.id)
    assert order.status == "REJECTED"  # the owner is told it was not sent
    # withdrawn as it is given up, before it is called unsent: from then on no bridge can take it
    command = await _submit(db, order.client_order_id)
    assert command.status == "EXPIRED" and command.sent_at is None
    assert command.finished_at == h.env.clock.now()
    async with db.connect() as conn:
        told = set(
            await conn.scalars(
                select(notifications.c.payload["reason"].astext).where(
                    notifications.c.kind == "order_rejected",
                    notifications.c.payload["client_order_id"].astext == order.client_order_id,
                )
            )
        )
    assert told == {NOT_TAKEN}  # never handed out, and said so
    # The terminal is back.
    h.env.clock.advance(seconds=back_after)
    emu.now_ms += back_after * 1000
    async with _demo_bridge(h, emu, tmp_path):
        await _later(h, emu, 1)
        await _later(h, emu, 1)
    assert len(emu.sent) == sent and not emu.positions  # and it never is
    command = await _submit(db, order.client_order_id)
    assert command.status == "EXPIRED" and command.sent_at is None
    # it never waited longer than any other command, with no news for four days
    assert command.expires_at - command.created_at == COMMAND_TTL
    assert int(command.payload["ttl_ms"]) == COMMAND_TTL.total_seconds() * 1000


async def test_an_order_taken_as_it_is_given_up_is_unknown_never_called_unsent(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The terminal fetches the order in the very moment the server stops waiting for it. It may
    have been sent: the order's outcome is unknown, to be read from Exness, and it is never
    recorded as not sent."""
    h, emu, adapter, svc = await _services(settings, db)
    async with _demo_bridge(h, emu, tmp_path):
        await _set_up(h, emu, adapter, settings, db)
        entry = await _approved_by_hand(h, settings, db)
    adapter.wait = timedelta(0)
    real = HfmBridgeAdapter._taken_back
    taken: list[dict[str, Any]] = []

    async def as_it_is_fetched(self: HfmBridgeAdapter, command_id: uuid.UUID) -> bool:
        taken.extend(await _claim(db, BRIDGE_EXNESS, h.env.clock.now(), settings, trading=True))
        return await real(self, command_id)

    monkeypatch.setattr(HfmBridgeAdapter, "_taken_back", as_it_is_fetched)
    await svc.execution.run_cycle()
    assert [c["kind"] for c in taken] == ["SUBMIT"]
    (order,) = await _entry_orders(db, entry.id)
    assert order.status == "UNKNOWN_ORDER_STATE"


async def test_an_order_is_judged_when_it_is_handed_out_never_when_its_report_came(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A report is stored before the orders it carries are handed out, and that takes time. An
    order whose time ran out meanwhile is late: it is never handed out with what was left of it
    when the report came (an independent review of S141k; the code before sent it)."""
    h, emu, adapter, svc = await _services(settings, db)
    async with _demo_bridge(h, emu, tmp_path):
        await _set_up(h, emu, adapter, settings, db)
        entry = await _approved_by_hand(h, settings, db)

    async def left_waiting(self: HfmBridgeAdapter, command_id: uuid.UUID) -> bool:
        return True  # given up, not withdrawn: only the report path decides what is handed out

    monkeypatch.setattr(HfmBridgeAdapter, "_taken_back", left_waiting)
    adapter.wait = timedelta(milliseconds=300)
    await svc.execution.run_cycle()
    (order,) = await _entry_orders(db, entry.id)
    async with db.transaction() as conn:  # half a second left: a robot's order near its end
        await conn.execute(
            update(bridge_commands)
            .where(bridge_commands.c.kind == "SUBMIT", bridge_commands.c.status == "PENDING")
            .values(expires_at=h.env.clock.now() + timedelta(milliseconds=500))
        )
    real, slow = bridge_sync._candles, [True]

    async def slow_store(*args: Any, **kwargs: Any) -> None:
        await real(*args, **kwargs)
        if slow:  # the first report of the terminal, back, takes a second to store
            slow.clear()
            h.env.clock.advance(seconds=1)

    monkeypatch.setattr(bridge_sync, "_candles", slow_store)
    sent = len(emu.sent)
    async with _demo_bridge(h, emu, tmp_path):
        await _reported(h, emu)
    assert not slow  # that report was stored slowly
    assert len(emu.sent) == sent and not emu.positions  # the late order was not handed out
    command = await _submit(db, order.client_order_id)
    assert command.status == "EXPIRED" and command.sent_at is None
