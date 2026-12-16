"""S141c: a trade the owner closed by hand in MT5 stays listed on the training page, marked, and is
no part of its statistics (Robot B's rule and the older ones are on that page)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from cosmic.reporting.gold_training import Trade, report

T0 = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


def _trade(net: str, *, minutes: int, by_owner: bool = False) -> Trade:
    return Trade(
        intent_id=uuid.uuid4(),
        rule="gold_m1",
        rule_version="gold_m1 v1",
        timeframe="M1",
        side="BUY",
        opened_at=T0 + timedelta(minutes=minutes),
        closed_at=T0 + timedelta(minutes=minutes + 2),
        ounces=D(1),
        entry=D("4100"),
        exit=D("4101"),
        spread=D("0.14"),
        stop_distance=D("1.90"),
        take_profit_distance=D("4.00"),
        planned_risk=D("2.00"),
        net=D(net),
        r_multiple=(D(net) / D("2.00")).quantize(D("0.01")),
        slippage_bps=None,
        mae=None,
        mfe=None,
        signal="",
        regime="quiet market",
        session="London",
        ai_version="none",
        account="exness-demo-1",
        by_owner=by_owner,
    )


def test_a_trade_closed_by_the_owner_is_listed_but_no_part_of_the_statistics() -> None:
    own_loss, own_win = _trade("-2.00", minutes=0), _trade("4.00", minutes=10)
    theirs = _trade("14.22", minutes=20, by_owner=True)
    r = report([own_loss, own_win, theirs], [])
    assert [t.by_owner for t in r.trades] == [False, False, True]  # all three listed
    assert r.count == 2 and r.win_rate == D("50.0") and r.net == D("2.00")
    assert r.by_owner == 1 and r.by_owner_net == D("14.22")
    assert theirs.outcome == "CLOSED BY OWNER" and own_win.outcome == "WIN"
    assert r.expectancy_r == D("0.50")  # (-1.00 + 2.00) / 2: the owner's +7.11 R left out
