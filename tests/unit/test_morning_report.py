"""The owner's morning report (S140): the pure parts — why an entry was not traded, in the
owner's words, from the reasons production recorded (2026-11-23 to 2026-12-07); a setup stopped
before an order, in stable buckets; a closed trade's line in R; the SIMULATED book's halt; and the
report cut only between lines (Qodo's review of PR #6 included)."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

import pytest

from cosmic.core import exness_only
from cosmic.gold import cent_book, robot_setup
from cosmic.reporting.daily import CUT, fit
from cosmic.reporting.morning import (
    REASON_WIDTH,
    Closed,
    _closed_lines,
    _counted,
    _trade_lines,
    book_lines,
    broker_word,
    setup_reason,
    why_not,
)
from cosmic.trading.brokers import mt5_bridge
from tests.unit.test_cent_book import ROBOT_B, UNPROVEN, _sell

AT = datetime(2026, 12, 7, 8, 57, tzinfo=UTC)
SINCE = AT - timedelta(hours=24)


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
        # the execution's recheck (risk/engine.py): the same check, other measured values, and
        # one entry failing two checks counts once, under its first
        (
            "NON_EXECUTABLE",
            "Blocked: R08 drawdown 31.40 % (limit 30)",
            None,
            "the loss limits (R08)",
        ),
        (
            "NON_EXECUTABLE",
            "Blocked: R08 drawdown 32.10 % (limit 30) | R06 2 positions (limit 1)",
            None,
            "the loss limits (R08)",
        ),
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


def test_closed_trades_in_r_and_in_usd_each_on_its_own_line() -> None:
    closed = [Closed(AT, "BUY", D("-1.761"), D("-1.02")), Closed(AT, "SELL", D("3.80"), D("2.10"))]
    assert _closed_lines(closed) == [
        "  Closed 2 trade(s): 1 won, 1 lost · +1.08 R · net +2.04 USD",
    ]
    assert _trade_lines(closed, SINCE) == [
        "   • 08:57 BUY -1.02 R (-1.76 USD)",
        "   • 08:57 SELL +2.10 R (+3.80 USD)",
    ]
    assert _closed_lines([]) == ["  Closed: no trade"] and _trade_lines([], SINCE) == []


def test_a_trade_whose_stop_is_unknown_is_never_given_an_r() -> None:
    closed = [Closed(AT, "BUY", D("-1"), None), Closed(AT, "BUY", D("2"), D("1.00"))]
    assert _closed_lines(closed) == [
        "  Closed 2 trade(s): 1 won, 1 lost · +1.00 R on 1 of them (the others' stop unknown) · "
        "net +1.00 USD"
    ]
    assert _trade_lines(closed, SINCE)[0] == "   • 08:57 BUY R unknown (-1.00 USD)"


def test_every_trade_of_a_day_is_listed_and_only_beyond_twelve_are_some_left_to_the_portal() -> (
    None
):
    seven = [Closed(AT, "BUY", D("1"), D("0.50"))] * 7  # no cut at five any more (Qodo)
    assert len(_trade_lines(seven, SINCE)) == 7
    lines = _trade_lines([Closed(AT, "BUY", D("1"), D("0.50"))] * 13, SINCE)
    assert lines[0] == "   … 1 earlier (on the portal), then:" and len(lines) == 1 + 12


def test_a_trade_closed_before_the_window_but_reviewed_in_it_shows_its_real_close_date() -> None:
    late = Closed(SINCE - timedelta(minutes=10), "SELL", D("-1.90"), D("-1.00"))
    assert _trade_lines([late], SINCE) == ["   • 06 Dec 08:47 SELL -1.00 R (-1.90 USD)"]


@pytest.mark.parametrize(
    ("reason", "bucket"),
    [
        ("WAIT — 1 trade(s) open: the most at once is 1", "N trade(s) open"),
        ("WAIT — 2 trade(s) open: the most at once is 2", "N trade(s) open"),
        (
            "WAIT — a trade of this gold is already on its way",
            "a trade of this gold is already on its way",
        ),
        ("WAIT — selling (a short) is off: you chose buying only", "selling (a short) is off"),
        (  # the speed rule's words (hfm_demo.TOO_SLOW), bounded
            "NO TRADE — an order could not leave for the broker within one second of its "
            "prediction now: its bridge answered in 1.40 s",
            "an order could not leave for the broker within one second of its pred…",
        ),
        ("", "no reason recorded"),
    ],
)
def test_a_setup_stopped_before_an_order_is_counted_in_a_stable_bucket(
    reason: str, bucket: str
) -> None:
    assert setup_reason(reason) == bucket


def test_long_reasons_are_bounded_so_they_never_crowd_out_the_lines_after_them() -> None:
    why = Counter({chr(97 + i) + " " + "x" * 300: 10 - i for i in range(10)})
    bounded = Counter[str]()
    for words, n in why.items():
        bounded[setup_reason(words)] += n
    text = _counted(bounded)
    assert all(len(w) <= REASON_WIDTH for w in bounded)
    assert len(text) <= 4 * (REASON_WIDTH + 6) + 40 and text.endswith("for other reasons")


def test_the_simulated_book_s_halt_now_is_said_though_nothing_was_refused_yet() -> None:
    # one loss of 7.35 % of the book (15 an ounce x 0.49 oz): the day breaker (6 %) holds now
    b = cent_book.run(ROBOT_B, [_sell(0, "-15")], lambda _t: UNPROVEN)
    assert not b.refused and b.halted is not None
    lines = book_lines([b])
    assert lines[0] == f"  • {cent_book.line(b)}"
    assert lines[1].startswith("    HALTED (SIMULATED): today's loss is 7.35 %")
    calm = cent_book.run(ROBOT_B, [_sell(0, "-1.895")], lambda _t: UNPROVEN)
    assert calm.halted is None and book_lines([calm]) == [f"  • {cent_book.line(calm)}"]


def test_the_report_is_cut_only_between_lines_and_says_so() -> None:
    lines = [f"line {i:03d} " + "x" * 90 for i in range(60)]  # about 6,000 characters
    text = fit(lines)
    assert len(text) <= 3900 and text.endswith("\n" + CUT)
    kept = text.split("\n")[:-1]
    assert kept == lines[: len(kept)]  # every line kept whole, in order
    assert fit(lines[:3]) == "\n".join(lines[:3])  # a short report is unchanged
    assert fit(["a" * 10, "b" * 10], limit=21) == "a" * 10 + "\n" + "b" * 10  # exactly fits


def test_a_broker_kept_out_of_the_owners_sight_is_never_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S140, the owner's "Exness only ... HFM can never come back in what I read": the morning
    report names the robots' broker, Exness; a name hidden while HFM's code is dormant becomes
    "the broker"."""
    monkeypatch.setattr(exness_only, "HFM", False)  # as production ships
    assert broker_word(robot_setup.ROBOT_A) == "Exness"
    assert broker_word(robot_setup.ROBOT_B) == "Exness"
    assert broker_word(robot_setup.ROBOT_A_HFM) == "the broker"
    monkeypatch.setattr(exness_only, "HFM", True)  # HFM's own tests, with its code on
    assert broker_word(robot_setup.ROBOT_A_HFM) == "HFM"


def test_one_entry_s_protected_position_never_vouches_for_another_s() -> None:
    """S140, Qodo's second review of PR #6: two entries on the same instrument, only one with its
    stop at the broker: only that one is confirmed, from the broker's own record of each."""
    a, b = "ct-A1-E", "ct-B2-E"
    snap = {
        "version": "17",
        "symbols": {"XAUUSD": {"contract_size": 100}},
        "positions": [
            {"magic": mt5_bridge.magic(a), "sl": 4090.5, "tp": 4120.5, "volume": 0.01},
            {"magic": mt5_bridge.magic(b), "sl": 0.0, "tp": 4130.0, "volume": 0.01},
        ],
    }
    check = mt5_bridge.entry_protection
    assert check(snap, a, "XAUUSD", D(1), D("4090.5"), D("4120.5")) is None
    assert check(snap, a, "XAUUSD", D(1), D("4090.5"), None) is None  # a stop only
    assert check(snap, b, "XAUUSD", D(1), D("4091"), D("4130")) == (
        "the broker's record shows another stop-loss, or none"
    )
    assert check(snap, a, "XAUUSD", D(1), D("4090.5"), D("4121")) == (
        "the broker's record shows another take-profit, or none"
    )
    assert check(snap, a, "XAUUSD", D(2), D("4090.5"), D("4120.5")) == (
        "the broker's record holds another size"
    )
    assert check(snap, "ct-C3-E", "XAUUSD", D(1), D(1), D(2)) == (
        "its position is not in its terminal's report"
    )
    assert (
        check(snap, a, "XAUUSD", D(1), None, D("4120.5")) == "no stop-loss of it is on record here"
    )
    assert check({**snap, "version": "6"}, a, "XAUUSD", D(1), D("4090.5"), D("4120.5")) == (
        "its terminal does not report take-profits"
    )
    assert check({**snap, "symbols": {}}, a, "XAUUSD", D(1), D("4090.5"), D("4120.5")) == (
        "its terminal has not reported XAUUSD"
    )


def test_a_report_of_another_account_is_never_taken_for_the_robot_s() -> None:
    """S140, Qodo's second review of PR #6: the trading path's own rule, without the report's age
    (the morning report says a stale report's age itself)."""
    mine = {"account": {"trade_mode": "DEMO", "currency": "USD", "fingerprint": "f1"}}
    assert mt5_bridge.account_problem(mine, "f1") is None
    assert mt5_bridge.account_problem(mine, "f2") == mt5_bridge.OTHER_ACCOUNT
    real = {"account": {**mine["account"], "trade_mode": "REAL"}}
    assert mt5_bridge.account_problem(real, "f1") == "the MT5 terminal is not on a demo account"
    old = datetime(2026, 12, 9, 5, 0, tzinfo=UTC)
    assert mt5_bridge.report_problem(mine, old, old + timedelta(seconds=16), "f1") == (
        "the bridge last reported 16 s ago"
    )
    assert mt5_bridge.report_problem(mine, old, old, "f2") == mt5_bridge.OTHER_ACCOUNT
