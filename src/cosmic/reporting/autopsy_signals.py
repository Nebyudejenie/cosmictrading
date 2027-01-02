"""Trade Autopsy, part 2: a robot's signal that became no trade, judged from facts alone (TA-2; the
owner's request of 2026-12-25 and their answers of 2026-12-25 and 2026-12-28, ADR-063).

- **REFUSED:** a risk check, the news guard, the daily limit, the limit of loss on one trade or a
  stop for good said no.
- **MISSED:** its rule said trade and nothing was filled, for a reason outside them: too slow, a
  requote or another refusal of the broker, the price gone, its terminal silent.
- **No card, only counted** (``Stop.kind`` None): the robot was paused or off, held a trade or had
  an order on its way already, its rule's own filters said no, the signals after the first one that
  met a stop for good, and the candles it did not decide on.

``stopped`` sorts what a robot, its checks and its broker recorded; ``Signal.after`` is what the
price did afterwards, SIMULATED; ``told`` writes the card's lines. ``autopsy_signals_facts`` reads
the records. No AI, and nothing here changes a rule, a size or an order.

A reason that is not sorted here is MISSED with its own words, never hidden and never guessed:
``tests/unit/test_autopsy_signals.py`` goes through every reason the robots' code writes."""

from __future__ import annotations

import re
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal

from cosmic.core.money import ZERO
from cosmic.notify.telegram.robots import CHECKS, MORE_CHECKS
from cosmic.reporting.autopsy import in_r, market, nearest, ounces, signed, usd, utc

REFUSED, MISSED = "REFUSED", "MISSED"
MEANS = {
    REFUSED: "a check or a limit of yours said no: a risk check, the news guard, its daily limit, "
    "its limit of loss on one trade, or its stop for good",
    MISSED: "its rule said trade and nothing was filled, for another reason: too slow, a requote "
    "or another refusal of the broker, the price gone, or its terminal silent",
}
# What said no
NEWS = "the news guard"
DAY = "its daily loss limit"
A_TRADE = "its limit of loss on one trade"
FOR_GOOD = "its stop for good"
GOAL = "its profit goal, which it had reached"
LOCK = "the lock after losses in a row (R08)"
SELLING = "your risk policy: selling is switched off"
MODE = f"{MORE_CHECKS['R01']} (R01)"
TRADES_A_DAY = "its number of trades a day (until 14 December)"
RUN = "the limits of its run"
# What went wrong
SLOW = "too slow: an order must leave within 1 second"
REQUOTE = "a requote: the broker asked for a new price"
GONE = "the price had moved past its limit: not filled"
BROKER = "the broker refused the order"
BRIDGE = "its bridge did not take the order in time"
SWITCHED_OFF = "demo trading was switched off for its terminal"
NOT_READY = "its terminal was not ready"
NO_PRICE = "no fresh price"
NO_MONEY = "its balance was not known"
LAPSED = "its time ran out before it was sent"
NO_DAYS = "its stop could not be measured: prices of gold's past days were not stored"
NOT_THERE = "this system was not looking at its moment"
RESTARTED = "this system restarted before it was sent"
OTHER = "another reason"
# Only counted
PAUSED = "it was paused or off"
HELD = "a trade was already open"
ON_ITS_WAY = "an order was already on its way"
TESTING = "its safety check was running"
FILTERED = "its rule's own filters said no"
AFTER_STOP = "it had stopped for good"
SILENT = "a candle without a decision"

ENDS = frozenset({FOR_GOOD, GOAL})  # only the first signal that meets one has a card
# The rule of Robots A, C and D closes a trade after it, Robot B's old one far sooner; Gold's Clock
# at 02:00 New York (``Signal.time_out``).
HOLD = timedelta(hours=24)


@dataclass(frozen=True)
class Stop:
    """What stopped a signal. ``why``: as it was recorded, without its tag."""

    kind: str | None  # REFUSED, MISSED; None: only counted
    what: str
    why: str = ""


# Each line a robot's decision can end with, by its own words; the first that matches sorts it.
_LINES: tuple[tuple[re.Pattern[str], str | None, str], ...] = tuple(
    (re.compile(pattern), kind, what)
    for pattern, kind, what in (
        (r"^WAIT — (?:news window: |the news calendar ends )", REFUSED, NEWS),
        (r"^WAIT — (?:stopped for today: |a full loss on this trade \()", REFUSED, DAY),
        (r"^WAIT — (?:stopped for good|loss limit): ", REFUSED, FOR_GOOD),
        (r"^WAIT — target reached: ", REFUSED, GOAL),
        (r"^WAIT — the account is locked: ", REFUSED, LOCK),
        (
            r"^WAIT — (?:the robot's own size: |its own size: |its loss at the stop \("
            r"|Your selected trading amount is too small|.{1,40} smallest (?:gold )?trade \()",
            REFUSED,
            A_TRADE,
        ),
        (r"^WAIT — selling \(a short\) is off", REFUSED, SELLING),
        (r"^WAIT — (?:paused: |this candle closed before its START)", None, PAUSED),
        (
            r"^WAIT — (?:.{1,20} holds one trade at a time, and one is (?:still )?open"
            r"|\d+ trade\(s\) open: |a \w+ is open: it holds one direction)",
            None,
            HELD,
        ),
        (r"^WAIT — a trade of this gold is already on its way", None, ON_ITS_WAY),
        (r"^WAIT — the demo self-test is running", None, TESTING),
        (
            r"^(?:WAIT|NO TRADE) — (?:The broker's spread |the commission counted for the broker "
            r"|the AI's second opinion |REJECTED, below |not taken: )|^(?:REJECTED|ASK) — ",
            None,
            FILTERED,
        ),
        (r"^(?:WAIT|NO TRADE) — an order could not leave ", MISSED, SLOW),
        (
            r"^WAIT — (?:no current .{1,20} price|.{1,20} (?:has|shows) no fresh gold price"
            r"|the stored gold price the risk checks read is not fresh)",
            MISSED,
            NO_PRICE,
        ),
        (
            r"^WAIT — (?:.{1,40} gold has no price step stored yet"
            r"|.{1,20} has not reported its gold's volume step yet)"
            r"|^(?:WAIT|NO TRADE) — the bridge on the Windows computer must be version ",
            MISSED,
            NOT_READY,
        ),
        (
            r"^WAIT — (?:its demo's equity is unknown|its balance is not known now"
            r"|its balance at 00:00 UTC is not known now|a figure to size from is not a number"
            r"|nothing to size from )|^no stop distance or no money to risk",
            MISSED,
            NO_MONEY,
        ),
        (  # Gold's Clock's stop, one average day
            r"^WAIT — (?:only \d+ of gold's past days are stored"
            r"|gold's prices of .{1,12} are missing|only \d+ hours of gold's prices of "
            r"|gold's past days have no range )",
            MISSED,
            NO_DAYS,
        ),
        (r"^WAIT — the program did not look in the first minute ", MISSED, NOT_THERE),
        (
            r"^WAIT — (?:its controls are missing|its daily stop is a share of its balance"
            r"|this is not .{1,20} own demo|a figure to set its stop by is not a number"
            r"|no price or no range to set its stop by|one average day \()"
            r"|^(?:WAIT|NO TRADE) — no price or no volatility ",
            MISSED,
            OTHER,
        ),
    )
)
# What a broker's side answered to an order that filled nothing, by its recorded words.
_ANSWERS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern, re.I), what)
    for pattern, what in (
        (r"^10004\b|\brequote\b", REQUOTE),
        (r"too late|^late: ", SLOW),
        (r"demo execution is off", SWITCHED_OFF),
        (r"^venue unavailable", BRIDGE),
        (r"^not sent: |^the bridge \(version ", NOT_READY),
        (r"^never transmitted \(|^interrupted before transmission", RESTARTED),
        (r"^entry (?:EXPIRED|CANCELLED) unfilled", GONE),
    )
)
_TAG = re.compile(r"^(?:WAIT|NO TRADE|REJECTED|ASK) — ")
# Gold's Clock's row of a day none of whose seconds could: the last of them's reason follows.
_ALL_MINUTE = re.compile(r"(?<=^WAIT — )in the whole first minute after 11:00 New York ")
_ANEW = re.compile(r"^not sent in its moment: ")  # its earlier order, withdrawn at its next look
_CODE = re.compile(r"^(?:Blocked: )?(R\d\d)\b:? ?")
_PREFIX = re.compile(r"^(?:venue rejected: |venue unavailable, not accepted: |not sent: )")
_ENDED = re.compile(r"below its best since START|reached the daily loss limit of")
_WITHDRAWN = re.compile(r"^(?:paused by the owner|switched off by the owner|emergency stop)")
AT_THE_BROKER = frozenset({REQUOTE, GONE, BROKER})  # its order did reach the broker


def line(text: str) -> Stop:
    """What a robot's own decision line says stopped it: it never proposed the trade."""
    said = " ".join(text.split())
    why = _TAG.sub("", said)
    sorts = _ALL_MINUTE.sub("", said)
    for pattern, kind, what in _LINES:
        if pattern.search(sorts) is not None:
            return Stop(kind, what, why)
    return Stop(MISSED, OTHER, why)


def _by_a_check(text: str) -> Stop | None:
    found = _CODE.match(text)
    if found is None:
        return None
    code = found.group(1)
    name = CHECKS.get(code) or MORE_CHECKS.get(code) or "a risk check"
    return Stop(REFUSED, f"{name} ({code})", text[found.end() :])


def _by_its_run(why: str) -> Stop:
    """Why its run did not let it through after its checks had passed (``mandates.approve``)."""
    if "auto trades are used" in why:
        return Stop(REFUSED, TRADES_A_DAY, why)
    if "are open or waiting to fill" in why:
        return Stop(None, HELD, why)
    if why.startswith("mode "):
        return Stop(REFUSED, MODE, why)
    if why.startswith("its loss at the stop"):
        return Stop(REFUSED, A_TRADE, why)
    if why.startswith("today's loss"):
        return Stop(REFUSED, DAY, why)
    return Stop(REFUSED, RUN, why)


def proposal(
    status: str, reason: str, *, at_send: str | None = None, answer: str | None = None
) -> Stop:
    """What stopped a trade its robot did propose. ``at_send``: what the last checks before
    sending refused it for; ``answer``: what its order's refusal, or its broker, said."""
    why = " ".join((reason or "").split())
    if status == "NON_EXECUTABLE":
        return _by_a_check(why) or Stop(REFUSED, "the order's own checks", why)
    if why.startswith("demo mandate: "):
        return _by_its_run(why.removeprefix("demo mandate: "))
    by_check = _by_a_check(why) or (_by_a_check(at_send) if at_send else None)
    if by_check is not None:
        return by_check
    if status == "EXPIRED" or _ANEW.match(why) is not None:
        return Stop(MISSED, LAPSED, why)
    if status == "EXECUTION_FAILED":
        said = " ".join((answer or why).split())
        own = _PREFIX.sub("", said)
        for pattern, what in _ANSWERS:
            if any(pattern.search(x) for x in (own, said, why)):
                return Stop(MISSED, what, own)
        return Stop(MISSED, BROKER, own)
    if answer is not None and answer.startswith("never transmitted: "):
        return Stop(REFUSED, MODE, why)
    if _ENDED.search(why) is not None:
        return Stop(REFUSED, FOR_GOOD, why)
    if "profit goal of" in why:
        return Stop(REFUSED, GOAL, why)
    if status == "REVOKED" or _WITHDRAWN.match(why) is not None:
        return Stop(None, PAUSED, why)  # the owner withdrew it before it was sent
    return Stop(MISSED, OTHER, why)


@dataclass(frozen=True)
class Plan:
    """The trade it would have been. ``own``: its robot set these prices; else they are worked
    out afterwards by its rule, because it was stopped before that."""

    limit: Decimal
    stop: Decimal
    target: Decimal
    own: bool


TARGET, STOPPED, TIME, OPEN, NO_DATA = "TARGET", "STOPPED", "TIME", "OPEN", "NO_DATA"


@dataclass(frozen=True)
class After:
    """What the price did after it, by its broker's stored candles (SIMULATED): its target or its
    stop came first, or neither until its rule closes a trade; ``OPEN``: not over yet; ``NO_DATA``:
    prices are missing, so which came first is not known."""

    how: str
    at: datetime | None = None
    price: Decimal | None = None


@dataclass(frozen=True)
class Signal:
    """A signal that became no trade, as the records have it."""

    id: uuid.UUID  # its decision's
    robot: str
    account: str
    at: datetime
    side: str
    stop: Stop
    why: str = ""  # why its rule said trade
    bid: Decimal | None = None
    ask: Decimal | None = None
    session: str = ""
    plan: Plan | None = None
    ounces: Decimal | None = None
    sent_ms: int | None = None
    code: str | None = None  # its proposal's, with its full record
    intent_id: uuid.UUID | None = None
    after: After | None = None
    rule: str = ""  # which of its robot's rules, for the robot that has had two (GC-3)
    time_out: str = ""  # its rule's fixed hour to close, for a rule that has one

    @property
    def entry(self) -> Decimal | None:
        """The price it was decided on: where the simulated trade opens."""
        return self.ask if self.side == "BUY" else self.bid

    @property
    def result_r(self) -> Decimal | None:
        """The simulated result in planned R, before swap."""
        a, p = self.after, self.plan
        if a is None or a.price is None or p is None or self.entry is None:
            return None
        one = abs(p.limit - p.stop)
        made = a.price - self.entry if self.side == "BUY" else self.entry - a.price
        return made / one if one > ZERO else None


def _signal(s: Signal) -> str:
    size = f" {ounces(s.ounces)}" if s.ounces else ""
    p = s.plan
    if p is None:
        said = f"{s.side}{size}; its stop and target were not set"
    else:
        said = (
            f"{s.side}{size} at {p.limit:,.2f} or better, stop {p.stop:,.2f}, target "
            f"{p.target:,.2f}"
        )
        if s.ounces:
            said += f"; {usd(s.ounces * abs(p.limit - p.stop))} to lose at its stop (1 R)"
        if not p.own:
            said += " (worked out by its rule afterwards: it was stopped before they were stored)"
    return f"{said}. Why: {s.why}" if s.why else said


def _order(s: Signal) -> str:
    if s.stop.what not in AT_THE_BROKER:
        return "none reached the broker"
    fast = "" if s.sent_ms is None else f" {s.sent_ms:,} ms after its decision"
    return f"reached the broker{fast}; nothing was filled"


def _after(s: Signal, clock: Callable[[datetime], str]) -> str:
    a = s.after
    if a is None:
        return "not judged: without its stop and target nothing can be followed"
    hours = HOLD // timedelta(hours=1)
    if a.how == NO_DATA:
        return "not known: prices are missing for a part of it"
    if a.how == OPEN:
        return "not over yet: neither its target nor its stop has come"
    r = s.result_r
    made = "" if r is None else f": {in_r(r)}"
    if s.ounces and s.plan is not None and r is not None:
        made += f", {signed(r * s.ounces * abs(s.plan.limit - s.plan.stop))} USD"
    if a.how == TIME and s.time_out:
        return f"neither its target nor its stop came before its time was out, {s.time_out}{made}"
    if a.how == TIME:
        return f"neither its target nor its stop came within {hours} hours{made} at their end"
    which = "its target" if a.how == TARGET else "its stop"
    when = "" if a.at is None else f", at {clock(a.at)}"
    return f"{which} would have come first{when}{made}"


SIMULATED = "What the price did after · SIMULATED"


def told(s: Signal, clock: Callable[[datetime], str] = utc) -> list[tuple[str, str]]:
    """The card's lines, in the owner's words."""
    why = f": {s.stop.why}" if s.stop.why else ""
    return [
        *([("Its rule", s.rule)] if s.rule else []),
        ("Signal", _signal(s)),
        ("What stopped it", f"{s.stop.what}{why}"),
        ("Market then", market(s.bid, s.ask, s.session)),
        ("News", nearest(s.at, s.at, "it")),
        ("Its order", _order(s)),
        (SIMULATED, _after(s, clock)),
    ]


def counted(numbers: Counter[str]) -> str:
    """The signals and candles without a card, on one line, the most frequent first."""
    return " · ".join(f"{n:,} × {what}" for what, n in numbers.most_common() if n) or "none"
