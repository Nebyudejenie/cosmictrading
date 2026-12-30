"""One robot now, read once for every screen that shows it (T2): ``read`` its account, run,
controls, terminal, price, day and open trades; ``state`` what it is doing, in a few words.

Each part comes from the function its own step or the morning report judges by (its day stop, its
account's lock, whether its terminal reports its own account), so no screen can say another state
than the robot's. Read-only; four robots cost a fixed number of statements, however many trades
they made (``tests/trading/test_telegram_see.py``)."""

from __future__ import annotations

import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import Text, case, func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.logs import get_logger
from cosmic.core.money import ZERO
from cosmic.db.schema_execution import fills, orders, trade_intents, trading_mandates
from cosmic.gold import controls, hfm_demo, learning, loss_lock, robot_setup, sim, trend_cd
from cosmic.gold import trend_cd_step as cd_step
from cosmic.gold.home import Home
from cosmic.gold.home import of as home_of
from cosmic.notify.telegram.robots import short, usd
from cosmic.notify.telegram.screens import words
from cosmic.notify.telegram.screens.common import OWNER_ZONE, clock
from cosmic.reporting import morning
from cosmic.trading import mandates, news
from cosmic.trading.accounts import Account, get_account

log = get_logger(__name__)
LETTERS = "ABCD"
GREEN, PAUSED, WAITS, STOPPED, OFF = "🟢", "⏸", "🟠", "🔴", "⚪"
REPORT_FRESH = timedelta(seconds=60)  # a balance older than this says when it was reported
STATE_WIDTH = 150
_ASIDE = re.compile(r" \([^()]*\)")  # what the portal's page adds in brackets: too long for a phone


@dataclass(frozen=True)
class Now:
    """One robot at this moment; what is not known, or not there yet, is None."""

    spec: robot_setup.Spec
    at: datetime
    setup: robot_setup.Setup | None = None  # before its START, or after its OFF
    account: Account | None = None
    home: Home | None = None
    runs: tuple[uuid.UUID, ...] = ()  # every run it had on its own demo
    started: datetime | None = None  # its START: the run that runs now, else its last one
    run: mandates.Mandate | None = None  # the one that runs now
    ctl: controls.Controls | None = None
    term: morning.Terminal | None = None
    price: sim.Price | None = None
    res: controls.Results | None = None  # realized results only: its open trades apart
    standing: trend_cd.Standing | None = None  # Robots C and D
    lock: loss_lock.Locked | None = None  # its account's (C's and D's while they run: standing)
    still: str | None = None  # Robot B: its money is too small for its smallest trade
    held: tuple[morning.Held, ...] = ()

    @property
    def letter(self) -> str:
        return self.spec.name[-1]

    @property
    def name(self) -> str:
        return self.spec.name


def letter_of(said: str) -> str:
    """The robot's letter in what followed a command: "a", "B", "robot c"; "" for anything else."""
    letter = said.strip().upper().removeprefix("ROBOT").strip()
    return letter if len(letter) == 1 and letter in LETTERS else ""


def spec_of(said: str) -> robot_setup.Spec | None:
    """The robot meant by it; None without one."""
    found = [s for s in robot_setup.robots() if s.name[-1] == letter_of(said)]
    return found[0] if found else None


async def _runs(
    conn: AsyncConnection, account_id: uuid.UUID, rule: str
) -> tuple[tuple[uuid.UUID, ...], datetime | None]:
    """Every run it had on its own demo, and the last one's START."""
    rows = list(
        await conn.execute(
            select(trading_mandates.c.id, trading_mandates.c.granted_at)
            .where(
                trading_mandates.c.account_id == account_id,
                trading_mandates.c.strategy_key == rule,
            )
            .order_by(trading_mandates.c.granted_at)
        )
    )
    return tuple(r.id for r in rows), rows[-1].granted_at if rows else None


async def holding(conn: AsyncConnection, account_id: uuid.UUID, rule: str) -> list[morning.Held]:
    """Its entries that still hold gold, whatever its run's state now, as ``morning.held``
    (``proposals.entry_held``: what its own orders bought less what they sold), in one statement:
    that one asks again for every trade it ever made, too much for a button. ``leaving``, an exit
    on its way, is not read here."""
    own = case((orders.c.side == trade_intents.c.side, fills.c.quantity), else_=-fills.c.quantity)
    still = func.sum(own)
    rows = await conn.execute(
        select(
            trade_intents.c.id,
            trade_intents.c.side,
            trade_intents.c.instrument_id,
            still.label("quantity"),
        )
        .join(
            trading_mandates,
            trading_mandates.c.id.cast(Text) == trade_intents.c.details["mandate_id"].astext,
        )
        .join(orders, orders.c.intent_id == trade_intents.c.id)
        .join(fills, fills.c.order_id == orders.c.id)
        .where(
            trade_intents.c.account_id == account_id,
            trading_mandates.c.strategy_key == rule,
            trade_intents.c.effect.in_(("OPEN", "INCREASE")),
            trade_intents.c.status.in_(("EXECUTING", "EXECUTED")),
        )
        .group_by(
            trade_intents.c.id,
            trade_intents.c.side,
            trade_intents.c.instrument_id,
            trade_intents.c.created_at,
        )
        .having(still > 0)
        .order_by(trade_intents.c.created_at)
    )
    return [morning.Held(r.id, r.side, r.instrument_id, Decimal(r.quantity), ZERO) for r in rows]


async def brief(conn: AsyncConnection, now: datetime, spec: robot_setup.Spec) -> Now:
    """Its account, runs, terminal, price and open trades: all a screen of its trades needs."""
    account_id = await robot_setup.own_account(conn, spec)
    if account_id is None:
        return Now(spec, now)
    account = await get_account(conn, account_id=account_id)
    share = spec.profile is not None
    home = cd_step.home_of(account) if share else home_of(account)
    runs, started = await _runs(conn, account_id, spec.rule)
    return Now(
        spec,
        now,
        account=account,
        home=home,
        runs=runs,
        started=started,
        term=await morning.terminal(conn, account),
        price=await cd_step.price_of(conn, home, now)  # C and D: the price they decide at
        if share
        else await sim.price_now(conn, now, bridge=home.prices, symbol=home.symbol),
        held=tuple(await holding(conn, account_id, spec.rule)),
    )


async def read(conn: AsyncConnection, now: datetime, spec: robot_setup.Spec) -> Now:
    """The robot now, with its run, controls, day and limits (``state`` needs them)."""
    n = await brief(conn, now, spec)
    running = await robot_setup.running(conn, now, spec) if n.account is not None else []
    if n.account is None or not running:
        return replace(
            n,
            setup=await robot_setup.status(conn, now, spec),
            lock=None if n.account is None else await loss_lock.of(conn, n.account.id),
        )
    m = running[0]
    ctl = await controls.get(conn, m.id)
    return replace(
        n,
        run=m,
        started=m.granted_at,
        ctl=ctl,
        res=await controls.results(conn, m, ctl, now, [], ZERO, ZERO) if ctl is not None else None,
        standing=await trend_cd.standing(conn, spec.profile, n.account, m, now)
        if spec.profile is not None
        else None,
        lock=None if spec.profile is not None else await loss_lock.of(conn, n.account.id),
        still=await hfm_demo.stands_still(conn, m, n.account, now),
    )


Reader = Callable[[AsyncConnection, datetime, robot_setup.Spec], Awaitable[Now]]


async def tried(
    conn: AsyncConnection, now: datetime, spec: robot_setup.Spec, reader: Reader = read
) -> Now | None:
    """This robot, read under its own savepoint; None when it cannot be read."""
    try:
        async with conn.begin_nested():
            return await reader(conn, now, spec)
    except Exception as exc:
        log.warning("telegram_robot_failed", robot=spec.name, error=type(exc).__name__)
        return None


async def each(
    conn: AsyncConnection, now: datetime, reader: Reader = read
) -> list[tuple[robot_setup.Spec, Now | None]]:
    """Every robot in its order: one that cannot be read (None) never hides the others."""
    return [(s, await tried(conn, now, s, reader)) for s in robot_setup.robots()]


def unread(spec: robot_setup.Spec) -> str:
    """A robot that could not be read, on every screen the same."""
    return f"❔ {spec.name}: could not be read now, so it is UNKNOWN; try again soon"


def locked(n: Now) -> str | None:
    """Its account's lock after losing trades in a row, in words; None without one."""
    if n.lock is not None:
        return n.lock.state
    if n.standing is not None and n.standing.locked is not None:
        return f"locked after {n.standing.streak} losses in a row"
    return None


def _stopped_today(n: Now) -> str | None:
    """Its day's stop, by the test its own step uses."""
    if n.standing is not None:
        return n.standing.stopped_today
    if n.run is None or n.ctl is None or n.res is None or n.account is None:
        return None
    if not (learning.on(n.account) or controls.robots_day(n.run)):
        return None
    return controls.day_stop(n.run, n.ctl, n.res)


def terminal_trouble(n: Now) -> str | None:
    """Why no order can reach its terminal now, or its figures cannot be shown."""
    term, where = n.term, n.spec.terminal
    if term is None or term.at is None:
        return f"{where} has never reported"
    if n.at - term.at > REPORT_FRESH:
        return f"{where} has not reported since {clock(term.at, n.at)}"
    if term.off is not None:
        return f"{where}: {short(term.off, 90)}"
    if term.snap is None:
        return f"{where} does not report its own demo ({short(term.problem or 'unknown', 90)})"
    return None


def state(n: Now) -> tuple[str, str]:
    """What it is doing: a mark, and a few words. The first that holds, in the order that matters
    to the owner: what only they or a new START can end, then what ends by itself."""
    st, lock = n.standing, locked(n)
    if n.run is None:
        left = "; a trade is still open, its stop and target held by the broker" if n.held else ""
        if n.account is None:
            why = n.setup.text if n.setup is not None else "its demo is not open yet"
            why = words.in_owner_time(_ASIDE.sub("", why), n.at)
            return OFF, f"not started: {short(why, STATE_WIDTH)}"
        if lock is not None:
            return OFF, f"switched off, and {lock}: a new START would open nothing{left}"
        if len(n.runs) > 0:
            return OFF, f"switched off: it waits for a new START{left}"
        return OFF, f"ready: it waits for your START{left}"
    if n.ctl is None:
        if st is not None:
            return WAITS, "its controls are missing: it opens nothing"
    elif n.ctl.status in controls.SHUT:
        why = words.plain(n.ctl.status_reason, n.at)
        return STOPPED, why if why.startswith("stopped for good") else f"stopped for good: {why}"
    if st is not None and st.breach is not None:
        return STOPPED, words.plain(st.breach, n.at)
    if n.ctl is not None and n.ctl.status == controls.PAUSED:
        why = words.plain(f"paused: {n.ctl.status_reason}", n.at)
        return PAUSED, short(why, STATE_WIDTH) + (f" (and {lock})" if lock else "")
    if lock is not None:
        unless = " unless its open trade wins" if n.lock is not None and n.lock.holding else ""
        return STOPPED, f"{lock}: it opens nothing more{unless}"
    today = _stopped_today(n)
    if today is not None:
        return WAITS, words.plain(today, n.at)
    if n.still is not None:
        return WAITS, f"stands still: {short(n.still, STATE_WIDTH)}"
    if st is not None and st.lost_today is None:
        return WAITS, words.NOT_KNOWN
    if st is not None and st.day_full is not None and not n.held:
        return WAITS, (
            f"what is left of today's limit ({usd(st.room_today)} USD) is less than one more full "
            f"loss: it waits until {words.DAY_STARTS}"
        )
    trouble = terminal_trouble(n)
    if trouble is not None:
        return WAITS, f"running, but {trouble}"
    window = news.window_at(n.at)
    if window is not None:
        until = f"{window.end.astimezone(OWNER_ZONE):%H:%M}"
        return GREEN, f"running; no new trade until {until} (news)"
    return GREEN, "running"


def balance(n: Now) -> Decimal | None:
    """Its demo's balance as the broker reports it; None when its terminal does not report the
    robot's own account (another account's figures are never shown)."""
    found = ((n.term.snap if n.term is not None else None) or {}).get("account") or {}
    return None if found.get("balance") is None else Decimal(str(found["balance"]))


def equity(n: Now) -> Decimal | None:
    found = ((n.term.snap if n.term is not None else None) or {}).get("account") or {}
    return None if found.get("equity") is None else Decimal(str(found["equity"]))


def money(n: Now) -> str:
    """ "10,172.26 USD", with when it was reported once that is over a minute ago."""
    value = balance(n)
    if value is None:
        return "balance not known now"
    assert n.term is not None and n.term.at is not None
    old = n.at - n.term.at > REPORT_FRESH
    return f"{usd(value)} USD" + (f" (last report {clock(n.term.at, n.at)})" if old else "")
