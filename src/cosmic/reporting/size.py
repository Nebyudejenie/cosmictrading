"""Why a robot's trade is as big as it is, in plain words (TM-1, ADR-064; the owner's plan of
2026-12-13: "each decision card shows the lot, the USD at risk, the % of the balance, and why: the
edge, the probability, the volatility and the drawdown").

From what the robot recorded with its decision (``trade_intents.details``), nothing worked out
again: Robot A, and Robot B's old 1-minute rule, size a trade by their measured edge
(``adaptive_risk``); Robots C and D, and Robot B's Gold's Clock, take a fixed share of their
balance (``share_size``). A trade from before that was recorded has no "why". Pure."""

from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from cosmic.reporting.autopsy import in_r, ounces, usd
from cosmic.trading.adaptive_risk import Branch

A_LOT = Decimal(100)  # ounces of gold in one lot at Exness
# the edge as ``adaptive_risk.choose`` writes it in its reason
_EDGE = re.compile(r"edge LCB ([+-]?[\d.]+) R \(n=(\d+), mean ([+-]?[\d.]+) R\)")
_NEEDS = re.compile(r"fewer than the (\d+) trades it needs")


def number(value: Any) -> Decimal | None:
    """A recorded figure; None when there is none, or it is not one."""
    try:
        return None if value is None else Decimal(str(value))
    except InvalidOperation:
        return None


def _pct(value: Decimal, places: str = "0.01") -> str:
    return f"{value.quantize(Decimal(places), ROUND_HALF_UP).normalize():f} %"


def lots(quantity: Decimal) -> str:
    """ "0.14 lot (14 oz)"."""
    return f"{(quantity / A_LOT).normalize():f} lot ({ounces(quantity)})"


def _edge(reason: str) -> str:
    """Its measured edge: " (10 results: +0.26 R each on average, at worst -0.49 R; it needs
    100)"."""
    found = _EDGE.search(reason)
    if found is None:
        return " (nothing measured yet)"
    needs = _NEEDS.search(reason)
    more = f"; it needs {needs[1]}" if needs is not None else ""
    return (
        f" ({int(found[2]):,} results: {in_r(Decimal(found[3]))} each on average, at worst "
        f"{in_r(Decimal(found[1]))}{more})"
    )


def why(details: Mapping[str, Any], quantity: Decimal) -> str | None:
    """Why this size; None when its robot recorded no reason."""
    share = details.get("share_size")
    if isinstance(share, Mapping):  # Robots C and D, and Gold's Clock
        pct = number(share.get("risk_pct"))
        if pct is None:
            return None
        balance = number(share.get("balance"))
        then = "" if balance is None else f" ({usd(balance)} then)"
        return (
            f"a fixed {_pct(pct)} of its balance{then}, costs counted, in whole ounces rounded down"
        )
    own = details.get("adaptive_risk")
    if not isinstance(own, Mapping) or own.get("mode") != "ENFORCE":
        return None  # not its own size: before S137, or only beside it (a shadow)
    reason, target = str(own.get("reason") or ""), number(own.get("target_pct"))
    branch, taken = str(own.get("branch")), number(own.get("quantity"))
    if target is None or taken is None:
        return None
    cut = f", cut to {ounces(quantity)} by its limits" if quantity < taken else ""
    if branch == Branch.PROBE:
        return (
            f"its edge is not proven yet{_edge(reason)}, so it risks at most its small test "
            f"share, {_pct(target)} of its money{cut}"
        )
    if branch == Branch.MIN_LOT:
        return (
            f"its edge is not proven{_edge(reason)}, and its small test share, {_pct(target)} of "
            f"its money, is less than the broker's smallest trade: it took that one{cut}"
        )
    if branch in (Branch.EDGE, Branch.CEILING):
        most = ", the most it may" if branch == Branch.CEILING else ""
        return (
            f"its edge is proven{_edge(reason)}: a quarter of what that edge allows, "
            f"{_pct(target)} of its money{most}{cut}"
        )
    return None


def chance(details: Mapping[str, Any]) -> str | None:
    """The chance of its target its robot's own model gave it when it opened; None when none is on
    record."""
    record, model = number(details.get("p_win")), number(details.get("probability"))
    if record is not None:  # Robots A, C and D: their rule's measured record
        each = number(details.get("expected_r"))
        made = "" if each is None else f", {in_r(each)} a trade on average"
        return (
            f"{_pct(record * 100, '0.1')} by its rule's record in {details.get('regime')} "
            f"markets like that one{made}"
        )
    if model is not None:  # the one of Robot B's old 1-minute rule
        each = number(details.get("expected"))
        made = "" if each is None else f", {each:+,.2f} USD a trade on average"
        return f"{_pct(model * 100, '0.1')} by its model{made}"
    return None


def volatility(by_moves: bool, away: Decimal | None, details: Mapping[str, Any]) -> str | None:
    """How lively the market was then, in its size. ``by_moves``: its rule sets the stop by it
    (Robots A, C and D: twice the 15-minute ATR); ``away``: its stop's distance from its entry.
    Gold's Clock recorded its own: one average day."""
    day = details.get("average_day")
    if isinstance(day, Mapping):
        wide = number(day.get("usd"))
        return (
            None
            if wide is None
            else (
                f"its stop stood one average day of gold away, {usd(wide)} of price then: the "
                "wider the stop, the fewer the ounces"
            )
        )
    if not by_moves:
        return (
            "its stop always stands about as far away; how lively the market was is in its "
            "model's chance"
        )
    if away is None:
        return None
    return (
        f"its stop stood {abs(away):,.2f} USD of price from its entry, about twice the usual "
        "15-minute move then: the wider the stop, the fewer the ounces"
    )


def line(
    details: Mapping[str, Any], quantity: Decimal, by_moves: bool, away: Decimal | None
) -> str:
    """All of it for a closed trade's card; without a recorded reason, only how big it was."""
    because = why(details, quantity)
    if because is None:
        return f"{lots(quantity)}; its robot recorded no reason for it"
    more = [
        f"{name}: {text}"
        for name, text in (
            ("Its chance of the target then", chance(details)),
            ("Volatility", volatility(by_moves, away, details)),
        )
        if text is not None
    ]
    return ". ".join([f"{lots(quantity)}: {because}", *more])
