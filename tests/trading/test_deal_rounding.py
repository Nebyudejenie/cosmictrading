"""S141i (the owner's decision of 2026-12-18): Exness books each closed trade's profit in whole
cents, the books hold it exactly. That morning two of Robot B's trades closed and a third opened
within one 5-minute check: the two roundings made a cent, the check failed and Robot B was
stopped (R03) until the owner accepted Exness's balance. Each closing deal's rounding is now
booked as Exness reports it, deal by deal, with trades open or not."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import ROUND_CEILING
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema_trading import ledger_entries, ledger_txns
from cosmic.trading import ledger, venue_balance
from cosmic.trading.accounts import get_account
from cosmic.trading.brokers.mt5_bridge import HfmBridgeAdapter
from tests.helpers import principal_for
from tests.mt5_emulator import MT5Emulator
from tests.trading.test_hfm import (
    XAU,
    Hfm,
    a_quote,
    bridge_running,
    build,
    next_report,
    open_account,
    paxg,
)

ROUNDINGS = (ledger.CENT_ROUNDING, ledger.DEAL_ROUNDING)


async def _at(h: Hfm, ask: str) -> None:
    """Gold offered at ``ask`` (3 decimals, as Exness prices it), 0.30 above the bid."""
    bid = str(D(ask) - D("0.3"))
    h.env.clock.advance(seconds=2)
    h.emu.now_ms += 2_000
    h.emu.move("XAUUSD", bid, ask)
    await next_report(h.emu)
    await a_quote(h.env.db, h.env.clock, XAU, "hfm_mt5_bridge", bid, ask)
    await paxg(h.env.db, h.env.clock, "4100.10", "4100.40")


async def _buy(h: Hfm) -> None:
    """The system buys 1 oz at the ask, its stop-loss at 4,099.00 held by Exness."""
    r = await h.env.propose(
        account_alias="hfm-demo",
        instrument_key=XAU,
        quantity=D("1"),
        limit_price=D("4101.00"),
        price_band_low=D("4090.00"),
        price_band_high=D("4110.00"),
        management_plan={"stop_loss": {"stop_price": D("4099.00"), "limit_price": D("4098.00")}},
        entry_conditions="Buy 1 oz at or below 4,101.",
    )
    assert r.status == "PROPOSED", r.problems
    await h.env.approve(r.intent_id)
    for _ in range(3):  # entry sent and filled; fill imported; stop recorded on the position
        await h.env.svc.execution.run_cycle()


async def _fallen_to(h: Hfm, bid: str) -> list[str]:
    """Gold falls to ``bid``, below every stop at 4,099.00: Exness's stop-losses sell what is
    open. The closing deals, in order."""
    open_before = len(h.emu.positions)
    h.emu.move("XAUUSD", bid, str(D(bid) + D("0.3")))
    for _ in range(3):
        await h.env.svc.execution.run_cycle()
    assert not h.emu.positions
    return [str(d["ticket"]) for d in h.emu.deals[-open_before:]]


async def _stopped_out(h: Hfm, ask: str, bid: str) -> str:
    """The system buys 1 oz at ``ask``; Exness's stop-loss sells it at ``bid``. Its closing deal."""
    await _at(h, ask)
    await _buy(h)
    (deal,) = await _fallen_to(h, bid)
    return deal


async def _unread(*_a: Any, **_k: Any) -> list[Any]:
    """The check as it was before S141i: no deal's rounding is read."""
    return []


async def _roundings(h: Hfm) -> list[tuple[str, str, D]]:
    """(kind of rounding, its reference, what it added to the cash), oldest first."""
    async with h.env.db.connect() as conn:
        rows = await conn.execute(
            select(ledger_txns.c.ref_type, ledger_txns.c.ref_id, ledger_entries.c.amount)
            .join(ledger_entries, ledger_entries.c.txn_id == ledger_txns.c.id)
            .where(
                ledger_txns.c.account_id == h.env.account_id,
                ledger_txns.c.ref_type.in_(ROUNDINGS),
                ledger_entries.c.book == "CASH",
            )
            .order_by(ledger_txns.c.created_at, ledger_txns.c.id)
        )
        return [(r.ref_type, r.ref_id, r.amount) for r in rows]


async def test_each_deals_rounding_is_booked_as_exness_booked_it_with_trades_open(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    emu = MT5Emulator()
    # Whole cents, up to just under a cent above the exact result: Exness credited -1.69 for a
    # loss worth -1.698 on 2026-12-18.
    emu.cent_profits, emu.cent_rounding = True, ROUND_CEILING
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        assert await h.reconcile() == ()

        # 1. Before S141i: a trade closed, nothing open, its rounding booked as one sum. Its
        # fill is then in books that equal Exness's: never booked again.
        with monkeypatch.context() as m:
            m.setattr(HfmBridgeAdapter, "deal_roundings", _unread)
            await _stopped_out(h, "4100.989", "4098.991")  # -1.998, booked -1.99
            assert await h.reconcile() == ()
        ((kind, _, amount),) = await _roundings(h)
        assert (kind, amount) == (ledger.CENT_ROUNDING, D("0.008"))
        # 2. Two trades close and a third opens within one check, as on 2026-12-18: their
        # roundings make 1.2 cents, which the S121 sum would never book (a cent or more, and a
        # trade open). Each is booked as Exness booked it, and the check passes.
        b = await _stopped_out(h, "4100.985", "4098.991")  # -1.994, booked -1.99
        c = await _stopped_out(h, "4100.989", "4098.991")  # -1.998, booked -1.99
        # MT5 reports money as a double: Robot B's -1.93 of 2026-12-17 came as
        # -1.9300000000000002. It is still Exness's -1.99.
        (deal,) = [x for x in emu.deals if str(x["ticket"]) == c]
        deal["profit"] = -1.9900000000000002
        await next_report(emu)
        await _at(h, "4100.900")
        await _buy(h)  # open, its stop with Exness
        assert len(emu.positions) == 1
        assert await h.reconcile() == ()
        account = h.env.account_id
        assert (await _roundings(h))[1:] == [
            (ledger.DEAL_ROUNDING, f"{account}:deal:{b}", D("0.004")),
            (ledger.DEAL_ROUNDING, f"{account}:deal:{c}", D("0.008")),
        ]
        # 3. Checked again: nothing booked twice.
        assert await h.reconcile() == ()
        assert len(await _roundings(h)) == 3
        # 4. A trade the owner makes by hand is theirs, booked as Exness booked it: no rounding.
        hand = emu.by_hand("SELL", "0.01")
        h.env.clock.advance(seconds=2)
        emu.move("XAUUSD", "4099.513", "4099.813")  # above the open trade's stop
        emu.by_hand("BUY", "0.01", position=hand)
        await next_report(emu)
        assert await h.reconcile() == ()
        assert len(await _roundings(h)) == 3
        # The books hold Exness's balance to the cent.
        assert await h.book("CASH", "USD") + await h.book("UNMANAGED", "USD") == emu.balance - (
            D("4100.900")  # the open trade's ounce, bought at the ask
        )


async def test_what_happens_in_one_instant_is_told_apart(
    settings: Settings, db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Qodo's review of PR #15: a trade that closes in the very instant a check that passed
    began, but after it, is still booked; one that such an instant's sum holds is not booked
    again. The test's clock stands still between the moves of ``_at``."""
    emu = MT5Emulator()
    emu.cent_profits, emu.cent_rounding = True, ROUND_CEILING
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        # Two trades open, a check passes, and in that instant gold falls through both stops:
        # their roundings make 1.2 cents, more than the S121 sum would ever book.
        for ask in ("4100.985", "4100.989"):
            await _at(h, ask)
            await _buy(h)
        assert len(emu.positions) == 2
        assert await h.reconcile() == ()
        assert await _roundings(h) == []
        instant = h.env.clock.now()
        b, c = await _fallen_to(h, "4098.991")
        assert await h.reconcile() == ()
        account = h.env.account_id
        booked = [
            (ledger.DEAL_ROUNDING, f"{account}:deal:{b}", D("0.004")),
            (ledger.DEAL_ROUNDING, f"{account}:deal:{c}", D("0.008")),
        ]
        assert await _roundings(h) == booked
        assert h.env.clock.now() == instant
        # And a trade whose rounding a check booked as one sum (S121): checked again in that
        # same instant, its deal read now, it is not booked a second time.
        with monkeypatch.context() as m:
            m.setattr(HfmBridgeAdapter, "deal_roundings", _unread)
            await _stopped_out(h, "4100.989", "4098.991")
            assert await h.reconcile() == ()
        instant = h.env.clock.now()
        for _ in range(2):
            assert await h.reconcile() == ()
        assert h.env.clock.now() == instant
        *earlier, (kind, _, amount) = await _roundings(h)
        assert earlier == booked
        assert (kind, amount) == (ledger.CENT_ROUNDING, D("0.008"))


@pytest.mark.parametrize("before_ms", [0, 20])
async def test_an_acceptance_holds_what_closed_before_it(
    settings: Settings,
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    before_ms: int,
) -> None:
    """Qodo's second review of PR #15: the portal books the owner's acceptance, the worker the
    trades, and two programs' IDs do not say which came first. A trade closes and the owner
    accepts Exness's balance in the same instant, or the portal had taken its time 20 ms before
    and waited: the trade is in the balance accepted, its rounding is not booked again."""
    emu = MT5Emulator()
    emu.cent_profits, emu.cent_rounding = True, ROUND_CEILING
    h = await build(settings, db, emu)
    async with bridge_running(db, h.env.clock, emu, tmp_path):
        await open_account(h)
        await _at(h, "4100.989")
        await _buy(h)
        emu.balance += D("5.00")  # money put in from outside: the check fails on it alone
        await next_report(emu)
        assert len(await h.reconcile()) == 1
        await _fallen_to(h, "4098.991")  # -1.998, booked -1.99
        await next_report(emu)
        mine = ledger.uuid7
        with monkeypatch.context() as m:  # the other program's ID, which sorts before the fill's
            m.setattr(ledger, "uuid7", lambda: uuid.UUID(int=mine().int - (3_600_000 << 80)))
            async with db.transaction() as conn:
                account = await get_account(conn, account_id=h.env.account_id)
                await venue_balance.accept(
                    conn,
                    account,
                    actor=principal_for(h.env.owner, h.env.clock).actor,
                    now=h.env.clock.now() - timedelta(milliseconds=before_ms),
                )
        assert await h.reconcile() == ()
        assert await _roundings(h) == []
        assert await h.book("CASH", "USD") + await h.book("UNMANAGED", "USD") == emu.balance
