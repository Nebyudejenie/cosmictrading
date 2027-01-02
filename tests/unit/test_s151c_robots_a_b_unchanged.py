"""S151c (Robots C and D, part 3): Robot A and Robot B unchanged, byte for byte.

Their pure outputs were captured on 037a65b (production 17fc323 + S151b) BEFORE S151c changed a
line, into ``golden_s151c_robots_a_b.json``: the rules' names, risk and exposure, their mandates'
day limit and every refusal text, their daily stop and room texts, their names, records and
flags (both name tables; which one applies follows the candle feed), Robot A's START terms at five amounts, its account's own limits in both runs, its stop for
good, and Robot B's own limits. S151c may only ADD Robot C's and Robot D's entries: every value
captured must come back the same. Never regenerate the file to make this pass."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

from cosmic.gold import controls, hfm_demo, learning, trend_test
from cosmic.trading import flags, mandates, policy
from cosmic.trading.mandates import Mandate, Usage, entry_refusal

GOLDEN = json.loads((Path(__file__).parent / "golden_s151c_robots_a_b.json").read_text())
NOW = datetime(2026, 12, 28, 12, tzinfo=UTC)
SINCE = datetime(2026, 12, 21, 13, 39, tzinfo=UTC)
EX = "CFD:XAU/USD@EXNESS"
A, B = mandates.GOLD_TREND_BUY, mandates.GOLD_M1


def _mandate(
    rule: str, per_trade: str, day: str, capital: str | None = None, risk: str | None = None
) -> Mandate:
    return Mandate(
        uuid.UUID(int=1),
        uuid.UUID(int=2),
        rule,
        "1h",
        (EX,),
        D(per_trade),
        5,
        1,
        D(day),
        "ACTIVE",
        uuid.UUID(int=3),
        NOW,
        NOW + timedelta(days=3650),
        None,
        None,
        capital=D(capital) if capital else None,
        risk_pct=D(risk) if risk else None,
        total_loss_limit=D(3000),
    )


def _now() -> dict[str, Any]:
    """The same values, computed by the code as it is now."""
    out: dict[str, Any] = {}
    out["AUTO_RULES"] = [list(x) for x in mandates.AUTO_RULES.items()]
    out["max_risk"] = {
        k: str(mandates.max_risk(k))
        for k in (A, B, "gold_reading", "gold_daily", "turtle_20_10", "unknown")
    }
    out["exposure"] = {
        "A": str(mandates.exposure((EX,), A, D(5))),
        "B5": str(mandates.exposure((EX,), B, D(5))),
        "B10": str(mandates.exposure((EX,), B, D(10))),
        "cfd": str(mandates.exposure((EX,), "turtle_20_10")),
        "spot": str(mandates.exposure(("SPOT:BTC/USDT@BINANCE",), "turtle_20_10")),
    }
    out["RULE_DAILY_LOSS_LIMIT"] = {k: str(v) for k, v in mandates.RULE_DAILY_LOSS_LIMIT.items()}
    out["CAP_COUNTS_FILLS"] = sorted(mandates.CAP_COUNTS_FILLS)
    out["GOLD_HFM_RULES"] = list(mandates.GOLD_HFM_RULES)
    m_a = _mandate(A, "500.00", "600.00", "10000", "5")
    m_b = _mandate(B, "9.81", "29.43", "98.11", "10")
    for name, m in (("A", m_a), ("B", m_b)):
        out[f"mandate_{name}"] = {
            "day_limit": str(m.day_limit),
            "own_day": m.own_day,
            "daily_cap": m.daily_cap,
            "money_cap": str(m.money_cap),
            "total_limit": str(m.total_limit),
        }
        out[f"refusal_{name}"] = [
            entry_refusal(m, u, loss, notional)
            for (u, loss, notional) in (
                (Usage(0, 0, D(0)), None, None),
                (Usage(0, 0, D(0)), m.max_loss_per_trade + D("0.01"), None),
                (Usage(9, 1, D(0)), D(2), None),
                (Usage(9, 0, -m.day_limit), D(2), None),
                (Usage(9, 0, -m.day_limit + D("0.01")), D(2), None),
                (Usage(0, 0, D(0), D(0), D(-2600)), D("400"), None),
                (Usage(0, 0, D(0)), D(2), D("10000000")),
            )
        ]
        ctl = controls.Controls(uuid.UUID(int=9), pause_after_losses=3)
        lim = m.day_limit
        at = controls.Results(-lim, -lim, -lim, D(0), 3, 3)
        under = controls.Results(-lim + D("0.01"), -lim + D("0.01"), -lim + D("0.01"), D(0), 0, 0)
        out[f"day_stop_{name}"] = [controls.day_stop(m, ctl, at), controls.day_stop(m, ctl, under)]
        out[f"day_room_{name}"] = [
            controls.day_room(m, under, D("0.02")),
            controls.day_room(m, under, D("0.01")),
        ]
    out["ROBOT_NAMES"] = dict(controls.ROBOT_NAMES)
    out["EXNESS_NAMES"] = dict(controls.EXNESS_NAMES)
    out["RECORDS"] = {k: repr(v) for k, v in learning.RECORDS.items()}
    out["flags"] = {
        k: [str(flags.adaptive_risk(k)), str(flags.governor(k))] for k in (A, B, "gold_reading")
    }
    terms = {
        money: trend_test.terms_for("exness-demo-2", EX, D(money)).model_dump(mode="json")
        for money in ("100", "999.99", "1000", "10000", "10076.32")
    }
    terms["hfm-default"] = trend_test.terms_for("hfm-demo-2").model_dump(mode="json")
    out["terms_for"] = terms
    out["account_limits"] = {
        "run100": trend_test.account_limits("exness-demo-2").model_dump(mode="json"),
        "learning": trend_test.account_limits(
            "exness-demo-2", learning=True, since=SINCE
        ).model_dump(mode="json"),
    }
    out["breaker"] = [
        trend_test.breaker(trend_test.BelowBest(D("10150"), D("14500"))),
        trend_test.breaker(trend_test.BelowBest(D("10150.01"), D("14500"))),
    ]
    out["is_learning"] = [
        trend_test.is_learning(_mandate(A, "1", "1", "999.99")),
        trend_test.is_learning(_mandate(A, "1", "1", "1000")),
    ]
    out["B_limits"] = hfm_demo.robot_b_limits("exness-demo-1").model_dump(mode="json")
    out["policy_consts"] = {
        k: str(getattr(policy, k))
        for k in (
            "MAX_ACCOUNT_DRAWDOWN_PCT",
            "MAX_ACCOUNT_OPEN_RISK_PCT",
            "MAX_ACCOUNT_NOTIONAL",
            "MAX_ACCOUNT_MARGIN_LEVERAGE",
            "MAX_ACCOUNT_DAILY_LOSS_PCT",
        )
    }
    read: dict[str, Any] = json.loads(json.dumps(out, default=str))
    return read


def test_every_value_of_robot_a_and_b_is_as_captured_before_s151c() -> None:
    now = _now()
    assert set(GOLDEN) == set(now)
    for key, expected in GOLDEN.items():
        got = now[key]
        if key == "AUTO_RULES":
            # Robot C's and Robot D's names are appended at the end: the first key stays the
            # default rule of the auto-trader pages, every earlier name the same.
            assert got[: len(expected)] == expected, key
        elif key in ("ROBOT_NAMES", "EXNESS_NAMES", "RECORDS", "RULE_DAILY_LOSS_LIMIT"):
            # Only additions: every entry of Robot A, Robot B and the others the same.
            assert {k: got.get(k) for k in expected} == expected, key
        elif key == "CAP_COUNTS_FILLS":  # GC-1 added Gold's Clock, Robot B's next rule
            assert [k for k in got if k != mandates.GOLD_CLOCK] == expected, key
        else:
            assert got == expected, key


def test_robot_a_and_b_keep_their_daily_limits_and_have_no_share_of_the_day() -> None:
    assert {A: D(100), B: D(30)} == mandates.RULE_DAILY_LOSS_LIMIT
