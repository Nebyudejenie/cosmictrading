"""/today and /week (T3, the owner's request of 2026-12-25: "results per robot and total, with the
best and worst trade").

Each robot's trades closed in the period, after costs. The robots' day is the UTC day, which is
03:00 to 03:00 of the owner's time (their daily limits start again then), and the week starts on
Monday at that hour. Its % is of its own money, by the race's own formula (``race.Racer.change``),
so the percentages are never added up; the USD are, as virtual money. The SIMULATED Cent book is no
trade of a robot and is never in it.

**/week by cause** (TA-3, ADR-063): under each robot its trades by their cards' main label, and
its missed and refused signals by what stopped them (``autopsy_week``, as on the portal's page)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.logs import get_logger
from cosmic.core.money import ZERO
from cosmic.gold import robot_setup
from cosmic.notify.telegram.screens import facts, results
from cosmic.notify.telegram.screens.common import Ask, Screen, Shown, signed, your_time
from cosmic.notify.telegram.screens.words import DAY_STARTS
from cosmic.reporting import autopsy_week, morning, race

log = get_logger(__name__)
CAUSES = (
    "By cause: each trade counts once, by its card's main label. /lasttrade shows a whole card."
)
CAUSES_UNREAD = "The causes could not be read now: see Trade autopsy in the portal."


@dataclass(frozen=True)
class Share:
    """One robot's part of the period."""

    spec: robot_setup.Spec
    tally: results.Tally
    change: Decimal | None  # % of the money it had when the period (or its first run) began
    open_now: Decimal | None  # its open trade's result now, not counted

    @property
    def letter(self) -> str:
        return self.spec.name[-1]


async def share(
    conn: AsyncConnection,
    now: datetime,
    spec: robot_setup.Spec,
    account_id: UUID,
    since: datetime,
) -> Share:
    closed = [t for t in await morning.closed_trades(conn, account_id, since) if t.at >= since]
    r = await race.racer(conn, now, spec, account_id, since)
    return Share(spec, results.of(closed), r.change, r.open_now)


def lines_of(s: Share) -> list[str]:
    t = s.tally
    if not t.trades:
        return [f"{s.spec.name}: no trade closed"]
    pct = "" if s.change is None else f" ({s.change:+.2f} %)"
    return [f"{s.spec.name}: {signed(t.net)} USD{pct}", f"   {results.words(t)}"]


def causes(w: autopsy_week.Week) -> list[str]:
    """Why its week went so, and what became no trade."""
    out = []
    if w.cards:
        out.append(f"   By cause: {autopsy_week.top(w.causes, most=len(w.causes))}")
    for name, stopped in (("Missed", w.signals.missed), ("Refused", w.signals.refused)):
        n = stopped.total()
        if n:
            signals = f"{n} signal{'' if n == 1 else 's'}"
            out.append(f"   {name} {signals}: {autopsy_week.top(stopped)}")
    return out


async def _by_cause(conn: AsyncConnection, began: datetime) -> dict[str, list[str]] | None:
    """Each robot's lines by cause, by its name; None when they could not be read: the results
    are still shown."""
    try:
        async with conn.begin_nested():
            weeks = await autopsy_week.read(conn, began, began + autopsy_week.LONG)
    except Exception as exc:
        log.warning("telegram_week_causes_failed", error=type(exc).__name__)
        return None
    return {w.robot: causes(w) for w in weeks}


def together(shares: list[Share]) -> list[str]:
    """The total in USD, and the best and the worst trade with whose they are."""
    n = sum(s.tally.trades for s in shares)
    if not n:
        return ["No trade closed in it yet."]
    net = sum((s.tally.net for s in shares), ZERO)
    out = [f"Together: {signed(net)} USD, {results.counted(n)} (demo, virtual money)."]
    wins = [(s.tally.best, s.spec.name) for s in shares if s.tally.best is not None]
    losses = [(s.tally.worst, s.spec.name) for s in shares if s.tally.worst is not None]
    ends = []
    if wins:
        best, whose = max(wins, key=lambda x: x[0])
        ends.append(f"Best trade: {whose}, {signed(best)} USD")
    if losses:
        worst, whose = min(losses, key=lambda x: x[0])
        ends.append(f"worst: {whose}, {signed(worst)} USD")
    if ends:
        said = " · ".join(ends)
        out.append(f"{said[0].upper()}{said[1:]}.")
    out.append("Each % is of that robot's own money, so they are not added up.")
    return out


async def period(
    ask: Ask, title: str, began: datetime, span: str, *, by_cause: bool = False
) -> Shown:
    conn, now = ask.conn, ask.now
    assert conn is not None
    lines = [f"{title} · {your_time(now)}", span, ""]
    why = await _by_cause(conn, began) if by_cause else {}
    found = await race.starts(conn)
    shares, idle, unread = [], [], 0
    for spec in robot_setup.robots():
        if spec.name[-1] not in found:
            idle.append(spec.name)
            continue
        _, account_id, first = found[spec.name[-1]]
        try:
            async with conn.begin_nested():
                s = await share(conn, now, spec, account_id, max(began, first))
        except Exception as exc:
            log.warning("telegram_period_failed", robot=spec.name, error=type(exc).__name__)
            lines.append(facts.unread(spec))
            unread += 1
            continue
        shares.append(s)
        lines += lines_of(s) + (why or {}).get(spec.name, [])
    if idle:
        lines.append(f"Not started yet: {', '.join(idle)}")
    lines.append("")
    lines += together(shares)
    if unread:
        lines.append("A robot that could not be read is not in the total.")
    waiting = [f"{s.letter} {signed(s.open_now)}" for s in shares if s.open_now is not None]
    if waiting:
        lines.append(f"Open now, not counted: {' · '.join(waiting)} USD.")
    if by_cause:
        lines.append(CAUSES_UNREAD if why is None else CAUSES)
    return Shown("\n".join(lines))


async def _today(ask: Ask) -> Shown:
    return await period(
        ask,
        "📆 Today",
        race.today(ask.now),
        f"The robots' day: from {DAY_STARTS} to {DAY_STARTS} your time.",
    )


async def _week(ask: Ask) -> Shown:
    began = race.monday(ask.now)
    return await period(ask, "🗓 This week", began, f"Since {your_time(began)}.", by_cause=True)


Build = Callable[[Ask], Awaitable[Shown]]


def _screen(key: str, label: str, build: Build) -> Screen:
    return Screen(key, label, "See", build, cache_seconds=30)


TODAY = _screen("today", "📆 Today", _today)
WEEK = _screen("week", "🗓 This week", _week)
