"""TA-3 (the owner's request of 2026-12-25, ADR-063): a robot's week by cause and its last trade's
whole card in Telegram, from trades worked out by hand. What they read from the database is in
``tests/trading/test_autopsy.py``, ``test_autopsy_signals.py`` and ``test_telegram_see.py``."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest

from cosmic.gold import robot_setup
from cosmic.notify.telegram.screens import lasttrade, periods
from cosmic.notify.telegram.screens.common import TEXT_LIMIT
from cosmic.reporting import autopsy as a
from cosmic.reporting import autopsy_signals as s
from cosmic.reporting.autopsy_signals_facts import Tally
from cosmic.reporting.autopsy_week import Sum, Week, top
from cosmic.trading.execution.protection import GAP_CREATED_BY
from cosmic.web.routes.autopsy import FIRST_WEEK, _week
from tests.unit.test_autopsy import AT, WON, _exit, _trade

pytestmark = pytest.mark.exness_market
LOST = a.judge(_trade())
WIN = a.judge(_trade(**WON))
# requoted, and decided on an old price: one main label, and one more cause
SLIPPED = a.judge(_trade(requotes=1, price_age=D(6), net=D("-19.50")))
BY_YOU = a.judge(_trade(exits=(_exit(a.BY_HAND, "4102.50"),), net=D(5)))


def test_each_trade_counts_once_by_its_main_label() -> None:
    assert (SLIPPED.label, SLIPPED.others) == (a.EXECUTION, (a.DATA,))
    w = Week("Robot A", (LOST, WIN, SLIPPED, BY_YOU, LOST))
    # in the owner's order, only the labels it has, and never another cause of a card
    assert list(w.labels.items()) == [
        (a.OWNER_ACTION, Sum(1, D(5), D("0.25"))),
        (a.EXECUTION, Sum(1, D("-19.50"), D("-0.975"))),
        (a.NORMAL_WIN, Sum(1, D(40), D(2))),
        (a.NORMAL_LOSS, Sum(2, D(-40), D(-2))),
    ]
    assert w.causes == {a.OWNER_ACTION: 1, a.EXECUTION: 1, a.NORMAL_WIN: 1, a.NORMAL_LOSS: 2}
    # the labels add up to the trades and their money
    assert w.all == Sum(5, D("-14.50"), D("-0.725"))
    assert sum(x.trades for x in w.labels.values()) == w.all.trades
    assert sum(x.net for x in w.labels.values()) == w.all.net
    # what the owner closed is in the money, and in none of the robot's own figures
    assert w.own == Sum(4, D("-19.50"), D("-0.975"))
    assert (w.won, w.lost) == (1, 3)
    assert not w.empty


def test_a_trade_whose_planned_loss_is_not_on_record_is_in_no_sum_of_r() -> None:
    unknown = a.judge(_trade(risk=None))
    w = Week("Robot A", (unknown, WIN))
    assert w.all == Sum(2, D(20), D(2))
    assert w.labels[a.NORMAL_LOSS] == Sum(1, D(-20), None)
    even = Week("Robot A", (a.judge(_trade(net=D(0))),))
    assert (even.won, even.lost, even.own.trades) == (0, 0, 1)
    assert Week("Robot B").empty and Week("Robot B").all == Sum()
    assert not Week("Robot B", signals=Tally(others=Counter({s.SILENT: 3}))).empty


def test_the_bots_lines_by_cause() -> None:
    w = Week(
        "Robot B",
        (LOST, LOST, WIN),
        Tally(
            refused=Counter({s.LOCK: 1}),
            missed=Counter({s.REQUOTE: 9, s.SLOW: 5, s.GONE: 2, s.BROKER: 1}),
            others=Counter({s.PAUSED: 70}),
        ),
    )
    assert periods.causes(w) == [
        "   By cause: 2 × NORMAL LOSS, 1 × NORMAL WIN",
        "   Missed 17 signals: 9 × a requote, 5 × too slow, 3 others",
        "   Refused 1 signal: 1 × the lock after losses in a row (R08)",
    ]
    assert periods.causes(Week("Robot C", signals=Tally(others=Counter({s.HELD: 4})))) == []
    assert top(Counter({"x": 2, "y": 1, "z": 1})) == "2 × x, 1 × y, 1 other"
    assert top(Counter()) == ""


NOW = AT + timedelta(hours=2)  # 14:00 of the owner's time


def _last(card: a.Card, **changes: Any) -> lasttrade.Trade:
    t = card.facts
    x = t.exits[-1]
    trade = lasttrade.Trade(
        spec=robot_setup.robots()[0],
        code=t.code,
        side=t.side,
        size=t.filled,
        entry=t.entry,
        opened=t.opened,
        net=t.net,
        r=D("-0.98"),  # of what filled
        exits=(lasttrade.Exit(x.at, x.ounces, x.price, "its stop was hit"),),
    )
    return replace(trade, **changes)


def test_the_last_trades_whole_card_in_the_owners_time() -> None:
    card = a.judge(_trade(session="London (07–12 UTC)"))
    told = lasttrade.whole(card, NOW)
    assert told[:7] == [
        "🔎 NORMAL LOSS: it lost no more than planned, and nothing went wrong.",
        "",
        "Decision: BUY 2 oz at 4,100.30 or better, stop 4,090.00, target 4,120.00; 20.00 USD to "
        "lose at its stop (1 R, 0.20 % of its money). Why: the 4-hour trend UP and the 15-minute "
        "momentum just turned up",
        "Market at entry: bid 4,099.70, ask 4,100.00 (spread 0.30); London (10–15 your time); "
        "3.0 bps from the second price (R10)",
        "News: the nearest listed news: US GDP and PCE prices, 1 day 4 h after it opened",
        "Execution: left after 300 ms; no requote; filled at 4,100.00, as decided",
        "While it was open: open 30 min; worst -20.00 USD (-1.00 R); best +4.00 USD (+0.20 R)",
    ]
    assert told[7:9] == ["", "Every test, with its limit:"]
    tests = told[9:]
    assert len(tests) == len(card.checks) and all(x.startswith("✓ ") for x in tests)
    assert "✓ Decision to send: 300 ms (at most 1,000 ms)" in tests
    assert not any("UTC" in x for x in told)
    # the card's R in the answer above it: its planned loss, not what filled
    top_ = lasttrade.shown(_last(card), NOW, card)
    assert "❌ Lost -20.00 USD, -1.00 R, after costs" in top_
    assert "❌ Lost -20.00 USD, -0.98 R, after costs" in lasttrade.shown(_last(card), NOW)


def test_a_card_with_causes_parts_costs_and_a_test_not_judged() -> None:
    parts = (
        _exit(a.ROBOT, "4101.00", at=AT + timedelta(minutes=10), ounces=D("0.5")),
        _exit(ounces=D("1.5")),
    )
    card = a.judge(
        _trade(
            exits=parts,
            requotes=1,
            sent_ms=None,
            costs=D("0.24"),
            stalls=("its terminal's prices stopped on 22 Dec 22:05 UTC",),
        )
    )
    assert (card.label, card.others) == (a.EXECUTION, (a.DATA,))
    told = lasttrade.whole(card, NOW)
    assert told[:4] == [
        "🔎 EXECUTION: its order left late, was requoted, or filled at a worse price.",
        "• Requotes: 1 (limit: none)",
        "• Also DATA: Its prices while open: its terminal's prices stopped on 23 Dec 01:05 "
        "(limit: no alarm)",  # the owner's next day
        "",
    ]
    assert "How it ended: 12:10: 0.5 oz, why, at 4,101.00; 12:30: 1.5 oz, why, at 4,090.00" in told
    assert "Result: -20.00 USD, -1.00 R; commission and swap -0.24 USD, already in it" in told
    assert "? Decision to send: not on record (at most 1,000 ms)" in told
    assert "✗ Requotes: 1 (none)" in told
    # the longest card stays within one message of Telegram
    assert len("\n".join(told)) < TEXT_LIMIT - 600


def test_a_stop_moved_by_hand_is_the_owners_in_the_answer_too() -> None:
    card = a.judge(_trade(exits=(_exit(price="4095.00"),), net=D(-10)))
    assert card.label == a.OWNER_ACTION
    told = lasttrade.shown(_last(card), NOW, card)
    assert "❌ Lost -10.00 USD, after costs" in told  # no R: not a result of the robot's
    assert "So it counts in the money, never as a win or a loss of the robot." in told
    assert "✗ Stop moved by hand: filled 0.50 R better than decided " in "\n".join(
        lasttrade.whole(card, NOW)
    )


def test_who_closed_it_here_is_said_as_its_card_says_it() -> None:
    def why(kind: str, name: str) -> tuple[str, bool]:
        said = "Close 2 oz of gold: the price is right."
        return lasttrade._why("EXIT", {"exit_intent_id": "x"}, said, NOW, (kind, name))

    assert why("USER", "owner") == ("you closed it from the portal", True)
    assert why("SERVICE", GAP_CREATED_BY) == (
        "the price had jumped past its stop, so it was closed at once",
        False,
    )
    assert why("SERVICE", "gold-robot") == ("the robot closed it: the price is right", False)


@pytest.mark.parametrize(
    ("asked", "began"),
    [
        ("", "2026-12-28"),
        ("no date", "2026-12-28"),
        ("2026-12-27", "2026-12-21"),  # a Sunday is in the week its Monday began
        ("2026-12-21", "2026-12-21"),
        (" 2026-12-31 ", "2026-12-28"),
        ("2027-03-01", "2026-12-28"),  # no week to come
        ("2026-01-03", "2025-12-29"),
        ("0001-01-01", "2025-12-29"),  # before every robot
    ],
)
def test_the_pages_week(asked: str, began: str) -> None:
    this = datetime(2026, 12, 28, tzinfo=UTC)
    assert _week(asked, this).date().isoformat() == began
    assert FIRST_WEEK.weekday() == 0
