"""Directive v3's switches, in one place (2026-12-06). Each is OFF, SHADOW or ENFORCE per robot
rule: SHADOW works its answer out and records it beside the robot's decision without changing
anything; ENFORCE uses it. They change only by a reviewed release the owner deploys, never at
run time, and a real account is never switched by them (``adaptive_risk.Kind``)."""

from __future__ import annotations

from enum import StrEnum
from typing import Final


class Mode(StrEnum):
    OFF = "OFF"
    SHADOW = "SHADOW"
    ENFORCE = "ENFORCE"


# capital.adaptive_risk (v3 §3), by mandate rule. S137: Robot B (gold_m1) sizes itself (the
# owner's decision 1 of v3 §11: its fixed 10 % replaced; with no measured edge that is the probe
# size). Robot A (gold_trend_buy) in SHADOW: at 100 USD its smallest trade is over every ceiling
# (Day-0 report), so ENFORCE would stop it; that waits for the owner's answer on its demo amount.
ADAPTIVE_RISK: Final[dict[str, Mode]] = {
    "gold_m1": Mode.ENFORCE,
    "gold_trend_buy": Mode.SHADOW,
}


def adaptive_risk(strategy_key: str) -> Mode:
    return ADAPTIVE_RISK.get(strategy_key, Mode.OFF)
