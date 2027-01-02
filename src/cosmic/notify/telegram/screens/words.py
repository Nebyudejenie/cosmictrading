"""The robots' recorded reasons in plain words (T2, the owner's request of 2026-12-25: "the last
decision and why, in plain words").

Each decision keeps its reasons as its robot wrote them, its first cause last: with the rule's
version, the numbers it was judged on, and UTC times. ``plain`` says the ones a robot can write in
one short sentence, in the owner's time. One it does not know is shown as recorded, without its tag
and version (``cleaned``): never hidden, and never guessed.

``tests/unit/test_telegram_words.py`` goes through every reason the robots' code writes."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from cosmic.market import gold_holidays
from cosmic.notify.telegram.robots import CHECKS, MORE_CHECKS, plain_reason, short
from cosmic.notify.telegram.screens.common import OWNER_ZONE, clock
from cosmic.trading import news
from cosmic.trading.brokers.hfm_trade_check import session_closed

WIDTH = 170  # a reason not known here, in characters
# The robots' day starts at 00:00 UTC (their daily limits): this hour of the owner's day.
DAY_STARTS = f"{datetime(2026, 1, 1, tzinfo=UTC).astimezone(OWNER_ZONE):%H:%M}"
AGAIN = f"it starts again by itself at {DAY_STARTS}"
TOO_SLOW = "the line to its terminal was too slow: an order must leave within 1 second"
NOT_KNOWN = "its money is not known this moment (a price or a booking is missing)"
NO_TERMS = "its terminal has not reported yet how gold trades there"
TOO_FEW = "too few candles yet to judge the trend"
TOO_WIDE = "the broker's price gap (spread) was too wide: the cost would eat the trade"

Words = str | Callable[[re.Match[str], datetime], str]


def _until(at: datetime) -> str:
    return f"{at.astimezone(OWNER_ZONE):%H:%M}"


def no_price(now: datetime) -> str:
    """Why there is no new price now, by gold's own calendars (SH-1)."""
    holiday = gold_holidays.at(now)
    if holiday is not None:
        return f"gold is closed for {holiday.name} until {clock(holiday.end, now)}"
    if session_closed(now) is not None:  # the weekend or the daily break
        return "gold is closed now, or about to open"
    return "gold should be open now, but no new price arrives"


def _news(_: re.Match[str], at: datetime) -> str:
    window = news.window_at(at)
    if window is None:  # recorded a moment past its end
        return "news window: no new trade in it"
    return f"news window ({window.what}): no new trade until {_until(window.end)}"


def _trend(m: re.Match[str], _: datetime) -> str:
    h4, h1 = m.group(1).lower(), m.group(2)
    if h1 is not None:  # Robot A's first rule, until 2026-12-21
        return (
            f"the 4-hour trend is {h4} and the 1-hour {h1.lower()}: it traded only when both "
            "were up or both down"
        )
    return f"the 4-hour trend is {h4}: it buys only when that is up and sells only when it is down"


def _turn(m: re.Match[str], _: datetime) -> str:
    way = m.group(1)
    return f"the big trend is {way}: it waits for the 15-minute price to turn {way} with it"


def _average(m: re.Match[str], _: datetime) -> str:
    way, side = ("up", "above") if m.group(1) == "above" else ("down", "below")
    return (
        f"the big trend is {way} and the 15-minute price turned with it, but it is not {side} "
        "its average yet"
    )


def _estimate(m: re.Match[str], _: datetime) -> str:
    why = m.group(1)
    if "weekend" in why:
        return "gold is closed for the weekend, or opens or closes about now"
    if "daily break" in why:
        return "gold is in its daily break, or enters it about now"
    if "market may be closed" in why:
        return "no new price: gold is closed, or its prices have stopped"
    if "current price" in why:
        return "no fresh price from the broker"
    if "do not move" in why:
        return "the price does not move, so there is nothing to judge"
    if "candles" in why:
        return TOO_FEW
    return f"no estimate of its chance now: {why}"


def _paused(m: re.Match[str], _: datetime) -> str:
    why = m.group(1).split("; it trades again only when you resume it")[0].rstrip(". ")
    return "paused by you" if why in ("paused by the owner", "paused by you") else f"paused: {why}"


def _below_best(m: re.Match[str], _: datetime) -> str:
    return f"stopped for good: its money fell {m.group(1)} % below its best"


def _whole_minute(m: re.Match[str], at: datetime) -> str:
    return f"in its whole first minute {plain(m.group(1), at)}"


# Each reason a robot can write, by words found only in it; the first that matches says it.
_RULES: tuple[tuple[re.Pattern[str], Words], ...] = tuple(
    (re.compile(pattern), words)
    for pattern, words in (
        # Robot B's Gold's Clock (GC-3): its one BUY of the day, and its close
        (r"in the whole first minute after 11:00 New York (.*)", _whole_minute),
        (
            r"(?:its one try|none of its \d+ tries) in the first minute after 11:00 New York",
            "its BUY did not go through in its first minute, so there is none that day",
        ),
        (r"gold was closed at 11:00 New York \((.*)\)", "gold was closed at its hour ({0})"),
        (
            r"the program did not look in the first minute",
            "the system did not look in its first minute (it was stopped, or busy)",
        ),
        (
            r"its time is out, and .* shows no fresh gold price",
            "its time is out, but its terminal shows no fresh price to close at: it tries again "
            "every minute",
        ),
        (r"stored gold price the risk checks read", "the price its checks read was not fresh"),
        # What stops it whatever the market does
        (r"news window", _news),
        (r"news calendar ends", "the news calendar has ended: next year's dates are needed"),
        (
            r"today's net realized result -([\d,.]+) reached the daily loss limit of ([\d,.]+)",
            f"stopped for today: it lost {{0}} USD (its daily limit is {{1}}); {AGAIN}",
        ),
        (
            r"today's loss ([\d,.]+) reached its daily limit of ([\d,.]+)",
            f"stopped for today: it lost {{0}} USD (its daily limit is {{1}}); {AGAIN}",
        ),
        (
            r"stopped for today: (\d+) losing trades in a row",
            f"stopped for today after {{0}} losses in a row; {AGAIN}",
        ),
        (
            r"a full loss on this trade \(([\d,.]+)\) would take today past",
            f"one more full loss ({{0}} USD) would pass today's limit: it waits until {DAY_STARTS}",
        ),
        (
            r"(\d+) (?:consecutive losing trades|losing trades in a row)",
            "locked after {0} losses in a row: it opens nothing more on this demo",
        ),
        (r"([\d.]+) % below its best since START", _below_best),
        (r"(?:WAIT — |^)paused: (.*)", _paused),
        (r"controls are missing", "its controls are missing: it opens nothing"),
        # What it waits for in the market (Robots A, C and D, then Robot B)
        (r"4-hour trend is (UP|DOWN|FLAT)(?: and the 1-hour (UP|DOWN|FLAT))?", _trend),
        (r"15-minute momentum has not just turned (up|down)", _turn),
        (r"15-minute close is not (above|below) its", _average),
        (r"no new 15-minute candle", "no new candle: gold is closed, or its prices have stopped"),
        (r"too few \d+-(?:minute|hour)|no 15-minute candles", TOO_FEW),
        (
            r"no 1-minute setup",
            "no setup: its 15- and 5-minute trends and the 1-minute turn do not agree",
        ),
        (r"no reliable estimate: (.*)", _estimate),
        (r"no current \S+ price|no fresh gold price", "no fresh price from the broker"),
        # Its open trades
        (
            r"holds one trade at a time, and one is (?:still )?open",
            "it has a trade open, and it holds one at a time",
        ),
        (
            r"(\d+) trade\(s\) (?:of this robot )?open: the most at once",
            "it has {0} trades open, the most it may hold",
        ),
        (
            r"a (BUY|SELL) is open: it holds one direction",
            "a {0} is open, and it holds one direction at a time",
        ),
        (r"already on its way", "a trade was on its way already"),
        # Whether the trade fits its money
        (r"spread .*(?:wider than|more than 5 %)", TOO_WIDE),
        (r"no price or no volatility", "no price movement to set its stop by"),
        (
            r"would lose about ([\d,.]+) at the stop, more than the ([\d,.]+) a trade",
            "its smallest trade would lose about {0} USD at its stop, more than the {1} it may",
        ),
        (r"selected trading amount is too small", "its money is too small for the smallest trade"),
        (
            r"its own size:|robot's own size:|smallest trade \(",
            "its smallest trade would risk more than its own size rule allows",
        ),
        (
            r"balance is not known|equity is unknown|nothing to size from|is not a number"
            r"|balance at 00:00 UTC is not known",
            NOT_KNOWN,
        ),
        (r"commission counted for the broker", "the broker's commission is above what it allows"),
        # Its terminal
        (r"could not leave", TOO_SLOW),
        (r"volume step yet|price step stored yet", NO_TERMS),
        (
            r"bridge on the Windows computer must be version",
            "the program on the Windows computer is too old for this trade",
        ),
        (r"self-test is running", "its safety check is running: it trades after it"),
        (r"closed before its START", "it had just started: it decides from the next candle"),
        (r"selling \(a short\) is off", "selling is switched off in your risk policy"),
        # A refusal by a risk check, by what it found; then by its check's name (``refused``)
        (r"today's (\d+) auto trades are used", "its {0} trades a day were used"),
        (
            r"daily loss ([\d,.]+) reached limit ([\d,.]+)",
            "today's loss {0} USD reached the limit of {1}",
        ),
        (r"drawdown ([\d.]+)% reached limit", "its money was {0} % below its best"),
        (r"venues differ by", "the two prices it compares differed too much"),
        (r"cross-venue check unavailable", "the second price it compares with was not available"),
        (r"outside approved band", "the price had already moved away"),
        (r"needs ([\d,.]+) incl\. estimated fees; .* is ([\d,.-]+)", "it needed {0} USD free"),
        (r"reconciliation is|reconciled first", "its books were being checked against the broker"),
        # Old rules, still in the record
        (r"AI's second opinion .* says (\w+)", "the AI's second opinion said {0}"),
        (r"below your 30 %|Your rule opens a trade by itself only", "its chance was too low"),
        (r"needs your approval, and none is waiting", "it needed your approval, and none waited"),
    )
)
_HEAD = re.compile(r"^(?:WAIT|NO TRADE|NOTE|SIZE|SHADOW|REJECTED|ASK) — |^(?:LEARNING|PRACTICE) ")
_ROBOT = re.compile(r"^Robot [A-D] \([^)]*\): ")
_VERSION = re.compile(r" ?\((?:model )?[a-z0-9]+(?:-[a-z0-9]+)*-\d+(?: and [a-z0-9-]+-\d+)?\)")
_CODE = re.compile(r"\bct-[A-Za-z0-9-]+\s?")  # an order's internal code
_CLOCK = re.compile(r"(?:(\d{1,2}) ([A-Z][a-z]{2}) )?(\d\d):(\d\d)(:\d\d)? UTC")
_HOURS = re.compile(r"\b(\d\d)–(\d\d) UTC")
_REFUSED = re.compile(r"(?:Blocked:\s*)?(R\d\d)\b")


def _span(m: re.Match[str]) -> str:
    a, b = (
        datetime(2026, 1, 1, int(h) % 24, tzinfo=UTC).astimezone(OWNER_ZONE) for h in m.groups()
    )
    return f"{a:%H}–{b:%H} your time"


def in_owner_time(text: str, at: datetime) -> str:
    """The text's "15:37 UTC" and "23 Dec 15:37 UTC" as the owner's clock: 18:37, 23 Dec 18:37;
    a session's "07–12 UTC" as 10–15 your time."""

    def one(m: re.Match[str]) -> str:
        day, month, hour, minute, _ = m.groups()
        when = at.astimezone(UTC).replace(hour=int(hour) % 24, minute=int(minute))
        if day is None:
            return f"{when.astimezone(OWNER_ZONE):%H:%M}"
        try:
            when = datetime.strptime(f"{day} {month} {at.year}", "%d %b %Y").replace(
                hour=int(hour) % 24, minute=int(minute), tzinfo=UTC
            )
        except ValueError:  # not a date after all
            return m.group(0)
        if when - at > timedelta(days=180):  # last year's December, read in January
            when = when.replace(year=when.year - 1)
        return f"{when.astimezone(OWNER_ZONE):%d %b %H:%M}"

    return _HOURS.sub(_span, _CLOCK.sub(one, text))


def cleaned(reason: str, at: datetime) -> str:
    """A reason as recorded, without its tag, its rule's version and any internal order code, in
    the owner's time."""
    text = _HEAD.sub("", " ".join(str(reason).split()))
    text = _CODE.sub("", _VERSION.sub("", _ROBOT.sub("", text)))
    return short(in_owner_time(text, at).rstrip(". "), WIDTH)


def known(reason: str, at: datetime) -> str | None:
    """A reason the robots are known to write, in plain words; None for any other."""
    text = " ".join(str(reason).split())
    for pattern, words in _RULES:
        m = pattern.search(text)
        if m is not None:
            if callable(words):
                return words(m, at)
            return words.format(*(g.rstrip(".,") for g in m.groups() if g is not None))
    return None


def plain(reason: str, at: datetime) -> str:
    """One recorded reason in plain words; ``at``: when it was recorded."""
    return known(reason, at) or cleaned(reason, at)


def refused(reason: str, at: datetime) -> str:
    """Why an entry was refused or not filled, in plain words: what the check found, else the
    check's own name, else the broker's answer."""
    text = str(reason).split("refused:", 1)[-1].strip()
    said = known(text, at)
    if said is not None:
        return said
    code = _REFUSED.match(text)
    if code is not None:
        name = CHECKS.get(code.group(1)) or MORE_CHECKS.get(code.group(1), "a risk check")
        return f"stopped by {name}"
    return cleaned(plain_reason(text.removeprefix("venue rejected: ")), at)


def first_cause(reasons: Sequence[Any] | None) -> str:
    """The decision's own line: the last its robot wrote (its notes stand before it)."""
    return str(reasons[-1]) if reasons else ""
