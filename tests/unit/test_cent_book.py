"""The SIMULATED 100 USD Cent book (Option A, 2026-12-06): the demos' trades replayed as a 100 USD
real Cent account would have to take them."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from cosmic.gold import cent_book
from cosmic.gold.cent_book import DemoTrade
from cosmic.trading.adaptive_risk import EdgeStats

D = Decimal
T0 = datetime(2026, 12, 7, 1, 0, tzinfo=UTC)
ROBOT_B = cent_book.ROBOTS[1]
ROBOT_A = cent_book.ROBOTS[0]
UNPROVEN = EdgeStats(596, D("-0.144"), D("-0.233"))  # Robot B on production, 2026-12-06
PROVEN = EdgeStats(200, D("0.3"), D("0.1"))


def _sell(
    i: int, net: str | None, *, opened: datetime | None = None, held: timedelta | None = None
) -> DemoTrade:
    """Robot B's shape: a SELL of 1 ounce, the stop 1.90 above, the target 4.00 below."""
    at = opened or T0 + timedelta(minutes=10 * i)
    return DemoTrade(
        f"T{i}",
        "SELL",
        at,
        D("4200.00"),
        D("4201.90"),
        D("4196.00"),
        D(1),
        None if net is None else at + (held or timedelta(minutes=4)),
        None if net is None else D(net),
    )


def test_robot_b_s_first_exness_trade_on_a_100_usd_cent_book() -> None:
    # its real fill of 2026-12-04: SELL 1 oz, the stop hit, -1.895
    b = cent_book.run(ROBOT_B, [_sell(0, "-1.895")], lambda _t: UNPROVEN)
    (r,) = b.rows
    assert r.per_ounce == D("2.04")  # 1.90 to the stop + the 0.14 spread
    assert r.ounces == D("0.49")  # 1 % of 100 = 1.00 USD, whole 0.01-oz steps, never rounded up
    assert r.risk == D("0.9996") and r.risk_pct == D("1.00")
    assert r.net == D("-0.9286")  # -1.895 an ounce x 0.49
    assert b.balance == D("99.0714") and r.balance == b.balance
    assert b.wins == 0 and b.losses == 1 and not b.open and not b.refused
    # an unproven edge is never traded on a real account, and the book says so
    assert not r.real_takes and b.real_takes == 0
    assert r.real_today.startswith("a real account would not take it today: unproven")
    assert "SIMULATED 100 USD Cent book" in cent_book.line(b)
    assert "a real account would take 0 of 1 today" in cent_book.line(b)


def test_robot_a_s_typical_trade_fits_a_100_usd_cent_account() -> None:
    # its median stop (11.84 an ounce at the 2 x ATR; 12.14 to the stop here) + the spread
    t = DemoTrade("A1", "BUY", T0, D("4200"), D("4187.86"), D("4224.28"), D(1))
    b = cent_book.run(ROBOT_A, [t], lambda _t: PROVEN)
    (r,) = b.rows
    assert r.per_ounce == D("12.28") and r.ounces == D("0.08") and r.risk == D("0.9824")
    assert b.smallest_pct == D("0.12")  # 0.01 oz = 0.12 USD: far under the 1 % ceiling
    assert r.real_takes and r.real_today.startswith("a real account would take it today: ")
    assert r.net is None and len(b.open) == 1 and b.balance == 100  # still open


def test_open_trades_never_risk_more_than_the_real_heat_of_3_percent() -> None:
    trades = [_sell(i, None, opened=T0 + timedelta(seconds=i)) for i in range(4)]
    b = cent_book.run(ROBOT_B, trades, lambda _t: UNPROVEN)
    assert [r.ounces for r in b.rows[:3]] == [D("0.49")] * 3  # 2.9988 USD open
    assert b.rows[3].refused is not None and "heat 3 %" in b.rows[3].refused


def test_only_closes_before_an_entry_count_in_its_balance() -> None:
    # T0 closes after T1 opens: T1 is sized from 100, T2 from what T0 and T1 left
    t0 = _sell(0, "-1.895", held=timedelta(minutes=30))
    t1 = _sell(1, "4.105", held=timedelta(minutes=5))
    t2 = _sell(5, "-1.895")
    b = cent_book.run(ROBOT_B, [t2, t0, t1], lambda _t: UNPROVEN)
    assert [r.trade.code for r in b.rows] == ["T0", "T1", "T5"]
    assert b.rows[1].risk_pct == D("1.00")
    assert b.rows[0].balance == D("100.0000") - D("0.9286") + D("2.0115")  # T1 closed first
    assert b.rows[2].ounces == D("0.49")


def test_a_day_s_loss_of_6_percent_refuses_new_trades_that_day_only() -> None:
    losses = [_sell(i, "-15") for i in range(5)]  # about 7.35 a trade at 0.49 oz
    nxt = _sell(0, "-1.895", opened=T0 + timedelta(days=1))
    b = cent_book.run(ROBOT_B, [*losses, nxt], lambda _t: UNPROVEN)
    refused = [r for r in b.rows if r.refused]
    assert refused and all("until the next server day" in (r.refused or "") for r in refused)
    assert b.rows[-1].refused is None  # the next server day


def test_15_percent_below_its_best_suspends_the_book() -> None:
    days = [_sell(0, "-15", opened=T0 + timedelta(days=d)) for d in range(4)]
    b = cent_book.run(ROBOT_B, days, lambda _t: UNPROVEN)
    assert b.worst_drawdown >= D("0.15")
    assert b.rows[-1].refused is not None and "SUSPENDED" in b.rows[-1].refused
    assert "SUSPENDED" in b.now


def test_after_its_first_100_trades_a_trade_may_risk_2_percent() -> None:
    wins = [_sell(i, "0.10") for i in range(101)]
    b = cent_book.run(ROBOT_B, wins, lambda _t: UNPROVEN)
    assert b.rows[99].risk_pct <= D("1.00") < b.rows[100].risk_pct <= D("2.00")


def test_no_trade_yet_is_100_usd() -> None:
    b = cent_book.run(ROBOT_A, [], lambda _t: None)
    assert b.balance == 100 and b.rows == () and b.smallest_pct is None
    assert cent_book.line(b) == (
        "Robot A: 100.00 USD, no demo trade to replay yet (SIMULATED 100 USD Cent book)"
    )


def test_yesterday_s_day_halt_is_over_on_the_next_server_day() -> None:
    """S139b (Qodo's review of S137+S138): the book's state for a new trade is today's; a day's
    halt from yesterday's last trade is not shown as still in force."""
    losses = [_sell(i, "-15") for i in range(5)]  # the day's 6 % lost
    assert "until the next server day" in cent_book.run(ROBOT_B, losses, lambda _t: UNPROVEN).now
    today = cent_book.run(ROBOT_B, losses, lambda _t: UNPROVEN, T0 + timedelta(days=1))
    assert "until the next server day" not in today.now
    assert today.now.startswith("next trade: 1 % x")


def test_after_its_first_100_trades_a_real_account_may_take_its_2_percent_ceiling() -> None:
    """S139b: the real rules beside each trade use the first 100 trades' cap of 1 % only for
    those trades."""
    wins = [_sell(i, "0.10") for i in range(101)]
    b = cent_book.run(ROBOT_B, wins, lambda _t: PROVEN)
    assert "capped at the ceiling 1.00 %" in b.rows[99].real_today
    assert b.rows[100].real_takes and "capped at the ceiling" not in b.rows[100].real_today


def test_a_halted_book_never_says_a_real_account_would_take_the_trade() -> None:
    """S139b: with a proven edge, a trade the day's breaker refuses is one a real account would
    not take either, for the same reason."""
    losses = [_sell(i, "-15") for i in range(6)]
    b = cent_book.run(ROBOT_B, losses, lambda _t: PROVEN)
    halted = [r for r in b.rows if r.refused]
    assert halted
    for r in halted:
        assert not r.real_takes
        assert r.real_today.startswith("a real account would not take it today: ")
        assert "until the next server day" in r.real_today


def test_the_real_rules_first_100_are_the_trades_a_real_account_would_have_taken() -> None:
    """Qodo's review of PR #4: a hundred trades the book replayed but the real rules refused
    (an unproven edge) leave the next one the real rules would take at the first 100's cap of
    1 %, not at the 2 % ceiling."""
    trades = [_sell(i, "0.10") for i in range(101)]
    b = cent_book.run(ROBOT_B, trades, lambda t: PROVEN if t.code == "T100" else UNPROVEN)
    assert not any(r.real_takes for r in b.rows[:100]) and len(b.rows) == 101
    assert b.rows[100].real_takes
    assert "capped at the ceiling 1.00 %" in b.rows[100].real_today


def test_a_later_winning_exit_never_lifts_the_day_s_breaker() -> None:
    """Qodo's review of PR #4: two trades open; the first closes at a loss past the day's 6 %,
    the second then wins and brings the day back under it. The breaker holds for the rest of
    the day, for the book and for the real rules beside it, and ends with the day."""
    a = _sell(0, "-15", opened=T0, held=timedelta(minutes=10))  # -7.35 USD: past 6 %
    b = _sell(1, "5", opened=T0 + timedelta(minutes=1), held=timedelta(minutes=20))  # +2.45
    c = _sell(2, "0.10", opened=T0 + timedelta(minutes=30))
    book = cent_book.run(ROBOT_B, [a, b, c], lambda _t: PROVEN)
    first, second, third = book.rows
    assert first.risk > 0 and second.risk > 0  # both taken
    assert D(94) < book.balance < D(96)  # the day ended under 6 % lost
    assert third.refused is not None and "until the next server day" in third.refused
    assert not third.real_takes and "until the next server day" in third.real_today
    tomorrow = cent_book.run(ROBOT_B, [a, b, c], lambda _t: PROVEN, T0 + timedelta(days=1))
    assert "until the next server day" not in tomorrow.now
