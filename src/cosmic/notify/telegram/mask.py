"""No full account number leaves in a Telegram message (T1, the owner's rule of 2026-12-25: "never
show secrets or full account numbers").

Applied to every message the bot sends, its answers and the outbox's alerts alike, as the last
step before Telegram: a number is shown by its last 4 digits only ("…5678") when it is
- one of the MT5 logins the portal stores (``broker_connections.login``), wherever it stands, a
  connection's nickname included (an owner may name a connection by its number);
- or any other plain run of 7 digits or more: an account number, an MT5 ticket.
Left whole: amounts and prices (a decimal point, or groups of three with commas), dates written
as 8 digits (a trade code's ``T-20261010-7F3K``, a backup's name), times and short numbers."""

from __future__ import annotations

import re
from collections.abc import Iterable

LONG = re.compile(r"(?<![\d.,])\d{7,}(?![\d]|[.,]\d)")
DATE = re.compile(r"20\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])")
SHORTEST_KNOWN = 5  # a stored login shorter than this is not looked for (it would hit amounts)


def short(number: str) -> str:
    return "…" + number[-4:]


def mask(text: str, known: Iterable[str] = ()) -> str:
    """``text`` with every known login and every other long plain number cut to its last 4."""
    for n in sorted({k for k in known if k.isdigit() and len(k) >= SHORTEST_KNOWN}, key=len)[::-1]:
        text = re.sub(rf"(?<![\d.,]){n}(?![\d]|[.,]\d)", short(n), text)
    return LONG.sub(lambda m: m.group() if DATE.fullmatch(m.group()) else short(m.group()), text)
