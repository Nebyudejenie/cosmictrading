"""Learning mode on the demo accounts (S124, the owner's choice of 2026-11-28, ADR-045).

The owner: "make the auto trader robots trade… start trade by themselves… find one logic, the
percentage of losing and winning and probability… learn… it is demo money". Their answers:

- **Every signal, by itself, on a demo:** on a demo account (SANDBOX, virtual money) each robot
  takes every valid signal of its own logic, with no approval, no 30 % line and no
  positive-expected-value gate. Its money limits and the risk checks still hold, and the broker
  holds every trade's stop-loss and take-profit. A real account never trades this way.
- **Stopped for the day:** three losing trades in a row, or the daily loss limit, stop a robot
  for the rest of the day (UTC) only; with the next day it trades again by itself.
- **One logic for its odds (this module):** each robot's chance of winning starts from its tested
  record (four years of HFM's gold) and moves to what its own demo trades show, one trade at a
  time: ``(W × record + won) / (W + trades)``, the record counting as ``W`` = 30 trades. Beside it
  the measured win and loss percentages with their 95 % range. LEARNING until 30 demo trades,
  then MEASURED; never called verified, and the rules themselves are never tuned on these
  results (a rule fitted to its own few trades only fools itself).
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.money import ZERO
from cosmic.db.schema_execution import orders, post_trade_reviews, trade_intents
from cosmic.notify.categories import about_a_trade
from cosmic.notify.outbox import notify_owners
from cosmic.trading import mandates
from cosmic.trading.accounts import Account
from cosmic.trading.hand_close import closed_by_owner

KINDS = frozenset({"SANDBOX"})  # demo accounts only: virtual money
UNSENT = frozenset({"CREATED", "VALIDATED", "AUTHORIZED"})  # orders that never left for the broker
WEIGHT = 30  # the tested record counts as this many trades
MEASURED_AT = 30  # demo trades before the card says MEASURED instead of LEARNING
TOLD_WITHIN = timedelta(hours=6)  # a closed trade is told once, while it is this recent
PCT = Decimal("0.1")


@dataclass(frozen=True)
class Record:
    """A robot's tested record: the chance its target comes first, and its break-even."""

    robot: str
    p_win: Decimal
    break_even: Decimal
    where: str


# Robot B: the 1-minute rule's model (lab Run 6): 26.9 % on 2026, 33.3 % needed.
M1 = Record("Robot B", Decimal("0.269"), Decimal("0.333"), "1-minute gold, 2022-11 to 2026-11")
# Robot A: the trend rule, both sides (lab Run 8): BUY 36.6 % of 372, SELL 31.2 % of 224.
TREND = Record("Robot A", Decimal("0.346"), Decimal("0.333"), "15-minute gold, 2022-11 to 2026-11")
# GC-3: Robot B's Gold's Clock (lab Run 14, trial 40, its BUY side): 51.15 % of 5,767 trades won;
# a win made 0.3025 R and a loss cost 0.2951 R on average, so 49.4 % breaks even. No evidence.
CLOCK = Record(
    "Robot B", Decimal("0.512"), Decimal("0.494"), "hourly gold, 2004-05 to 2026-08, no evidence"
)
# S151c: Robots C and D trade Robot A's rule, so they carry its record under their own names
# (each closed-trade line names its robot).
RECORDS = {
    mandates.GOLD_M1: M1,
    mandates.GOLD_TREND_BUY: TREND,
    mandates.GOLD_TREND_C: replace(TREND, robot="Robot C"),
    mandates.GOLD_TREND_D: replace(TREND, robot="Robot D"),
    mandates.GOLD_CLOCK: CLOCK,
}


def on(account: Account) -> bool:
    """Learning mode applies to this account: a demo, never a real one."""
    return account.kind in KINDS


def wilson(won: int, n: int, z: float = 1.96) -> tuple[Decimal, Decimal]:
    """The 95 % range of a win rate measured on ``n`` trades."""
    if n <= 0:
        return ZERO, Decimal(1)
    p = won / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return (
        Decimal(str(round(max(centre - half, 0.0), 4))),
        Decimal(str(round(min(centre + half, 1.0), 4))),
    )


def learned(record: Decimal, won: int, trades: int) -> Decimal:
    """The robot's chance of winning: its record, moved by its own demo trades."""
    value = (WEIGHT * record + won) / (WEIGHT + trades)
    return value.quantize(Decimal("0.0001"), ROUND_HALF_UP)


def pct(x: Decimal) -> str:
    return f"{(x * 100).quantize(PCT, ROUND_HALF_UP)} %"


@dataclass(frozen=True)
class Card:
    """A robot's learning card: its demo trades since learning mode began."""

    record: Record
    trades: int
    won: int
    lost: int
    net: Decimal
    # S127: its learning orders at the broker: sent, filled, and not filled (expired: the price
    # moved past the entry's allowance before the order arrived; rejected: refused there).
    sent: int = 0
    filled: int = 0
    expired: int = 0
    rejected: int = 0
    # S138 (the owner's decision of 2026-12-06: Robot A's learning run counted in R): its trades'
    # results in R, each its net over what it would lose at its stop; None when one is unknown
    r_net: Decimal | None = None

    @property
    def in_r(self) -> str:
        return f" ({self.r_net:+.2f} R)" if self.r_net is not None and self.trades else ""

    @property
    def even(self) -> int:
        return self.trades - self.won - self.lost

    @property
    def win_rate(self) -> Decimal | None:
        return Decimal(self.won) / self.trades if self.trades else None

    @property
    def loss_rate(self) -> Decimal | None:
        return Decimal(self.lost) / self.trades if self.trades else None

    @property
    def chance(self) -> Decimal:
        return learned(self.record.p_win, self.won, self.trades)

    @property
    def range(self) -> tuple[Decimal, Decimal] | None:
        return wilson(self.won, self.trades) if self.trades else None

    @property
    def label(self) -> str:
        if self.trades >= MEASURED_AT:
            return f"MEASURED · DEMO · {self.trades} trades"
        return f"LEARNING · DEMO · {self.trades} of {MEASURED_AT} trades"

    def line(self) -> str:
        """One sentence, for the owner's messages and the page."""
        start = f"tested record {pct(self.record.p_win)} ({self.record.where})"
        orders_line = (
            f"; orders sent {self.sent}: filled {self.filled}, not filled {self.expired}"
            + (f", refused {self.rejected}" if self.rejected else "")
            if self.sent
            else ""
        )
        if not self.trades:
            return (
                f"{self.record.robot}: no demo trade closed yet; chance of winning "
                f"{pct(self.chance)}, its {start}; break-even {pct(self.record.break_even)}"
                f"{orders_line}"
            )
        low, high = self.range or (ZERO, Decimal(1))
        assert self.win_rate is not None and self.loss_rate is not None
        return (
            f"{self.record.robot}: {self.trades} demo trade(s): won {self.won} "
            f"({pct(self.win_rate)}), lost {self.lost} ({pct(self.loss_rate)}), net "
            f"{self.net:+,.2f} USD{self.in_r}; its win rate is between {pct(low)} and "
            f"{pct(high)} (95 %); chance of winning now {pct(self.chance)}, learned from its "
            f"{start}; break-even {pct(self.record.break_even)}{orders_line} [{self.label}]"
        )


def closed_message(card: Card, code: str | None, net: Decimal, r: Decimal | None = None) -> str:
    """A closed learning trade told to the owner with the card after it (S136: short lines, the
    owner's Telegram; the page keeps ``line``)."""
    word = "WON" if net > 0 else "LOST" if net < 0 else "EVEN"
    mark = "✅" if net > 0 else "❌" if net < 0 else "➖"
    rates = f" ({pct(card.win_rate)})" if card.win_rate is not None else ""
    lost = f" ({pct(card.loss_rate)})" if card.loss_rate is not None else ""
    orders_line = (
        f"\nOrders sent {card.sent}: filled {card.filled}, not filled {card.expired}"
        + (f", refused {card.rejected}" if card.rejected else "")
        if card.sent
        else ""
    )
    return (
        f"{mark} {card.record.robot} · trade {code or ''} closed: {word} {net:+,.2f} USD"
        f"{f' ({r:+.2f} R)' if r is not None else ''} (learning mode, demo)\n"
        f"Its record: {card.trades} trade(s) · won {card.won}{rates} · lost {card.lost}{lost} · "
        f"net {card.net:+,.2f} USD{card.in_r}\n"
        f"Chance of a win now {pct(card.chance)} (tested {pct(card.record.p_win)}; break-even "
        f"{pct(card.record.break_even)}) · {card.label}{orders_line}"
    )


def result_in_r(net: Decimal, qty: object, entry: object, plan: object) -> Decimal | None:
    """A trade's result in R: its net over what it would lose at its stop (``qty`` x the stop's
    distance from its entry); None when that is unknown."""
    stop = (
        ((plan or {}).get("stop_loss") or {}).get("stop_price") if isinstance(plan, dict) else None
    )
    if qty is None or entry is None or stop is None:
        return None
    risk = Decimal(str(qty)) * abs(Decimal(str(entry)) - Decimal(str(stop)))
    return (net / risk).quantize(Decimal("0.01"), ROUND_HALF_UP) if risk > 0 else None


def entry_fills() -> Any:
    """Each intent's entry as filled (S139b, Qodo's review of S137+S138): the ounces filled and
    their average price, so a trade's R is of what was really at risk; a trade without a fill
    recorded keeps its plan's."""
    qty = func.sum(orders.c.filled_qty)
    return (
        select(
            orders.c.intent_id,
            qty.label("qty"),
            (func.sum(orders.c.filled_qty * orders.c.avg_fill_price) / qty).label("price"),
        )
        .where(
            orders.c.purpose == "ENTRY",
            orders.c.filled_qty > 0,
            orders.c.avg_fill_price.is_not(None),
        )
        .group_by(orders.c.intent_id)
        .subquery("entry_fills")
    )


async def _closed(
    conn: AsyncConnection, m: mandates.Mandate
) -> list[tuple[object, Decimal, datetime, str | None, Decimal | None]]:
    """This robot's closed learning trades (each opened in learning mode says so on its
    intent): (review, net, when, trade code, its result in R). Not one the owner closed by hand in
    MT5 (S141c): the robot did not choose that exit, so it is no part of its record, its chance
    of a win or its card; its money still counts in its limits (``controls``)."""
    filled = entry_fills()
    rows = await conn.execute(
        select(
            post_trade_reviews.c.id,
            post_trade_reviews.c.realized_pnl,
            post_trade_reviews.c.created_at,
            trade_intents.c.trade_code,
            func.coalesce(filled.c.qty, trade_intents.c.quantity).label("quantity"),
            func.coalesce(filled.c.price, trade_intents.c.limit_price).label("limit_price"),
            trade_intents.c.management_plan,
        )
        .select_from(post_trade_reviews)
        .join(trade_intents, trade_intents.c.id == post_trade_reviews.c.intent_id)
        .outerjoin(filled, filled.c.intent_id == trade_intents.c.id)
        .where(
            trade_intents.c.account_id == m.account_id,
            trade_intents.c.details["mandate_id"].astext == str(m.id),
            trade_intents.c.details["learning"].astext == "true",
            post_trade_reviews.c.realized_pnl.is_not(None),
            ~closed_by_owner(trade_intents.c.id),
        )
        .order_by(post_trade_reviews.c.created_at)
    )
    out = []
    for r in rows:
        net = Decimal(str(r.realized_pnl))
        out.append(
            (
                r.id,
                net,
                r.created_at,
                r.trade_code,
                result_in_r(net, r.quantity, r.limit_price, r.management_plan),
            )
        )
    return out


def _card(record: Record, nets: list[Decimal], rs: list[Decimal | None] | None = None) -> Card:
    known = [x for x in rs or [] if x is not None]
    return Card(
        record,
        len(nets),
        sum(1 for n in nets if n > 0),
        sum(1 for n in nets if n < 0),
        sum(nets, ZERO),
        r_net=sum(known, ZERO) if rs is not None and len(known) == len(nets) else None,
    )


async def _entries(conn: AsyncConnection, m: mandates.Mandate) -> Counter[str]:
    """Its learning entries at the broker, by the order's status (S127): what was sent, and what
    came of it. Not filled is never counted as a trade, won or lost."""
    rows = await conn.execute(
        select(orders.c.status, func.count())
        .select_from(orders)
        .join(trade_intents, trade_intents.c.id == orders.c.intent_id)
        .where(
            orders.c.purpose == "ENTRY",
            trade_intents.c.account_id == m.account_id,
            trade_intents.c.details["mandate_id"].astext == str(m.id),
            trade_intents.c.details["learning"].astext == "true",
        )
        .group_by(orders.c.status)
    )
    return Counter({r[0]: int(r[1]) for r in rows})


async def card(conn: AsyncConnection, m: mandates.Mandate) -> Card | None:
    """The robot's learning card, or None for a rule learning mode does not cover."""
    record = RECORDS.get(m.strategy_key or "")
    if record is None:
        return None
    closed = await _closed(conn, m)
    base = _card(record, [c[1] for c in closed], [c[4] for c in closed])
    entries = await _entries(conn, m)
    sent = sum(n for status, n in entries.items() if status not in UNSENT)
    return replace(
        base,
        sent=sent,
        filled=entries["FILLED"] + entries["PARTIALLY_FILLED"],
        expired=entries["EXPIRED"],
        rejected=entries["REJECTED"],
    )


async def tell_closed(conn: AsyncConnection, m: mandates.Mandate, now: datetime) -> int:
    """Each closed demo trade, told once to the owner with the robot's card after it."""
    record = RECORDS.get(m.strategy_key or "")
    if record is None:
        return 0
    closed = await _closed(conn, m)
    told = 0
    for i, (review, net, at, code, r) in enumerate(closed):
        if now - at > TOLD_WITHIN:
            continue
        after = _card(record, [c[1] for c in closed[: i + 1]], [c[4] for c in closed[: i + 1]])
        told += await notify_owners(
            conn,
            kind="gold_sim",
            payload=about_a_trade(closed_message(after, code, net, r)),
            now=now,
            dedup_key=f"learning:{review}",
        )
    return told
