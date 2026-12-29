"""The robots in Telegram (S136, the owner's request of 2026-12-05: "moderate the Telegram bot and
make it amazing").

What the owner's messages looked like before (production, 2026-12-04): a robot's trade came as
five messages ("AUTO TRADE …", the entry's fill, the stop's fill, "closed", the learning card)
that named the account (``exness-demo-1``) and not the robot, said "confirmed by HFM" and "on
1-hour bars" for Exness's 1-minute trades, showed order codes (``ct-T-…-SL1``), environment tags
and quantities such as 1.000000000000000000, and answered a refusal with "10004 Requote".

- **The robots' own messages** (``robot_text``): which robot, BUY or SELL, how much gold, its
  entry, stop and target and what it can lose; filled (or not, and why, in plain words); its
  result. A stop or a target filling is said by the close message that follows it, not on its
  own (that message is recorded SKIPPED for Telegram, still shown in the portal).
- **/robots** (``card``): each robot now, from the records it keeps: running or why not, its
  balance at its broker, what a trade risks now, today, its open trade, its learning record and
  its last setup.
- **/why** (``why``): each robot's recent setups and what came of each, and what it waits for now.

Robots C and D (S151e) are judged by shares of their balance (``trend_cd.standing``), never by
their run's stored amounts, and told shorter; both answers stay within one message (``fitted``).

Read-only, like every command but the emergency stop. Other accounts' messages are unchanged."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.logs import get_logger
from cosmic.core.money import ZERO
from cosmic.db.schema_execution import trade_intents
from cosmic.db.schema_gold import gold_hfm_decisions
from cosmic.db.schema_trading import bridge_state
from cosmic.gold import (
    cent_book,
    controls,
    edge,
    hfm_demo,
    learning,
    loss_lock,
    robot_setup,
    sim,
    trend_cd,
    trend_cd_start,
    trend_cd_step,
    trend_test,
)
from cosmic.gold.home import of as home_of
from cosmic.market import data as md
from cosmic.trading import flags, mandates, venue_balance
from cosmic.trading.accounts import get_account
from cosmic.trading.brokers.mt5_bridge import BY_ADAPTER

log = get_logger(__name__)

SAID_BY_THE_CLOSE = ("STOP_LOSS", "TAKE_PROFIT")
REPORT_FRESH = timedelta(seconds=60)  # its terminal's report, as the robot panel reads it
SETUPS = 6  # /why: the setups shown for each robot
SHARE_SETUPS = 2  # and for Robots C and D: they take Robot A's setups
SHARE_WIDTH = 120  # Robots C and D: a reason, in characters
RECENT = timedelta(minutes=5)  # /why: a decision this recent is "now"
TEXT_LIMIT = 4096  # Telegram's longest message
LINE_WIDTH = 160  # an answer past ``TEXT_LIMIT``: its longest lines are cut to this
STOPPED_TODAY = "WAIT — stopped for today: "
PUT_IN_SINCE = "it is not traded until OFF and a new START"
LOCKED = "locked: opens nothing more on this demo"
# A risk check's code, as the owner reads it (trading.risk.checks).
CHECKS = {
    "R05": "the size limit of one order",
    "R06": "the position limit",
    "R07": "the money held for open trades",
    "R08": "the loss limits",
    "R10": "the price check",
    "R11": "the costs check",
    "R19": "the limit on money at risk at once",
}


def _dec(value: Any) -> Decimal | None:
    try:
        return Decimal(str(value)) if value is not None else None
    except (InvalidOperation, ValueError):
        return None


def num(value: Any) -> str:
    """A price or a quantity as people write it: 3,638.827, 4, never 4.000000000000000000."""
    d = _dec(value)
    if d is None:
        return "—"
    d = d.normalize()
    return f"{d:,f}"


def usd(value: Any, *, sign: bool = False) -> str:
    d = _dec(value)
    if d is None:
        return "—"
    return f"{d:+,.2f}" if sign else f"{d:,.2f}"


def known(value: Decimal | None) -> str:
    """An amount, or UNKNOWN: never a 0 or a dash for a limit that is not known now."""
    return "UNKNOWN" if value is None else usd(value)


def short(text: str, width: int) -> str:
    """``text`` on one line within ``width`` characters, cut with an ellipsis."""
    text = " ".join(text.split())
    return text if len(text) <= width else text[: width - 1].rstrip() + "…"


def fitted(text: str) -> str:
    """An answer within one Telegram message: only when it is too long are its longest lines cut,
    so the last robot and the closing line are never lost."""
    lines = text.split("\n")
    while len("\n".join(lines)) > TEXT_LIMIT:
        i = max(range(len(lines)), key=lambda n: len(lines[n]))
        if len(lines[i]) <= LINE_WIDTH:
            break
        lines[i] = short(lines[i], LINE_WIDTH)
    return "\n".join(lines)


def ounces(qty: Any) -> str:
    return f"{num(qty)} oz"


def _specs() -> dict[str, robot_setup.Spec]:
    return {s.alias: s for s in robot_setup.robots()}


def robot_of(payload: dict[str, Any]) -> robot_setup.Spec | None:
    """The robot whose own demo a message is about, or None."""
    return _specs().get(str(payload.get("account") or ""))


def plain_reason(reason: Any) -> str:
    """Why an order went nowhere, in the owner's words."""
    text = str(reason or "").strip()
    low = text.lower()
    if "requote" in low or "10004" in low:
        return "the broker asked for a new price (a requote)"
    if "too late" in low or "time to leave" in low:
        return "it could not leave within 1 second of its decision (your speed rule)"
    if "immediate or cancel" in low or "below the limit" in low or "above the limit" in low:
        return "the price moved past its entry allowance in the moment it was sent"
    if "demo execution is off" in low:
        return "demo trading is switched off for its terminal (Broker Connections)"
    return text.removeprefix("not sent: ") or "no reason given"


def refused_reason(reason: str) -> str:
    """A refusal's risk check in plain words, its own message after it."""
    text = reason.split("refused:", 1)[-1].strip()
    code = text[:3]
    if code in CHECKS:
        return f"{CHECKS[code]} ({text})"
    return text


def robot_text(kind: str, payload: dict[str, Any]) -> str | None:
    """A robot's message in plain words; "" when another message says it (recorded SKIPPED);
    None when it is not about a robot's own demo, or not a kind told this way."""
    spec = robot_of(payload)
    if spec is None:
        return None
    name, demo = spec.name, f"{spec.broker} demo"
    if kind == "auto_trade":
        side = payload.get("side")
        if side not in ("BUY", "SELL") or payload.get("effect") not in ("OPEN", "INCREASE"):
            return f"🤖 {name} · {demo}: {payload.get('action')}"
        verb = "BUY" if side == "BUY" else "SELL"
        entry = "at most" if side == "BUY" else "at least"
        return (
            f"🤖 {name} {verb} · {ounces(payload.get('quantity'))} gold · {demo}\n"
            f"Entry {entry} {num(payload.get('limit_price'))} · stop "
            f"{num(payload.get('stop_price'))} · target {num(payload.get('take_profit'))}\n"
            f"Can lose at most {usd(payload.get('max_loss'))} USD at its stop. Sent now: the "
            "fill follows."
        )
    if kind == "order_fill":
        purpose = payload.get("purpose")
        if purpose in SAID_BY_THE_CLOSE:
            return ""
        part = " (part)" if payload.get("status") == "PARTIALLY_FILLED" else ""
        what = "closed" if purpose == "EXIT" else "filled"
        return (
            f"✅ {name}: {what}{part} {ounces(payload.get('filled_qty'))} at "
            f"{num(payload.get('avg_price'))} · {demo}"
        )
    if kind == "order_not_filled":
        side = "SELL" if payload.get("side") == "SELL" else "BUY"
        fast = (
            f" It reached the market {payload['speed_total_ms']} ms after its decision."
            if payload.get("speed_total_ms")
            else ""
        )
        return (
            f"⏭️ {name}: its {side} of {ounces(payload.get('quantity'))} was not filled: "
            f"{plain_reason(payload.get('reason'))}. Nothing opened, nothing lost.{fast}"
        )
    if kind == "order_rejected":
        return (
            f"⛔ {name}: its order was not placed: {plain_reason(payload.get('reason'))}. "
            "Nothing opened, nothing lost."
        )
    if kind == "trade_closed":
        pnl = _dec(payload.get("realized_pnl")) or ZERO
        if payload.get("by_owner"):  # S141c: the owner's exit, in their own words of 2026-12-11
            how = (
                "closed in part by the owner in MT5 and the rest by its own exit"
                if payload.get("by_owner_in_part")
                else "closed by the owner in MT5"
            )
            return (
                f"✋ {name}: trade {how}, result {usd(pnl, sign=True)} USD.\n"
                f"Trade {payload.get('trade_code')} · {demo}. It counts in its money and limits, "
                f"not in {name}'s record: it did not choose that exit."
            )
        outcome, mark = ("WIN", "✅") if pnl > 0 else ("LOSS", "❌") if pnl < 0 else ("EVEN", "➖")
        over = payload.get("over_plan")
        past = (
            f" It lost {usd(over)} more than planned at its stop (a jump past the stop, or swap)."
            if over is not None
            else ""
        )
        return (
            f"{mark} {name}: {outcome} {usd(pnl, sign=True)} USD · trade "
            f"{payload.get('trade_code')} closed · {demo}.{past}"
        )
    if kind == "auto_trade_skipped":
        return f"⏸️ {name}: not traded: {payload.get('reason')}"
    return None


# ---- /robots ---------------------------------------------------------------------------------


async def broker_report(
    conn: AsyncConnection, adapter: str | None
) -> tuple[Any, Any, datetime | None]:
    """Its balance and equity as its broker reports them, and when that report came (None:
    never)."""
    bridge = BY_ADAPTER.get(adapter or "")
    if bridge is None:
        return None, None, None
    row = (
        await conn.execute(
            select(bridge_state.c.received_at, bridge_state.c.snapshot).where(
                bridge_state.c.bridge == bridge.name
            )
        )
    ).first()
    if row is None:
        return None, None, None
    acct = (row.snapshot or {}).get("account") or {}
    return acct.get("balance"), acct.get("equity"), row.received_at


async def _balance(
    conn: AsyncConnection, adapter: str | None, now: datetime
) -> tuple[Any, Any, bool]:
    """Its balance and equity as its broker reports them, and whether that report is fresh."""
    balance, equity, at = await broker_report(conn, adapter)
    return balance, equity, at is not None and now - at <= REPORT_FRESH


async def _last(conn: AsyncConnection, mandate_id: Any, setups: bool, n: int = 1) -> list[Any]:
    q = select(gold_hfm_decisions).where(gold_hfm_decisions.c.mandate_id == mandate_id)
    if setups:
        q = q.where(gold_hfm_decisions.c.decision.in_(("BUY", "SELL")))
    return list(await conn.execute(q.order_by(desc(gold_hfm_decisions.c.at)).limit(n)))


def _outcome(d: Any) -> str:
    """What came of one setup, from its decision's own reasons."""
    reasons = [str(r) for r in (d.reasons or [])]
    last = reasons[-1] if reasons else ""
    if d.action == "PROPOSED":
        return "sent to the broker"
    if d.action == "REFUSED":
        return f"refused by {refused_reason(last)}"
    return last.removeprefix("WAIT — ").removeprefix("NO TRADE — ")[:220]


def _edge_words(
    e: Any,
    *,
    needed: int = 30,
    probe: str = "its broker's smallest trade",
    what: str = "setups",
    sized: dict[str, Any] | None = None,
) -> str:
    """Its edge in plain words (S137): proven, or the probe size until it is. ``needed``: the
    measured trades its edge needs to count (Robot A's: 100, the owner's rule of 2026-12-06).
    A rate measured at its model's reward to risk (``e.b``, Robot B's) is proven only after each
    trade's own costs (``adaptive_risk.lcb_after_costs``, S139b: Qodo's review of PR #4): it is
    called proven only when ``sized``, its latest entry's own size, was a proven one."""
    if e is None:
        return f"No measured edge yet: it trades its probe size ({probe})"
    said = f"Edge {e.mean_r:+.2f} R a trade (at worst {e.lcb95:+.2f} R, {e.n:,} {what} measured)"
    if e.n >= needed and e.lcb95 > 0:
        if not getattr(e, "b", None) or (sized or {}).get("kelly") is not None:
            return f"{said}: proven, so it bets a quarter of what the edge allows"
        return (
            f"{said} at its model's {e.b.normalize():f} to 1 before costs: after its trades' "
            f"costs not proven yet, so it trades its probe size ({probe})"
        )
    short = f", fewer than the {needed} it needs" if e.n < needed else ""
    return f"{said}: not proven{short}, so it trades its probe size ({probe})"


async def _last_size(conn: AsyncConnection, m: mandates.Mandate) -> dict[str, Any] | None:
    """The robot's own size for its latest entry, as recorded with it (S137)."""
    details = await conn.scalar(
        select(trade_intents.c.details)
        .where(
            trade_intents.c.details["mandate_id"].astext == str(m.id),
            trade_intents.c.effect.in_(["OPEN", "INCREASE"]),
        )
        .order_by(desc(trade_intents.c.created_at))
        .limit(1)
    )
    chosen = (details or {}).get("adaptive_risk")
    return chosen if isinstance(chosen, dict) else None


def share_state(st: trend_cd.Standing, ctl: controls.Controls | None, *, held: bool = False) -> str:
    """Robot C's or D's state while its status is RUNNING, with all that stops it now. ``held``:
    it holds a trade (its result still decides what is left of the day)."""
    if ctl is None:
        return "RUNNING, but its controls are missing: it opens nothing"
    said = ["RUNNING"]
    if st.breach is not None:
        said.append(f"stopped for good: {st.breach}")
    if st.locked is not None:
        said.append(f"locked after {st.streak} losses in a row")
    if st.stopped_today is not None:
        said.append(
            f"stopped for today: lost {known(st.lost_today)} of at most {known(st.day_limit)}; "
            "it starts again by itself at 00:00 UTC"
        )
    elif st.lost_today is None:
        said.append("its day's result unknown now")
    elif st.day_full is not None and not held and len(said) == 1:
        said.append(st.day_full)
    return ", ".join(said)


async def _robot(conn: AsyncConnection, now: datetime, spec: robot_setup.Spec) -> str:
    running = await robot_setup.running(conn, now, spec)
    if not running:
        setup = await robot_setup.status(conn, now, spec)
        said = f"🤖 {spec.name} · {spec.broker} demo · {setup.stage}\n{setup.text}."
        if spec.profile is not None and setup.stage == "READY":  # as on its card
            refused = await trend_cd_start.refusal(conn, now, spec)
            if refused is not None:  # e.g. a trade still open after OFF
                said += f"\nSTART is refused now: {refused}."
        own = await robot_setup.own_account(conn, spec) if spec.profile is None else None
        lock = await loss_lock.of(conn, own) if own is not None else None
        if lock is not None:  # Robots A and B: their START does not look at it
            said += f"\nA START would open nothing: {lock.words}."
        return said
    m = running[0]
    account = await get_account(conn, account_id=m.account_id)
    p = spec.profile
    st = await trend_cd.standing(conn, p, account, m, now) if p is not None else None
    home = home_of(account)
    inst = await md.instrument_by_key(conn, home.gold)
    if p is not None:  # Robots C and D: at the price they decide at
        price = await trend_cd_step.price_of(conn, trend_cd_step.home_of(account), now)
    else:
        price = await sim.price_now(conn, now, bridge=home.prices, symbol=home.symbol)
    bid, ask = (price.bid, price.ask) if price is not None else (ZERO, ZERO)
    held = await hfm_demo._held_entries(conn, account, inst.id, {str(m.id)})
    ctl = await controls.get(conn, m.id)
    res = await controls.results(conn, m, ctl, now, held, bid, ask) if ctl is not None else None
    status = ctl.status if ctl is not None else controls.RUNNING
    why_status = f" ({ctl.status_reason})" if ctl is not None and status != controls.RUNNING else ""
    balance, equity, fresh = await _balance(conn, account.broker_adapter, now)
    # Robots A and B: their account's lock (R08); C's and D's is in ``share_state``
    lock = await loss_lock.of(conn, account.id) if st is None else None
    if lock is not None:  # before a reason, so that a long one never cuts it off
        status = f"{status}, {lock.state}"
    if st is not None:
        why_status = short(why_status, SHARE_WIDTH)
        why_status = f" {why_status}" if why_status else ""
        if status == controls.RUNNING:
            status = short(share_state(st, ctl, held=bool(held)), LINE_WIDTH)
    lines = [f"🤖 {spec.name} · {spec.broker} demo · {status}{why_status}"]
    money = f"Balance {usd(balance)} USD" if balance is not None else "Balance not reported"
    if equity is not None and balance is not None and _dec(equity) != _dec(balance):
        money += f" · equity {usd(equity)}"
    lines.append(money + ("" if fresh else " (last report)"))
    if st is not None:
        _, apart = await venue_balance.amounts(conn, account)
        if apart > ZERO:
            lines.append(f"{usd(apart)} USD of it was put in since START: {PUT_IN_SINCE}")
        lines.append(
            f"A trade risks {num(st.p.risk_pct)} % of its balance: now at most "
            f"{known(st.risk_now)} USD"
        )
    elif m.strategy_key == mandates.GOLD_M1 and (
        flags.adaptive_risk(m.strategy_key) is flags.Mode.ENFORCE
    ):  # S137: it sizes itself from its measured edge, inside its mandate's amount
        base = await hfm_demo.balance_base(conn, account, now)
        cap = hfm_demo.trade_budget(m, base) if hfm_demo.of_balance(m) else m.max_loss_per_trade
        measured = _edge_words(await edge.robot_b(conn, now), sized=await _last_size(conn, m))
        lines.append(f"Its size: its own, from its measured edge. {measured}")
        lines.append(f"Never more than {usd(cap)} USD a trade")
    elif (
        m.strategy_key == mandates.GOLD_TREND_BUY
        and trend_test.is_learning(m)
        and (flags.adaptive_risk(m.strategy_key) is flags.Mode.ENFORCE)
    ):  # S138: its learning run, the probe size until its own demo trades prove an edge
        measured = _edge_words(
            (await edge.robot_a(conn, now)).stats,
            needed=edge.ROBOT_A_MIN_TRADES,
            probe="0.5 % of its money",
            what="of its demo trades",
        )
        lines.append(f"Its size: its own (learning run; results in R). {measured}")
        lines.append(f"Never more than {usd(m.max_loss_per_trade)} USD a trade")
    elif hfm_demo.of_balance(m):
        base = await hfm_demo.balance_base(conn, account, now)
        budget = hfm_demo.trade_budget(m, base)
        lines.append(
            f"A trade risks {num(m.risk_pct)} % of its balance: now at most {usd(budget)} USD"
        )
    else:
        lines.append(f"A trade risks at most {usd(m.max_loss_per_trade)} USD")
    trades_today = await conn.scalar(
        select(func.count())
        .select_from(trade_intents)
        .where(
            trade_intents.c.account_id == account.id,
            trade_intents.c.effect.in_(["OPEN", "INCREASE"]),
            trade_intents.c.status.in_(["EXECUTING", "EXECUTED"]),
            trade_intents.c.created_at >= mandates.day_start(now),
            trade_intents.c.details["mandate_id"].astext == str(m.id),
        )
    )
    if st is not None:
        net = "UNKNOWN" if res is None else usd(res.today, sign=True)
        if st.breach is not None or (ctl is not None and ctl.status in controls.SHUT):
            left = "opens nothing more until a new START"
        elif st.locked is not None:
            left = LOCKED
        elif st.stopped_today is not None:
            left = "stopped for today"
        elif st.day_full is not None and not held:
            left = f"{known(st.room_today)} left of its limit, too little for a full-size trade"
        else:
            left = f"may still lose {known(st.room_today)} today"
        lines.append(f"Today: {int(trades_today or 0)} trade(s), net {net} USD · {left}")
        lines.append(
            f"Stops for good at {known(st.stop_line)} USD ({num(st.p.stop_pct)} % below its best)"
        )
    elif res is not None:
        room = max(m.day_limit - max(-res.today, ZERO), ZERO)
        left = LOCKED if lock is not None else f"may still lose {usd(room)} today"
        lines.append(
            f"Today: {int(trades_today or 0)} trade(s), net {usd(res.today, sign=True)} USD · "
            f"{left}"
        )
    for intent_id, qty in held:
        side = await conn.scalar(
            select(trade_intents.c.side).where(trade_intents.c.id == intent_id)
        )
        lines.append(f"Open: {side} {ounces(qty)} (its stop and target held by {spec.broker})")
    if res is not None and held:
        # without a price (gold's daily break, a weekend) its result was worked out from 0: a loss
        # of the trade's whole value
        floating = "UNKNOWN" if price is None else usd(res.floating, sign=True)
        lines.append(f"Floating now {floating} USD")
    card = await learning.card(conn, m) if learning.on(account) else None
    if card is not None:
        lines.append(
            f"Record: {card.trades} trade(s) · won {card.won} · lost {card.lost} · net "
            f"{usd(card.net, sign=True)} USD{card.in_r} · chance of a win now {card.chance:.1%} "
            f"(break-even {card.record.break_even:.1%}) · {card.label}"
        )
    last = await _last(conn, m.id, setups=True)
    if last:
        d = last[0]
        came = _outcome(d) if st is None else short(_outcome(d), SHARE_WIDTH)
        lines.append(f"Last setup {d.at:%d %b %H:%M} UTC: {d.decision}, {came}")
    return "\n".join(lines)


async def _each(
    conn: AsyncConnection,
    now: datetime,
    build: Callable[[AsyncConnection, datetime, robot_setup.Spec], Awaitable[str]],
) -> list[str]:
    """Each robot's part under its own savepoint: one that fails never hides the others."""
    parts = []
    for spec in robot_setup.robots():
        try:
            async with conn.begin_nested():
                parts.append(await build(conn, now, spec))
        except Exception as exc:
            log.warning("telegram_robot_failed", robot=spec.name, error=type(exc).__name__)
            parts.append(
                f"🤖 {spec.name}: could not be read now, so it is UNKNOWN. Try again soon."
            )
    return parts


async def card(conn: AsyncConnection, now: datetime) -> str:
    """/robots: each robot now."""
    parts = await _each(conn, now, _robot)
    books = await cent_book.books(conn, now)
    parts.append(
        "Your 100 USD real account, SIMULATED (Robots A's and B's demo trades replayed on a "
        "100 USD Exness Cent book, never an account):\n"
        + "\n".join(f"• {line}" for line in cent_book.summary(books))
    )
    return fitted(
        "\n\n".join(parts) + f"\n\nAs of {now:%d %b %H:%M:%S} UTC · virtual money (demos)."
    )


async def _why(conn: AsyncConnection, now: datetime, spec: robot_setup.Spec) -> str:
    running = await robot_setup.running(conn, now, spec)
    if not running:
        return f"🤖 {spec.name}: not running, so it takes no setup."
    share = spec.profile is not None

    def came(d: Any) -> str:
        return short(_outcome(d), SHARE_WIDTH) if share else _outcome(d)

    m = running[0]
    lines = [f"🤖 {spec.name} · {spec.broker} demo"]
    now_d = await _last(conn, m.id, setups=False)
    if now_d:
        d = now_d[0]
        waits = d.decision not in ("BUY", "SELL")
        when = (  # S137: an old decision (a closed market) is not called "now"
            f"Now ({d.at:%H:%M} UTC)"
            if now - d.at <= RECENT
            else f"Last check {d.at:%a %d %b %H:%M} UTC"
        )
        lines.append(f"{when}: " + (f"waiting: {came(d)}" if waits else f"{d.decision}, {came(d)}"))
    setups = await _last(conn, m.id, setups=True, n=SHARE_SETUPS if share else SETUPS)
    if not setups:
        lines.append("No setup since it started.")
    for d in setups:
        lines.append(f"• {d.at:%d %b %H:%M} {d.decision}: {came(d)}")
    return "\n".join(lines)


async def why(conn: AsyncConnection, now: datetime) -> str:
    """/why: each robot's recent setups and what came of each, and what it waits for now."""
    return fitted("\n\n".join(await _each(conn, now, _why)))
