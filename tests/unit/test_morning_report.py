"""The owner's morning report (S140): the pure parts — why an entry was not traded, in the
owner's words, from the reasons production recorded (2026-11-23 to 2026-12-07); a closed trade's
line in R; and the report cut only between lines."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal as D

import pytest

from cosmic.reporting.daily import CUT, fit
from cosmic.reporting.morning import Closed, _closed_lines, why_not

AT = datetime(2026, 12, 7, 8, 57, tzinfo=UTC)


@pytest.mark.parametrize(
    ("status", "reason", "order", "words"),
    [
        (
            "NON_EXECUTABLE",
            "R10 venues differ by 61 bps (limit 50)",
            None,
            "the price check (R10)",
        ),
        (
            "EXECUTION_FAILED",
            "venue rejected: not sent: DEMO execution is off for robot1 (Broker Connections)",
            "REJECTED",
            "demo trading is switched off for its terminal (Broker Connections)",
        ),
        (
            "BLOCKED",
            "demo mandate: today's 5 auto trades are used",
            None,
            "its 5-a-day cap was full",
        ),
        (
            "EXECUTION_FAILED",
            "entry EXPIRED unfilled",
            "EXPIRED",
            "it expired at the broker unfilled",
        ),
        (
            "EXECUTION_FAILED",
            "venue rejected: 10004 Requote",
            "REJECTED",
            "the broker asked for a new price (a requote)",
        ),
        (
            "EXECUTION_FAILED",
            "venue rejected: not sent: its time to leave for HFM had passed (too late)",
            "REJECTED",
            "it could not leave within 1 second of its decision (your speed rule)",
        ),
        (
            "BLOCKED",
            "demo mandate: 2 position(s) are open or waiting to fill (at most 2)",
            None,
            "its mandate: 2 position(s) are open or waiting to fill (at most 2)",
        ),
        ("NON_EXECUTABLE", "R08 drawdown 31.03 % (limit 30)", None, "the loss limits (R08)"),
        ("NON_EXECUTABLE", "R99 something new", None, "a risk check (R99)"),
    ],
)
def test_each_reason_an_entry_was_not_traded_in_the_owners_words(
    status: str, reason: str, order: str | None, words: str
) -> None:
    assert why_not(status, reason, order) == words


@pytest.mark.parametrize(
    ("status", "order"),
    [
        ("EXECUTED", "FILLED"),
        ("EXECUTING", "PARTIALLY_FILLED"),
        ("PROPOSED", None),
        ("APPROVED", None),
    ],
)
def test_a_filled_entry_or_one_still_on_its_way_is_never_called_blocked(
    status: str, order: str | None
) -> None:
    assert why_not(status, None, order) is None


def test_closed_trades_in_r_and_in_usd_the_most_recent_listed() -> None:
    closed = [Closed(AT, "BUY", D("-1.761"), D("-1.02")), Closed(AT, "SELL", D("3.80"), D("2.10"))]
    assert _closed_lines(closed) == [
        "  Closed 2 trade(s): 1 won, 1 lost · +1.08 R · net +2.04 USD",
        "   • 08:57 BUY -1.02 R (-1.76 USD)",
        "   • 08:57 SELL +2.10 R (+3.80 USD)",
    ]
    assert _closed_lines([]) == ["  Closed: no trade"]


def test_a_trade_whose_stop_is_unknown_is_never_given_an_r() -> None:
    closed = [Closed(AT, "BUY", D("-1"), None), Closed(AT, "BUY", D("2"), D("1.00"))]
    lines = _closed_lines(closed)
    assert lines[0] == (
        "  Closed 2 trade(s): 1 won, 1 lost · +1.00 R on 1 of them (the others' stop unknown) · "
        "net +1.00 USD"
    )
    assert lines[1] == "   • 08:57 BUY R unknown (-1.00 USD)"


def test_many_trades_show_the_last_five_and_say_how_many_came_before() -> None:
    closed = [Closed(AT, "BUY", D("1"), D("0.50"))] * 7
    lines = _closed_lines(closed)
    assert lines[1] == "   … 2 earlier, then:" and len(lines) == 2 + 5


def test_the_report_is_cut_only_between_lines_and_says_so() -> None:
    lines = [f"line {i:03d} " + "x" * 90 for i in range(60)]  # about 6,000 characters
    text = fit(lines)
    assert len(text) <= 3900 and text.endswith("\n" + CUT)
    kept = text.split("\n")[:-1]
    assert kept == lines[: len(kept)]  # every line kept whole, in order
    assert fit(lines[:3]) == "\n".join(lines[:3])  # a short report is unchanged
    assert fit(["a" * 10, "b" * 10], limit=21) == "a" * 10 + "\n" + "b" * 10  # exactly fits
