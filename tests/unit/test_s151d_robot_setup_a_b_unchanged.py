"""S151d (Robots C and D, part 4): Robot A's and Robot B's set-up unchanged.

Their set-up values (who they are, START's terms and words, their cards' anchors, the order of the
robots, on both candle feeds) were captured on af80e27 (S151c) BEFORE S151d changed a line, into
``golden_s151d_robot_setup_a_b.json``. S151d may only ADD Robot C and Robot D. Never regenerate the
file to make this pass."""

from __future__ import annotations

import dataclasses
import json
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest

from cosmic.core.errors import ConflictError
from cosmic.gold import robot_setup, trend_cd, warm
from cosmic.market import hfm_candles
from cosmic.reporting import morning
from cosmic.trading import mandates
from cosmic.trading.brokers import mt5_bridge

GOLDEN = Path(__file__).parent / "golden_s151d_robot_setup_a_b.json"
ALIASES = ("hfm-demo-2", "exness-demo-2", "exness-demo-1", "nope")


def _spec(s: robot_setup.Spec) -> dict[str, Any]:
    fields = dataclasses.asdict(s)
    assert fields.pop("profile", None) is None  # Robots C and D only
    terms = s.terms()
    return {
        "fields": fields,
        "gold": s.gold,
        "terms": terms.model_dump(mode="json"),
        "shown": s.shown(terms),
        "size_words": [s.size_words(D("10")), s.size_words("—")],
        "start": f"{s.start.__module__}.{s.start.__qualname__}",
    }


def _now(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    out: dict[str, Any] = {
        "specs": [
            _spec(s) for s in (robot_setup.ROBOT_A_HFM, robot_setup.ROBOT_A, robot_setup.ROBOT_B)
        ],
        "life": str(robot_setup.LIFE),
        "retry": str(robot_setup.RETRY),
        "hfm_demos": sorted(robot_setup.HFM_DEMOS),
    }
    for name, feed in (("HFM", hfm_candles.HFM), ("EXNESS", hfm_candles.EXNESS)):
        monkeypatch.setattr(hfm_candles, "FEED", feed)
        out[name] = {
            "first_robots": [[s.key, s.alias] for s in robot_setup.robots()[:2]],
            "robot_a": robot_setup.robot_a().alias,
            "spec_of_a": robot_setup.spec_of("ROBOT_A").alias,
            "cards": {a: robot_setup.card_of(a) for a in ALIASES},
        }
    return out


def test_robot_a_and_b_setup_values_are_as_captured_before_s151d(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _now(monkeypatch) == json.loads(GOLDEN.read_text())


@pytest.mark.parametrize(
    ("spec", "p"),
    [(robot_setup.ROBOT_C, trend_cd.ROBOT_C), (robot_setup.ROBOT_D, trend_cd.ROBOT_D)],
    ids=["C", "D"],
)
async def test_robots_c_and_d_come_from_their_profiles_and_have_no_start(
    spec: robot_setup.Spec, p: trend_cd.RobotProfile
) -> None:
    assert (spec.key, spec.name, spec.alias, spec.adapter, spec.terminal, spec.rule) == (
        p.robot,
        p.label,
        p.alias,
        p.adapter,
        p.terminal,
        p.key,
    )
    assert spec.bridge == mt5_bridge.BY_ADAPTER[spec.adapter].name
    assert spec.gold == mandates.ROBOT_CD_GOLD
    with pytest.raises(ConflictError, match="comes with its own card"):
        spec.terms()
    with pytest.raises(ConflictError, match="comes with its own card"):
        await spec.start()


def test_robots_c_and_d_open_with_their_whole_balance_when_a_start_would_take_it() -> None:
    c, d = robot_setup.ROBOT_C, robot_setup.ROBOT_D
    for money in ("10000", "12345.67", "1000000"):
        assert c.opening(D(money)) == d.opening(D(money)) == (D(money), None)
    assert c.opening(D(200)) == (D(200), None) and d.opening(D(1000)) == (D(1000), None)
    for spec, money, why in (
        (c, "0", "too little"),
        (c, "199.99", "too little"),
        (d, "999.99", "too little"),
        (d, "1000000.01", "more than"),
    ):
        managed, refused = spec.opening(D(money))
        assert managed == 0 and refused is not None and why in refused
    for spec in (robot_setup.ROBOT_A, robot_setup.ROBOT_B):
        assert spec.opening(D(10000)) == (D(100), None) and spec.opening(D(60)) == (D(60), None)


def test_every_adapter_has_its_holder_and_the_warm_up_knows_only_robots_a_and_b() -> None:
    assert set(robot_setup.HOLDERS) == set(mt5_bridge.ADAPTERS)
    assert {mandates.GOLD_TREND_BUY, mandates.GOLD_M1} == warm.WARMED


def test_news_held_counts_follow_the_robots_order(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hfm_candles, "FEED", hfm_candles.EXNESS)
    a, b, c, d = (s.rule for s in robot_setup.robots())
    assert morning.robot_order([d, b, "x", c, a]) == [a, b, c, d, "x"]
