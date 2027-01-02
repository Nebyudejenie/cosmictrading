"""S151f: the daily "Robot race" message: its text, its table's width, and how Telegram shows it."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal as D
from typing import Any

import pytest

from cosmic.gold import trend_cd
from cosmic.notify.telegram import runner
from cosmic.notify.telegram.mask import mask
from cosmic.reporting import race
from cosmic.reporting.race import Money, Racer

BEGAN = datetime(2026, 12, 30, 8, 10, tzinfo=UTC)
NOW = datetime(2027, 1, 4, 5, 1, tzinfo=UTC)
FOUR = [
    Racer(
        "A",
        BEGAN,
        D("10012.34"),
        D("10000"),
        D("12.34"),
        won=2,
        lost=1,
        best=D("98.05"),
        worst=D("-50.10"),
        fall=D("0.5021"),
        open_now=D("-12.1"),
    ),
    Racer(
        "B",
        BEGAN,
        D("65.29"),
        D("68.04"),
        D("-2.75"),
        won=1,
        lost=3,
        even=1,
        by_hand=1,
        by_hand_net=D("-1.90"),
        best=D("2.10"),
        worst=D("-1.95"),
        fall=D("6.1"),
    ),
    Racer("C", BEGAN, D("10000"), D("10000")),
    Racer(
        "D",
        BEGAN.replace(day=31),
        D("10642.10"),
        D("10000"),
        D("642.10"),
        won=2,
        lost=1,
        best=D("981.2"),
        worst=D("-501"),
        fall=D("4.9"),
        note="paused (paused by the owner)",
    ),
]


def lines(rows: list[Racer], now: datetime = NOW) -> tuple[list[str], list[str]]:
    """The table's lines, and the others."""
    said = race.message(rows, now)
    text, (first, last) = said["text"].split("\n"), said["table"]
    return text[first : last + 1], text[:first] + text[last + 1 :]


def test_the_four_side_by_side_the_furthest_ahead_first() -> None:
    table, rest = lines(FOUR)
    assert table == [
        "    Balance   Change Won Lost",
        "D 10,642.10   +6.42%   2    1",
        "A 10,012.34   +0.12%   2    1",
        "C 10,000.00   +0.00%   0    0",
        "B     65.29   -4.04%   1    3",
        "",
        "   Best win     Worst    Fall",
        "D   +981.20   -501.00   4.90%",
        "A    +98.05    -50.10   0.50%",
        "C         -         -       ?",
        "B     +2.10     -1.95   6.10%",
    ]
    assert rest[:3] == [
        "🏁 Robot race · day 6 · 2027-01-04 05:01 UTC",
        "First now: Robot D, +6.42% since the start.",
        "",
    ]
    assert "Trades closed: A 3 · B 6 (1 by you, -1.90 USD; 1 at zero) · C 0 · D 3." in rest
    assert "Open now, not counted yet: A -12.10 USD." in rest
    assert "Robot D: paused (paused by the owner)." in rest
    assert (
        "Counted since Wed 30 Dec 08:10 UTC; Robot D since Thu 31 Dec 08:10 UTC." in rest
    )  # it joined later
    assert rest[-1].startswith("Demo accounts, virtual money")


def test_what_each_risks_is_said_from_their_own_profiles() -> None:
    risks = {p.robot[-1]: p.risk_pct for p in trend_cd.PROFILES.values()}
    assert risks == {"B": D("0.5"), "C": D(2), "D": D(10)}
    assert "C 2 % and D 10 % of the balance" in race.message(FOUR, NOW)["text"]


def test_money_put_in_is_no_gain_and_a_figure_not_known_is_never_a_zero() -> None:
    # Robot D lost 8,000 of its 10,000 and its demo was filled up again: never "even"
    filled = Racer("D", BEGAN, D("10000"), D("10000"), D("-8000"))
    assert filled.change == D(-80)
    silent = replace(FOUR[2], balance=None, note="terminal 4 last reported 3 h ago")
    changing = replace(FOUR[0], began=None)  # its books were changing while they were read
    assert changing.change is None
    table, rest = lines([changing, replace(FOUR[1], made=D(-9)), silent])
    assert [x[0] for x in table[1:4]] == ["C", "B", "A"]  # not known: last, whatever it is
    assert table[1].split() == ["C", "?", "+0.00%", "0", "0"]
    assert table[3].split() == ["A", "10,012.34", "?", "2", "1"]
    assert "Robot C: terminal 4 last reported 3 h ago." in rest
    assert Racer("C", BEGAN, D(0), D(0), D(-100)).change is None  # it began with nothing


def test_none_is_ahead_before_a_trade_and_on_the_first_day() -> None:
    same = [replace(r, made=D(0)) for r in FOUR]
    _, rest = lines(same, BEGAN.replace(hour=9))
    assert rest[0].startswith("🏁 Robot race · day 1 · ") and rest[1] == "No robot is ahead yet."


def test_robots_level_in_front_are_all_named() -> None:
    """The first days: A, C and D have closed nothing yet, and Robot B has lost a trade."""
    zero = [replace(r, made=D(0)) for r in FOUR]
    _, rest = lines([zero[0], FOUR[1], zero[2], zero[3]])
    assert rest[1] == "Level in front: Robots A, C and D, +0.00% since the start."
    _, rest = lines([FOUR[1], zero[2], zero[3]])
    assert rest[1] == "Level in front: Robots C and D, +0.00% since the start."
    # level as shown: a thousandth of a per cent ahead is not ahead
    _, rest = lines([replace(zero[0], made=D("0.1")), FOUR[1], zero[2]])
    assert rest[1] == "Level in front: Robots A and C, +0.00% since the start."


@pytest.mark.parametrize("scale", [1, 40, 9_000])
def test_a_phone_never_wraps_the_table_and_telegram_takes_the_longest(scale: int) -> None:
    long = "; ".join(["x" * race.NOTE_WIDTH] * 3)  # its terminal, why it is not trading, its money
    rows = [
        replace(
            r,
            balance=D(9_999) * scale,
            began=D(18_999) * scale,
            made=D(-9_000) * scale,
            best=D("999.99") * scale,
            worst=D("-999.99") * scale,
            won=999,
            lost=999,
            fall=D(100),
            note=long,
            open_now=D("-999.99") * scale,
        )
        for r in FOUR
    ]
    table, _ = lines(rows)
    assert max(map(len, table)) <= 29, table
    assert len(race.message(rows, NOW)["text"]) < 4096


def terminal(*held: tuple[int, str, str, str]) -> dict[str, Any]:
    """What a terminal reports: (magic, lots below zero for a SELL, opening price, profit); the
    owner's own trades by hand carry no magic number."""
    return {
        "symbols": {"XAUUSD": {"contract_size": 100}},
        "deals": [],
        "positions": [
            {
                "ticket": n,
                "magic": magic,
                "symbol": "XAUUSD",
                "type": int(D(lots) < 0),
                "volume": str(abs(D(lots))),
                "price_open": price,
                "profit": profit,
                "swap": "-0.5" if n == 9 else 0,
            }
            for n, (magic, lots, price, profit) in enumerate(held, 1)
        ],
    }


# Robot D: 10,000 USD and 1,000 won; then 60 oz bought at 4,000 and 30 of them sold by the owner at
# 4,020, 600 USD taken. Robot B: 65.29 USD; two sold at 4,000 and 4,010, the first stopped at 4,008.
PART = Money(cash=D(11_000) - 60 * 4_000 + 30 * 4_020, held=D(30), cost=D(30 * 4_000))
ONE_OF_TWO = Money(cash=D("65.29") + 4_000 + 4_010 - 4_008, held=D(-1), cost=D(-4_005))


@pytest.mark.parametrize(
    ("snap", "balance", "money"),
    [
        (terminal((7, "0.30", "4000", "600")), D(11_600), PART),
        (terminal((7, "-0.01", "4010", "2")), D("57.29"), ONE_OF_TWO),
        (terminal(), D(10_000), Money(D(10_000), D(0), D(0))),
    ],
    ids=["a-part-closed", "one-of-two-closed", "nothing-open"],
)
def test_money_that_is_not_the_robot_s_own_is_told_with_a_trade_open_too(
    snap: dict[str, Any], balance: D, money: Money
) -> None:
    assert race._aside(snap, balance, money) is None  # all of it is its own
    said = race._aside(snap, balance + 4_000, money)
    assert said is not None and said.startswith("4,000.00 USD of its balance is not the robot's")
    said = race._aside(snap, balance - 40, money)
    if balance < 100:
        assert said is not None and said.startswith("its demo holds 40.00 USD less than")
    else:
        assert said is None  # under 5 % of it
    # one more trade opened, or closed, than the books hold yet: nothing is told from the two
    assert race._aside(snap, balance + 4_000, replace(money, held=money.held + 1)) is None
    # the owner's own trade by hand is not the robot's: its money comes with its close
    own = terminal((0, "0.50", "4001", "-90"))["positions"][0] | {"ticket": 77}
    beside = snap | {"positions": [*snap["positions"], own]}
    assert race._aside(beside, balance, money) is None
    assert race._open_now(beside, D(0)) == race._open_now(snap, D(0))


def test_a_demo_emptied_by_the_owner_is_not_said_to_hold_0_usd_of_theirs() -> None:
    empty = Money(D(0), D(0), D(0))
    assert race._aside(terminal(), D(0), empty) is None
    assert race._aside(terminal(), D("0.004"), empty) is None  # a rounding of the broker's
    assert race._aside(terminal(), None, empty) is None
    assert race._aside(terminal(), D(5), None) is None  # its books are changing


def test_the_part_taken_of_a_trade_still_open_is_said_with_it() -> None:
    assert race._open_now(terminal((7, "0.30", "4000", "600")), D(600)) == 1_200
    assert race._open_now(terminal((7, "0.30", "4000", "600")), D(0)) == 600
    assert race._open_now(terminal(), D(0)) is None
    assert race._open_now(terminal(), D(600)) == 600  # just closed: its result is not counted yet
    assert race._open_now(None, D(600)) is None  # its terminal's figures are not known


def test_telegram_shows_the_table_in_one_width_and_every_line_escaped() -> None:
    said = race.message([replace(FOUR[3], note="equity <b>5</b> & less"), FOUR[0]], NOW)
    table = runner.table_of(said)
    assert table is not None
    text = mask(said["text"], frozenset())
    shown = runner.in_one_width(text, table)
    head, rest = shown.split("<pre>")
    inside, tail = rest.split("</pre>")
    assert head.endswith("since the start.\n\n") and tail.startswith("\n\nCounted since")
    assert inside.split("\n") == lines(FOUR[3:] + FOUR[:1])[0]
    assert "equity &lt;b&gt;5&lt;/b&gt; &amp; less" in tail and "<b>" not in shown


def test_only_a_well_formed_table_is_one() -> None:
    assert runner.table_of({"table": [3, 13]}) == (3, 13)
    for bad in (None, [], [3], [3, 2], [-1, 2], ["3", 4], [True, 4], "3-4", {"a": 1}):
        assert runner.table_of({"table": bad}) is None, bad
    assert runner.table_of({"text": "x"}) is None
