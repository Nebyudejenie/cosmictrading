"""Trade Autopsy: a robot's closed trade judged from facts alone, with one cause label (TA-1; the
owner's request of 2026-12-25 and their answers of 2026-12-25 and 2026-12-28, ADR-063).

No AI writes or judges a card, and nothing here changes a rule, a size or an order. This module is
the judge: arithmetic over one trade's facts, which ``autopsy_facts`` reads from the records.

**One main label**, the first in the owner's fixed order (``ORDER``) whose test is broken; with
none, NORMAL WIN or NORMAL LOSS. **The other causes** found are listed on the same card and are
never counted: a summary counts main labels only. OWNER ACTION is asked first, because such a
trade leaves the robot's own statistics, as the owner's closes by hand do (ADR-055); RULE NOT
FOLLOWED is a robot's fault only.

**The card's R** is the planned one: the loss at the stop the checks approved before the order
left. /lasttrade shows the card's; in the bot's other messages R is of what filled
(``gold.learning``), so the two may differ a little.

**The limits** (``SENT_WITHIN_MS`` and the rest) are the owner's starting values; each card shows
the one it was judged by. A test whose fact is not on record is not judged, and says so."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal

from cosmic.core.money import ZERO
from cosmic.trading import news

OWNER_ACTION = "OWNER ACTION"
RULE_NOT_FOLLOWED = "RULE NOT FOLLOWED"
RISK = "RISK"
EXECUTION = "EXECUTION"
DATA = "DATA"
NEWS_SHOCK = "NEWS SHOCK"
LUCKY_WIN = "LUCKY WIN"
NORMAL_WIN = "NORMAL WIN"
NORMAL_LOSS = "NORMAL LOSS"
ORDER = (OWNER_ACTION, RULE_NOT_FOLLOWED, RISK, EXECUTION, DATA, NEWS_SHOCK, LUCKY_WIN)
LABELS = (*ORDER, NORMAL_WIN, NORMAL_LOSS)
MEANS = {
    OWNER_ACTION: "you closed it, or a part of it, or moved its stop or target: not a result of "
    "the robot",
    RULE_NOT_FOLLOWED: "its side, size, stop or target was not as the robot decided",
    RISK: "it lost more than planned, or a limit was broken",
    EXECUTION: "its order left late, was requoted, or filled at a worse price",
    DATA: "the price it was decided on was old or out of line, or its prices stopped coming",
    NEWS_SHOCK: "big US news came just before it opened or while it was open",
    LUCKY_WIN: "it won, after coming close to its stop",
    NORMAL_WIN: "it won, and nothing went wrong",
    NORMAL_LOSS: "it lost no more than planned, and nothing went wrong",
}

SENT_WITHIN_MS = 1000  # the owner's 1-second rule, from the decision to the broker
SLIPPED_R = Decimal("0.10")  # a price worse (EXECUTION) or better (moved by hand) by more
PRICE_AGE_S = Decimal(5)
NEWS_BEFORE = timedelta(minutes=15)  # a release this long before the entry, or while it is open
LOST_R = Decimal("1.2")
DEEP_R = Decimal("-0.8")  # a win whose worst point was here or below
# The calendar's first day: a trade opened before it is not judged by the news.
NEWS_FROM = news.RELEASES[0].at.replace(hour=0, minute=0)

STOP, TARGET, ROBOT, BY_HAND, PORTAL, GUARD = (
    "STOP",
    "TARGET",
    "ROBOT",
    "BY_HAND",
    "PORTAL",
    "GUARD",
)
YOURS = frozenset({BY_HAND, PORTAL})
HELD = frozenset({STOP, TARGET})  # the levels its broker holds, which can be moved by hand
NAMED = {STOP: "its stop", TARGET: "its target", ROBOT: "its own exit"}
R2 = Decimal("0.01")


@dataclass(frozen=True)
class Exit:
    """One order that closed the trade, or a part of it."""

    at: datetime
    how: str
    ounces: Decimal
    price: Decimal
    why: str  # in the owner's words
    due: Decimal | None = None  # the price it was decided at: its stop, its target, its bid or ask


@dataclass(frozen=True)
class Day:
    """The robot's own day (UTC) once this trade had closed, and what it may lose in one."""

    result: Decimal
    limit: Decimal


@dataclass(frozen=True)
class Facts:
    """A closed trade as the records have it. None: not on record, so not judged."""

    intent_id: uuid.UUID
    code: str
    robot: str
    account: str
    # decided
    side: str
    ounces: Decimal
    limit: Decimal  # the worst entry price it allowed
    stop: Decimal | None
    target: Decimal | None
    risk: Decimal | None  # its planned loss in USD: 1 R
    risk_pct: Decimal | None  # of its money then
    why: str
    risk_limit: Decimal | None  # the most this robot may plan to lose on a trade
    # filled
    filled: Decimal
    filled_side: str
    entry: Decimal
    opened: datetime
    exits: tuple[Exit, ...]
    net: Decimal  # after costs
    costs: Decimal
    # the market at its decision
    bid: Decimal | None = None
    ask: Decimal | None = None
    session: str = ""
    trends: str | None = None
    price_age: Decimal | None = None  # seconds
    gap: Decimal | None = None  # R10's, in bps
    gap_limit: Decimal | None = None
    # what was sent
    sent_stop: Decimal | None = None
    sent_target: Decimal | None = None
    sent_ms: int | None = None
    requotes: int = 0
    # while it was open
    worst: Decimal | None = None  # USD, 0 or below
    best: Decimal | None = None  # USD, 0 or above
    holes: bool = False  # prices missing for a part of it
    stalls: tuple[str, ...] = ()
    day: Day | None = None
    sized: str = ""  # why it was that big, as its robot recorded it (TM-1)
    rule: str = ""  # which of its robot's rules, for the robot that has had two (GC-3)

    @property
    def closed(self) -> datetime:
        return max((x.at for x in self.exits), default=self.opened)

    @property
    def yours(self) -> Decimal:
        """The ounces the owner closed."""
        return sum((x.ounces for x in self.exits if x.how in YOURS), ZERO)

    def r(self, usd: Decimal | None) -> Decimal | None:
        """An amount in R."""
        if usd is None or not self.risk or self.risk <= ZERO:
            return None
        return usd / self.risk

    def r_of_price(self, worse: Decimal | None) -> Decimal | None:
        """A price difference (an ounce) in R."""
        return None if worse is None else self.r(worse * self.ounces)

    @property
    def result_r(self) -> Decimal | None:
        return self.r(self.net)

    @property
    def entry_worse(self) -> Decimal | None:
        """How much worse than the price it was decided on it filled (USD an ounce)."""
        due = self.ask if self.side == "BUY" else self.bid
        if due is None:
            return None
        return self.entry - due if self.side == "BUY" else due - self.entry

    def exit_worse(self, x: Exit) -> Decimal | None:
        if x.due is None:
            return None
        return x.due - x.price if self.side == "BUY" else x.price - x.due


@dataclass(frozen=True)
class Check:
    """One test of a card: what was found, the limit it was judged by, and whether it is broken
    (None: not on record, not judged)."""

    label: str
    name: str
    found: str
    limit: str
    broken: bool | None


@dataclass(frozen=True)
class Card:
    facts: Facts
    checks: tuple[Check, ...]
    label: str
    others: tuple[str, ...] = field(default=())  # never counted

    @property
    def causes(self) -> tuple[Check, ...]:
        """Every broken test, the main label's first."""
        return tuple(c for c in self.checks if c.broken)

    @property
    def not_judged(self) -> tuple[Check, ...]:
        return tuple(c for c in self.checks if c.broken is None)

    @property
    def robots_own(self) -> bool:
        """Whether it counts in the robot's own statistics."""
        return self.label != OWNER_ACTION


def usd(value: Decimal) -> str:
    return f"{value:,.2f} USD"


def in_r(value: Decimal) -> str:
    r = value.quantize(R2, ROUND_HALF_UP)
    return f"{r:+.2f} R" if r else "0.00 R"


def ounces(value: Decimal) -> str:
    return f"{value.normalize():f} oz"


def _slip(worse_r: Decimal) -> str:
    """ "0.03 R worse than decided"."""
    r = worse_r.quantize(R2, ROUND_HALF_UP)
    if r == ZERO:
        return "as decided"
    return f"{abs(r):.2f} R {'worse' if r > ZERO else 'better'} than decided"


NOT_KNOWN = "not on record"
HOLES = "no prices for a part of it (a holiday, or they are missing)"


def _owner(t: Facts) -> list[Check]:
    closed = "no"
    if t.yours > ZERO:
        whole = t.yours >= sum((x.ounces for x in t.exits), ZERO)
        where = " and ".join(
            words
            for how, words in ((BY_HAND, "by hand in MT5"), (PORTAL, "from the portal"))
            if any(x.how == how for x in t.exits)
        )
        closed = f"{'all of it' if whole else ounces(t.yours)}, {where}"
    out = [Check(OWNER_ACTION, "Closed by you", closed, "none of it", t.yours > ZERO)]
    for x in t.exits:
        if x.how not in HELD:
            continue
        worse = t.r_of_price(t.exit_worse(x))
        name = f"{'Stop' if x.how == STOP else 'Target'} moved by hand"
        limit = f"not filled more than {SLIPPED_R} R better than decided"
        if worse is None:
            out.append(Check(OWNER_ACTION, name, NOT_KNOWN, limit, None))
        else:
            out.append(
                Check(OWNER_ACTION, name, f"filled {_slip(worse)}", limit, worse < -SLIPPED_R)
            )
    return out


def _rule(t: Facts) -> list[Check]:
    out = [
        Check(
            RULE_NOT_FOLLOWED,
            "Side",
            t.filled_side,
            f"{t.side}, as decided",
            t.filled_side != t.side,
        ),
        Check(
            RULE_NOT_FOLLOWED,
            "Size",
            ounces(t.filled),
            f"{ounces(t.ounces)}, as decided",
            t.filled != t.ounces,
        ),
    ]
    for name, sent, due in (
        ("Stop sent", t.sent_stop, t.stop),
        ("Target sent", t.sent_target, t.target),
    ):
        if due is None:
            continue
        out.append(
            Check(
                RULE_NOT_FOLLOWED,
                name,
                NOT_KNOWN if sent is None else f"{sent:,.2f}",
                f"{due:,.2f}, as decided",
                None if sent is None else sent != due,
            )
        )
    return out


def _risk(t: Facts) -> list[Check]:
    r = t.result_r
    out = [
        Check(
            RISK,
            "Its result",
            NOT_KNOWN if r is None else in_r(r),
            f"at most {LOST_R} R lost",
            None if r is None else r < -LOST_R,
        )
    ]
    if t.risk_limit is not None:
        out.append(
            Check(
                RISK,
                "Planned loss",
                NOT_KNOWN if t.risk is None else usd(t.risk),
                f"at most {usd(t.risk_limit)} a trade",
                None if t.risk is None else t.risk > t.risk_limit,
            )
        )
    if t.day is None:
        out.append(Check(RISK, "Its robot's day", NOT_KNOWN, "its daily loss limit", None))
    else:
        out.append(
            Check(
                RISK,
                "Its robot's day",
                f"{t.day.result:+,.2f} USD once it had closed",
                f"at most {usd(t.day.limit)} lost in a day",
                t.net < ZERO and t.day.result < -t.day.limit,
            )
        )
    return out


def _execution(t: Facts) -> list[Check]:
    ms = t.sent_ms
    out = [
        Check(
            EXECUTION,
            "Decision to send",
            NOT_KNOWN if ms is None else f"{ms:,} ms",
            f"at most {SENT_WITHIN_MS:,} ms",
            None if ms is None else ms > SENT_WITHIN_MS,
        ),
        Check(
            EXECUTION,
            "Requotes",
            "none" if not t.requotes else f"{t.requotes}",
            "none",
            t.requotes > 0,
        ),
    ]
    limit = f"at most {SLIPPED_R} R worse than decided"
    slips = [("Entry price", t.entry_worse)]
    slips += [
        (f"{NAMED[x.how][4:].capitalize()} price", t.exit_worse(x))
        for x in t.exits
        if x.how in NAMED
    ]
    for name, by in slips:
        worse = t.r_of_price(by)
        out.append(
            Check(
                EXECUTION,
                name,
                NOT_KNOWN if worse is None else _slip(worse),
                limit,
                None if worse is None else worse > SLIPPED_R,
            )
        )
    return out


def _data(t: Facts) -> list[Check]:
    age, gap, band = t.price_age, t.gap, t.gap_limit
    return [
        Check(
            DATA,
            "Age of the price",
            NOT_KNOWN if age is None else f"{max(age, ZERO):.1f} s",
            f"at most {PRICE_AGE_S} s",
            None if age is None else age > PRICE_AGE_S,
        ),
        Check(
            DATA,
            "Gap to the second price (R10)",
            f"{abs(gap):.1f} bps" if gap is not None else NOT_KNOWN,
            f"at most {band.normalize():f} bps" if band is not None else "R10's own limit",
            None if gap is None or band is None else abs(gap) > band,
        ),
        Check(
            DATA,
            "Its prices while open",
            "; ".join(t.stalls) or "no alarm",
            "no alarm",
            bool(t.stalls),
        ),
    ]


def shock(opened: datetime, closed: datetime) -> news.Release | None:
    """The big US news that came just before it opened or while it was open: the first."""
    for release in news.RELEASES:
        if opened - NEWS_BEFORE <= release.at <= closed:
            return release
    return None


def _news(t: Facts) -> list[Check]:
    limit = f"none from {NEWS_BEFORE // timedelta(minutes=1)} minutes before it to its end"
    if t.opened < NEWS_FROM or not news.known(t.closed):
        return [Check(NEWS_SHOCK, "Big US news", "no news calendar for that day", limit, None)]
    r = shock(t.opened, t.closed)
    if r is None:
        return [Check(NEWS_SHOCK, "Big US news", "none", limit, False)]
    when = "before it opened" if r.at < t.opened else "while it was open"
    return [Check(NEWS_SHOCK, "Big US news", f"{r.what} at {r.at:%H:%M} UTC, {when}", limit, True)]


def _luck(t: Facts) -> list[Check]:
    if t.net <= ZERO:
        return []
    r = t.r(t.worst)
    limit = f"a win no deeper than {DEEP_R} R"
    if r is None:
        return [Check(LUCKY_WIN, "Its worst point", "no price data", limit, None)]
    # how deep it was seen is a fact; that it was no deeper is not one with prices missing
    broken = True if r <= DEEP_R else None if t.holes else False
    part = f", {HOLES}" if t.holes else ""
    return [Check(LUCKY_WIN, "Its worst point", in_r(r) + part, limit, broken)]


def judge(t: Facts) -> Card:
    """The card of a closed trade: every test, its one main label and the other causes."""
    checks = (
        *_owner(t),
        *_rule(t),
        *_risk(t),
        *_execution(t),
        *_data(t),
        *_news(t),
        *_luck(t),
    )
    broken = [label for label in ORDER if any(c.broken and c.label == label for c in checks)]
    if broken:
        return Card(t, checks, broken[0], tuple(broken[1:]))
    return Card(t, checks, NORMAL_WIN if t.net > ZERO else NORMAL_LOSS)


# ---- the card's lines, for the portal and the bot ---------------------------------------------


def utc(at: datetime) -> str:
    return f"{at:%d %b %H:%M} UTC"


def lasted(long: timedelta) -> str:
    """ "42 s", "12 min", "3 h 05 min", "2 days 4 h"."""
    seconds = max(int(long.total_seconds()), 0)
    minutes, hours, days = seconds // 60, seconds // 3600, seconds // 86_400
    if minutes == 0:
        return f"{seconds} s"
    if hours == 0:
        return f"{minutes} min"
    if days == 0:
        return f"{hours} h {minutes % 60:02d} min"
    return f"{days} day{'s' if days != 1 else ''} {hours % 24} h"


def signed(value: Decimal) -> str:
    return f"{value:+,.2f}" if round(value, 2) else "0.00"


def _decision(t: Facts) -> str:
    levels = "".join(
        f", {name} {level:,.2f}"
        for name, level in (("stop", t.stop), ("target", t.target))
        if level is not None
    )
    said = f"{t.side} {ounces(t.ounces)} at {t.limit:,.2f} or better{levels}"
    if t.risk is not None:
        share = "" if t.risk_pct is None else f", {t.risk_pct:.2f} % of its money"
        said += f"; {usd(t.risk)} to lose at its stop (1 R{share})"
    return f"{said}. Why: {t.why}" if t.why else said


def market(
    bid: Decimal | None,
    ask: Decimal | None,
    session: str,
    trends: str | None = None,
    gap: Decimal | None = None,
) -> str:
    said = []
    if bid is not None and ask is not None:
        said.append(f"bid {bid:,.2f}, ask {ask:,.2f} (spread {ask - bid:,.2f})")
    if session:
        said.append(session)
    if trends:
        said.append(trends)
    if gap is not None:
        said.append(f"{abs(gap):.1f} bps from the second price (R10)")
    return "; ".join(said) or NOT_KNOWN


def nearest(at: datetime, until: datetime, moment: str) -> str:
    """The listed release nearest to ``at``, before or after it. ``until``: the last moment the
    calendar must know; ``moment``: what ``at`` is, as its card says it."""
    if at < NEWS_FROM or not news.known(until):
        return "no news calendar for that day"
    r = min(news.RELEASES, key=lambda r: abs(r.at - at))
    side = "before" if r.at < at else "after"
    return f"the nearest listed news: {r.what}, {lasted(abs(r.at - at))} {side} {moment}"


def _sent(t: Facts) -> str:
    ms = (
        "how fast it left is not on record" if t.sent_ms is None else f"left after {t.sent_ms:,} ms"
    )
    many = (
        "no requote" if not t.requotes else f"{t.requotes} requote{'s' if t.requotes > 1 else ''}"
    )
    worse = t.r_of_price(t.entry_worse)
    price = f"filled at {t.entry:,.2f}" + ("" if worse is None else f", {_slip(worse)}")
    return f"{ms}; {many}; {price}"


def _went(t: Facts) -> str:
    said = [f"open {lasted(t.closed - t.opened)}"]
    if t.worst is None or t.best is None:
        said.append("no price data for how far it went")
    else:
        for name, value in (("worst", t.worst), ("best", t.best)):
            r = t.r(value)
            said.append(f"{name} {signed(value)} USD" + ("" if r is None else f" ({in_r(r)})"))
        if t.costs:
            said.append("before commission and swap")
        if t.holes:
            said.append(HOLES)
    return "; ".join(said)


def _ended(t: Facts, clock: Callable[[datetime], str]) -> str:
    parts = len(t.exits) > 1
    return "; ".join(
        f"{clock(x.at)}: {f'{ounces(x.ounces)}, ' if parts else ''}{x.why}, at {x.price:,.2f}"
        for x in t.exits
    )


def told(t: Facts, clock: Callable[[datetime], str] = utc) -> list[tuple[str, str]]:
    """What happened, line by line, in the owner's words (their request of 2026-12-25)."""
    r = t.result_r
    result = f"{signed(t.net)} USD" + ("" if r is None else f", {in_r(r)}")
    result += (
        f"; commission and swap {signed(-t.costs)} USD, already in it"
        if t.costs
        else "; no commission or swap"
    )
    return [
        *([("Its rule", t.rule)] if t.rule else []),
        ("Decision", _decision(t)),
        *([("Its size", t.sized)] if t.sized else []),
        ("Market at entry", market(t.bid, t.ask, t.session, t.trends, t.gap)),
        ("News", nearest(t.opened, t.closed, "it opened")),
        ("Execution", _sent(t)),
        ("While it was open", _went(t)),
        ("How it ended", _ended(t, clock)),
        ("Result", result),
    ]
