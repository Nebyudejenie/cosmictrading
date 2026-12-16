"""S141f: Robot B reads what its past trades still hold at every candle, in one statement
(``proposals.available_by_intent``). That statement reads its tables a fixed number of times
(orders twice, fills once), sums them by trade once, and keeps the sums (``MATERIALIZED``), so no
plan can make them again for every trade. Nothing inside it refers to the outer row: a subquery
tied to each trade read the whole orders table once for every past trade, so the step would have
slowed again with the square of its trades (found on production's own query plan, 2026-12-16). Its
values are checked against
``entry_available`` after every trading test (tests/trading/conftest.py), and its growth by
tests/trading/test_robot_b_speed.py."""

from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from cosmic.gold import hfm_demo
from cosmic.trading.proposals import available_by_intent


def _sql(stmt: Any) -> str:
    return " ".join(str(stmt.compile(dialect=postgresql.dialect())).split())


@pytest.mark.parametrize("statement", [hfm_demo._HELD, hfm_demo._HELD_ON_A_SIDE])
def test_what_the_past_trades_hold_is_summed_once_not_once_a_trade(statement: Any) -> None:
    sql = _sql(statement)
    start, end = "WITH held AS MATERIALIZED (SELECT", ") SELECT trade_intents.id"
    assert sql.startswith(start), sql  # summed once and kept, whatever the plan
    inside = sql[: sql.index(end)]
    assert "JOIN held ON held.intent_id = trade_intents.id" in sql[len(inside) :], sql
    assert "trade_intents." not in inside, sql  # only its own alias (``held_e``)
    assert sql.count("FROM orders") == 2 and sql.count("JOIN fills") == 1, sql
    assert "GROUP BY held_parts.intent_id HAVING sum(held_parts.quantity) >" in inside, sql


def test_every_trade_is_given_when_those_that_hold_nothing_are_asked_for_too() -> None:
    every = available_by_intent()
    sql = _sql(select(every.c.intent_id, every.c.available))
    assert "HAVING" not in sql and "UNION ALL" in sql, sql
