"""T3: a robot's closed trades summed up for /robot, /today and /week, worked out by hand."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D

from cosmic.notify.telegram.screens import results
from cosmic.reporting.morning import Closed

T0 = datetime(2026, 12, 28, 6, 0, tzinfo=UTC)


def _closed(*trades: tuple[str, str | None, bool]) -> list[Closed]:
    """(net after costs, R, closed by the owner's hand), in the order they closed."""
    return [
        Closed(
            at=T0 + timedelta(hours=i),
            side="BUY",
            net=D(net),
            r=None if r is None else D(r),
            by_owner=by_owner,
        )
        for i, (net, r, by_owner) in enumerate(trades)
    ]


def test_wins_losses_r_and_the_ends_are_the_robot_s_own() -> None:
    t = results.of(
        _closed(
            ("95.40", "1.90", False),
            ("-52.10", "-1.04", False),
            ("-49.90", "-1.00", False),
            ("0", "0", False),
        )
    )
    assert (t.won, t.lost, t.even, t.own, t.trades) == (1, 2, 1, 4, 4)
    assert (t.net, t.r, t.r_of) == (D("-6.60"), D("-0.14"), 4)
    assert (t.best, t.worst, t.longest) == (D("95.40"), D("-52.10"), 2)
    assert results.words(t) == "4 trades: 1 won, 2 lost, 1 even, -0.14 R"


def test_a_trade_the_owner_ended_by_hand_is_money_but_no_win_loss_or_r() -> None:
    """Its loss still counts in the row that locks the account, as the lock itself counts it."""
    t = results.of(
        _closed(
            ("-10", "-1", False), ("-250", "-5", True), ("-12", "-1.2", False), ("300", "6", True)
        )
    )
    assert (t.won, t.lost, t.own, t.by_you, t.trades) == (0, 2, 2, 2, 4)
    assert (t.net, t.by_you_net, t.r) == (D(28), D(50), D("-2.2"))
    assert (t.best, t.worst) == (None, D(-12))  # never the 300 and the 250
    assert t.longest == 3
    assert results.words(t) == "4 trades: 0 won, 2 lost, -2.20 R, 2 closed by you (+50.00 USD)"
    only = results.of(_closed(("-3.10", None, True)))
    assert results.words(only) == "1 trade: 1 closed by you (-3.10 USD)"
    assert (only.r, only.best, only.worst) == (None, None, None)


def test_an_r_that_is_not_known_is_said_never_a_zero() -> None:
    some = results.of(_closed(("5", "0.5", False), ("-4", None, False)))
    assert results.in_r(some) == "+0.50 R on 1 of its 2"
    none = results.of(_closed(("-4", None, False)))
    assert none.r is None and results.in_r(none) == "R not known"
    assert results.words(none) == "1 trade: 0 won, 1 lost, R not known"


def test_no_trade_is_said_as_none() -> None:
    t = results.of([])
    assert (t.trades, t.net, t.r, t.best, t.worst, t.longest) == (0, 0, None, None, None, 0)
    assert results.words(t) == "no trade closed"
