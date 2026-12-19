"""S141i: only a broker's rounding to the cent is booked as a rounding, deal by deal."""

from __future__ import annotations

from decimal import Decimal as D

from cosmic.trading.brokers.mt5_bridge import DealRounding
from cosmic.trading.reconcile import bookable


def _deal(ticket: str, booked: str, exact: str) -> DealRounding:
    return DealRounding(ticket, D(booked), D(exact))


def test_only_a_profit_in_whole_cents_less_than_a_cent_from_its_prices_is_a_rounding() -> None:
    found = [
        _deal("1", "3.93", "3.927"),  # Exness, 2026-12-18: +0.003
        _deal("2", "-1.69", "-1.698"),  # +0.008
        _deal("3", "-2.10", "-2.104"),  # +0.004
        _deal("4", "17.79", "17.79"),  # nothing to book
        _deal("5", "-1.68", "-1.698"),  # 1.8 cents: a real difference, for the check to show
        _deal("6", "-1.70", "-1.71"),  # exactly a cent: not a rounding
        _deal("7", "3.925", "3.927"),  # not in whole cents: not the broker's rounding
    ]
    assert [(r.ticket, r.rounding) for r in bookable(found)] == [
        ("1", D("0.003")),
        ("2", D("0.008")),
        ("3", D("0.004")),
    ]
