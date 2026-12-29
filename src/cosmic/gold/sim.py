"""The internal gold simulation (S62, ADR-037). SIMULATED: nothing is ever sent to HFM.

The owner (2026-11-04): "I choose the amount. I choose my risk. The system calculates the
position size and handles the trading logic. Internal simulation must support fractional XAUUSD
positions and automatically execute simulated BUY and SELL trades using HFM market prices."

- **The account:** the owner's own starting balance; its balance is the sum of its ledger
  (deposit, results, swap); equity adds the open positions at HFM's current price.
- **The size:** from the owner's amount and risk per trade: at most ``risk`` % of the amount
  (never more than the equity left) may be lost at the stop; ounces in steps of 0.01 from 0.01.
  Too small: WAIT, saying so and from which amount this opportunity would trade at this risk.
  The risk is the owner's: never raised to make a trade.
- **The prices:** HFM's own bid and ask from the bridge's report, at most 15 seconds old; no
  price, nothing happens. A buy opens at the ask and closes at the bid, a sell the other way, so
  the spread is paid as at HFM.
- **Stops and targets:** checked every second; a position closes at the price that crossed them,
  so a jump past a stop loses more than planned, as at a broker.
- **Swap:** HFM's own overnight terms for gold, per night held at 17:00 New York, three nights on
  HFM's triple day. Commission: none (HFM charged none on the owner's demo deals, 2026-11-04).
- **Decisions:** once per 1-minute candle (``analysis.read``), recorded with the reasons; a
  restart never decides, or opens, twice (the decision's unique key).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_DOWN, Decimal
from typing import Any

from sqlalchemy import desc, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.audit.service import Actor
from cosmic.audit.service import record as audit
from cosmic.core.errors import ConflictError, ValidationFailedError
from cosmic.core.ids import uuid7
from cosmic.core.money import ZERO
from cosmic.db.engine import Database
from cosmic.db.schema_gold import (
    gold_sim_accounts,
    gold_sim_answers,
    gold_sim_decisions,
    gold_sim_ledger,
    gold_sim_positions,
    gold_sim_settings,
)
from cosmic.db.schema_trading import bridge_fast, bridge_state
from cosmic.gold import analysis, second_opinion
from cosmic.market import hfm_candles
from cosmic.notify.categories import about_a_trade
from cosmic.notify.outbox import notify_owners
from cosmic.trading import venue_terms
from cosmic.trading.authority import get_state
from cosmic.trading.brokers.mt5_bridge import BRIDGES, market_bridge, market_bridges, market_symbol
from cosmic.trading.modes import Mode

STEP = Decimal("0.01")  # ounces
SMALLEST = Decimal("0.01")
CENT = Decimal("0.01")
FRESH = timedelta(seconds=15)  # HFM's report
FAST_FRESH = timedelta(seconds=2)  # the fast lane's price (S87): older, the report's is used
MARKET_MOVING = timedelta(minutes=5)  # an older tick: the market is closed or stalled
# The owner's 100 USD rules (2026-11-10, S77): a trade's risk counts its costs, its target is
# twice that risk (1:2 in money), a new trade never takes the day past its limit, and losing
# trades in a row pause the robot until the owner switches it on again.
SLIPPAGE_FILLS = 2  # estimated slippage: one spread at the entry's fill and one at the stop's
COMMISSION_PER_OUNCE = Decimal(0)  # a side; HFM charged none on the owner's demo (2026-11-04)
PAUSE_AFTER_LOSSES = 3
ACTOR = Actor.system("gold_sim")
HALTED = (Mode.EMERGENCY_STOP, Mode.PROTECTION_ONLY)  # no new trade, as for every other robot


async def halted(conn: AsyncConnection) -> str | None:
    """Why the emergency stop (or protection-only mode) lets no new simulated trade open, or
    None (S78): the 100 USD robot obeys it like the robots at HFM. Open trades keep their
    stop-loss and take-profit."""
    mode = (await get_state(conn)).mode
    if mode in HALTED:
        return (
            f"the system is in {mode.value.replace('_', ' ').lower()}: no new trade; open ones "
            "keep their stop-loss and take-profit"
        )
    return None


LEVERAGE_UNKNOWN = Decimal(100)  # when HFM has not said its leverage: a cautious margin
BRIDGE = "hfm-demo"
# The rule an account trades, for good (S102, migration 0035): the gold reading (every account
# before S102), or Robot A's TEST rule (``trend_sim``). Accounts of one rule never stop, decide
# for or show as those of the other.
GOLD_SIM = "gold_sim"
CANDLES = {"1m": 240, "5m": 120, "15m": 120, "1h": 240, "1d": 120}
OPEN, CLOSED = "OPEN", "CLOSED"


# ---- the owner's settings ---------------------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    amount: Decimal
    risk_pct: Decimal
    daily_loss: Decimal
    max_open_risk_pct: Decimal = Decimal(5)
    max_drawdown_pct: Decimal = Decimal(20)
    max_positions: int = 1
    take_profit_r: Decimal | None = Decimal(2)
    allow_sell: bool = True
    permission: str = "AUTO"  # AUTO: it trades by itself; ASK: each trade waits for the owner


def defaults(amount: Decimal) -> Settings:
    """What the system sets from the owner's amount alone (the owner, 2026-11-04: "the application
    should calculate everything else"): 2 % of the amount at most lost a trade, 6 % a day (three
    trades' worth), 5 % at risk at once, stop opening after a 20 % drop from the best balance,
    one trade at a time, a take-profit twice the stop distance, buying and selling. Each can be
    changed under Advanced."""
    daily = max((amount * Decimal(6) / 100).quantize(CENT, ROUND_DOWN), CENT)
    return Settings(amount=amount, risk_pct=Decimal(2), daily_loss=daily)


def problems(s: Settings, balance: Decimal) -> list[str]:
    """Each setting that cannot be used, and why, in the owner's words; nothing is changed."""
    out: list[str] = []
    if not s.amount > 0:
        out.append("Trading amount: it must be more than 0.")
    elif s.amount > balance:
        out.append(
            f"Trading amount: {s.amount:,.2f} is more than the account's balance "
            f"({balance:,.2f}); the system trades only money the account has."
        )
    if not Decimal("0.1") <= s.risk_pct <= 10:
        out.append(f"Risk per trade: {s.risk_pct:f} % is outside 0.1 % to 10 %.")
    if not s.daily_loss > 0:
        out.append("Most a day may lose: it must be more than 0.")
    if not Decimal("0.1") <= s.max_open_risk_pct <= 100:
        out.append(
            f"Most at risk at once: {s.max_open_risk_pct:f} % of the amount is outside 0.1 % to "
            "100 %."
        )
    elif s.max_open_risk_pct < s.risk_pct:
        out.append(
            f"Most at risk at once: {s.max_open_risk_pct:f} % is less than one trade's risk "
            f"({s.risk_pct:f} %), so no trade could ever open; make it at least that."
        )
    if not Decimal(1) <= s.max_drawdown_pct <= 100:
        out.append(f"Largest drop: {s.max_drawdown_pct:f} % is outside 1 % to 100 %.")
    if not 1 <= s.max_positions <= 10:
        out.append(f"Trades open at once: {s.max_positions} is outside 1 to 10.")
    if s.permission not in ("AUTO", "ASK"):
        out.append("Trading permission: choose automatic or ask me first.")
    if s.take_profit_r is not None and not Decimal("0.5") <= s.take_profit_r <= 10:
        out.append(
            f"Take-profit: {s.take_profit_r:f} × the stop distance is outside 0.5 to 10 "
            "(or choose none: the rule closes it)."
        )
    return out


# ---- the account ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Position:
    id: uuid.UUID
    side: str
    ounces: Decimal
    entry_price: Decimal
    entry_at: datetime
    stop_price: Decimal
    take_profit_price: Decimal | None
    spread: Decimal
    margin: Decimal
    status: str
    exit_price: Decimal | None = None
    exit_at: datetime | None = None
    exit_reason: str | None = None
    result: Decimal | None = None
    swap: Decimal = ZERO

    def floating(self, bid: Decimal, ask: Decimal) -> Decimal:
        """Its result if closed now: a buy at the bid, a sell at the ask (before swap)."""
        if self.side == "BUY":
            return (bid - self.entry_price) * self.ounces
        return (self.entry_price - ask) * self.ounces

    @property
    def risk(self) -> Decimal:
        """What it loses if its stop is hit at the stop's price."""
        return abs(self.entry_price - self.stop_price) * self.ounces


@dataclass(frozen=True)
class Price:
    bid: Decimal
    ask: Decimal
    at: datetime  # the tick's time (UTC)
    leverage: Decimal
    swap_terms: dict[str, Any] = field(default_factory=dict)  # HFM's symbol rules for gold

    @property
    def spread(self) -> Decimal:
        return self.ask - self.bid


@dataclass(frozen=True)
class State:
    """An account's money now."""

    balance: Decimal
    floating: Decimal
    equity: Decimal
    margin_used: Decimal
    free_margin: Decimal
    peak: Decimal  # the highest balance it has had
    today: Decimal  # closed results and swap today (HFM's trading day), plus the floating
    positions: list[Position]

    @property
    def drawdown_pct(self) -> Decimal:
        if self.peak <= 0:
            return ZERO
        return max(ZERO, (self.peak - self.equity) / self.peak * 100)


# Why there is no current price, in the owner's words (``feed``).
FEED_OK, BRIDGE_SILENT, NOT_DEMO, NO_PRICE, MARKET_CLOSED = (
    "OK",
    "BRIDGE_SILENT",
    "NOT_DEMO",
    "NO_PRICE",
    "MARKET_CLOSED",
)
FEED_WORDS = {
    BRIDGE_SILENT: "the bridge has not reported for over 15 seconds",
    NOT_DEMO: "the bridge does not report the broker's demo account",
    NO_PRICE: "The broker's report has no gold price",
    MARKET_CLOSED: "the gold market is closed (no new price for 5 minutes)",
}


async def price_now(
    conn: AsyncConnection,
    now: datetime,
    *,
    bridge: str | None = None,
    symbol: str | None = None,
) -> Price | None:
    """Gold's market price from the bridge's latest report, or None when there is no current one:
    the bridge silent for 15 s, or the market closed or stalled (no new tick for 5 minutes).
    The bridge that feeds the market data now (S125: Exness's), unless ``bridge`` and ``symbol``
    name another demo terminal's own gold (a robot's own demo)."""
    return (await feed(conn, now, bridge=bridge, symbol=symbol))[0]


async def feed(
    conn: AsyncConnection,
    now: datetime,
    *,
    bridge: str | None = None,
    symbol: str | None = None,
) -> tuple[Price | None, str]:
    """Gold's market price now, or why there is none (one of ``FEED_WORDS``)."""
    if bridge is None:
        bridge = await market_bridge(conn, now)
    if symbol is None:
        spec = BRIDGES.get(bridge)
        symbol = market_symbol(spec) if spec is not None else hfm_candles.SYMBOL
    row = await _report(conn, bridge)
    if row is None or now - row.received_at > FRESH:
        return None, BRIDGE_SILENT
    price, why = _price_in(row.snapshot or {}, symbol)
    if price is None:
        return None, why
    price = await _newest(conn, price, now, bridge, symbol)
    if now - price.at > MARKET_MOVING:
        return None, MARKET_CLOSED
    return price, FEED_OK


async def _newest(
    conn: AsyncConnection,
    price: Price,
    now: datetime,
    bridge: str = BRIDGE,
    symbol: str = "XAUUSD",
) -> Price:
    """The report's price, or the fast lane's when that is newer (S87, bridge 8: HFM's price a
    few times a second, beside a report that arrives every two to three seconds). Only ever
    beside a fresh report of the demo account: the report says whose prices these are."""
    row = (
        await conn.execute(
            select(
                bridge_fast.c.received_at, bridge_fast.c.ticks, bridge_fast.c.server_utc_offset_ms
            ).where(bridge_fast.c.bridge == bridge)
        )
    ).first()
    if row is None or now - row.received_at > FAST_FRESH or row.server_utc_offset_ms is None:
        return price
    tick = (row.ticks or {}).get(symbol) or {}
    if tick.get("bid") is None or tick.get("ask") is None or tick.get("time_msc") is None:
        return price
    at = datetime.fromtimestamp((int(tick["time_msc"]) - int(row.server_utc_offset_ms)) / 1000, UTC)
    if at <= price.at:
        return price
    return replace(price, bid=Decimal(str(tick["bid"])), ask=Decimal(str(tick["ask"])), at=at)


async def last_price(conn: AsyncConnection) -> Price | None:
    """HFM's last gold price however old (the weekend, or the bridge quiet), from the demo
    account only: to tell whether an amount carries HFM's smallest trade while the market is
    closed (S72), never to trade on. S125: the market data's bridge that reported last."""
    row, symbol = None, hfm_candles.SYMBOL
    for name in market_bridges():
        found = await _report(conn, name)
        if found is not None and (row is None or found.received_at > row.received_at):
            spec = BRIDGES.get(name)
            row, symbol = found, (market_symbol(spec) if spec else hfm_candles.SYMBOL)
    return None if row is None else _price_in(row.snapshot or {}, symbol)[0]


async def _report(conn: AsyncConnection, bridge: str = BRIDGE) -> Any | None:
    return (
        await conn.execute(
            select(bridge_state.c.received_at, bridge_state.c.snapshot).where(
                bridge_state.c.bridge == bridge
            )
        )
    ).first()


def _price_in(snap: dict[str, Any], symbol: str = "XAUUSD") -> tuple[Price | None, str]:
    account = snap.get("account") or {}
    if account.get("trade_mode") not in ("DEMO",):
        return None, NOT_DEMO  # prices are read only from the demo account the server trusts
    tick = (snap.get("ticks") or {}).get(symbol) or {}
    offset = snap.get("server_utc_offset_ms")
    if tick.get("bid") is None or tick.get("ask") is None or offset is None:
        return None, NO_PRICE
    at = datetime.fromtimestamp((int(tick["time_msc"]) - int(offset)) / 1000, UTC)
    leverage = Decimal(str(account.get("leverage") or 0)) or LEVERAGE_UNKNOWN
    return (
        Price(
            Decimal(str(tick["bid"])),
            Decimal(str(tick["ask"])),
            at,
            leverage,
            dict((snap.get("symbols") or {}).get(symbol) or {}),
        ),
        FEED_OK,
    )


def _position(r: Any, swap: Decimal = ZERO) -> Position:
    return Position(
        r.id,
        r.side,
        r.ounces,
        r.entry_price,
        r.entry_at,
        r.stop_price,
        r.take_profit_price,
        r.spread,
        r.margin,
        r.status,
        r.exit_price,
        r.exit_at,
        r.exit_reason,
        r.result,
        swap,
    )


async def positions(
    conn: AsyncConnection, account_id: uuid.UUID, *, status: str | None = OPEN, limit: int = 200
) -> list[Position]:
    q = (
        select(gold_sim_positions)
        .where(gold_sim_positions.c.account_id == account_id)
        .order_by(gold_sim_positions.c.entry_at.desc())
        .limit(limit)
    )
    if status is not None:
        q = q.where(gold_sim_positions.c.status == status)
    rows = list(await conn.execute(q))
    swaps = {
        r.position_id: Decimal(str(r.total))
        for r in await conn.execute(
            select(gold_sim_ledger.c.position_id, func.sum(gold_sim_ledger.c.amount).label("total"))
            .where(gold_sim_ledger.c.account_id == account_id, gold_sim_ledger.c.kind == "SWAP")
            .group_by(gold_sim_ledger.c.position_id)
        )
    }
    return [_position(r, swaps.get(r.id, ZERO)) for r in rows]


def trading_day(t: datetime) -> datetime:
    """When HFM's trading day containing ``t`` began (17:00 New York)."""
    return hfm_candles.open_of(t, "1d")


async def state(
    conn: AsyncConnection, account_id: uuid.UUID, price: Price | None, now: datetime
) -> State:
    rows = list(
        await conn.execute(
            select(gold_sim_ledger.c.at, gold_sim_ledger.c.amount, gold_sim_ledger.c.kind)
            .where(gold_sim_ledger.c.account_id == account_id)
            .order_by(gold_sim_ledger.c.at, gold_sim_ledger.c.id)
        )
    )
    balance = peak = today = ZERO
    day = trading_day(now)
    for r in rows:
        balance += r.amount
        peak = max(peak, balance)
        if r.at >= day and r.kind != "DEPOSIT":  # trading results of HFM's trading day
            today += r.amount
    open_now = await positions(conn, account_id)
    floating = sum((p.floating(price.bid, price.ask) for p in open_now), ZERO) if price else ZERO
    used = sum((p.margin for p in open_now), ZERO)
    equity = balance + floating
    return State(balance, floating, equity, used, equity - used, peak, today + floating, open_now)


def fresh_state(balance: Decimal) -> State:
    """A new account's money: what the calculations show before it starts."""
    return State(balance, ZERO, balance, ZERO, balance, balance, ZERO, [])


# ---- sizing -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Size:
    ounces: Decimal
    max_loss: Decimal  # the most this trade may lose at its stop
    per_ounce: Decimal  # one ounce's loss at the stop
    margin: Decimal
    why_not: str | None = None  # WAIT, in the owner's words
    smallest_amount: Decimal | None = None  # from which amount it would trade, at this risk


def costs(spread: Decimal) -> Decimal:
    """An ounce's costs a trade's risk must carry besides its stop distance: the estimated
    slippage (a spread at the entry and one at the stop) and the commission both ways."""
    return SLIPPAGE_FILLS * spread + 2 * COMMISSION_PER_OUNCE


def size(
    s: Settings,
    st: State,
    stop_distance: Decimal,
    price: Decimal,
    leverage: Decimal,
    cost: Decimal = ZERO,
) -> Size:
    """How many ounces this opportunity buys or sells within every one of the owner's limits.
    ``cost``: an ounce's costs (``costs``), counted in its loss at the stop (S77). The base is
    the amount, or less when losses left less: the risk never grows after a loss."""
    base = min(s.amount, st.equity)  # never more than the money that is left
    max_loss = (base * s.risk_pct / 100).quantize(Decimal("0.0001"), ROUND_DOWN)
    per_ounce = stop_distance + cost
    if per_ounce <= 0 or max_loss <= 0:
        return Size(ZERO, max_loss, per_ounce, ZERO, "no stop distance or no money to risk")
    ounces = (max_loss / per_ounce / STEP).to_integral_value(ROUND_DOWN) * STEP
    if ounces < SMALLEST:
        smallest_amount = (SMALLEST * per_ounce * 100 / s.risk_pct).quantize(CENT, ROUND_CEILING)
        return Size(
            ZERO,
            max_loss,
            per_ounce,
            ZERO,
            "Your selected trading amount is too small for this opportunity at your chosen risk "
            f"level: the smallest trade (0.01 ounce) would lose about "
            f"{(SMALLEST * per_ounce).quantize(CENT)} at its stop (costs included), more than the "
            f"{max_loss.quantize(CENT)} you allow ({s.risk_pct.normalize():f} % of "
            f"{base:,.2f}). At {s.risk_pct.normalize():f} %, this opportunity trades from "
            f"an amount of {smallest_amount:,.2f}",
            smallest_amount,
        )
    room = base * s.max_open_risk_pct / 100 - sum((p.risk for p in st.positions), ZERO)
    if ounces * per_ounce > room:
        ounces = (max(room, ZERO) / per_ounce / STEP).to_integral_value(ROUND_DOWN) * STEP
        if ounces < SMALLEST:
            at_risk = sum((p.risk for p in st.positions), ZERO)
            return Size(
                ZERO,
                max_loss,
                per_ounce,
                ZERO,
                f"the open trades already risk {at_risk:,.2f}: another would pass your limit of "
                f"{s.max_open_risk_pct.normalize():f} % of the amount at risk at once"
                if st.positions
                else f"your limit at risk at once ({s.max_open_risk_pct.normalize():f} % of the "
                f"amount) is less than the smallest trade's risk "
                f"({(SMALLEST * per_ounce).quantize(CENT)})",
            )
    margin = (ounces * price / leverage).quantize(CENT, ROUND_CEILING)
    if margin > st.free_margin:
        return Size(
            ZERO,
            max_loss,
            per_ounce,
            margin,
            f"not enough free margin: {margin:,.2f} needed, {st.free_margin:,.2f} free",
        )
    return Size(ounces, max_loss, per_ounce, margin)


# ---- the account's life -----------------------------------------------------------------------


async def create(
    conn: AsyncConnection,
    *,
    name: str,
    starting_balance: Decimal,
    settings: Settings,
    owner: uuid.UUID,
    now: datetime,
    rule: str = GOLD_SIM,
) -> uuid.UUID:
    """A new simulated account with the owner's balance and settings; the one of the same rule
    running before is stopped (one runs at a time a rule), its records kept."""
    if not starting_balance > 0 or starting_balance > 1_000_000:
        raise ValidationFailedError(
            "Starting balance: it must be more than 0 and at most 1,000,000."
        )
    wrong = problems(settings, starting_balance)
    if wrong:
        raise ValidationFailedError(" ".join(wrong))
    await conn.execute(  # one start at a time, so one simulation runs
        text("SELECT pg_advisory_xact_lock(hashtextextended('gold-sim:accounts', 0))")
    )
    name = name.strip()
    if not 2 <= len(name) <= 40:
        raise ValidationFailedError("Name: 2 to 40 characters.")
    taken = await conn.scalar(
        select(gold_sim_accounts.c.id).where(gold_sim_accounts.c.name == name)
    )
    if taken is not None:
        raise ConflictError(f"a simulated account named {name!r} exists; choose another name")
    for running in await active_accounts(conn, rule):
        await close_all(conn, running, now, "a new simulation was started")
        await set_running(conn, running, False, "a new simulation was started", now)
    account_id = uuid7()
    await conn.execute(
        gold_sim_accounts.insert().values(
            id=account_id,
            rule=rule,
            name=name,
            starting_balance=starting_balance,
            currency="USD",
            created_by=owner,
            created_at=now,
            status="RUNNING",
            status_changed_at=now,
            status_reason="started by the owner",
        )
    )
    await conn.execute(
        gold_sim_ledger.insert().values(
            id=uuid7(),
            account_id=account_id,
            at=now,
            kind="DEPOSIT",
            amount=starting_balance,
            ref=f"deposit:{account_id}",
            note="the owner's starting balance (simulated)",
        )
    )
    await save_settings(conn, account_id, settings, owner, now, balance=starting_balance)
    return account_id


async def save_settings(
    conn: AsyncConnection,
    account_id: uuid.UUID,
    s: Settings,
    owner: uuid.UUID,
    now: datetime,
    *,
    balance: Decimal | None = None,
) -> None:
    if balance is None:
        balance = (await state(conn, account_id, None, now)).balance
    wrong = problems(s, balance)
    if wrong:
        raise ValidationFailedError(" ".join(wrong))
    await conn.execute(
        gold_sim_settings.insert().values(
            id=uuid7(),
            account_id=account_id,
            amount=s.amount,
            risk_pct=s.risk_pct,
            daily_loss=s.daily_loss,
            max_open_risk_pct=s.max_open_risk_pct,
            max_drawdown_pct=s.max_drawdown_pct,
            max_positions=s.max_positions,
            take_profit_r=s.take_profit_r,
            allow_sell=s.allow_sell,
            permission=s.permission,
            created_by=owner,
            created_at=now,
        )
    )


RUNNING, PAUSED, STOPPED = "RUNNING", "PAUSED", "STOPPED"
ACTIVE = (RUNNING, PAUSED)


async def set_state(
    conn: AsyncConnection, account_id: uuid.UUID, state: str, reason: str, now: datetime
) -> None:
    """RUNNING; PAUSED (automation off: no new trade, the open ones keep their stop-loss and
    take-profit); STOPPED (its open trades close at HFM's price, now or the next one)."""
    await _lock(conn, account_id)
    await conn.execute(
        update(gold_sim_accounts)
        .where(gold_sim_accounts.c.id == account_id)
        .values(status=state, status_changed_at=now, status_reason=reason)
    )


async def set_running(
    conn: AsyncConnection, account_id: uuid.UUID, running: bool, reason: str, now: datetime
) -> None:
    await set_state(conn, account_id, RUNNING if running else STOPPED, reason, now)


async def settings_of(conn: AsyncConnection, account_id: uuid.UUID) -> Settings | None:
    r = (
        await conn.execute(
            select(gold_sim_settings)
            .where(gold_sim_settings.c.account_id == account_id)
            .order_by(gold_sim_settings.c.created_at.desc(), gold_sim_settings.c.id.desc())
            .limit(1)
        )
    ).first()
    if r is None:
        return None
    return Settings(
        r.amount,
        r.risk_pct,
        r.daily_loss,
        r.max_open_risk_pct,
        r.max_drawdown_pct,
        r.max_positions,
        r.take_profit_r,
        r.allow_sell,
        r.permission,
    )


async def close(
    conn: AsyncConnection, p: Position, exit_price: Decimal, reason: str, now: datetime
) -> Decimal | None:
    """Close it at ``exit_price`` and book its result, once; None when it was already closed."""
    result = (
        (exit_price - p.entry_price) * p.ounces
        if p.side == "BUY"
        else (p.entry_price - exit_price) * p.ounces
    )
    done = await conn.execute(
        update(gold_sim_positions)
        .where(gold_sim_positions.c.id == p.id, gold_sim_positions.c.status == OPEN)
        .values(
            status=CLOSED, exit_price=exit_price, exit_at=now, exit_reason=reason, result=result
        )
    )
    if not done.rowcount:
        return None
    words = {
        "STOP_LOSS": "its stop-loss",
        "TAKE_PROFIT": "its take-profit",
        "RULE": "the rule (the hourly trend turned)",
        "OWNER": "you",
    }
    await _tell(
        conn,
        f"gold-sim:{p.id}:closed",
        f"SIMULATION (not sent to the broker): {p.side} {p.ounces.normalize():f} oz closed by "
        f"{words.get(reason, reason)} at {exit_price}: {'+' if result >= 0 else ''}"
        f"{result.quantize(CENT)} USD.",
        now,
        trade=True,
    )
    account_id = await conn.scalar(
        select(gold_sim_positions.c.account_id).where(gold_sim_positions.c.id == p.id)
    )
    await conn.execute(
        pg_insert(gold_sim_ledger)
        .values(
            id=uuid7(),
            account_id=account_id,
            at=now,
            kind="RESULT",
            amount=result,
            position_id=p.id,
            ref=f"result:{p.id}",
            note=f"{p.side} {p.ounces.normalize():f} oz closed ({reason}) at {exit_price}",
        )
        .on_conflict_do_nothing(index_elements=[gold_sim_ledger.c.ref])
    )
    if result < 0 and account_id is not None:
        await _pause_after_losses(conn, account_id, now)
    return result


async def _pause_after_losses(conn: AsyncConnection, account_id: uuid.UUID, now: datetime) -> None:
    """PAUSE_AFTER_LOSSES losing trades in a row since it last ran on: paused until the owner
    switches it on again (S77). Open trades keep their stop-loss and take-profit."""
    acct = (
        await conn.execute(
            select(gold_sim_accounts.c.status, gold_sim_accounts.c.status_changed_at).where(
                gold_sim_accounts.c.id == account_id
            )
        )
    ).first()
    if acct is None or acct.status != RUNNING:
        return
    since = select(gold_sim_positions.c.result).where(
        gold_sim_positions.c.account_id == account_id, gold_sim_positions.c.status == CLOSED
    )
    if acct.status_changed_at is not None:
        since = since.where(gold_sim_positions.c.exit_at >= acct.status_changed_at)
    last = [
        r.result
        for r in await conn.execute(
            since.order_by(desc(gold_sim_positions.c.exit_at)).limit(PAUSE_AFTER_LOSSES)
        )
    ]
    if len(last) < PAUSE_AFTER_LOSSES or any(x is None or x >= 0 for x in last):
        return
    why = f"{PAUSE_AFTER_LOSSES} losing trades in a row: paused until you switch it on again"
    await set_state(conn, account_id, PAUSED, why, now)
    await audit(
        conn,
        action="gold_sim.paused_after_losses",
        actor=ACTOR,
        occurred_at=now,
        entity_type="gold_sim_account",
        entity_id=account_id,
        payload={"reason": why, "losses": [str(x) for x in last]},
    )
    await _tell(
        conn,
        f"gold-sim:{account_id}:paused-after-losses:{now:%Y-%m-%dT%H:%M:%S}",
        f"SIMULATION: {PAUSE_AFTER_LOSSES} losing trades in a row, so the robot paused itself. "
        "No new trade opens; open ones keep their stop-loss. Switch automation ON on My Gold "
        "Auto-Trader when you want it to trade again.",
        now,
    )


def _hit(p: Position, price: Price) -> tuple[Decimal, str] | None:
    """The price and reason it closes at now, or None: a buy watches the bid, a sell the ask."""
    if p.side == "BUY":
        if price.bid <= p.stop_price:
            return price.bid, "STOP_LOSS"
        if p.take_profit_price is not None and price.bid >= p.take_profit_price:
            return price.bid, "TAKE_PROFIT"
        return None
    if price.ask >= p.stop_price:
        return price.ask, "STOP_LOSS"
    if p.take_profit_price is not None and price.ask <= p.take_profit_price:
        return price.ask, "TAKE_PROFIT"
    return None


def swap_per_ounce(terms: dict[str, Any], side: str, price: Decimal) -> Decimal | None:
    """HFM's overnight swap for one ounce held one night (negative: paid), from its own terms,
    in Decimal; None when the terms are not known or not money."""
    try:
        mode = int(terms["swap_mode"])
        raw = Decimal(str(terms["swap_long" if side == "BUY" else "swap_short"]))
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return None
    contract = Decimal(str(terms.get("contract_size") or 0))
    point = Decimal(str(terms.get("point") or 0))
    if mode == 0:
        return ZERO
    if mode == 1 and point > 0:  # points per lot: per ounce it is points × point, in price
        return raw * point
    if mode in (3, 4) and contract > 0:  # money per lot per night
        return raw / contract
    if mode in (5, 6):  # a yearly percentage of the price
        return price * raw / 100 / 360
    return None


def _triple(terms: dict[str, Any]) -> int | None:
    """HFM's triple-swap day as a Python weekday (Monday 0)."""
    day = terms.get("swap_rollover3days")
    try:
        return (int(day) + 6) % 7 if day is not None and 0 <= int(day) <= 6 else None
    except (TypeError, ValueError):
        return None


async def _swap(conn: AsyncConnection, p: Position, price: Price, now: datetime) -> None:
    """HFM's swap for each night it has been held, once a night."""
    per = swap_per_ounce(price.swap_terms, p.side, p.entry_price)
    if per is None:
        return
    held = venue_terms.nights(p.entry_at, now, _triple(price.swap_terms))
    booked = int(
        await conn.scalar(
            select(func.count())
            .select_from(gold_sim_ledger)
            .where(gold_sim_ledger.c.position_id == p.id, gold_sim_ledger.c.kind == "SWAP")
        )
        or 0
    )
    if held <= booked:
        return
    per_night = (per * p.ounces).quantize(Decimal("0.0001"))
    account_id = await conn.scalar(
        select(gold_sim_positions.c.account_id).where(gold_sim_positions.c.id == p.id)
    )
    for n in range(booked, held):  # one row a night, so each is booked once
        await conn.execute(
            pg_insert(gold_sim_ledger)
            .values(
                id=uuid7(),
                account_id=account_id,
                at=now,
                kind="SWAP",
                amount=per_night,
                position_id=p.id,
                ref=f"swap:{p.id}:{n}",
                note="The broker's overnight swap (simulated)",
            )
            .on_conflict_do_nothing(index_elements=[gold_sim_ledger.c.ref])
        )


async def running_accounts(conn: AsyncConnection, rule: str = GOLD_SIM) -> list[uuid.UUID]:
    return [
        r.id
        for r in await conn.execute(
            select(gold_sim_accounts.c.id).where(
                gold_sim_accounts.c.status == "RUNNING", gold_sim_accounts.c.rule == rule
            )
        )
    ]


async def active_accounts(conn: AsyncConnection, rule: str = GOLD_SIM) -> list[uuid.UUID]:
    """Running or paused: the one of this rule the owner is using (one at a time a rule)."""
    return [
        r.id
        for r in await conn.execute(
            select(gold_sim_accounts.c.id).where(
                gold_sim_accounts.c.status.in_(ACTIVE), gold_sim_accounts.c.rule == rule
            )
        )
    ]


async def rule_of(conn: AsyncConnection, account_id: uuid.UUID) -> str | None:
    rule: str | None = await conn.scalar(
        select(gold_sim_accounts.c.rule).where(gold_sim_accounts.c.id == account_id)
    )
    return rule


async def _lock(conn: AsyncConnection, account_id: uuid.UUID) -> None:
    await conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
        {"k": f"gold-sim:{account_id}"},
    )


async def watch(db: Database, now: datetime) -> list[str]:
    """Every second, for every open position of every simulated account: the swap due, then its
    stop or target; a stopped account's trades close at HFM's price (they were left open only
    when there was no price at the stop)."""
    done: list[str] = []
    async with db.transaction() as conn:
        price = await price_now(conn, now)
        if price is None:
            return done
        rows = list(
            await conn.execute(
                select(gold_sim_positions.c.account_id, gold_sim_accounts.c.status)
                .join(gold_sim_accounts, gold_sim_accounts.c.id == gold_sim_positions.c.account_id)
                .where(gold_sim_positions.c.status == OPEN)
                .distinct()
            )
        )
        for r in rows:
            await _lock(conn, r.account_id)
            for p in await positions(conn, r.account_id):
                await _swap(conn, p, price, now)  # a night held is paid even when it closes now
                hit = _hit(p, price)
                if hit is None and r.status == STOPPED:  # a paused one keeps its trades
                    hit = (price.bid if p.side == "BUY" else price.ask, "OWNER")
                if hit is not None and await close(conn, p, hit[0], hit[1], now) is not None:
                    done.append(f"{p.side}:{hit[1]}")
    return done


async def reading_now(conn: AsyncConnection, now: datetime) -> analysis.Reading:
    candles = {tf: await hfm_candles.candles(conn, tf, n) for tf, n in CANDLES.items()}
    return analysis.read(now, candles)


async def decide(db: Database, now: datetime) -> list[str]:
    """Once per new 1-minute candle and running account: the rule's exit, then BUY, SELL or
    WAIT within every limit, recorded."""
    out: list[str] = []
    async with db.transaction() as conn:
        reading = await reading_now(conn, now)
        if reading.bar is None:
            return out
        price = await price_now(conn, now)
        for account_id in await running_accounts(conn):
            await _lock(conn, account_id)
            status = await conn.scalar(
                select(gold_sim_accounts.c.status).where(gold_sim_accounts.c.id == account_id)
            )
            if status != "RUNNING":
                continue  # stopped meanwhile
            seen = await conn.scalar(
                select(gold_sim_decisions.c.id).where(
                    gold_sim_decisions.c.account_id == account_id,
                    gold_sim_decisions.c.bar == reading.bar,
                )
            )
            if seen is not None:
                continue  # decided on this candle already (a restart, a second worker)
            out.append(await _decide_one(conn, account_id, reading, price, now))
    return out


async def _decide_one(
    conn: AsyncConnection,
    account_id: uuid.UUID,
    reading: analysis.Reading,
    price: Price | None,
    now: datetime,
) -> str:
    s = await settings_of(conn, account_id)
    decision_id = uuid7()
    reasons = list(reading.reasons)
    action, ounces, opened = "WAIT", None, None

    async def record() -> None:
        await conn.execute(
            pg_insert(gold_sim_decisions)
            .values(
                id=decision_id,
                account_id=account_id,
                bar=reading.bar,
                at=now,
                decision=reading.decision,
                action=action,
                reasons=reasons,
                bid=price.bid if price else None,
                ask=price.ask if price else None,
                ounces=ounces,
                stop_distance=reading.stop_distance,
                position_id=opened,
            )
            .on_conflict_do_nothing(index_elements=["account_id", "bar"])
        )

    if s is None or price is None:
        reasons.append("no current price" if price is None else "no settings")
        await record()
        return f"{account_id}:WAIT"
    # The rule's exit: a position the hourly trend has turned against closes.
    h1 = reading.frames["1h"].trend
    for p in await positions(conn, account_id):
        against = (p.side == "BUY" and h1 == analysis.DOWN) or (
            p.side == "SELL" and h1 == analysis.UP
        )
        if against:
            exit_price = price.bid if p.side == "BUY" else price.ask
            if await close(conn, p, exit_price, "RULE", now) is not None:
                reasons.append(f"closed the {p.side}: the hourly trend turned {h1}")
    if reading.decision == analysis.WAIT:
        await record()
        return f"{account_id}:WAIT"
    side = reading.decision
    st = await state(conn, account_id, price, now)
    why = limits_hold(s, st, side) or await halted(conn)
    if why is None and reading.stop_distance is None:
        why = "no stop distance"
    if why is None:  # the AI's second opinion may only stop a trade (S68)
        vetoed = await second_opinion.veto(conn, side, now)
        why = vetoed.removeprefix("WAIT — ") if vetoed is not None else None
    sz: Size | None = None
    if why is None:
        assert reading.stop_distance is not None
        entry = price.ask if side == analysis.BUY else price.bid
        sz = size(s, st, reading.stop_distance, entry, price.leverage, costs(price.spread))
        why = sz.why_not or day_room(s, st, sz)
    if why is not None or sz is None:
        reasons.append(f"WAIT — {why}")
        action = "WAIT"
        await record()
        return f"{account_id}:WAIT"
    assert reading.stop_distance is not None
    plan = _plan(side, sz, reading.stop_distance, price, s)
    ounces = sz.ounces
    if s.permission == "ASK":
        action = "ASKED"
        reasons.append(
            f"ASKED you: {plan.text}; approve or reject it on My Gold Auto-Trader within 5 minutes"
        )
        await record()
        await _tell(
            conn,
            f"gold-sim:{decision_id}:asked",
            f"MARKET OPPORTUNITY (simulation, not sent to the broker): {plan.text}. Why: "
            f"{'; '.join(reading.reasons)}. Approve or reject it in the portal, on My Gold "
            "Auto-Trader, within 5 minutes.",
            now,
        )
        return f"{account_id}:ASKED"
    opened = uuid7()
    action = "OPENED"
    reasons.append(plan.text)
    await record()  # the decision first: its key is what stops a second opening
    await _open(conn, account_id, decision_id, opened, plan, sz, price, now)
    await _tell(
        conn,
        f"gold-sim:{opened}:opened",
        f"SIMULATION (not sent to the broker): {plan.text}. Why: {'; '.join(reading.reasons)}.",
        now,
        trade=True,
    )
    return f"{account_id}:{side}"


def limits_hold(s: Settings, st: State, side: str) -> str | None:
    """Why the owner's limits let no new trade open now (a WAIT, in their words), or None. The
    same checks before a trade opens by itself and when the owner approves one it asked about."""
    if side == analysis.SELL and not s.allow_sell:
        return "selling is off in your settings"
    if st.today <= -s.daily_loss:
        return f"today's loss ({-st.today:,.2f}) reached your daily limit of {s.daily_loss:,.2f}"
    if st.drawdown_pct >= s.max_drawdown_pct:
        return (
            f"the account is {st.drawdown_pct:.2f} % below its best ({st.peak:,.2f}): your "
            f"limit is {s.max_drawdown_pct.normalize():f} %"
        )
    if len(st.positions) >= s.max_positions:
        return f"{len(st.positions)} trade(s) open: your limit is {s.max_positions}"
    return None


@dataclass(frozen=True)
class Plan:
    side: str
    entry: Decimal
    stop: Decimal
    target: Decimal | None
    text: str


def _plan(
    side: str,
    sz: Size,
    stop_d: Decimal,
    price: Price,
    s: Settings,
    target_distance: Decimal | None = None,
) -> Plan:
    """The stop at the rule's distance; the target at ``take_profit_r`` times the whole risk of
    an ounce, costs included (S77: 1:2 in money, the owner's 2 USD for 4), or, for a rule that
    sets its own (``target_distance``, Robot A's 2 × the stop distance from the fill, as the lab
    measured it), at that distance."""
    entry = price.ask if side == analysis.BUY else price.bid
    sign = 1 if side == analysis.BUY else -1
    stop = entry - sign * stop_d
    if target_distance is not None:
        target: Decimal | None = (entry + sign * target_distance).quantize(CENT)
    else:
        target = (
            (entry + sign * sz.per_ounce * s.take_profit_r).quantize(CENT)
            if s.take_profit_r is not None
            else None
        )
    risk = (sz.ounces * sz.per_ounce).quantize(CENT)
    text_ = (
        f"{side} {sz.ounces.normalize():f} oz at {entry}: stop {stop}"
        + (f", target {target}" if target is not None else ", no fixed target")
        + f"; at most {risk} lost at the stop, costs included"
        + (
            f"; {(risk * s.take_profit_r).quantize(CENT)} at the target"
            if s.take_profit_r is not None
            else ""
        )
    )
    return Plan(side, entry, stop, target, text_)


def day_room(s: Settings, st: State, sz: Size) -> str | None:
    """Why this trade may not open: a full loss on it would take today past the daily limit
    (S77: the owner's 6 USD a day is a ceiling, never passed by one more trade), or None."""
    lost = max(-st.today, ZERO)
    risk = sz.ounces * sz.per_ounce
    if lost + risk > s.daily_loss:
        return (
            f"a full loss on this trade ({risk.quantize(CENT)}) would take today past your daily "
            f"limit of {s.daily_loss:,.2f} (lost so far {lost.quantize(CENT)})"
        )
    return None


async def _open(
    conn: AsyncConnection,
    account_id: uuid.UUID,
    decision_id: uuid.UUID,
    position_id: uuid.UUID,
    plan: Plan,
    sz: Size,
    price: Price,
    now: datetime,
) -> None:
    await conn.execute(
        gold_sim_positions.insert().values(
            id=position_id,
            account_id=account_id,
            decision_id=decision_id,
            side=plan.side,
            ounces=sz.ounces,
            entry_price=plan.entry,
            entry_at=now,
            stop_price=plan.stop,
            take_profit_price=plan.target,
            spread=price.spread,
            margin=sz.margin,
            status=OPEN,
        )
    )


async def _tell(
    conn: AsyncConnection,
    key: str,
    text_: str,
    now: datetime,
    *,
    telegram: bool = True,
    trade: bool = False,
) -> None:
    """One alert to the owner (the portal, and Telegram unless ``telegram`` is off), never twice
    for the same event. ``trade``: it only tells of a trade (T8, ``categories``)."""
    await notify_owners(
        conn,
        kind="gold_sim",
        payload=about_a_trade(text_) if trade else {"text": text_},
        now=now,
        dedup_key=key,
        telegram=telegram,
    )


ASK_VALID = timedelta(minutes=5)  # an asked trade is answered within this, or it lapses


async def answer(
    conn: AsyncConnection, decision_id: uuid.UUID, approve: bool, owner: uuid.UUID, now: datetime
) -> str:
    """The owner's answer to a trade the simulation asked about. Approved, it opens at HFM's
    price now, sized again within every limit; rejected or too late, nothing opens."""
    d = (
        await conn.execute(select(gold_sim_decisions).where(gold_sim_decisions.c.id == decision_id))
    ).first()
    if d is None or d.action != "ASKED":
        raise ValidationFailedError("there is no such trade waiting for your answer")
    await _lock(conn, d.account_id)
    done = await conn.scalar(
        select(gold_sim_answers.c.answer).where(gold_sim_answers.c.decision_id == decision_id)
    )
    if done is not None:
        raise ConflictError(f"already answered: {done.lower()}")
    if now - d.at > ASK_VALID:
        raise ConflictError(
            "too late: it was asked more than 5 minutes ago; the next one is asked again"
        )
    await conn.execute(
        gold_sim_answers.insert().values(
            decision_id=decision_id,
            answer="APPROVED" if approve else "REJECTED",
            answered_by=owner,
            answered_at=now,
        )
    )
    if not approve:
        return "rejected: nothing opens"
    status = await conn.scalar(
        select(gold_sim_accounts.c.status).where(gold_sim_accounts.c.id == d.account_id)
    )
    s = await settings_of(conn, d.account_id)
    price = await price_now(conn, now)
    if status != RUNNING or s is None or price is None or d.stop_distance is None:
        return "not opened: the simulation is not running, or there is no current price"
    st = await state(conn, d.account_id, price, now)
    held_back = limits_hold(s, st, d.decision) or await halted(conn)  # minutes have passed
    if held_back is not None:
        return f"not opened: {held_back}"
    entry = price.ask if d.decision == analysis.BUY else price.bid
    sz = size(s, st, d.stop_distance, entry, price.leverage, costs(price.spread))
    why = sz.why_not or day_room(s, st, sz)
    if why is not None:
        return f"not opened: {why}"
    # Robot A's TEST rule sets its own target: 2 × the stop distance from the fill (S102).
    own_target = 2 * d.stop_distance if await rule_of(conn, d.account_id) != GOLD_SIM else None
    plan = _plan(d.decision, sz, d.stop_distance, price, s, own_target)
    opened = uuid7()
    await _open(conn, d.account_id, decision_id, opened, plan, sz, price, now)
    await _tell(
        conn,
        f"gold-sim:{opened}:opened",
        f"SIMULATION (not sent to the broker): you approved {plan.text}.",
        now,
        trade=True,
    )
    return f"opened: {plan.text}"


async def close_all(conn: AsyncConnection, account_id: uuid.UUID, now: datetime, why: str) -> int:
    """The owner stops it: every open position closes at HFM's price now (if there is one)."""
    price = await price_now(conn, now)
    if price is None:
        return 0
    n = 0
    for p in await positions(conn, account_id):
        exit_price = price.bid if p.side == "BUY" else price.ask
        if await close(conn, p, exit_price, "OWNER", now) is not None:
            n += 1
    return n


async def resume(conn: AsyncConnection, account_id: uuid.UUID, now: datetime) -> None:
    """Run this simulation again; any other running or paused one stops (one at a time), and
    its trades close at HFM's price (now, or the next one)."""
    await conn.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended('gold-sim:accounts', 0))")
    )
    for other in await active_accounts(conn, await rule_of(conn, account_id) or GOLD_SIM):
        if other != account_id:
            await close_all(conn, other, now, "another simulation was resumed")
            await set_running(conn, other, False, "another simulation was resumed", now)
    await set_running(conn, account_id, True, "resumed by the owner", now)


async def automation(conn: AsyncConnection, account_id: uuid.UUID, on: bool, now: datetime) -> None:
    """The owner's Automation switch. OFF pauses it: no new trade opens, and the open ones keep
    their stop-loss and take-profit, watched every second. ON runs it again. Nothing else
    changes: the amount, the risk and every limit stay as the owner set them."""
    status = await conn.scalar(
        select(gold_sim_accounts.c.status).where(gold_sim_accounts.c.id == account_id)
    )
    if status is None:
        raise ValidationFailedError("there is no such simulation")
    if on:
        if status != RUNNING:
            await resume(conn, account_id, now)
        return
    if status == RUNNING:
        await set_state(conn, account_id, PAUSED, "automation switched off by the owner", now)
    elif status == STOPPED:
        raise ConflictError("it is stopped already: press START for a new one, or switch it on")


async def pending_ask(conn: AsyncConnection, account_id: uuid.UUID, now: datetime) -> Any | None:
    """The trade it asked about in the last 5 minutes that waits for the owner's answer."""
    answered = select(gold_sim_answers.c.decision_id)
    return (
        await conn.execute(
            select(gold_sim_decisions)
            .where(
                gold_sim_decisions.c.account_id == account_id,
                gold_sim_decisions.c.action == "ASKED",
                gold_sim_decisions.c.at >= now - ASK_VALID,
                gold_sim_decisions.c.id.notin_(answered),
            )
            .order_by(gold_sim_decisions.c.at.desc())
            .limit(1)
        )
    ).first()
