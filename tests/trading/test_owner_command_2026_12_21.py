"""The owner's command of 2026-12-21: "Both robots trade NOW on their demos, with the balance they
have." Robot B had stood still since 2026-12-18 12:25 UTC at 65.29 USD: its smallest trade (1
ounce, 2.00 USD at its stop here) was 3.06 % of its money, over the 3 % a demo allowed the broker's
smallest trade. A demo now allows it up to its ceiling, 5 %: never more than any trade may risk.
Robot A's option a) is tested with its rule (``tests/unit/test_gold_trend_buy.py``)."""

from __future__ import annotations

from decimal import Decimal as D
from pathlib import Path

import pytest
from sqlalchemy import select

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema_execution import trade_intents
from cosmic.gold import robot_setup
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_1
from tests.trading.test_robot_b_cap import _decide
from tests.trading.test_robots_on_exness import _exness_world, _start, _terminals

pytestmark = [pytest.mark.keeps_binance_paused, pytest.mark.exness_market]


@pytest.mark.parametrize(("money", "trades"), [("65.29", True), ("40.00", True), ("39.99", False)])
async def test_robot_b_trades_its_smallest_trade_with_the_money_it_has(
    settings: Settings, db: Database, tmp_path: Path, money: str, trades: bool
) -> None:
    """At its 65.29 USD of 2026-12-18 it buys 1 ounce, Exness holding its stop and target; down to
    40.00 (2.00 is 5 %) too; one cent under that its own size still refuses, and says why."""
    h, emus, adapters, w = await _exness_world(settings, db)
    t1 = emus[BRIDGE_EXNESS_1]
    t1.balance = D(money)
    async with _terminals(h, emus, tmp_path):
        m = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        decided = await _decide(h, w, emus)
        if trades:
            assert decided == [f"{m.id}:PROPOSED"]
            for _ in range(4):
                await h.env.svc.execution.run_cycle()
            (pos,) = t1.positions.values()
            assert pos.volume == D("0.01") and pos.sl is not None and pos.tp is not None
    if not trades:
        (said,) = decided
        assert said.startswith(f"{m.id}:WAIT (WAIT — the robot's own size: ")
        assert "the smallest trade would risk 5.00 %, over 5.00 %" in said
        return
    async with db.connect() as conn:
        (intent,) = list(
            await conn.execute(
                select(trade_intents).where(
                    trade_intents.c.details["mandate_id"].astext == str(m.id)
                )
            )
        )
    sized = intent.details["adaptive_risk"]
    assert (sized["mode"], sized["branch"], sized["quantity"]) == ("ENFORCE", "MIN_LOT", "1")
    assert "a demo allows it up to 5.00 %" in sized["reason"]
