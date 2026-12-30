"""Which messages the owner may switch off in Telegram (T8, their request of 2026-12-25: "choose
which messages I get (trades, daily report, race, lessons) and quiet hours; safety alarms always
on").

A message can be silenced only when it is listed here as one of the four. Everything else is
always sent, in quiet hours too: every alarm (whatever its kind), the emergency stop, a robot that
paused, stopped or was locked, a trade that was refused, an order or a stop that is not confirmed,
a trade the owner closed by hand, permissions, and approvals waiting. So is every kind this file
does not know. ``ALWAYS`` names the others on purpose: a test reads the code for each kind that is
sent and fails on one nobody decided about.

The portal keeps every message whatever is chosen: only the Telegram copy is held back."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from cosmic.notify.alerts import alert_from_payload

TRADES, REPORTS, RACE, LESSONS = "trades", "daily_report", "race", "lessons"
SWITCHES = (TRADES, REPORTS, RACE, LESSONS)

# Why a Telegram message was not sent (``notifications.last_error``): the owner's own choice.
MUTED = "switched off by the owner"
QUIET = "quiet hours"

ROBOTS = "gold_sim"  # a robot's own message: its sender says when it is only about a trade
KINDS: dict[str, str] = {
    "auto_trade": TRADES,
    "auto_trade_soon": TRADES,
    "manual_setup": TRADES,
    "order_acknowledged": TRADES,
    "order_fill": TRADES,
    "order_not_filled": TRADES,
    "trade_closed": TRADES,
    "trade_watch": TRADES,  # TM-1: +1 R, near its stop, a news window while it is open
    "daily_report": REPORTS,
    "weekly_report": REPORTS,
    "monthly_report": REPORTS,
    "robot_race": RACE,
    "robot_race_chart": RACE,
    "lesson": LESSONS,
}
ALWAYS = frozenset(
    {
        ROBOTS,  # unless its sender marked it as a trade's (``about_a_trade``)
        "ai_billing_signal",
        "approval_requested",
        "auto_trade_skipped",
        "closed_at_take_profit",
        "closed_by_hand",
        "emergency_stop",
        "execution_blocked",
        "incident",
        "mandate_changed",
        "order_rejected",
        "order_unknown",
        "proposal_expired",
        "protection_degraded",
        "quiet_summary",
        "task_escalated",
        "telegram_codes",  # ten wrong codes sent to the bot (T6)
    }
)


def about_a_trade(text: str) -> dict[str, Any]:
    """The payload of a robot's message that only tells of a trade or a setup (opened, closed, not
    taken by its own rule): the "trades" switch and quiet hours hold it back. Never for one that
    tells of the robot itself, of a refusal, or that asks the owner something."""
    return {"text": text, "category": TRADES}


def of(kind: str, payload: Mapping[str, Any]) -> str | None:
    """The switch this message belongs to, or None: it is always sent."""
    if alert_from_payload(dict(payload)) is not None:
        return None  # an alarm, whatever its kind
    if kind == ROBOTS:
        return TRADES if payload.get("category") == TRADES else None
    if kind == "trade_closed" and payload.get("by_owner"):
        return None  # the owner's own close by hand
    return KINDS.get(kind)
