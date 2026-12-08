"""S136: the robots' own messages in plain words (production, 2026-12-04, before: "AUTO TRADE …
on exness-demo-1 [SIMULATED · DEMO] … Rule HFM gold … on 1-hour bars", "confirmed by HFM",
"1.000000000000000000", "10004 Requote", five messages a trade). Every other account's messages
are unchanged."""

from __future__ import annotations

from decimal import Decimal as D

import pytest

from cosmic.notify.telegram.handlers import HELP
from cosmic.notify.telegram.robots import _edge_words, num, refused_reason
from cosmic.notify.telegram.runner import COMMANDS, notification_text
from cosmic.trading.adaptive_risk import EdgeStats, lcb_after_costs

pytestmark = pytest.mark.exness_market  # the robots on their own Exness demos, as shipped

B = {"account": "exness-demo-1", "account_ref": "exness-demo-1 [SIMULATED · DEMO]"}
A = {"account": "exness-demo-2", "account_ref": "exness-demo-2 [SIMULATED · DEMO]"}
TRADE = {
    "trade_code": "T-20261204-1VB6",
    "action": "SELL (open a short) 4 XAU at a limit of 3638.722 USD",
    "max_loss": "7.900000000000000000",
    "rule": "HFM gold, 1-minute entries in the 5- and 15-minute trend (probability model)",
    "bars": "1-hour bars",
    "side": "SELL",
    "effect": "OPEN",
    "quantity": "4.000000000000000000",
    "limit_price": "3638.722000000000000000",
    "stop_price": "3640.722",
    "take_profit": "3634.822",
}
FILL = {
    "client_order_id": "ct-T-20261204-1VB6-E",
    "status": "FILLED",
    "filled_qty": "4.000000000000000000",
    "avg_price": "3638.827000000000000000",
    "simulated": True,
    "purpose": "ENTRY",
    "side": "SELL",
}


def test_a_robots_trade_is_told_in_plain_words() -> None:
    sent = notification_text("auto_trade", {**B, **TRADE})
    assert sent == (
        "🤖 Robot B SELL · 4 oz gold · Exness demo\n"
        "Entry at least 3,638.722 · stop 3,640.722 · target 3,634.822\n"
        "Can lose at most 7.90 USD at its stop. Sent now: the fill follows."
    )
    filled = notification_text("order_fill", {**B, **FILL})
    assert filled == "✅ Robot B: filled 4 oz at 3,638.827 · Exness demo"
    closed = notification_text(
        "trade_closed",
        {**B, "trade_code": "T-20261204-1VB6", "realized_pnl": "-7.58", "auto": True},
    )
    assert closed == "❌ Robot B: LOSS -7.58 USD · trade T-20261204-1VB6 closed · Exness demo."
    for text in (sent, filled, closed):
        for word in ("HFM", "1-hour", "SIMULATED", "exness-demo-1", "ct-T-", "000000"):
            assert word not in text, (word, text)
    buy = notification_text("auto_trade", {**A, **TRADE, "side": "BUY", "quantity": "1"})
    assert buy.startswith("🤖 Robot A BUY · 1 oz gold · Exness demo\nEntry at most 3,638.722")


def test_a_stop_or_target_filling_is_said_by_the_close_message_not_on_its_own() -> None:
    for purpose in ("STOP_LOSS", "TAKE_PROFIT"):
        assert notification_text("order_fill", {**B, **FILL, "purpose": purpose}) == ""
    exit_ = notification_text("order_fill", {**B, **FILL, "purpose": "EXIT"})
    assert exit_ == "✅ Robot B: closed 4 oz at 3,638.827 · Exness demo"


def test_why_an_order_went_nowhere_is_said_in_plain_words() -> None:
    nothing = "Nothing opened, nothing lost."
    for reason, said in (
        ("10004 Requote", "the broker asked for a new price (a requote)"),
        (
            "not sent: its time to leave for the broker had passed (too late)",
            "it could not leave within 1 second of its decision (your speed rule)",
        ),
        (
            "not sent: DEMO execution is off for robot1 (Broker Connections)",
            "demo trading is switched off for its terminal (Broker Connections)",
        ),
    ):
        text = notification_text("order_rejected", {**B, "status": "REJECTED", "reason": reason})
        assert text == f"⛔ Robot B: its order was not placed: {said}. {nothing}"
    expired = notification_text(
        "order_not_filled",
        {
            **B,
            "side": "SELL",
            "quantity": "1.000000000000000000",
            "status": "EXPIRED",
            "reason": "bid below the limit (immediate or cancel)",
            "speed_total_ms": 587,
        },
    )
    assert expired == (
        "⏭️ Robot B: its SELL of 1 oz was not filled: the price moved past its entry allowance "
        f"in the moment it was sent. {nothing} It reached the market 587 ms after its decision."
    )
    assert (
        refused_reason(
            "LEARNING BUY 4 ounces at most 3728.58 …: refused: R10: venues differ by 59.8 bps "
            "(limit 50)"
        )
        == "the price check (R10: venues differ by 59.8 bps (limit 50))"
    )


def test_every_other_accounts_messages_are_unchanged() -> None:
    paper = {"account": "paper-main", "account_ref": "paper-main [SIMULATED · PAPER]"}
    fill = notification_text("order_fill", {**paper, **FILL})
    assert fill.startswith("Order ct-T-20261204-1VB6-E on paper-main [SIMULATED · PAPER]: FILLED")
    stop = notification_text("order_fill", {**paper, **FILL, "purpose": "STOP_LOSS"})
    assert stop.startswith("Order ct-T-20261204-1VB6-E")  # not skipped: no close message says it
    assert notification_text("auto_trade", {**paper, **TRADE}).startswith("AUTO TRADE")


def test_numbers_as_people_write_them() -> None:
    assert [num(v) for v in ("4.000000000000000000", "3638.827000", "100", "0.10", None)] == [
        "4",
        "3,638.827",
        "100",
        "0.1",
        "—",
    ]


def test_the_command_menu_and_the_help_lead_with_the_robots() -> None:
    assert [c for c, _ in COMMANDS][:2] == ["robots", "why"]
    assert all(c.islower() and c.isalpha() and 3 <= len(d) <= 256 for c, d in COMMANDS)
    assert HELP.startswith("Your robots and your money, on demand:\n/robots")
    assert "/why" in HELP and "/stop <reason>" in HELP


def test_robot_b_s_card_calls_its_edge_proven_only_after_its_trades_costs() -> None:
    """Qodo's review of PR #4: Robot B's target-first rate is proven at its model's 2 to 1 but
    not after a trade's costs (about 1.76 to 1 on Exness): its card says it trades the probe,
    as its sizing does, until an entry of its own was sized as proven."""
    rate = EdgeStats(200, D("0.20"), D("0.05"), b=D(2))
    assert lcb_after_costs(rate, D("1.76")) < 0 < rate.lcb95
    said = _edge_words(rate)
    assert "not proven yet, so it trades its probe size" in said and ": proven" not in said
    assert "at its model's 2 to 1 before costs" in said
    assert ": proven, so it bets a quarter" in _edge_words(rate, sized={"kelly": "0.04"})
    assert ": not proven" not in _edge_words(EdgeStats(200, D("0.3"), D("0.1")))  # in R: as before
