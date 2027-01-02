"""The owner's morning report (S140, their request of 2026-12-06: "every morning: each robot's
trades, wins and losses in R, balance, the SIMULATED 100 USD Cent book, anything blocked").

It is the first of the 05:00 UTC daily report's two messages (S151d; it opened the one message
before), so Telegram's length limit never cuts it (the report was
cut at 3,900 characters every day, and the robots' lines came near its end). For each robot on
its own demo:

- whether it runs, is stopped for today (learning mode's day stop), or why not;
- what blocks it now: a terminal not reporting within the 15 seconds its entries need, or
  reporting another account (its figures are then never shown), no usable price, the trading
  mode (an emergency stop, protection only), a stop or target its broker does not hold;
- its balance as its broker reports it (said "last reported" when that report is old), and its
  result since START; its day's stop, from its realized results alone (no price needed);
- the trades it closed in the last 24 hours, each in R (its net over what it would lose at its
  stop, from the entry as it really filled: ``learning.entry_fills``) and in USD, at the time
  its exit filled; wins and losses;
- its record since START, and every trade still open from its fills (a mandate that ended or an
  exit still on its way does not hide it), each with its protection as the broker's own record
  of that very trade shows it;
- what kept its entries of the last 24 hours from the market, in plain words and counted (its
  daily cap, a risk check, the broker's answer), and the setups it saw but stopped before an
  order (a trade already open, too slow, ...).

Then the SIMULATED 100 USD Cent book, its current halt included. Then each closed trade, one per
line: last, so that a long list can only shorten itself, never the lines above (S140, Qodo's
review of PR #6). Each robot and the book are built apart, each under its own savepoint: one that
fails is replaced by a note, and the others and the rest of the report still go out. Read-only;
the demos' money is virtual, and said so."""

from __future__ import annotations

import re
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import Text, case, desc, func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core import exness_only
from cosmic.core.errors import ConflictError
from cosmic.core.logs import get_logger
from cosmic.core.money import ZERO
from cosmic.db.schema_execution import (
    fills,
    orders,
    post_trade_reviews,
    trade_intents,
    trading_mandates,
)
from cosmic.db.schema_gold import gold_hfm_decisions
from cosmic.db.schema_trading import bridge_state
from cosmic.gold import (
    cent_book,
    controls,
    golds_clock_view,
    hfm_demo,
    learning,
    loss_lock,
    robot_setup,
    sim,
    trend_cd,
    trend_cd_step,
)
from cosmic.gold.home import Home
from cosmic.gold.home import of as home_of
from cosmic.market import data as md
from cosmic.notify.telegram.robots import (
    CHECKS,
    STOPPED_TODAY,
    ounces,
    plain_reason,
    share_state,
    short,
    usd,
)
from cosmic.ops.incidents import is_open
from cosmic.trading import flags, mandates, news
from cosmic.trading.accounts import Account, get_account
from cosmic.trading.authority import get_state
from cosmic.trading.brokers import mt5_bridge
from cosmic.trading.hand_close import closed_by_owner
from cosmic.trading.modes import Operation, mode_permits
from cosmic.trading.orders import TERMINAL
from cosmic.trading.proposals import entry_available, entry_held

log = get_logger(__name__)

DAY = timedelta(hours=24)
TRADES_SHOWN = 12  # closed trades listed one by one, a robot; the rest are counted
REASONS_SHOWN = 4  # the commonest reasons an entry was not traded
REASON_WIDTH = 70  # one reason, in characters: a long one never crowds out the lines after it
STATUS_WIDTH = 160
FILLED = frozenset({"FILLED", "PARTIALLY_FILLED"})
HEADING = "Your robots, last 24 h (demos: real orders, virtual money):"
CENT = (
    "Your 100 USD real account, SIMULATED (Robots A's and B's demo trades on a 100 USD Cent book):"
)
DETAILS = "Their closed trades, one by one:"
NEWS = f"📰 News guard: {news.RULE}."
REPORT_FRESH = timedelta(seconds=60)  # older: its terminal is said to have stopped reporting
HELD_SINCE = timedelta(days=60)  # how far back the last window that held a signal is looked for
# a risk refusal: at proposal "R08 …"; at execution "Blocked: R08 … | R03 …"
RISK = re.compile(r"(?:Blocked:\s*)?(R\d\d)\b")
UNVERIFIED = "the login its account was opened on is not on record"


@dataclass(frozen=True)
class Closed:
    """One closed trade of a robot: when its exit filled, its side, its net after costs and its
    result in R."""

    at: datetime
    side: str
    net: Decimal
    r: Decimal | None
    by_owner: bool = False  # S141c: the owner closed it by hand in MT5, not the robot


async def closed_trades(conn: AsyncConnection, account_id: object, since: datetime) -> list[Closed]:
    """The robots' trades on this account that became known since ``since`` (a robot's trade
    names its mandate; the owner's own trades at the broker are not intents, and are never
    counted).

    A trade is reported once: in the first report after both its exit filled and its review was
    written, and dated by its exit's fill (S140, Qodo: not by the review, which reconciliation
    can write later). One closed just before a report but reviewed after it comes in the next
    report, with its real close time."""
    filled = learning.entry_fills()
    exits = orders.alias("exits")
    closed_at = (
        select(func.max(fills.c.filled_at))
        .select_from(fills.join(exits, exits.c.id == fills.c.order_id))
        .where(exits.c.intent_id == trade_intents.c.id, exits.c.purpose != "ENTRY")
        .scalar_subquery()
    )
    at = func.coalesce(closed_at, post_trade_reviews.c.created_at)
    known = func.greatest(closed_at, post_trade_reviews.c.created_at)  # NULLs ignored
    rows = await conn.execute(
        select(
            post_trade_reviews.c.realized_pnl,
            at.label("at"),
            trade_intents.c.side,
            func.coalesce(filled.c.qty, trade_intents.c.quantity).label("quantity"),
            func.coalesce(filled.c.price, trade_intents.c.limit_price).label("price"),
            trade_intents.c.management_plan,
            closed_by_owner(trade_intents.c.id).label("by_owner"),
        )
        .select_from(post_trade_reviews)
        .join(trade_intents, trade_intents.c.id == post_trade_reviews.c.intent_id)
        .outerjoin(filled, filled.c.intent_id == trade_intents.c.id)
        .where(
            trade_intents.c.account_id == account_id,
            trade_intents.c.details.has_key("mandate_id"),
            known >= since,
            post_trade_reviews.c.realized_pnl.is_not(None),
        )
        .order_by(at)
    )
    out = []
    for r in rows:
        net = Decimal(str(r.realized_pnl))
        out.append(
            Closed(
                r.at,
                r.side,
                net,
                learning.result_in_r(net, r.quantity, r.price, r.management_plan),
                bool(r.by_owner),
            )
        )
    return out


def why_not(status: str, reason: str | None, order_status: str | None) -> str | None:
    """Why one entry never reached the market or was not filled there, in the owner's words;
    None when it filled or may still fill. A risk refusal is named by its check, at proposal
    ("R08 …") and at execution ("Blocked: R08 … | R03 …") alike: one entry counts once, under
    its first failing check, whatever the measured values."""
    if order_status in FILLED or status == "EXECUTED" or status in mandates.IN_FLIGHT:
        return None
    text = (reason or "").strip()
    cap = re.search(r"today's (\d+) auto trades are used", text)
    if cap:  # Robot B's cap counts its filled trades (S139c); another rule's, its approvals
        return f"its {cap.group(1)}-a-day cap was full"
    risk = RISK.match(text)
    if risk:
        code = risk.group(1)
        return f"{CHECKS.get(code, 'a risk check')} ({code})"
    if "EXPIRED" in text or order_status == "EXPIRED":
        return "it expired at the broker unfilled"
    if text.startswith("demo mandate: "):
        return "its mandate: " + text.removeprefix("demo mandate: ")
    return plain_reason(text.removeprefix("venue rejected: "))


async def entries(
    conn: AsyncConnection, account_id: object, since: datetime
) -> tuple[int, int, Counter[str]]:
    """The robots' entries on this account since ``since``: how many, how many filled, and why
    the others were not traded."""
    rows = await conn.execute(
        select(trade_intents.c.status, trade_intents.c.status_reason, orders.c.status)
        .select_from(trade_intents)
        .outerjoin(
            orders, (orders.c.intent_id == trade_intents.c.id) & (orders.c.purpose == "ENTRY")
        )
        .where(
            trade_intents.c.account_id == account_id,
            trade_intents.c.effect.in_(("OPEN", "INCREASE")),
            trade_intents.c.details.has_key("mandate_id"),
            trade_intents.c.created_at >= since,
        )
    )
    tried, filled, why = 0, 0, Counter[str]()
    for status, reason, order_status in rows:
        tried += 1
        if order_status in FILLED or status == "EXECUTED":
            filled += 1
        words = why_not(status, reason, order_status)
        if words is not None:
            why[short(words, REASON_WIDTH)] += 1
    return tried, filled, why


def setup_reason(text: str) -> str:
    """A setup's last recorded reason as a stable bucket: its first clause, numbers as N."""
    head = re.sub(r"^(?:WAIT|NO TRADE)\s*[—-]\s*", "", " ".join(text.split()))
    head = re.split(r"[:;]", head, maxsplit=1)[0].strip()
    head = re.sub(r"\d+(?:[.,]\d+)*", "N", head)
    return short(head or "no reason recorded", REASON_WIDTH)


async def setups_stopped(
    conn: AsyncConnection, mandate_ids: list[uuid.UUID], since: datetime
) -> Counter[str]:
    """The setups (a BUY or SELL decision) a robot saw since ``since`` and stopped before any
    order existed (S140, Qodo: a setup blocked by a trade already open or the speed rule left
    "Entries: none"), by reason. One with an entry is counted by ``entries``, never twice."""
    why = Counter[str]()
    if not mandate_ids:
        return why
    rows = await conn.execute(
        select(gold_hfm_decisions.c.reasons).where(
            gold_hfm_decisions.c.mandate_id.in_(mandate_ids),
            gold_hfm_decisions.c.decision.in_(("BUY", "SELL")),
            gold_hfm_decisions.c.intent_id.is_(None),
            gold_hfm_decisions.c.at >= since,
        )
    )
    for (reasons,) in rows:
        why[setup_reason(reasons[-1] if reasons else "")] += 1
    return why


@dataclass(frozen=True)
class Held:
    """One entry still holding gold, from its fills."""

    intent_id: uuid.UUID
    side: str
    instrument_id: uuid.UUID
    quantity: Decimal  # still held
    leaving: Decimal  # of it, in an exit order not yet filled


async def held(conn: AsyncConnection, account_id: uuid.UUID, rule: str) -> list[Held]:
    """This robot's entries on its own account that still hold gold, whatever its mandate's
    state now (S140, Qodo: the robot's own view, ``_held_entries``, counts only its active
    mandate and only what a new exit may still take, so a mandate that ended or a full exit
    on its way hid an open trade)."""
    rows = await conn.execute(
        select(trade_intents.c.id, trade_intents.c.side, trade_intents.c.instrument_id)
        .join(
            trading_mandates,
            trading_mandates.c.id.cast(Text) == trade_intents.c.details["mandate_id"].astext,
        )
        .where(
            trade_intents.c.account_id == account_id,
            trading_mandates.c.strategy_key == rule,
            trade_intents.c.effect.in_(("OPEN", "INCREASE")),
            trade_intents.c.status.in_(("EXECUTING", "EXECUTED")),
        )
        .order_by(trade_intents.c.created_at)
    )
    out = []
    for r in rows:
        qty = await entry_held(conn, r.id)
        if qty > 0:
            free = await entry_available(conn, r.id)
            out.append(Held(r.id, r.side, r.instrument_id, qty, max(qty - free, ZERO)))
    return out


async def holding(conn: AsyncConnection, account_id: uuid.UUID, rule: str) -> list[Held]:
    """Its entries that still hold gold, whatever its run's state now, as ``held``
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
    return [Held(r.id, r.side, r.instrument_id, Decimal(r.quantity), ZERO) for r in rows]


def home_for(spec: robot_setup.Spec, account: Account) -> Home:
    """This robot's own terminal and gold, and whose price it decides at (Robots C and D: Robot
    A's terminal's)."""
    return trend_cd_step.home_of(account) if spec.follows_a else home_of(account)


async def price_of(
    conn: AsyncConnection, spec: robot_setup.Spec, account: Account, now: datetime
) -> sim.Price | None:
    """The price this robot decides at now; None without a fresh one."""
    at = home_for(spec, account)
    if spec.follows_a:
        return await trend_cd_step.price_of(conn, at, now)
    return await sim.price_now(conn, now, bridge=at.prices, symbol=at.symbol)


@dataclass(frozen=True)
class Terminal:
    """The last report of a robot's terminal, as its morning lines may use it."""

    snap: Mapping[str, Any] | None  # None: never reported, or not known to be the robot's
    at: datetime | None  # when it came (None: never)
    problem: str | None  # why it is not the robot's account: its figures are never shown
    unverified: bool = False  # the robot's own login is not on record: nothing can be checked
    # why MT5 refuses orders now (``mt5_bridge.trading_off``), whatever account it reports: the
    # terminal's own health, never its figures (S140a, Qodo's fourth review of PR #6)
    off: str | None = None


def balance_of(term: Terminal | None) -> Decimal | None:
    """Its demo's balance as its broker reports it; None when its terminal does not report the
    robot's own account."""
    found = ((term.snap if term is not None else None) or {}).get("account") or {}
    return None if found.get("balance") is None else Decimal(str(found["balance"]))


async def terminal(conn: AsyncConnection, account: Account) -> Terminal:
    """The last report of the robot's terminal, and why it is not of the robot's own account
    (another login, not a demo, another currency) whatever its age: the trading path's own rule
    (``mt5_bridge.account_problem``). A report of another account is never shown as the robot's,
    nor used to confirm anything of it (S140, Qodo's second review of PR #6). Nor is one whose
    login cannot be checked, the login the account was opened on not being on record
    (``mt5_bridge.opened_on``): its figures are not shown, though orders are not refused for it
    (Qodo's third review; the order path is unchanged)."""
    bridge = mt5_bridge.BY_ADAPTER.get(account.broker_adapter or "")
    if bridge is None:
        return Terminal(None, None, None)
    row = (
        await conn.execute(
            select(bridge_state.c.snapshot, bridge_state.c.received_at).where(
                bridge_state.c.bridge == bridge.name
            )
        )
    ).first()
    if row is None:
        return Terminal(None, None, None)
    snap = row.snapshot or {}
    off = mt5_bridge.trading_off(snap)
    expected = await mt5_bridge.opened_on(conn, bridge.adapter)
    if expected is None:
        return Terminal(None, row.received_at, UNVERIFIED, unverified=True, off=off)
    problem = mt5_bridge.account_problem(snap, expected)
    return Terminal(None if problem else snap, row.received_at, problem, off=off)


async def protection(
    conn: AsyncConnection,
    h: Held,
    broker: str,
    snap: Mapping[str, Any] | None,
    symbol: str,
    unusable: str = "its terminal has no fresh report of it now",
) -> tuple[str, bool]:
    """An open trade's protection, and whether that is a warning: an open incident of the
    execution's protection step for its stop-loss or its take-profit first; otherwise the
    broker's own record of this very trade's positions, in its terminal's fresh report of the
    robot's account (``mt5_bridge.entry_protection``): its stop and target on all it still
    holds. Never "with the broker" without that check (S140, Qodo's reviews of PR #6: the
    account's one position state let one protected trade vouch for another)."""
    for prefix in hfm_demo.UNPROTECTED:
        if await is_open(conn, f"{prefix}{h.intent_id}"):
            what = "stop-loss" if "degraded" in prefix else "take-profit"
            return f"{broker} does NOT hold its {what}", True
    row = (
        await conn.execute(
            select(orders.c.client_order_id, trade_intents.c.management_plan)
            .join(trade_intents, trade_intents.c.id == orders.c.intent_id)
            .where(orders.c.intent_id == h.intent_id, orders.c.purpose == "ENTRY")
        )
    ).first()
    plan = (row.management_plan if row is not None else None) or {}
    target = plan.get("take_profit_price")
    what = "its stop and target" if target is not None else "its stop"
    if row is None:
        return f"{what} not confirmed: its entry order is not on record", True
    if snap is None:  # ``unusable``: why its terminal's report cannot show it now
        return f"{what} not confirmed: {unusable}", True
    # the stop the protection step last placed; before it, the one approved with the trade
    stop = await conn.scalar(
        select(orders.c.stop_price)
        .where(
            orders.c.intent_id == h.intent_id,
            orders.c.purpose == "STOP_LOSS",
            orders.c.status.not_in([s.value for s in TERMINAL]),
        )
        .order_by(orders.c.created_at.desc())
        .limit(1)
    )
    if stop is None and plan.get("stop_loss"):
        stop = plan["stop_loss"]["stop_price"]
    problem = mt5_bridge.entry_protection(
        snap,
        row.client_order_id,
        symbol,
        h.quantity,
        None if stop is None else Decimal(str(stop)),
        None if target is None else Decimal(str(target)),
    )
    if problem is None:
        return f"{what} with {broker} (protection check OK)", False
    return f"{what} not confirmed: {problem}", True


def terminal_trouble(
    spec: robot_setup.Spec,
    term: Terminal | None,
    now: datetime,
    clock: Callable[[datetime], str],
) -> str | None:
    """Why no order can reach its terminal now, or its figures cannot be shown; None: no reason
    known."""
    where = spec.terminal
    if term is None or term.at is None:
        return f"{where} has never reported"
    if now - term.at > REPORT_FRESH:
        return f"{where} has not reported since {clock(term.at)}"
    if term.off is not None:
        return f"{where}: {short(term.off, 90)}"
    if term.snap is None:
        return f"{where} does not report its own demo ({short(term.problem or 'unknown', 90)})"
    return None


async def guarded(
    conn: AsyncConnection,
    now: datetime,
    spec: robot_setup.Spec,
    home: Home,
    term: Terminal,
    h: Held,
    clock: Callable[[datetime], str],
) -> tuple[str, bool]:
    """Whether the broker itself holds this trade's stop and target now, in words, and whether that
    is a warning: only its own record in a fresh report confirms it."""
    fresh = term.at is not None and now - term.at <= sim.FRESH
    linked = term.snap is not None and (term.snap.get("terminal") or {}).get("connected")
    return await protection(
        conn,
        h,
        spec.broker,
        term.snap if fresh and linked else None,  # a cached position confirms nothing
        home.symbol,
        terminal_trouble(spec, term, now, clock)
        or f"{spec.terminal} has no fresh report of it now",
    )


def _closed_lines(closed: list[Closed]) -> list[str]:
    """The closed trades' summary line: the robot's own won, lost and R; those the owner closed
    by hand in MT5 apart (S141c), their money in the net."""
    if not closed:
        return ["  Closed: no trade"]
    own = [c for c in closed if not c.by_owner]
    won = sum(1 for c in own if c.net > 0)
    lost = sum(1 for c in own if c.net < 0)
    known = [c.r for c in own if c.r is not None]
    in_r = (
        f" · {sum(known, ZERO):+.2f} R"
        if own and len(known) == len(own)
        else f" · {sum(known, ZERO):+.2f} R on {len(known)} of them (the others' stop unknown)"
        if known
        else ""
    )
    yours = len(closed) - len(own)
    by_you = f", {yours} closed by you in MT5" if yours else ""
    return [
        f"  Closed {len(closed)} trade(s): {won} won, {lost} lost{by_you}{in_r} · net "
        f"{usd(sum((c.net for c in closed), ZERO), sign=True)} USD"
    ]


def _trade_lines(closed: list[Closed], since: datetime) -> list[str]:
    """Each closed trade, one per line: the most recent ``TRADES_SHOWN``."""
    out = []
    if len(closed) > TRADES_SHOWN:
        out.append(f"   … {len(closed) - TRADES_SHOWN} earlier (on the portal), then:")
    for c in closed[-TRADES_SHOWN:]:
        r = f"{c.r:+.2f} R" if c.r is not None else "R unknown"
        when = f"{c.at:%H:%M}" if c.at >= since else f"{c.at:%d %b %H:%M}"
        if c.by_owner:  # S141c: its R is no result of the robot's
            out.append(f"   • {when} {c.side} closed by you in MT5 ({usd(c.net, sign=True)} USD)")
        else:
            out.append(f"   • {when} {c.side} {r} ({usd(c.net, sign=True)} USD)")
    return out


def _counted(why: Counter[str]) -> str:
    """ "3× this; 1× that; 2 for other reasons": the commonest ``REASONS_SHOWN``."""
    shown = why.most_common(REASONS_SHOWN)
    text = "; ".join(f"{n}× {w}" for w, n in shown)
    rest = sum(why.values()) - sum(n for _, n in shown)
    return text + (f"; {rest} for other reasons" if rest else "")


def _age(at: datetime, now: datetime) -> str:
    seconds = int((now - at).total_seconds())
    if seconds < 120:
        return f"{seconds} s"
    minutes = seconds // 60
    return f"{minutes} min" if minutes < 120 else f"{minutes // 60} h"


def broker_word(spec: robot_setup.Spec) -> str:
    """The robot's broker as the owner reads it (Exness): never a name kept out of their sight
    while HFM's code is dormant, "the broker" in its place (S140, the owner's "HFM can never come
    back in what I read")."""
    return "the broker" if exness_only.hidden(spec.broker) else spec.broker


async def robot(
    conn: AsyncConnection, now: datetime, spec: robot_setup.Spec
) -> tuple[list[str], list[str]]:
    """One robot's morning lines: those always shown, and its closed trades one by one (which
    come after every robot and the Cent book)."""
    broker = broker_word(spec)
    head = f"🤖 {spec.name} · {broker} demo" if broker == spec.broker else f"🤖 {spec.name} · demo"
    since = now - DAY
    account_id = await robot_setup.own_account(conn, spec)
    if account_id is None:
        setup = await robot_setup.status(conn, now, spec)
        return [f"{head} · {setup.stage}: {short(setup.text, 200)}"], []
    account = await get_account(conn, account_id=account_id)
    running = await robot_setup.running(conn, now, spec)
    m = running[0] if running else None
    ctl = await controls.get(conn, m.id) if m is not None else None
    home = home_of(account)
    warnings: list[str] = []
    term = await terminal(conn, account)
    figures = (term.snap or {}).get("account") or {}
    balance, equity, at = figures.get("balance"), figures.get("equity"), term.at
    # its terminal's heartbeat and health, whatever account it reports: an untrusted report
    # hides its figures, never an outage (S140a, Qodo's fourth review of PR #6)
    fresh = at is not None and now - at <= sim.FRESH
    # MT5 off its broker, or its Algo Trading off: orders refused (``mt5_bridge.trading_off``)
    off = term.off if fresh else None
    linked = term.snap is not None and bool((term.snap.get("terminal") or {}).get("connected"))
    # its own account, not loaded yet (S141a): MT5 reconnects by itself, while it still reports;
    # silent since, it is said as silent, never as a reconnect going on
    incomplete = term.problem == mt5_bridge.NOT_LOADED
    loading = incomplete and fresh
    if term.unverified:  # nothing of it is shown or checked; orders are not refused for it
        warnings.append(
            f"  WARNING: {spec.terminal}'s login cannot be verified ({UNVERIFIED}): its "
            "figures are not shown, and its trades' protection is not checked"
        )
    elif loading:
        warnings.append(
            f"  BLOCKED: {spec.terminal}: {mt5_bridge.NOT_LOADED}: it opens nothing until then, "
            "and its figures are not shown"
        )
    elif incomplete:
        warnings.append(
            f"  WARNING: {spec.terminal}'s last report was not complete (MT5 was reconnecting "
            "then): its figures are not shown"
        )
    elif term.problem is not None:  # never its figures, never "ready" (S140, Qodo)
        warnings.append(
            f"  BLOCKED: {spec.terminal} reports another account than this robot's "
            f"({short(term.problem, REASON_WIDTH)}): it opens nothing, and its figures are not "
            "shown"
        )
    if off is not None:  # reporting, but MT5 refuses orders (S140, Qodo's third review)
        warnings.append(
            f"  BLOCKED: {spec.terminal}: {short(off, REASON_WIDTH)}: it opens nothing until then"
        )
    elif not fresh:  # its entries need a report under 15 seconds old (``sim.feed``)
        silent = "has never reported" if at is None else f"has not reported for {_age(at, now)}"
        warnings.append(
            f"  BLOCKED: {spec.terminal} {silent}: it opens nothing until its terminal reports"
        )
    price, feed = await sim.feed(conn, now, bridge=home.prices, symbol=home.symbol)
    if price is None and fresh and off is None:
        words = sim.FEED_WORDS.get(feed, feed)
        warnings.append(f"  BLOCKED: no usable price now ({words}): it opens nothing until then")
    # its account's lock after losing trades in a row (Robot B, locked 2026-12-23 while its status
    # still said RUNNING); switched off too, as its START would open nothing
    locked = await loss_lock.of(conn, account.id, spec.rule)
    if locked is not None:
        warnings.append(f"  BLOCKED: {locked.words}")
    if m is not None:  # an emergency stop or protection only: no new trade (S140, Qodo)
        try:
            authority = await get_state(conn)
            allowed, refused = mode_permits(
                authority.mode, Operation.OPEN_EXPOSURE, account_kind=account.kind
            )
        except ConflictError:
            allowed, refused = False, "the trading mode is not known"
        if not allowed:
            warnings.append(f"  BLOCKED by the trading mode: {short(refused, REASON_WIDTH)}")
        # S141e: its money is too small for its smallest trade (Robot B, 2026-12-18)
        still = await hfm_demo.stands_still(conn, m, account, now)
        if still is not None:
            warnings.append(f"  BLOCKED: {still}")
    # realized results only (the day's stop and "since START"): no price needed (S140, Qodo)
    res = (
        await controls.results(conn, m, ctl, now, [], ZERO, ZERO)
        if m is not None and ctl is not None
        else None
    )
    if m is None:
        setup = await robot_setup.status(conn, now, spec)
        state = f"NOT RUNNING ({setup.stage}): it takes no trade until its START"
    elif ctl is not None and ctl.status != controls.RUNNING:
        why_now = f" ({ctl.status_reason})" if ctl.status_reason else ""
        state = ctl.status.replace("_", " ") + why_now
    elif spec.profile is not None:  # a share robot's own day, a share of its balance
        st = await trend_cd.standing(conn, spec.profile, account, m, now)
        state = share_state(st, ctl, held=bool(await held(conn, account.id, spec.rule)))
    else:
        stopped = (
            controls.day_stop(m, ctl, res)
            if ctl is not None and res is not None and learning.on(account)
            else None
        )
        state = "RUNNING"
        if locked is not None:  # never the day's stop with it: "it starts again by itself"
            state += f", {locked.state}"
        elif stopped is not None:
            state += ", stopped for today: " + stopped.removeprefix(STOPPED_TODAY)
    lines = [f"{head} · {short(state, STATUS_WIDTH)}"]
    if spec.profile is not None and spec.profile.clock:  # GC-3: always with its label
        coming = "" if m is None else f"; its next BUY: {golds_clock_view.next_words(now)}"
        lines.append(f"  {golds_clock_view.label()}{coming}")
    open_lines = []
    unusable = (
        f"its terminal's login cannot be verified ({UNVERIFIED})"
        if term.unverified
        else "its terminal is reconnecting"
        if loading
        else "its terminal reports another account"
        if term.problem is not None and not incomplete
        else "its terminal has no fresh report of it now"
        if not fresh
        else "its terminal has lost its link to the broker"
    )
    usable = term.snap if fresh and linked else None  # a cached position is no confirmation
    for h in await held(conn, account.id, spec.rule):
        words, bad = await protection(conn, h, broker, usable, home.symbol, unusable)
        if bad:
            warnings.append(f"  WARNING: its open {h.side} of {ounces(h.quantity)}: {words}")
        leaving = f"; an exit of {ounces(h.leaving)} on its way" if h.leaving > 0 else ""
        open_lines.append(
            f"  Open: {h.side} {ounces(h.quantity)}, "
            + ("see the warning above" if bad else words)
            + leaving
        )
    lines += warnings
    if term.unverified:
        money = f"  Balance: not shown ({spec.terminal}'s login cannot be verified)"
    elif loading:
        money = f"  Balance: not shown ({spec.terminal} is reconnecting)"
    elif incomplete:
        money = f"  Balance: not shown ({spec.terminal}'s last report was not complete)"
    elif term.problem is not None:
        money = f"  Balance: not shown ({spec.terminal} reports another account)"
    elif balance is None:
        money = f"  Balance: {broker} has not reported it"
    else:
        money = f"  Balance {usd(balance)} USD at {broker}"
        if equity is not None and str(equity) != str(balance):
            money += f" · equity {usd(equity)}"
        if not fresh and at is not None:
            money += f" (last reported {_age(at, now)} ago)"
        elif not linked:  # its terminal is off its broker: the last it knew
            money += " (last known: its terminal has lost its link to the broker)"
    if res is not None:
        money += f" · since START {usd(res.total, sign=True)} USD"
    lines.append(money)
    closed = await closed_trades(conn, account.id, since)
    lines += _closed_lines(closed)
    if m is not None and learning.on(account):
        card = await learning.card(conn, m)
        if card is not None and card.trades:
            lines.append(
                f"  Record since START: {card.trades} trade(s) · won {card.won} · lost "
                f"{card.lost} · net {usd(card.net, sign=True)} USD{card.in_r}"
            )
    # S141: Directive v3 §4's governor in SHADOW: what it would do, beside the rules that act
    if (
        res is not None
        and res.governor is not None
        and flags.governor(spec.rule) is flags.Mode.SHADOW
    ):
        limits = controls.limits_of(await md.instrument_by_key(conn, home.gold))
        word = controls.governor_next(res.governor, res.last_size, *limits)
        lines.append(f"  Governor v3 (SHADOW, not acting yet): {word}")
    lines += open_lines
    tried, filled, why = await entries(conn, account.id, since)
    if tried:
        text = f"  Entries: {tried} tried, {filled} filled"
        lines.append(text + (f"; not traded: {_counted(why)}" if why else ""))
    else:
        lines.append("  Entries: none in the last 24 h")
    mandate_ids = list(
        await conn.scalars(
            select(trading_mandates.c.id).where(
                trading_mandates.c.account_id == account.id,
                trading_mandates.c.strategy_key == spec.rule,
            )
        )
    )
    stopped_setups = await setups_stopped(conn, mandate_ids, since)
    if stopped_setups:
        n = sum(stopped_setups.values())
        lines.append(f"  Setups not tried: {n} · {_counted(stopped_setups)}")
    return lines, _trade_lines(closed, since)


def robot_order(keys: Iterable[str]) -> list[str]:
    """Rules in their robots' order (A, B, C, D); one no robot has comes last."""
    place = {s.rule: i for i, s in enumerate(robot_setup.robots())}
    return sorted(keys, key=lambda k: (place.get(k, len(place)), k))


async def held_by_news(conn: AsyncConnection, now: datetime) -> str | None:
    """The last news window that held a robot's signal, and how many it held for each robot
    (S141d), in the last ``HELD_SINCE``; None when none did."""
    # its first cause, the last line: a robot paused in a window held nothing because of the news
    marked = gold_hfm_decisions.c.reasons[-1].astext.like("WAIT — news window:%") & (
        gold_hfm_decisions.c.decision.in_(("BUY", "SELL"))  # a signal, not every decision in it
    )
    last = (
        await conn.execute(
            select(gold_hfm_decisions.c.at)
            .where(marked, gold_hfm_decisions.c.at >= now - HELD_SINCE)
            .order_by(desc(gold_hfm_decisions.c.at))
            .limit(1)
        )
    ).first()
    release = news.window_at(last.at) if last is not None else None
    if release is None:
        return None
    rules = {s.rule: s.name for s in robot_setup.robots()}
    counted = await conn.execute(
        select(trading_mandates.c.strategy_key, func.count())
        .select_from(gold_hfm_decisions)
        .join(trading_mandates, trading_mandates.c.id == gold_hfm_decisions.c.mandate_id)
        .where(
            marked,
            gold_hfm_decisions.c.at >= release.start,
            gold_hfm_decisions.c.at < release.end,
        )
        .group_by(trading_mandates.c.strategy_key)
    )
    by_rule = {str(rule): int(n) for rule, n in counted}
    held = ", ".join(
        f"{rules.get(key, key)} {by_rule[key]} signal{'s' if by_rule[key] != 1 else ''}"
        for key in robot_order(by_rule)
    )
    return f"{release.what} on {release.at:%d %b} at {release.at:%H:%M} UTC ({held})"


async def news_lines(conn: AsyncConnection, now: datetime) -> list[str]:
    """The news guard: its next window, the last that held a signal, and its calendar's end."""
    out = [NEWS]
    upcoming = news.next_window(now)
    out.append(f"  Next: {upcoming.words}" if upcoming is not None else "  Next: none known")
    held = await held_by_news(conn, now)
    out.append(
        f"  Last that held a signal: {held}" if held else "  Last that held a signal: none yet"
    )
    if news.ending(now):
        out.append(
            f"  ⚠️ Its calendar ends {news.KNOWN_UNTIL:%d %b %Y}: next year's official dates are "
            "needed (ask for them); after that day no robot opens a new trade."
        )
    return out


def book_lines(books: list[cent_book.Book]) -> list[str]:
    """Each SIMULATED book's line, and its governor's halt now, if one holds (S140, Qodo: a
    halt with no refusal yet was not said). Not a closed rule's: that never changes (GC-3)."""
    out = []
    for b in cent_book.living(books):
        out.append(f"  • {cent_book.line(b)}")
        if b.halted:
            out.append(f"    HALTED (SIMULATED): {short(b.halted, STATUS_WIDTH)}")
    return out


async def morning_lines(conn: AsyncConnection, now: datetime) -> list[str]:
    """The morning section: each robot apart, first (the owner's rule of 2026-12-09), then the news
    guard (S141d), then the SIMULATED Cent book, then each robot's closed trades one by one. Each
    part under its own savepoint: one that fails is a note, and
    the others still go out (S140, Qodo)."""
    out = [HEADING]
    details: list[str] = []
    for spec in robot_setup.robots():
        try:
            async with conn.begin_nested():
                lines, trades = await robot(conn, now, spec)
        except Exception:
            log.exception("morning_robot_failed", robot=spec.name)
            lines, trades = [f"🤖 {spec.name}: not available this time (ask /robots)"], []
        out += lines
        if trades:
            details += [f"  {spec.name}:", *trades]
    try:
        async with conn.begin_nested():
            out += await news_lines(conn, now)
    except Exception:
        log.exception("morning_news_failed")
        out.append(NEWS.split(":", 1)[0] + ": not available this time (see the portal)")
    try:
        async with conn.begin_nested():
            books = await cent_book.books(conn, now)
        out += [CENT, *book_lines(books)]
    except Exception:
        log.exception("morning_cent_book_failed")
        out.append(CENT.removesuffix(":") + ": not available this time (see the portal)")
    if details:
        out += [DETAILS, *details]
    return out
