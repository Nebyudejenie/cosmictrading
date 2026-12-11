"""S141b: a trade's own result, from its own fills, whatever else was open beside it."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from hypothesis import given
from hypothesis import strategies as st

from cosmic.trading.fills import STORED, book, own_result

D = Decimal
ZERO = D(0)
price = st.decimals(min_value=D("3000"), max_value=D("5000"), places=2)
ounces = st.integers(min_value=1, max_value=20).map(D)
fee = st.decimals(min_value=D(0), max_value=D(3), places=3)


@dataclass(frozen=True)
class Fill:
    side: str
    purpose: str
    quantity: Decimal
    price: Decimal
    fee: Decimal = ZERO
    fee_currency: str = "USD"


def _trade(side: str, size: D, entry: D, exits: list[tuple[D, D]], cost: D) -> list[Fill]:
    """A trade of ``size`` at ``entry``, closed in parts (quantity, price), ``cost`` a fill."""
    closing = "SELL" if side == "BUY" else "BUY"
    return [
        Fill(side, "ENTRY", size, entry, cost),
        *(Fill(closing, "STOP_LOSS", q, p, cost) for q, p in exits),
    ]


def _books(fills: list[Fill]) -> list[D | None]:
    """What the books realize on each fill, all of them on one holding at its average cost, each
    figure stored at the books' 18 decimals, as ``apply_fill`` reads and writes them."""
    held, avg, out = ZERO, None, []
    for f in fills:
        b = book(
            held,
            avg,
            side=f.side,
            entry=f.purpose == "ENTRY",
            quantity=f.quantity,
            price=f.price,
            base_fee=f.fee if f.fee_currency == "XAU" else ZERO,
            quote_fee=f.fee if f.fee_currency == "USD" else ZERO,
        )
        held = b.held
        avg = None if b.avg_cost is None else b.avg_cost.quantize(STORED, ROUND_HALF_UP)
        out.append(None if b.realized is None else b.realized.quantize(STORED, ROUND_HALF_UP))
    assert held == ZERO
    return out


def _money(side: str, size: D, entry: D, exits: list[tuple[D, D]], cost: D) -> D:
    """Money out less money in, less the fees: the trade's result, worked out by hand."""
    moved = sum((q * p for q, p in exits), ZERO) - size * entry
    return (moved if side == "BUY" else -moved) - cost * (1 + len(exits))


@given(
    side=st.sampled_from(["BUY", "SELL"]), size=ounces, entry=price, first=price, last=price, c=fee
)
def test_a_trade_alone_in_its_market_has_the_very_result_the_books_realized(
    side: str, size: D, entry: D, first: D, last: D, c: D
) -> None:
    half = (size / 2).to_integral_value()
    exits = [(q, p) for q, p in ((half, first), (size - half, last)) if q > ZERO]
    trade = _trade(side, size, entry, exits, c)
    own = own_result(trade, base="XAU", quote="USD")
    assert own == sum((x for x in _books(trade) if x is not None), ZERO)
    assert own is not None and abs(own - _money(side, size, entry, exits, c)) < D("1E-15")


@given(
    side=st.sampled_from(["BUY", "SELL"]),
    one=st.tuples(ounces, price, price),
    two=st.tuples(ounces, price, price),
    c=fee,
    second_first=st.booleans(),
)
def test_two_trades_open_at_once_each_keep_their_own_result_and_add_up_to_the_books(
    side: str, one: tuple[D, D, D], two: tuple[D, D, D], c: D, second_first: bool
) -> None:
    """The books realize both exits at the average of the two entry prices; each trade's own
    result is its own money, and the two together are the books'."""
    a, b = (_trade(side, q, i, [(q, o)], c) for q, i, o in (one, two))
    exits = [b[1], a[1]] if second_first else [a[1], b[1]]
    books = sum((x for x in _books([a[0], b[0], *exits]) if x is not None), ZERO)
    own = [own_result(t, base="XAU", quote="USD") for t in (a, b)]
    for r, (q, i, o) in zip(own, (one, two), strict=True):
        assert r is not None and abs(r - _money(side, q, i, [(q, o)], c)) < D("1E-15")
    assert abs(sum((r for r in own if r is not None), ZERO) - books) < D("1E-15")


def test_a_win_the_books_call_a_loss_is_a_win() -> None:
    """Qodo's review of PR #8: an ounce bought at 4100 and one at 4104; the first closes at 4101,
    1.00 won. At the books' average, 4102, it reads as 1.00 lost."""
    a = _trade("BUY", D(1), D(4100), [(D(1), D(4101))], ZERO)
    b = _trade("BUY", D(1), D(4104), [(D(1), D(4105))], ZERO)
    assert _books([a[0], b[0], a[1], b[1]]) == [None, None, D(-1), D(3)]
    assert [own_result(t, base="XAU", quote="USD") for t in (a, b)] == [D(1), D(1)]


def test_a_fee_taken_in_the_metal_is_counted_at_what_it_cost() -> None:
    """Binance takes a buy's commission from the asset received: fewer ounces at a higher cost
    each, and the part left below a lot is no exit."""
    trade = [
        Fill("BUY", "ENTRY", D("1"), D(4000), D("0.001"), "XAU"),
        Fill("SELL", "STOP_LOSS", D("0.99"), D(4100)),
    ]
    each = (D(4000) / D("0.999")).quantize(STORED, ROUND_HALF_UP)  # 0.999 ounce was received
    won = (D("0.99") * (D(4100) - each)).quantize(STORED, ROUND_HALF_UP)
    assert own_result(trade, base="XAU", quote="USD") == won


def test_an_exit_whose_id_sorts_before_its_entry_still_gives_the_trades_own_result() -> None:
    """Qodo's review of PR #10: a fill's id comes from the clock of the process that booked it. After
    a clock step the exit sorts first; the trade's own result is the same."""
    for side, out, won in (("BUY", D(4101), D("0.94")), ("SELL", D(4099), D("0.94"))):
        entry = Fill(side, "ENTRY", D(1), D(4100), D("0.03"))
        exit_ = Fill("SELL" if side == "BUY" else "BUY", "EXIT", D(1), out, D("0.03"))
        assert own_result([entry, exit_], base="XAU", quote="USD") == won
        assert own_result([exit_, entry], base="XAU", quote="USD") == won


def test_a_trade_whose_ids_are_out_of_order_and_that_left_dust_is_left_to_the_books() -> None:
    """Qodo's second review of PR #10: a fee taken in the metal leaves dust, and dust keeps a cost
    that depends on the order of the fills. With its entries first it would read 33.24, not the
    49.90 it was booked with: the books' figure stands."""
    bought = Fill("BUY", "ENTRY", D(2), D(100), D("0.001"), "XAU")
    first = Fill("SELL", "EXIT", D(1), D(100))
    again = Fill("BUY", "ENTRY", D(1), D(200))
    last = Fill("SELL", "EXIT", D(1), D(200))
    booked = own_result([bought, first, again, last], base="XAU", quote="USD")
    assert booked is not None and booked.quantize(D("0.01")) == D("49.90")
    assert own_result([first, bought, again, last], base="XAU", quote="USD") is None
    # With nothing left, the order of the fills changes nothing.
    last_two = Fill("SELL", "EXIT", D(2), D(200))
    for order in ([bought, first, again, last_two], [first, bought, again, last_two]):
        whole = [Fill(f.side, f.purpose, f.quantity, f.price) for f in order]
        result = own_result(whole, base="XAU", quote="USD")
        assert result is not None and result.quantize(D("0.01")) == D("100.00")


def test_exits_that_do_not_fit_the_entry_leave_the_result_to_the_books() -> None:
    entry = Fill("BUY", "ENTRY", D(1), D(4100))
    for odd in (
        [Fill("SELL", "EXIT", D(1), D(4101))],  # nothing was opened
        [entry, Fill("SELL", "EXIT", D(2), D(4101))],  # more than it holds
        [entry, Fill("BUY", "EXIT", D(1), D(4101))],  # an exit that would add
    ):
        assert own_result(odd, base="XAU", quote="USD") is None
