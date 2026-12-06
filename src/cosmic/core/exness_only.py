"""S139, the owner's "EXNESS ONLY" of 2026-12-06: CosmicTrading uses one broker, Exness.

HFM's code is kept, dormant behind this one switch, so its history stays readable and its tests
run with it on. Off, as production ships (ADR-051):

- no HFM bridge is served or asked for anything, and no HFM job runs;
- no HFM page, section, connection, account, instrument, venue or source is offered or shown,
  and nothing the owner sees says HFM;
- the HFM accounts stay disabled whatever it says (a release cannot enable them).

It changes only by a reviewed release the owner deploys, never at run time. In ``core`` so that
every layer may read it (the market data's watch among them)."""

from __future__ import annotations

import re

HFM = False

_HFM_NAME = re.compile(r"(?i)(?<![a-z])hfm(?![a-z])")
# Terminal 3's bridge keeps its first name: it holds the owner's real Exness account (read-only)
# and their Exness demo. Never hidden; the pages call it by its terminal.
EXNESS_UNDER_AN_OLD_NAME = frozenset({"hfm-real"})


def hfm() -> bool:
    """Whether HFM's dormant code is switched on (``HFM``), read at each use."""
    return HFM


def hidden(name: str | None) -> bool:
    """Whether something named for HFM (an account such as ``hfm-sim``, a venue such as
    ``HFM_CENT``, an instrument such as ``CFD:XAU/USD@HFM``, a source such as ``hfm_mt5_bridge``,
    a bridge such as ``hfm-demo``) is kept out of the owner's sight while HFM's code is dormant.
    Its records are kept as they are. Terminal 3's ``hfm-real`` is Exness's, never hidden."""
    if hfm() or not name or name in EXNESS_UNDER_AN_OLD_NAME:
        return False
    return _HFM_NAME.search(name) is not None
