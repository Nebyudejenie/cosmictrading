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
# size). S138: Robot A (gold_trend_buy) too, on its learning run (the owner's decision of
# 2026-12-06: its demo at 10,000 USD for learning, its results in R): ``trend_test.LEARNING_FROM``.
# Its 100 USD run of 2026-11-20 stays in SHADOW (1 ounce) until the owner's new START: at 100 USD
# its smallest trade is over every ceiling, so ENFORCE would stop it.
# S151c: Robots C and D OFF, by name: they size from their own share of the balance
# (``gold.trend_cd``), never from a measured edge (the owner's answers of 2026-12-22). GC-1:
# Gold's Clock OFF too, for the same reason.
ADAPTIVE_RISK: Final[dict[str, Mode]] = {
    "gold_m1": Mode.ENFORCE,
    "gold_trend_buy": Mode.ENFORCE,
    "gold_trend_c": Mode.OFF,
    "gold_trend_d": Mode.OFF,
    "gold_clock": Mode.OFF,
}


def adaptive_risk(strategy_key: str) -> Mode:
    return ADAPTIVE_RISK.get(strategy_key, Mode.OFF)


# capital.governor (v3 §4), by mandate rule. The owner's decision of 2026-12-06: on the robots'
# demos the governor's size ladder replaces "stop for the day after 3 losses in a row". S141:
# SHADOW on both demos first: what it would do is recorded beside each entry decision and each
# 3-loss stop, and the 3-loss stop still acts; ENFORCE (S142) only after the shadow's records
# are read, by its own reviewed release.
# S151c: OFF for Robots C and D, by name (the owner's answer of 2026-12-22: "governor off for C
# and D"). GC-1: OFF for Gold's Clock: its size is the 0.5 % of its plan, all the time.
GOVERNOR: Final[dict[str, Mode]] = {
    "gold_m1": Mode.SHADOW,
    "gold_trend_buy": Mode.SHADOW,
    "gold_trend_c": Mode.OFF,
    "gold_trend_d": Mode.OFF,
    "gold_clock": Mode.OFF,
}


def governor(strategy_key: str) -> Mode:
    return GOVERNOR.get(strategy_key, Mode.OFF)
