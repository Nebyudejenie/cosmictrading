"""Robot controls (S79, the P0 demo directive of 2026-11-11): the owner's rules and profit goals
for a gold robot at HFM, and its status, beside its immutable mandate.

- **Rules:** a pause after N losing trades in a row (3 by default), the take-profit as a multiple
  of the trade's whole risk (2: the owner's 2 USD for 4), and a day ceiling: no entry whose full
  loss would take the robot's day past the mandate's daily loss.
- **Profit goals:** daily, session (since START or RESUME) and long-term (since START) targets,
  each optional, measured on the robot's own net realized result (after commission and swap) or
  that plus the floating result of its open trades.
- **Status:** RUNNING; PAUSED (no new entry; open trades keep their stop-loss and take-profit);
  TARGET_REACHED and LOSS_LIMIT (no new entry, this robot's waiting entries are withdrawn and its
  open trades are closed at market; when it holds nothing, its final net result is recorded).
  Nothing restarts by itself: only the owner's RESUME does. Every change is audited and told.
  On a demo in learning mode (S124) the daily loss limit and the losing trades in a row stop a
  robot for the rest of the day only (``day_stop``): it trades again by itself the next day.
- A robot without a control row (granted before S79) trades as before.

Only this robot's own trades are ever touched: its mandate's entries, never another robot's,
never a trade made by hand."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import bindparam, case, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.audit.service import Actor
from cosmic.audit.service import record as audit
from cosmic.core.money import ZERO
from cosmic.db.schema_execution import (
    approvals,
    fills,
    orders,
    post_trade_reviews,
    trade_intents,
    trading_mandates,
)
from cosmic.db.schema_gold import robot_controls
from cosmic.notify.outbox import notify_owners
from cosmic.trading import flags, mandates
from cosmic.trading import governor as v3_governor
from cosmic.trading.adaptive_risk import Kind, steps
from cosmic.trading.authority import get_state

RUNNING, PAUSED = "RUNNING", "PAUSED"
TARGET_REACHED, LOSS_LIMIT = "TARGET_REACHED", "LOSS_LIMIT"
SHUT = (TARGET_REACHED, LOSS_LIMIT)  # stop entries and close this robot's trades
# The reason of a pause the owner made (the portal's PAUSE, Telegram's /pause). No robot writes it:
# /resume lifts a pause with this reason only (T6, ``owner_controls``).
BY_THE_OWNER = "paused by the owner"
REALIZED, WITH_FLOATING = "REALIZED", "REALIZED_AND_FLOATING"
ACTOR = Actor.system("gold_robot")
WAITING = ("PROPOSED", "APPROVED", "REQUIRES_REAPPROVAL")


# Each robot named as the owner knows it (S112): two robots now trade two HFM demos.
ROBOT_NAMES = {
    mandates.GOLD_TREND_BUY: "Robot A (demo 2)",
    mandates.GOLD_M1: "Robot B (demo)",
    mandates.GOLD_TREND_C: "Robot C (demo 4)",  # S151c: Robots C and D, Exness only
    mandates.GOLD_TREND_D: "Robot D (demo 5)",
    mandates.GOLD_CLOCK: "Robot B (demo)",  # GC-1: its new rule, Gold's Clock, Exness only
}


# S125 (ADR-046): each robot on its own Exness demo, terminal 1 (Robot B) and 2 (Robot A).
EXNESS_NAMES = {
    mandates.GOLD_TREND_BUY: "Robot A (Exness demo 2)",
    mandates.GOLD_M1: "Robot B (Exness demo 1)",
    # S151c: Robots C and D on their own Exness Pro demos, terminals 4 and 5.
    mandates.GOLD_TREND_C: "Robot C (Exness demo 4)",
    mandates.GOLD_TREND_D: "Robot D (Exness demo 5)",
    mandates.GOLD_CLOCK: "Robot B (Exness demo 1)",  # GC-1, on the demo its 1-minute rule had
}


def robot_name(strategy: str | None) -> str:
    from cosmic.market import hfm_candles

    names = ROBOT_NAMES if hfm_candles.FEED.broker == "HFM" else EXNESS_NAMES
    return names.get(strategy or "", "demo robot")


@dataclass(frozen=True)
class Controls:
    mandate_id: uuid.UUID
    pause_after_losses: int = 3
    take_profit_r: Decimal = Decimal(2)
    daily_target: Decimal | None = None
    session_target: Decimal | None = None
    long_target: Decimal | None = None
    measure: str = REALIZED
    session_started_at: datetime | None = None
    status: str = RUNNING
    status_reason: str = "started"
    status_at: datetime | None = None
    final_net: Decimal | None = None


@dataclass(frozen=True)
class Results:
    """This robot's net results (after commission and swap), in the account's money."""

    today: Decimal
    session: Decimal
    total: Decimal
    floating: Decimal
    losses_in_a_row: int  # since it last ran on
    losses_today: int = 0  # in a row, today (UTC) and since it last ran on (S124)
    # S141: Directive v3 §4's governor for its next entry (``governor_now``); None without the
    # amount it started with
    governor: v3_governor.Verdict | None = None
    last_size: Decimal | None = None  # the ounces its last closed trade had opened with (S141)


def _row(r: Any) -> Controls:
    return Controls(
        r.mandate_id,
        r.pause_after_losses,
        r.take_profit_r,
        r.daily_target,
        r.session_target,
        r.long_target,
        r.measure,
        r.session_started_at,
        r.status,
        r.status_reason,
        r.status_at,
        r.final_net,
    )


async def get(conn: AsyncConnection, mandate_id: uuid.UUID) -> Controls | None:
    row = (
        await conn.execute(select(robot_controls).where(robot_controls.c.mandate_id == mandate_id))
    ).first()
    return None if row is None else _row(row)


def check(c: Controls) -> list[str]:
    """Each setting that cannot be used, in the owner's words; nothing is changed."""
    out = []
    if not 1 <= c.pause_after_losses <= 20:
        out.append("Pause after losses in a row: 1 to 20.")
    if not Decimal("0.5") <= c.take_profit_r <= 10:
        out.append("Take-profit: 0.5 to 10 times the risk.")
    for label, v in (
        ("Daily target", c.daily_target),
        ("Session target", c.session_target),
        ("Long-term target", c.long_target),
    ):
        if v is not None and v <= 0:
            out.append(f"{label}: more than 0, or empty for none.")
    if c.measure not in (REALIZED, WITH_FLOATING):
        out.append("Measured on: net realized, or net realized plus floating.")
    return out


async def create(conn: AsyncConnection, c: Controls, *, now: datetime, actor: Actor) -> Controls:
    """The controls of a robot just started (its status RUNNING, its session from now)."""
    c = Controls(**{**c.__dict__, "session_started_at": now, "status_at": now})
    await conn.execute(
        robot_controls.insert().values(
            mandate_id=c.mandate_id,
            pause_after_losses=c.pause_after_losses,
            take_profit_r=c.take_profit_r,
            daily_target=c.daily_target,
            session_target=c.session_target,
            long_target=c.long_target,
            measure=c.measure,
            session_started_at=now,
            status=RUNNING,
            status_reason="started by the owner",
            status_at=now,
            updated_at=now,
            updated_by=f"{actor.type.value}:{actor.id}",
        )
    )
    await audit(
        conn,
        action="robot.controls_set",
        actor=actor,
        occurred_at=now,
        entity_type="trading_mandate",
        entity_id=c.mandate_id,
        payload=_payload(c),
    )
    return c


async def change(conn: AsyncConnection, c: Controls, *, now: datetime, actor: Actor) -> Controls:
    """The owner's new rules and goals; the status and session are kept."""
    await conn.execute(
        update(robot_controls)
        .where(robot_controls.c.mandate_id == c.mandate_id)
        .values(
            pause_after_losses=c.pause_after_losses,
            take_profit_r=c.take_profit_r,
            daily_target=c.daily_target,
            session_target=c.session_target,
            long_target=c.long_target,
            measure=c.measure,
            updated_at=now,
            updated_by=f"{actor.type.value}:{actor.id}",
        )
    )
    await audit(
        conn,
        action="robot.controls_changed",
        actor=actor,
        occurred_at=now,
        entity_type="trading_mandate",
        entity_id=c.mandate_id,
        payload=_payload(c),
    )
    return c


def _payload(c: Controls) -> dict[str, Any]:
    return {
        "pause_after_losses": c.pause_after_losses,
        "take_profit_r": str(c.take_profit_r),
        "daily_target": None if c.daily_target is None else str(c.daily_target),
        "session_target": None if c.session_target is None else str(c.session_target),
        "long_target": None if c.long_target is None else str(c.long_target),
        "measure": c.measure,
    }


async def set_status(
    conn: AsyncConnection,
    mandate_id: uuid.UUID,
    status: str,
    reason: str,
    *,
    now: datetime,
    actor: Actor,
    new_session: bool = False,
    only_from: str | None = None,
) -> bool:
    """Set the robot's status, with its audit record and the owner's message. ``only_from``
    (S141a): only while it has this status, decided by the database as it writes; otherwise
    nothing is changed, recorded or told, and False is returned."""
    values: dict[str, Any] = {
        "status": status,
        "status_reason": reason[:500],
        "status_at": now,
        "updated_at": now,
        "updated_by": f"{actor.type.value}:{actor.id}",
    }
    if new_session:
        values.update(session_started_at=now, final_net=None)
    where = [robot_controls.c.mandate_id == mandate_id]
    if only_from is not None:
        where.append(robot_controls.c.status == only_from)
    changed = await conn.execute(update(robot_controls).where(*where).values(**values))
    if only_from is not None and changed.rowcount == 0:
        return False
    await audit(
        conn,
        action=f"robot.{status.lower()}",
        actor=actor,
        occurred_at=now,
        entity_type="trading_mandate",
        entity_id=mandate_id,
        payload={"reason": reason[:500]},
    )
    strategy = await conn.scalar(
        select(trading_mandates.c.strategy_key).where(trading_mandates.c.id == mandate_id)
    )
    await notify_owners(
        conn,
        kind="gold_sim",
        payload={"text": f"{robot_name(strategy)}: {status.replace('_', ' ')} — {reason}"},
        now=now,
        dedup_key=f"robot:{mandate_id}:{status}:{now:%Y-%m-%dT%H:%M:%S}",
    )
    return True


async def results(
    conn: AsyncConnection,
    m: mandates.Mandate,
    c: Controls,
    now: datetime,
    held: list[tuple[uuid.UUID, Decimal]],
    bid: Decimal,
    ask: Decimal,
) -> Results:
    """The robot's own net results: today (UTC), this session, since START; the floating
    result of its open trades at HFM's price; and its losing trades in a row since it last ran
    on (reviews written at the same moment in the order their trades closed)."""
    rows = [
        r
        for r in await conn.execute(_REVIEWED_TRADES, {"account": m.account_id})
        if r.mandate_id == str(m.id)
    ]
    # S141: the governor replays each trade's own result when it closed; a stable sort keeps the
    # order above between trades closed at the same moment
    closed = sorted(
        (
            (r.closed_at or r.created_at, Decimal(str(r.realized_pnl if r.net is None else r.net)))
            for r in rows
            if r.realized_pnl is not None
        ),
        key=lambda t: t[0],
    )
    sizes = [r.ounces for r in rows if r.ounces is not None]
    day = mandates.day_start(now)
    since = c.session_started_at or m.granted_at
    run_on = c.status_at or m.granted_at

    def total(after: datetime) -> Decimal:
        return sum((Decimal(str(r.realized_pnl or 0)) for r in rows if r.created_at >= after), ZERO)

    def in_a_row(after: datetime) -> int:
        n = 0
        for r in reversed([r for r in rows if r.created_at >= after]):
            if r.realized_pnl is not None and r.realized_pnl < 0:
                n += 1
            else:
                break
        return n

    streak, today_streak = in_a_row(run_on), in_a_row(max(run_on, day))
    floating = ZERO
    for intent_id, qty in held:
        entry = (
            await conn.execute(
                select(orders.c.avg_fill_price, orders.c.side).where(
                    orders.c.intent_id == intent_id, orders.c.purpose == "ENTRY"
                )
            )
        ).first()
        if entry is None or entry.avg_fill_price is None:
            continue
        if entry.side == "BUY":
            floating += (bid - entry.avg_fill_price) * qty
        else:
            floating += (entry.avg_fill_price - ask) * qty
    return Results(
        total(day),
        total(since),
        total(m.granted_at),
        floating,
        streak,
        today_streak,
        governor_now(m, closed, now),
        Decimal(str(sizes[-1])) if sizes else None,
    )


def _by_its_own_fills() -> Any:
    """Each trade of an account by its own fills: its net result (its exits less its entry, less
    its fees), when its last exit filled, and the ounces it opened with (S141, Qodo's review of
    PR #8). A review written before S141b holds what the books realized, at the account's
    average entry price (``fills.apply_fill``): right for the account, but with two trades open
    at once a part of one's result is written to the other, and a win can read as a loss. A
    later one holds this same result (``fills.own_result``)."""
    money = fills.c.quantity * fills.c.price
    entry = orders.c.purpose == "ENTRY"
    paid = case((orders.c.side == "SELL", money), else_=-money) - fills.c.fee
    return (
        select(
            orders.c.intent_id,
            func.sum(paid).label("net"),
            func.max(fills.c.filled_at).filter(~entry).label("closed_at"),
            func.sum(fills.c.quantity).filter(entry).label("ounces"),
        )
        .select_from(orders)
        .join(fills, fills.c.order_id == orders.c.id)
        .join(trade_intents, trade_intents.c.id == orders.c.intent_id)
        .where(trade_intents.c.account_id == bindparam("account"))
        .group_by(orders.c.intent_id)
        .subquery("own_fills")
    )


def _reviewed_trades() -> Any:
    """``results``'s one statement: an account's closed trades with the run each belongs to. The
    run is picked in Python, not here: PostgreSQL knows nothing of a key inside ``details``,
    expected one trade to match, and summed every trade's fills again for each one (S141f: 4 ms
    at 20 trades, 163 ms at 250, on every candle). Built once, below."""
    own = _by_its_own_fills()
    return (
        select(
            trade_intents.c.details["mandate_id"].astext.label("mandate_id"),
            post_trade_reviews.c.realized_pnl,
            post_trade_reviews.c.created_at,
            own.c.net,
            own.c.closed_at,
            own.c.ounces,
        )
        .select_from(post_trade_reviews)
        .join(trade_intents, trade_intents.c.id == post_trade_reviews.c.intent_id)
        .outerjoin(own, own.c.intent_id == trade_intents.c.id)
        .where(trade_intents.c.account_id == bindparam("account"))
        .order_by(post_trade_reviews.c.created_at, own.c.closed_at, post_trade_reviews.c.id)
    )


_REVIEWED_TRADES = _reviewed_trades()


def governor_now(
    m: mandates.Mandate, closed: Sequence[tuple[datetime, Decimal]], now: datetime
) -> v3_governor.Verdict | None:
    """Directive v3 §4's governor for this robot's next entry (S141): each of its closed trades
    since START (when its last exit filled, its own net result), in the order they closed, on
    the amount it started with; its server day is the UTC day a trade closed on, whenever it was
    reviewed. A demo's breakers (a robot trades only on a demo): 6 % of a day's start lost stops
    the day, 30 % from its best suspends it. None when the amount it started with is not known.

    The owner's PAUSE and RESUME change nothing here, on purpose: a button that forgot the losses
    would raise the size after them. A new START is a new run: its own trades, its own amount."""
    if m.capital is None or m.capital <= 0:
        return None
    s = v3_governor.start(Kind.DEMO, m.capital)
    for at, net in closed:
        s = v3_governor.closed(v3_governor.on_day(s, at.date()), net)
    return v3_governor.verdict(v3_governor.on_day(s, now.date()))


SHADOW_GOVERNOR = "SHADOW — governor v3, not acting"


def governed(
    qty: Decimal, v: v3_governor.Verdict, step: Decimal, minimum: Decimal
) -> tuple[Decimal, str]:
    """What the governor makes of an entry of ``qty`` (S141 records it beside the decision;
    S142 is to trade it): the size times its multiplier, down to the volume step; nothing under
    the broker's smallest trade, at full size either, and nothing while a breaker halts. Never
    more than ``qty``: it only shrinks (no martingale)."""
    if v.halted is not None:
        return ZERO, f"it would open nothing: {v.halted}"
    full = v.multiplier >= 1
    times = "full size" if full else f"x{v.multiplier.normalize():f} ({v.why})"
    sized = qty if full else min(steps(qty * v.multiplier, Decimal(1), step), qty)
    if sized < minimum:
        return ZERO, (
            f"{times}: {(qty * min(v.multiplier, Decimal(1))).normalize():f} oz is under the "
            f"smallest trade ({minimum.normalize():f} oz): it would not trade"
        )
    if full:
        return qty, f"{times}: {qty.normalize():f} oz, as now"
    return sized, f"{times}: {sized.normalize():f} oz instead of {qty.normalize():f}"


def governor_next(
    v: v3_governor.Verdict, size: Decimal | None, step: Decimal, minimum: Decimal
) -> str:
    """The governor's word on the robot's next entry, for the owner's reports (S141). The size of
    that entry is not known yet, so a smaller one is said at the size of its last closed trade
    (``Results.last_size``): under the broker's smallest trade it would not trade at all."""
    if v.halted is not None:
        return f"it would open nothing: {v.halted}"
    if v.multiplier >= 1:
        return "its next trade at full size"
    if size is None:
        return (
            f"its next trade x{v.multiplier.normalize():f} ({v.why}), none under the smallest "
            f"trade ({minimum.normalize():f} oz)"
        )
    return (
        f"its next trade, at its last closed trade's size ({size.normalize():f} oz): "
        f"{governed(size, v, step, minimum)[1]}"
    )


def instead_of_stopping(
    v: v3_governor.Verdict, size: Decimal | None, step: Decimal, minimum: Decimal
) -> str:
    """The governor's shadow beside a stop for the day after losing trades in a row (S141): the
    stop it replaces on a demo (the owner's decision of 2026-12-06)."""
    if v.halted is not None:
        return f"{SHADOW_GOVERNOR}: it would open nothing either: {v.halted}"
    if v.multiplier >= 1:
        return f"{SHADOW_GOVERNOR}: instead of stopping for the day it would trade on at full size"
    return f"{SHADOW_GOVERNOR}: instead of stopping for the day, " + governor_next(
        v, size, step, minimum
    )


def governor_beside_stop(
    m: mandates.Mandate, c: Controls, r: Results, step: Decimal, minimum: Decimal
) -> str | None:
    """The governor's shadow to record beside today's stop (S141), or None: not in SHADOW for
    this robot, its governor unknown, or the stop is the daily loss limit (which stays)."""
    if flags.governor(m.strategy_key) is not flags.Mode.SHADOW or r.governor is None:
        return None
    if not losses_stop(m, c, r):
        return None
    return instead_of_stopping(r.governor, r.last_size, step, minimum)


def limits_of(inst: Any) -> tuple[Decimal, Decimal]:
    """The volume step and the smallest trade of this instrument, in ounces."""
    step = inst.lot_size or Decimal(1)
    return step, inst.min_qty or step


def governor_beside_entry(
    m: mandates.Mandate, r: Results | None, qty: Decimal, step: Decimal, minimum: Decimal
) -> tuple[str | None, dict[str, Any] | None]:
    """The governor's shadow to record beside an entry of ``qty`` (S141): its line among the
    decision's reasons and its record in the trade's details, or (None, None) when not in
    SHADOW for this robot or its governor is unknown. The entry itself is unchanged."""
    if flags.governor(m.strategy_key) is not flags.Mode.SHADOW or r is None:
        return None, None
    v = r.governor
    if v is None:
        return None, None
    sized, words = governed(qty, v, step, minimum)
    return f"{SHADOW_GOVERNOR}: {words}", {
        "mode": flags.Mode.SHADOW.value,
        "multiplier": f"{v.multiplier.normalize():f}",
        "halted": v.halted,
        "why": v.why,
        "quantity": f"{sized.normalize():f}",
    }


def robots_day(m: mandates.Mandate) -> bool:
    """Whether this is one of the two robots, whose day is the owner's of 2026-12-14 on any
    account (``mandates.ROBOT_RULES``): the daily loss limit stops it for that day only (never for
    good), and losses in a row never stop it."""
    return getattr(m, "strategy_key", None) in mandates.ROBOT_RULES


def streak_stops(m: mandates.Mandate) -> bool:
    """Whether losses in a row may stop or pause this robot (never the two robots': the owner's
    decision of 2026-12-14; the account's lock after 10 in a row stays)."""
    return getattr(m, "strategy_key", None) not in mandates.NO_LOSS_STREAK_STOP


def losses_stop(m: mandates.Mandate, c: Controls, r: Results) -> bool:
    """Whether today's stop is the losing trades in a row (``day_stop``), the stop the governor
    replaces on a demo, and not the daily loss limit, which stays."""
    return streak_stops(m) and r.today > -m.day_limit and r.losses_today >= c.pause_after_losses


def judge(
    m: mandates.Mandate, c: Controls, r: Results, *, learning: bool = False
) -> tuple[str, str] | None:
    """The status this robot's results call for now, with why, or None (no change). Checked
    while RUNNING (and PAUSED for the loss limit): the daily loss first, then the goals, then
    the losing trades in a row. ``learning`` (S124, a demo in learning mode): the daily loss
    and the losing trades in a row stop it for the day only (``day_stop``), never for good."""
    if c.status in SHUT:
        return None
    floating = r.floating if c.measure == WITH_FLOATING else ZERO
    # Realized only: each open trade's stop caps the rest, and the day ceiling (day_room) never
    # lets one more full loss pass the limit.
    if r.today <= -m.day_limit and not learning and not robots_day(m):
        return LOSS_LIMIT, (
            f"today's net realized result {r.today:,.2f} reached the daily loss limit of "
            f"{m.day_limit:,.2f}"
        )
    if c.status != RUNNING:
        return None
    for label, target, value in (
        ("daily", c.daily_target, r.today),
        ("session", c.session_target, r.session),
        ("long-term", c.long_target, r.total),
    ):
        if target is not None and value + floating >= target:
            how = "net realized" + (" plus floating" if c.measure == WITH_FLOATING else "")
            return TARGET_REACHED, (
                f"the {label} profit goal of {target:,.2f} is reached ({how}: "
                f"{value + floating:,.2f})"
            )
    if r.losses_in_a_row >= c.pause_after_losses and not learning and streak_stops(m):
        return PAUSED, (
            f"{r.losses_in_a_row} losing trades in a row: paused until you resume it "
            f"(your limit is {c.pause_after_losses})"
        )
    return None


AGAIN = "it starts again by itself at 00:00 UTC (learning mode on the demo)"
AGAIN_ROBOT = "it starts again by itself at 00:00 UTC"
# S151c (the reviews): Robots C's and D's daily stop is a share of their balance at 00:00 UTC
# (``trend_cd.day_room``, R08), never their mandate's fixed term. ``day_room`` refuses their entries
# (fail closed: a step built for Robots A and B never opens a C or D trade by that term);
# ``day_stop`` says nothing for them (it is also read by the morning report and the board, which
# would otherwise show them stopped every day; their own day is shown by S151e).
SHARE_DAY = (
    "WAIT — its daily stop is a share of its balance at 00:00 UTC, judged by its own step "
    "(trend_cd.day_room), not this one"
)


def day_stop(m: mandates.Mandate, c: Controls, r: Results) -> str | None:
    """Learning mode on a demo (S124, the owner's choice of 2026-11-28, "stop for the day"):
    why this robot opens nothing more today, or None. The daily loss limit, or as many losing
    trades in a row today as the owner's pause allows, stop it until the day (UTC) ends; its
    status stays RUNNING, so with the next day it trades again by itself."""
    if getattr(m, "strategy_key", None) in mandates.RULE_DAILY_LOSS_PCT:
        return None  # their own day: ``trend_cd.day_room`` and R08 (S151c)
    again = AGAIN_ROBOT if robots_day(m) else AGAIN
    if r.today <= -m.day_limit:
        return (
            f"WAIT — stopped for today: today's net realized result {r.today:,.2f} reached the "
            f"daily loss limit of {m.day_limit:,.2f}; {again}"
        )
    if streak_stops(m) and r.losses_today >= c.pause_after_losses:
        return (
            f"WAIT — stopped for today: {r.losses_today} losing trades in a row today (your "
            f"limit is {c.pause_after_losses}); {AGAIN}"
        )
    return None


def day_room(m: mandates.Mandate, r: Results, risk: Decimal) -> str | None:
    """Why this entry may not open: a full loss on it would take the robot's day past the
    mandate's daily loss (the owner's 6 USD is a ceiling, never passed by one more trade)."""
    if getattr(m, "strategy_key", None) in mandates.RULE_DAILY_LOSS_PCT:
        return SHARE_DAY
    lost = max(-r.today, ZERO)
    if lost + risk > m.day_limit:
        return (
            f"WAIT — a full loss on this trade ({risk:,.2f}) would take today past the daily "
            f"limit of {m.day_limit:,.2f} (lost so far {lost:,.2f})"
        )
    return None


async def decision_locks(conn: AsyncConnection, mandate_id: uuid.UUID) -> None:
    """The locks a robot's decision for one run takes first, at the start of its own
    transaction (S139a, Qodo's fourth review): the run's own lock (one decision of a run at a
    time), then the authority state shared, before it writes anything.

    Whatever the decision writes afterwards (a status and its audit record, a withdrawal, a
    proposal) then keeps the one order every writer of an entry keeps: the authority state, the
    entries, their approvals, the audit chain. The owner's emergency stop holds the authority
    state alone before its own audit record, so it waits for a decision under way to finish and
    never deadlocks with it (a deadlock would undo one of them: the emergency stop, or a
    robot's stop for good)."""
    await conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"gold-hfm:{mandate_id}"},
    )
    await get_state(conn, lock="share")


async def withdraw_entries(
    conn: AsyncConnection,
    m: mandates.Mandate,
    why: str,
    now: datetime,
    *,
    effects: tuple[str, ...] = ("OPEN", "INCREASE"),
) -> int:
    """This robot's entries not yet sent to HFM are withdrawn (their approval revoked, the
    proposal blocked); an entry already on its way finishes as HFM answers (immediate or
    cancel), and its position is then closed like the others. ``effects``: its own closes instead
    (GC-2, Gold's Clock, which decides a close anew at a fresh price).

    The locks follow the one order every writer of an entry and its approval keeps (S139a,
    Qodo's second and third reviews): the authority state shared (the emergency stop holds it
    alone), then the proposals in id order, then their approvals; the order a send takes them
    in. So a stop never deadlocks with a send, a revocation, an expiry or the emergency stop
    (which would undo the stop with it); one already sent is left to finish."""
    await get_state(conn, lock="share")
    ids = [
        r.id
        for r in await conn.execute(
            select(trade_intents.c.id)
            .where(
                trade_intents.c.account_id == m.account_id,
                trade_intents.c.effect.in_(effects),
                trade_intents.c.status.in_(WAITING),
                trade_intents.c.details["mandate_id"].astext == str(m.id),
            )
            .order_by(trade_intents.c.id)
            .with_for_update()
        )
    ]
    if not ids:
        return 0
    await conn.execute(
        update(approvals)
        .where(approvals.c.intent_id.in_(ids), approvals.c.status == "ACTIVE")
        .values(status="REVOKED", status_reason=why[:500])
    )
    await conn.execute(
        update(trade_intents)
        .where(trade_intents.c.id.in_(ids), trade_intents.c.status.in_(WAITING))
        .values(status="BLOCKED", status_reason=why[:2000], updated_at=now)
    )
    return len(ids)


async def record_final(
    conn: AsyncConnection, m: mandates.Mandate, net: Decimal, now: datetime
) -> None:
    """Once this robot holds nothing after a shutdown: its final net result, recorded once."""
    done = await conn.execute(
        update(robot_controls)
        .where(robot_controls.c.mandate_id == m.id, robot_controls.c.final_net.is_(None))
        .values(final_net=net, updated_at=now)
    )
    if done.rowcount:
        await audit(
            conn,
            action="robot.final_result",
            actor=ACTOR,
            occurred_at=now,
            entity_type="trading_mandate",
            entity_id=m.id,
            payload={"session_net": str(net)},
        )
        await notify_owners(
            conn,
            kind="gold_sim",
            payload={
                "text": f"{robot_name(m.strategy_key)}: every trade closed at the broker; the "
                "session's final net "
                f"result is {net:+,.2f} USD (after commission and swap)."
            },
            now=now,
            dedup_key=f"robot:{m.id}:final:{now:%Y-%m-%dT%H:%M:%S}",
        )
