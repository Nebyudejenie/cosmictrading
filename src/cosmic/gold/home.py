"""Where a robot trades (S125, the owner's directive of 2026-11-28, ADR-046): its demo account's
broker, that broker's gold, the terminal its orders go to, and the terminal whose price an entry
is made at. Both robots work it out from their account the same way.

- An HFM demo (before S125): HFM's gold, entered at terminal 1's HFM price (HFM's market data),
  its orders through its own terminal's bridge.
- An Exness demo (Robot B's on terminal 1, Robot A's on terminal 2): Exness's gold, entered at
  its own terminal's Exness price, its orders through that same bridge.
"""

from __future__ import annotations

from dataclasses import dataclass

from cosmic.market import hfm_candles
from cosmic.trading.accounts import Account
from cosmic.trading.brokers.mt5_bridge import (
    ADAPTER_2,
    ADAPTER_EXNESS_1,
    ADAPTER_EXNESS_2,
    ADAPTER_EXNESS_4,
    ADAPTER_EXNESS_5,
    BRIDGE,
    BY_ADAPTER,
    symbols_of,
)

HFM_GOLD = "CFD:XAU/USD@HFM"
EXNESS_GOLD = "CFD:XAU/USD@EXNESS"
# Each demo as the owner knows it.
WORDS = {
    ADAPTER_2: "demo 2",
    ADAPTER_EXNESS_1: "Exness demo 1",
    ADAPTER_EXNESS_2: "Exness demo 2",
    ADAPTER_EXNESS_4: "Exness demo 4",
    ADAPTER_EXNESS_5: "Exness demo 5",
}


@dataclass(frozen=True)
class Home:
    broker: str  # as the owner reads it: HFM or Exness
    gold: str  # the instrument key
    symbol: str  # the gold's MT5 symbol there
    prices: str  # the bridge whose price an entry is made at
    own: str  # the bridge its orders go through (its fast lane, its version)
    source: str  # where that price is stored
    word: str  # the demo, as the owner knows it

    @property
    def exness(self) -> bool:
        return self.broker == "Exness"


def of(account: Account) -> Home:
    """The home of a robot whose mandate is on this account."""
    adapter = account.broker_adapter or ""
    bridge = BY_ADAPTER.get(adapter)
    word = WORDS.get(adapter, "demo")
    if bridge is None or bridge.venue != "EXNESS" or bridge.quote_source is None:
        own = bridge.name if bridge is not None else BRIDGE
        hfm = hfm_candles.HFM  # HFM's own price and source, whatever the market data is now
        return Home("HFM", HFM_GOLD, hfm.symbol, BRIDGE, own, hfm.source, word)
    symbol = symbols_of(bridge).get(EXNESS_GOLD, hfm_candles.EXNESS.symbol)
    return Home("Exness", EXNESS_GOLD, symbol, bridge.name, bridge.name, bridge.quote_source, word)
