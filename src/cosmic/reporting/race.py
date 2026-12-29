"""The robots' race (S151f, ADR-061; the owner's request of 2026-12-22): Robots A, B, C and D side
by side, once a day after the 05:00 UTC report, from the day Robot C or D first started.

It stores nothing and decides nothing. Each robot counts from its own start in the race: the race's
(the first START of Robot C or D), or its own first START on its demo when that came later.

- **Balance:** what Exness reports now, by the morning report's own rule (``morning.terminal``):
  never another account's figures. **Change:** what its closed trades made of the money it began
  with, both from its own books. Money put in or taken out is left out, accepted or not yet, and so
  is the owner's own money there. An open trade's result is said apart, with what was taken of it
  already.
- **Won and lost:** its closed trades after costs. One the owner closed by hand counts in the money
  and in the number of trades, never as a win or a loss of the robot (S141c).
- **Fall:** its deepest fall below its best so far, from the books' 5-minute equity samples, an open
  trade included. It starts again when the money it trades with was set anew (as R08's best does,
  S100); money kept apart as the owner's sets nothing anew.

A figure that is not known now is "?", with why; never guessed.

``chart``: once a week, after Monday's message, the numbers of a picture (``telegram.race_chart``
draws it): the same change since the same start, an open trade counted. With nothing open both say
the same."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any

from sqlalchemy import extract, func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.money import ZERO
from cosmic.db.schema import notifications
from cosmic.db.schema_execution import fills, orders, post_trade_reviews, trading_mandates
from cosmic.db.schema_trading import equity_snapshots, ledger_entries, ledger_txns
from cosmic.gold import controls, hfm_demo, loss_lock, robot_setup, sim, trend_cd
from cosmic.notify.telegram.robots import short
from cosmic.reporting import morning
from cosmic.trading import ledger
from cosmic.trading.accounts import Account, get_account
from cosmic.trading.brokers import mt5_bridge
from cosmic.trading.context_builder import RESTART_SETTLE, books_now

KIND = "robot_race"
CHART_KIND = "robot_race_chart"
POINTS = 240  # a line's points at most: the picture is some 700 pixels wide
CENT = Decimal("0.01")
NOTE_WIDTH = 170  # each part of a robot's note, in characters
ASIDE_FROM = Decimal("0.05")  # of its balance: money there that is not its own is said from here
UNKNOWN = "?"
NONE = "-"
LATER = "CD"  # the race begins with the first START of one of these

Move = tuple[datetime, Decimal]  # when the money it trades with was set anew, and by how much


@dataclass(frozen=True)
class Money:
    """What a robot trades with, in its own books, at one moment."""

    cash: Decimal
    held: Decimal  # the ounces of its open trades, a short's below zero
    cost: Decimal  # what the books paid for them (a short: received)

    @property
    def managed(self) -> Decimal:
        return self.cash + self.cost


@dataclass(frozen=True)
class Racer:
    """One robot since its start in the race."""

    robot: str  # "A"
    since: datetime
    balance: Decimal | None  # as Exness reports it; None: not known now
    began: Decimal | None  # the money it traded with at its start; None: not known now
    made: Decimal = ZERO  # its closed trades' results since, after costs
    won: int = 0
    lost: int = 0
    even: int = 0
    by_hand: int = 0  # closed by the owner in MT5
    by_hand_net: Decimal = ZERO
    best: Decimal | None = None  # its biggest win; None: none yet
    worst: Decimal | None = None
    fall: Decimal | None = None  # % below its best, the deepest since; None: no sample yet
    open_now: Decimal | None = None  # its open trade's result now, the part taken too: not counted
    note: str | None = None  # why it is not trading, or why a figure is not known
    account_id: uuid.UUID | None = None  # for its line in the picture
    moves: tuple[Move, ...] = ()

    @property
    def change(self) -> Decimal | None:
        """What its closed trades made of the money it began with, in %."""
        if self.began is None or self.began <= ZERO:
            return None
        return self.made / self.began * 100


async def starts(
    conn: AsyncConnection, *, newest: bool = False
) -> dict[str, tuple[robot_setup.Spec, uuid.UUID, datetime]]:
    """Each robot's own demo account and its first START there (its ``newest``, when asked)."""
    pick = func.max if newest else func.min
    out = {}
    for spec in robot_setup.robots():
        home = await robot_setup.own_account(conn, spec)
        if home is None:
            continue
        at = await conn.scalar(
            select(pick(trading_mandates.c.granted_at)).where(
                trading_mandates.c.account_id == home,
                trading_mandates.c.strategy_key == spec.rule,
            )
        )
        if at is not None:
            out[spec.name[-1]] = (spec, home, at)
    return out


async def _moves(conn: AsyncConnection, account_id: uuid.UUID, since: datetime) -> list[Move]:
    """When the money it trades with was set anew since then, and by how much (``venue_balance``:
    a withdrawal the owner accepted, or money a new START gave it), as R08 counts it
    (``context_builder.money_restarted_at``: CASH alone). Money kept apart as the owner's
    (UNMANAGED) is no part of what it trades with."""
    rows = await conn.execute(
        select(ledger_txns.c.created_at, func.sum(ledger_entries.c.amount).label("moved"))
        .join(ledger_entries, ledger_entries.c.txn_id == ledger_txns.c.id)
        .where(
            ledger_txns.c.account_id == account_id,
            ledger_txns.c.ref_type == ledger.BALANCE_ACCEPTED,
            ledger_txns.c.created_at > since + RESTART_SETTLE,  # a START's own: before it
            ledger_entries.c.book == "CASH",
        )
        .group_by(ledger_txns.c.id, ledger_txns.c.created_at)
        .order_by(ledger_txns.c.created_at)
    )
    return [(r.created_at, Decimal(r.moved)) for r in rows]


async def _money(conn: AsyncConnection, now: datetime, account: Account) -> Money | None:
    """None while its books are changing."""
    books = await books_now(conn, account, now)
    if books.cash is None or books.positions is None:
        return None
    held = cost = ZERO
    for p in books.positions:
        if p.avg_cost is None:
            return None
        held += p.quantity
        cost += p.quantity * p.avg_cost
    return Money(books.cash, held, cost)


async def _booked(
    conn: AsyncConnection, account_id: uuid.UUID, since: datetime
) -> tuple[Decimal, Decimal]:
    """By how much its closing fills since then moved the money it trades with, as the books hold
    them; and what of that belongs to a trade not over yet, closed in part (its review, and so its
    own result, comes with its end). An opening fill moves nothing: its cost is in ``Money``."""
    made = fills.c.realized_pnl
    row = (
        await conn.execute(
            select(
                func.coalesce(func.sum(made), 0),
                func.coalesce(func.sum(made).filter(post_trade_reviews.c.id.is_(None)), 0),
            )
            .select_from(fills)
            .join(orders, orders.c.id == fills.c.order_id)
            .outerjoin(post_trade_reviews, post_trade_reviews.c.intent_id == orders.c.intent_id)
            .where(orders.c.account_id == account_id, fills.c.filled_at >= since)
        )
    ).one()
    return Decimal(row[0]), Decimal(row[1])


def _own(snap: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The robot's own positions there: never one the owner opened by hand on that demo."""
    _, by_hand = mt5_bridge.by_hand(snap)
    return [p for p in snap.get("positions") or [] if p.get("ticket") not in by_hand]


def _open_now(snap: Mapping[str, Any] | None, taken: Decimal) -> Decimal | None:
    """Its open trade's result, as Exness reports it, with what was ``taken`` of it already. None
    when it holds none, or when its terminal's figures are not known."""
    if snap is None:
        return None
    own = _own(snap)
    if not own and taken == ZERO:
        return None
    parts = (Decimal(str(p.get(key) or 0)) for p in own for key in ("profit", "swap"))
    return sum(parts, taken)


def _aside(snap: Mapping[str, Any], balance: Decimal | None, money: Money | None) -> str | None:
    """The money on its demo that is not the robot's own, when it is enough to make its change
    look wrong beside Exness's balance: put in or taken out there, accepted by the owner yet or
    not, or the result of the owner's own trades by hand. Told as the reconciliation tells it
    (``HfmBridgeAdapter.get_balances``), so with a trade open too: Exness's balance less what its
    own trades opened at, against the books' cash. None while the two do not hold the same trade:
    one has just opened or closed."""
    if balance is None or money is None:
        return None
    held = paid = ZERO
    for p in _own(snap):
        spec = (snap.get("symbols") or {}).get(p.get("symbol")) or {}
        ounces = Decimal(str(p["volume"])) * Decimal(str(spec.get("contract_size") or 0))
        if p.get("type") == mt5_bridge.POSITION_SELL:
            ounces = -ounces
        held += ounces
        paid += ounces * Decimal(str(p["price_open"]))
    if held != money.held:
        return None
    aside = balance - paid - money.cash
    if abs(aside) < max(CENT, max(balance, money.managed) * ASIDE_FROM):
        return None
    if aside < ZERO:
        return (
            f"its demo holds {_number(-aside)} USD less than the robot's own money (taken out, or "
            "lost by your own trades there): not counted"
        )
    return (
        f"{_number(aside)} USD of its balance is not the robot's own money (put in, or made by "
        "your own trades there): not counted"
    )


def _stretches(
    since: datetime, moves: Sequence[Move]
) -> list[tuple[datetime, datetime | None, Decimal]]:
    """From one setting of its money to the next, the last still open, each with what had been
    given to it (or taken from it) by then."""
    out: list[tuple[datetime, datetime | None, Decimal]] = []
    start, given = since, ZERO
    for at, amount in moves:
        out.append((start + RESTART_SETTLE, at, given))
        start, given = at, given + amount
    return [*out, (start + RESTART_SETTLE, None, given)]


async def deepest_fall(
    conn: AsyncConnection, account_id: uuid.UUID, since: datetime, moves: Sequence[Move] = ()
) -> Decimal | None:
    """The deepest fall below the best so far since then, in %, over each stretch between two
    settings of its money. None without a sample."""
    e = equity_snapshots.c
    worst: Decimal | None = None
    for start, end, _ in _stretches(since, moves):
        q = select(
            e.equity, func.max(e.equity).over(order_by=(e.taken_at, e.id)).label("best")
        ).where(e.account_id == account_id, e.taken_at >= start)
        if end is not None:
            q = q.where(e.taken_at < end)
        s = q.subquery()
        fall = await conn.scalar(
            select(func.max((s.c.best - s.c.equity) / s.c.best * 100)).where(s.c.best > 0)
        )
        if fall is not None:
            worst = Decimal(fall) if worst is None else max(worst, Decimal(fall))
    return worst


async def _not_trading(
    conn: AsyncConnection, now: datetime, spec: robot_setup.Spec, account: Account
) -> str | None:
    """Why it is not trading now; None when it runs."""
    runs = await robot_setup.running(conn, now, spec)
    ctl = await controls.get(conn, runs[0].id) if runs else None
    locked = await loss_lock.of(conn, account.id)
    if ctl is None:
        return "switched off" if locked is None else f"switched off; {locked.words}"
    if ctl.status == controls.LOSS_LIMIT:
        return f"stopped for good ({ctl.status_reason})"
    if locked is not None:  # before a pause: RESUME would not open it
        return locked.words
    if ctl.status != controls.RUNNING:
        return f"{ctl.status.lower().replace('_', ' ')} ({ctl.status_reason})"
    still = await hfm_demo.stands_still(conn, runs[0], account, now)
    return None if still is None else f"stands still: {still}"


def _unread(now: datetime, spec: robot_setup.Spec, term: morning.Terminal) -> str | None:
    """Why its figures are not known, or not from now."""
    if term.at is None:
        return f"{spec.terminal} has never reported"
    if term.snap is None:
        return f"{spec.terminal} reports no figures of this demo: {term.problem}"
    if now - term.at > sim.FRESH:
        return f"{spec.terminal} last reported {morning._age(term.at, now)} ago"
    if not (term.snap.get("terminal") or {}).get("connected"):  # it still reports, the last known
        return f"{spec.terminal} has lost its link to Exness: these are its last known figures"
    return None if term.off is None else f"{spec.terminal}: {term.off}"


async def racer(
    conn: AsyncConnection,
    now: datetime,
    spec: robot_setup.Spec,
    account_id: uuid.UUID,
    since: datetime,
) -> Racer:
    account = await get_account(conn, account_id=account_id)
    term = await morning.terminal(conn, account)
    figures: dict[str, Any] = dict((term.snap or {}).get("account") or {})
    balance = None if figures.get("balance") is None else Decimal(str(figures["balance"]))
    closed = [t for t in await morning.closed_trades(conn, account_id, since) if t.at >= since]
    own = [t.net for t in closed if not t.by_owner]
    hand = [t.net for t in closed if t.by_owner]
    made = sum((t.net for t in closed), ZERO)
    moves = await _moves(conn, account_id, since)
    money = await _money(conn, now, account)
    booked, taken = await _booked(conn, account_id, since)
    # why its figures are old first; each on its own line's length, so none cuts another off
    notes = (
        _unread(now, spec, term),
        await _not_trading(conn, now, spec, account),
        _aside(term.snap or {}, balance, money),
    )
    note = "; ".join(short(x, NOTE_WIDTH) for x in notes if x)
    return Racer(
        robot=spec.name[-1],
        since=since,
        balance=balance,
        # its money now, less all that moved it since: what its fills booked, and what was given
        # to it. Never by ``made``: the books' own part of a trade closed in part, or of one of
        # Robot B's two, is not that trade's result (a review of 2026-12-29)
        began=None if money is None else money.managed - booked - sum((m for _, m in moves), ZERO),
        made=made,
        won=sum(n > ZERO for n in own),
        lost=sum(n < ZERO for n in own),
        even=sum(n == ZERO for n in own),
        by_hand=len(hand),
        by_hand_net=sum(hand, ZERO),
        best=max((n for n in own if n > ZERO), default=None),
        worst=min((n for n in own if n < ZERO), default=None),
        fall=await deepest_fall(conn, account_id, since, moves),
        open_now=_open_now(term.snap, taken),
        note=note or None,
        account_id=account_id,
        moves=tuple(moves),
    )


async def _racing(
    conn: AsyncConnection,
) -> list[tuple[robot_setup.Spec, uuid.UUID, datetime]]:
    """The robots that started, in their order, each with its start in the race; none before
    Robot C or D first started."""
    found = await starts(conn)
    began = [at for key, (_, _, at) in found.items() if key in LATER]
    if not began:
        return []
    return [(spec, home, max(first, min(began))) for spec, home, first in found.values()]


async def racers(conn: AsyncConnection, now: datetime) -> list[Racer]:
    return [await racer(conn, now, spec, home, since) for spec, home, since in await _racing(conn)]


async def side_by_side(conn: AsyncConnection, now: datetime) -> list[Racer]:
    """The race when the owner asks for it (/race, T9): as the daily message has it; before
    Robot C or D first started, the robots there are, each from its own newest START (the owner's
    choice of 2026-12-25)."""
    racing = await _racing(conn)
    if not racing:
        racing = list((await starts(conn, newest=True)).values())
    return [await racer(conn, now, spec, home, since) for spec, home, since in racing]


def _number(value: Decimal, sign: str = "") -> str:
    """In cents; from a million on in whole dollars, so a column keeps its width."""
    places = Decimal(1) if abs(value) >= 1_000_000 else CENT
    return f"{value.quantize(places, ROUND_HALF_EVEN):{sign},}"


def _pct(value: Decimal | None, sign: str = "") -> str:
    if value is None:
        return UNKNOWN
    return f"{value.quantize(CENT, ROUND_HALF_EVEN):{sign},}%"


def ranked(rows: list[Racer]) -> list[Racer]:
    """The furthest ahead first; one whose change is not known last. Equal ones keep their
    order (A, B, C, D)."""
    return sorted(rows, key=lambda r: (r.change is None, -(r.change or ZERO)))


def _names(robots: Sequence[str]) -> str:
    """ "A", "A and C", "A, C and D"."""
    return " and ".join(x for x in (", ".join(robots[:-1]), robots[-1]) if x)


def _leader(rows: list[Racer], since: str) -> str:
    """Who is ahead, as the figures shown say it: level ones are all named."""
    shown = [(r.robot, _pct(r.change, "+")) for r in ranked(rows) if r.change is not None]
    first = [robot for robot, pct in shown if pct == shown[0][1]]
    if len(first) == len(shown):
        return "No robot is ahead yet."
    if len(first) == 1:
        return f"First now: Robot {first[0]}, {shown[0][1]} since {since}."
    return f"Level in front: Robots {_names(sorted(first))}, {shown[0][1]} since {since}."


def _trades(r: Racer) -> str:
    """How many trades it closed, and those that are neither a win nor a loss of its own."""
    aside = []
    if r.by_hand:
        aside.append(f"{r.by_hand} by you, {_number(r.by_hand_net, '+')} USD")
    if r.even:
        aside.append(f"{r.even} at zero")
    count = r.won + r.lost + r.even + r.by_hand
    return f"{r.robot} {count}" + (f" ({'; '.join(aside)})" if aside else "")


def _day_number(began: datetime, now: datetime) -> int:
    return max((now.date() - began.date()).days, 0) + 1


def _day(at: datetime, clock: str) -> str:
    return f"{at:%a} {at.day} {at:%b %H:%M} {clock}"


def message(
    rows: list[Racer], now: datetime, zone: tzinfo = UTC, clock: str = "UTC"
) -> dict[str, Any]:
    """The message: its text, and which of its lines are the table (``table``: first and last,
    shown in one width by Telegram and the portal). At most 29 characters a table line, so a
    phone never wraps it. In UTC as the report it follows, unless ``zone`` and its name
    (``clock``) say otherwise (/race, T9)."""
    now = now.astimezone(zone)
    since = [(r.robot, r.since.astimezone(zone)) for r in rows]
    began = min(at for _, at in since)
    racing = any(r.robot in LATER for r in rows)
    head = [
        f"🏁 Robot race · day {_day_number(began, now)} · {now:%Y-%m-%d %H:%M} {clock}",
        _leader(rows, "the start" if racing else "its own START"),
        "",
    ]
    order = ranked(rows)
    table = [f" {'Balance':>10}{'Change':>9}{'Won':>4}{'Lost':>5}"]
    for r in order:
        balance = UNKNOWN if r.balance is None else _number(r.balance)
        table.append(f"{r.robot}{balance:>10}{_pct(r.change, '+'):>9}{r.won:>4}{r.lost:>5}")
    table += ["", f" {'Best win':>10}{'Worst':>10}{'Fall':>8}"]
    for r in order:
        best = NONE if r.best is None else _number(r.best, "+")
        worst = NONE if r.worst is None else _number(r.worst, "+")
        table.append(f"{r.robot}{best:>10}{worst:>10}{_pct(r.fall):>8}")
    tail = [""]
    late = [f"Robot {robot} since {_day(at, clock)}" for robot, at in since if at > began]
    tail.append(
        f"Counted since {_day(began, clock)}" + (f"; {'; '.join(late)}" if late else "") + "."
    )
    now_open = [f"{r.robot} {_number(r.open_now, '+')}" for r in rows if r.open_now is not None]
    if now_open:
        tail.append(f"Open now, not counted yet: {' · '.join(now_open)} USD.")
    tail.append(f"Trades closed: {' · '.join(map(_trades, rows))}.")
    tail += [f"Robot {r.robot}: {r.note}." for r in rows if r.note]
    risks = " and ".join(
        f"{p.robot[-1]} {p.risk_pct.normalize():f} %"
        for p in sorted(trend_cd.PROFILES.values(), key=lambda p: p.robot)
    )
    tail += [
        "Change: what the closed trades made of the money it started with. Fall: the deepest fall "
        "below its best so far. Amounts in USD.",
        *(
            (
                f"A, C and D follow the same signals: A risks the least on a trade, {risks} of "
                "the balance. B has its own rule.",
                "Demo accounts, virtual money: the race shows what more risk does, not that a "
                "rule earns.",
            )
            if racing
            else (
                "Robots C and D join when you press their START: every robot is then counted from "
                "the first of the two.",
                "Demo accounts, virtual money: it shows what each has done, not that a rule earns.",
            )
        ),
    ]
    lines = head + table + tail
    return {"text": "\n".join(lines), "table": [len(head), len(head) + len(table) - 1]}


async def _line(
    conn: AsyncConnection, r: Racer, every: timedelta
) -> list[tuple[datetime, Decimal]]:
    """Its change since its start in %, an open trade counted: the last sample in each stretch of
    ``every``. What was given to it (or taken from it) by then is left out, so it makes no step."""
    if r.began is None or r.began <= ZERO:
        return []
    e = equity_snapshots.c
    slot = func.floor(extract("epoch", e.taken_at - r.since) / every.total_seconds())
    out: list[tuple[datetime, Decimal]] = []
    for start, end, given in _stretches(r.since, r.moves):
        q = select(e.id, e.taken_at, e.equity, slot.label("slot")).where(
            e.account_id == r.account_id, e.taken_at >= start
        )
        if end is not None:
            q = q.where(e.taken_at < end)
        s = q.subquery().c
        last = (
            select(s.taken_at, s.equity)
            .ext(distinct_on(s.slot))
            .order_by(s.slot, s.taken_at.desc(), s.id.desc())
        )
        out += [
            (row.taken_at, (Decimal(row.equity) - given - r.began) / r.began * 100)
            for row in await conn.execute(last)
        ]
    return out


async def chart(conn: AsyncConnection, rows: list[Racer], now: datetime) -> dict[str, Any] | None:
    """The week's picture of these robots: its caption, and its lines as [minutes since the race
    began, %]. None before two of them have a line."""
    if not rows:
        return None
    began = min(r.since for r in rows)
    every = max(timedelta(hours=1), (now - began) / POINTS)
    series: list[dict[str, Any]] = []
    for r in rows:
        points = await _line(conn, r, every)
        if points:
            series.append(
                {
                    "robot": r.robot,
                    "points": [
                        [int((at - began).total_seconds() // 60), str(pct.quantize(CENT))]
                        for at, pct in points
                    ],
                }
            )
    if len(series) < 2:
        return None
    ends = sorted(series, key=lambda s: -Decimal(s["points"][-1][1]))
    text = "\n".join(
        [
            f"📈 Robot race · the week's picture · day {_day_number(began, now)}",
            "What each robot made of the money it started with, in %, an open trade counted: "
            + " · ".join(f"{s['robot']} {_pct(Decimal(s['points'][-1][1]), '+')}" for s in ends)
            + ".",
            "One scale for all. Demo accounts, virtual money: it shows what more risk does, not "
            "that a rule earns.",
        ]
    )
    return {
        "text": text,
        "chart": {"began": began.isoformat(), "now": now.isoformat(), "series": series},
    }


async def sent_since(conn: AsyncConnection, kind: str, since: datetime) -> bool:
    n = notifications.c
    q = select(func.count()).select_from(notifications).where(n.kind == kind, n.created_at >= since)
    return bool(await conn.scalar(q))


def today(now: datetime) -> datetime:
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def monday(now: datetime) -> datetime:
    """When this week began, 00:00 UTC."""
    return today(now) - timedelta(days=now.weekday())


def dedup_key(kind: str, now: datetime) -> str:
    return f"{kind}:{now.date().isoformat()}"
