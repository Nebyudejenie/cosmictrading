"""S129 (the owner, 2026-11-28: "keep Robot B's HFM account separate from its future Exness account
and maintain separate performance records"): the training report keeps each demo account's
closed trades apart, beside the figures of all of them together."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from cosmic.reporting import gold_training


def _trade(account: str, net: str, k: int) -> gold_training.Trade:
    at = datetime(2026, 11, 30, 9, 0, tzinfo=UTC) + timedelta(minutes=10 * k)
    return gold_training.Trade(
        intent_id=uuid.uuid4(),
        rule="gold_m1",
        rule_version="m1-prob-1",
        timeframe="1h",
        side="BUY",
        opened_at=at,
        closed_at=at + timedelta(minutes=5),
        ounces=D(1),
        entry=D("4100.30"),
        exit=None,
        spread=D("0.14"),
        stop_distance=D("1.90"),
        take_profit_distance=D("4.00"),
        planned_risk=D("2.00"),
        net=D(net),
        r_multiple=None,
        slippage_bps=None,
        mae=None,
        mfe=None,
        signal="",
        regime="normal",
        session="London",
        ai_version="no AI opinion in force",
        account=account,
    )


def test_each_demo_accounts_record_is_kept_apart() -> None:
    trades = [
        _trade("hfm-demo", "-1.90", 0),
        _trade("hfm-demo", "4.00", 1),
        _trade("exness-demo-1", "-1.90", 2),
        _trade("exness-demo-1", "-1.90", 3),
        _trade("exness-demo-1", "-1.90", 4),
    ]
    rep = gold_training.report(trades, [])
    assert rep.count == 5  # every account together, as before
    assert set(rep.by_account) == {"hfm-demo", "exness-demo-1"}
    hfm, exness = rep.by_account["hfm-demo"], rep.by_account["exness-demo-1"]
    assert (hfm["count"], hfm["net"], hfm["win_rate"]) == (2, D("2.10"), D("50.0"))
    assert (exness["count"], exness["net"], exness["win_rate"]) == (3, D("-5.70"), D("0.0"))
    # Each account's own worst drawdown and longest losing streak, never mixed with another's.
    assert (hfm["max_drawdown"], hfm["losing_streak"]) == (D("1.90"), 1)
    assert (exness["max_drawdown"], exness["losing_streak"]) == (D("5.70"), 3)
    assert (exness["expectancy"], hfm["expectancy"]) == (D("-1.90"), D("1.05"))
