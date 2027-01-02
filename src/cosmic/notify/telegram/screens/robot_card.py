"""/robot A (B, C, D) (T3, the owner's request of 2026-12-25): one robot's full card: its rule in
a sentence, what a trade risks now, its limits, and its results today, this week and since its
START.

Every number comes from the constants and functions the robot itself decides by; nothing is typed
here a second time. Its results are its closed trades after costs, those the owner ended by hand
apart (S141c)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.errors import ConflictError
from cosmic.core.money import ZERO
from cosmic.gold import (
    controls,
    edge,
    golds_clock_view,
    hfm_demo,
    probability,
    trend_buy,
    trend_test,
)
from cosmic.market import data as md
from cosmic.notify.telegram.robots import known, num, usd
from cosmic.notify.telegram.screens import facts, results
from cosmic.notify.telegram.screens.common import (
    OWNER_ZONE,
    Ask,
    Button,
    Screen,
    Shown,
    signed,
    your_time,
)
from cosmic.notify.telegram.screens.words import DAY_STARTS
from cosmic.reporting import morning, race
from cosmic.trading import adaptive_risk, context_builder, flags, mandates
from cosmic.trading.policy import active_policy

CHOOSE = (
    "🤖 Which robot? Press its letter for its full card: its rule, what a trade risks, its "
    "limits, and its results today, this week and since its START."
)
# When Robot A took the owner's option a) (S141l, released on production): before it, its rule
# asked the 1-hour trend too, so its record since an earlier START holds both.
OPTION_A = datetime(2026, 12, 21, 13, 39, tzinfo=UTC)
HOURS = int(trend_buy.HOLD.total_seconds() // 3600)


def _pct(x: Decimal) -> str:
    """ "0.5 %", "3.1 %", "10 %"."""
    return f"{num(x.quantize(Decimal('0.1')))} %"


def rule(n: facts.Now) -> str:
    """What it trades on, in a sentence or two."""
    held = "both are held at Exness"
    if n.spec.rule == mandates.GOLD_M1:
        m = probability.MODEL
        return (
            "it follows a turn of the 1-minute price that goes the way of the 15- and 5-minute "
            f"trends. Its stop is {num(m.stop)} USD of gold's price away and its target "
            f"{num(m.target)}; {held}."
        )
    shape = (
        f"Its stop is {num(trend_buy.STOP_ATR)} usual 15-minute moves away and its target "
        f"{num(trend_buy.REWARD)} times as far; {held}. What is still open after {HOURS} hours, "
        "it closes."
    )
    if n.spec.follows_a:
        return f"Robot A's rule and signals, with its own share of its own money. {shape}"
    if n.spec.profile is not None:
        return (
            f"{golds_clock_view.rule_words(n.at)}.\n{golds_clock_view.NO_EVIDENCE}. "
            f"{golds_clock_view.IN_THE_LAB}."
        )
    return (
        "it buys when the 4-hour trend is up and the 15-minute price turns up with it, and sells "
        f"when both are down. {shape}"
    )


async def _robot_a_risk(conn: AsyncConnection, n: facts.Now, money: Decimal | None) -> str:
    assert n.run is not None and n.account is not None
    if not (
        trend_test.is_learning(n.run)
        and flags.adaptive_risk(n.spec.rule) is flags.Mode.ENFORCE  # its size is its own
    ):
        return f"the broker's smallest trade, at most {usd(n.run.max_loss_per_trade)} USD"
    k = adaptive_risk.constants(adaptive_risk.kind_of(n.account.kind))
    never = f"never more than {_pct(k.ceiling * 100)}"
    stats = (await edge.robot_a(conn, n.at)).stats
    needed = edge.ROBOT_A_MIN_TRADES
    if stats is not None and stats.n >= needed and stats.lcb95 > 0:
        return f"a quarter of what its proven edge allows, {never} of its money"
    now = "" if money is None else f": about {usd(money * k.probe)} USD now"
    return (
        f"{_pct(k.probe * 100)} of its money at the stop{now}. It stays this small until its own "
        f"trades prove an edge ({stats.n if stats is not None else 0} of {needed} so far); {never}"
    )


async def _robot_b_risk(conn: AsyncConnection, n: facts.Now, money: Decimal | None) -> str:
    """By the same steps as its decision (``hfm_demo._decide_m1``, ``stands_still``)."""
    assert n.run is not None and n.account is not None and n.home is not None
    inst = await md.instrument_by_key(conn, n.home.gold)
    small = await hfm_demo.smallest(conn, n.account.kind, inst, n.at)
    if small is None or not money:
        return "not known now: no fresh price, or a trade is being booked"
    size = adaptive_risk.choose(
        kind=small.kind,
        equity=money,
        entry=small.found.limit,
        stop=small.found.stop,
        take_profit=small.found.take_profit,
        cost_per_unit=small.fee,
        step=small.step,
        minimum=small.minimum,
        open_risk=ZERO,
        edge=await edge.robot_b(conn, n.at, probability.MODEL),
    )
    never = f"never more than {_pct(small.most_pct)}"
    if size.refused:
        return (
            f"none now: its smallest trade would lose {usd(small.loss)} USD at its stop, more "
            f"than {_pct(small.most_pct)} of its money"
        )
    # never above its mandate's loss a trade, as its decision has it
    budget = hfm_demo.trade_budget(n.run, money)
    per_ounce = small.loss / small.minimum
    ounces = min(size.quantity, adaptive_risk.steps(budget, per_ounce, small.step))
    loss = ounces * per_ounce
    least = ", the broker's smallest trade," if ounces <= small.minimum else ""
    return (
        f"{num(ounces)} oz{least} loses about {usd(loss)} USD at its stop, "
        f"{_pct(loss / money * 100)} of its money; {never}"
    )


async def risk(conn: AsyncConnection, n: facts.Now) -> str:
    """What a trade can lose at its stop, by its own size rule."""
    p = n.spec.profile
    if p is not None:
        share = f"{_pct(p.risk_pct)} of its balance, never more than {usd(p.loss_cap)} USD"
        if p.clock:  # never more gold than its balance can pay, and never one ounce rounded up
            share += ", in whole ounces rounded down"
        if n.standing is None:
            return share
        return f"{share}: now at most {known(n.standing.risk_now)} USD"
    if n.run is None or n.account is None:
        return "its START sets it"
    money = await hfm_demo.balance_base(conn, n.account, n.at)
    if n.spec.rule == mandates.GOLD_M1:
        return await _robot_b_risk(conn, n, money)
    return await _robot_a_risk(conn, n, money)


def _day(n: facts.Now) -> str:
    p, again = n.spec.profile, f"from {DAY_STARTS} it starts again"
    if p is not None:
        now = ""
        if n.standing is not None:
            now = (
                f" (today {known(n.standing.day_limit)} USD, {known(n.standing.room_today)} of it "
                "left)"
            )
        return (
            f"a day: {_pct(p.day_pct)} of the balance it had at {DAY_STARTS}{now}, then no new "
            f"trade; {again}"
        )
    limit = mandates.RULE_DAILY_LOSS_LIMIT[n.spec.rule]
    left = ""
    if n.res is not None:
        left = f" ({usd(max(limit - max(-n.res.today, ZERO), ZERO))} left today)"
    return f"a day: {usd(limit)} USD lost{left}, then no new trade; {again}"


def _below(line: Decimal | None, pct: Decimal) -> str:
    return f" (at {known(line)} USD; now {_pct(pct)} below)"


async def _for_good(conn: AsyncConnection, n: facts.Now) -> str:
    p, m = n.spec.profile, n.run
    if p is not None:
        now = ""
        if n.standing is not None and n.standing.below is not None:
            now = _below(n.standing.stop_line, n.standing.below.pct)
        return f"for good: {_pct(p.stop_pct)} below its best since START{now}"
    total = ""
    if m is not None and m.total_stops:
        lost = "" if n.res is None else f" (lost so far {usd(max(-n.res.total, ZERO))})"
        total = f"before its losses since START can pass {usd(m.total_limit)} USD{lost}"
    if n.spec.rule == mandates.GOLD_M1:
        return "for good: " + (
            total or f"before {_pct(hfm_demo.ROBOT_B_TOTAL_PCT)} of its money is lost"
        )
    best = f"{_pct(trend_test.LEARNING_TOTAL_PCT)} below its best since START"
    if m is None or n.account is None:
        return f"for good: {best}"
    if not trend_test.is_learning(m):
        return f"for good: {total}"
    below = await trend_test.below_best(conn, n.account, m, n.at)
    if below is not None:
        best += _below(below.best * (100 - trend_test.LEARNING_TOTAL_PCT) / 100, below.pct)
    return f"for good: {best}, or {total}"


async def _streak(conn: AsyncConnection, n: facts.Now) -> tuple[int, int | None]:
    """Its account's losing trades in a row now, and how many lock it (R08)."""
    if n.standing is not None:
        return n.standing.streak, n.standing.lock
    try:
        _, policy = await active_policy(conn)
    except ConflictError:  # every check then refuses, and says so itself
        limit = None
    else:
        limit = policy.max_loss_streak
    if n.account is None or await context_builder.counts_afresh(conn, n.account.id, n.spec.rule):
        return 0, limit
    fresh = context_builder.fresh_count(n.account)
    _, streak = await context_builder.loss_history(conn, n.account.id, fresh=fresh)
    return streak, limit


async def limits(conn: AsyncConnection, n: facts.Now, streak: int, lock: int | None) -> list[str]:
    most = 1 if n.run is None else n.run.max_open_positions
    if n.run is None and n.spec.rule == mandates.GOLD_M1:
        most = hfm_demo.ROBOT_B_OPEN
    held = "one trade" if most == 1 else f"{most} trades"
    locks = "its limit is not known now" if lock is None else f"{lock} lock its demo"
    return [
        "Its limits:",
        f"• {_day(n)}",
        f"• {await _for_good(conn, n)}",
        f"• losing trades in a row: {streak} now; {locks}",
        f"• {held} open at most, and no new trade in a news window (/news)",
    ]


async def history(conn: AsyncConnection, n: facts.Now) -> list[str]:
    """Its closed trades today, this week and since its START, and its worst fall."""
    assert n.account is not None and n.started is not None
    first = n.first or n.started  # its rule's own trades alone
    today, monday = max(race.today(n.at), first), max(race.monday(n.at), first)
    closed = await morning.closed_trades(conn, n.account.id, min(n.started, monday))
    parts = [("Today", today), ("This week", monday), ("Since START", n.started)]
    lines = [f"Its results, after costs (its START: {n.started.astimezone(OWNER_ZONE):%d %b %Y}):"]
    for name, start in parts:
        t = results.of([c for c in closed if c.at >= start])
        net = f"{signed(t.net)} USD, " if t.trades else ""
        lines.append(f"• {name}: {net}{results.words(t)}")
    whole = results.of([c for c in closed if c.at >= n.started])
    since = await race.racer(conn, n.at, n.spec, n.account.id, n.started)
    if whole.trades:
        ends = [f"best {signed(whole.best)}"] if whole.best is not None else []
        ends += [f"worst {signed(whole.worst)}"] if whole.worst is not None else []
        ends.append(f"most losses in a row {whole.longest}")
        change = "" if since.change is None else f", {since.change:+.2f} % of the money it had"
        lines.append(f"  Since START: {', '.join(ends)}{change}")
    if since.fall is not None:
        lines.append(
            f"• Worst fall: {since.fall:.1f} % below its best (approximate: a sample every 5 "
            "minutes, open trades counted)"
        )
    if n.spec.rule == mandates.GOLD_TREND_BUY and n.started < OPTION_A:
        lines.append(
            f"Until {OPTION_A.astimezone(OWNER_ZONE):%d %b} it asked the 1-hour trend too, so "
            "“since START” mixes both rules."
        )
    return lines


async def build(ask: Ask) -> Shown:
    assert ask.conn is not None
    spec = facts.spec_of(ask.args)
    if spec is None:
        return Shown(CHOOSE)
    conn = ask.conn
    n = await facts.read(conn, ask.now, spec)
    mark, doing = facts.state(n)
    lines = [f"🤖 {spec.name} · {your_time(ask.now)}", f"{mark} {doing}"]
    if n.account is not None:
        lines.append(f"{facts.money(n)}, its own Exness demo ({spec.terminal}): virtual money")
    streak, lock = await _streak(conn, n)
    lines += [
        "",
        f"Its rule: {rule(n)}",
        "",
        f"A trade: {await risk(conn, n)}.",
        "",
        *await limits(conn, n, streak, lock),
        "",
    ]
    if n.runs and n.account is not None:
        lines += await history(conn, n)
    else:
        lines.append("It has not traded yet.")
    return Shown(
        "\n".join(lines),
        [
            [
                ("❓ Why (no) trade", f"m:why:{n.letter}"),
                ("🏁 Last trade", f"m:lasttrade:{n.letter}"),
            ],
            *_control(n),
        ],
    )


def _control(n: facts.Now) -> list[list[Button]]:
    """T6: PAUSE while it runs, RESUME while it is paused; neither before its START."""
    if n.ctl is None or n.ctl.status not in (controls.RUNNING, controls.PAUSED):
        return []
    if n.ctl.status == controls.PAUSED:
        return [[("▶ Resume it", f"m:resume:{n.letter}")]]
    return [[("⏸ Pause it", f"m:pause:{n.letter}")]]


ROBOT = Screen("robot", "🪪 One robot's card", "See", build, cache_seconds=15, by_robot=True)
