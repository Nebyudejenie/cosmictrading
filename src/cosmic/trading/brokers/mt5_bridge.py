"""HFM through a MetaTrader 5 bridge (ADR-028): the worker's adapter and shared names.

The bridge program (``bridge/cosmic_mt5_bridge.py``) runs on Windows next to the MT5 terminal
and syncs with the portal; this adapter never touches the network. It:
- turns order operations into bridge commands (``bridge_commands``) and waits for their result.
  A read that times out is "venue unavailable"; a send or cancel that times out is "outcome
  unknown" (BrokerAmbiguousError), so the order is reconciled and never resent;
- answers questions about orders, fills and balances from the bridge's latest report
  (``bridge_state``), which must be fresh and from a demo account;
- shows the hedging CFD account as fully paid spot: USD cash = balance − Σ open (volume × contract
  × open price), holdings = Σ open volume × contract per symbol, fees = −(commission + fee +
  swap) of each deal. A buy therefore needs its full notional in cash (effective leverage ≤ 1).

MT5 times are the broker's server time; the bridge reports the offset to UTC.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import desc, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core import exness_only
from cosmic.core.clock import Clock
from cosmic.core.ids import uuid7
from cosmic.core.logs import get_logger
from cosmic.core.money import ZERO, canonical_str
from cosmic.db.engine import Database
from cosmic.db.schema import audit_events
from cosmic.db.schema_execution import orders as orders_t
from cosmic.db.schema_execution import trade_intents
from cosmic.db.schema_trading import (
    accounts,
    bridge_commands,
    bridge_fast,
    bridge_state,
    broker_contract_runs,
)
from cosmic.trading.brokers.base import (
    AdapterCapabilities,
    BrokerAmbiguousError,
    BrokerOrderNotFoundError,
    BrokerUnavailableError,
    SubmitRequest,
    SubmitResult,
    VenueBalance,
    VenueFill,
    VenueOrder,
    VenueOrderStatus,
)

ADAPTER = "hfm_mt5_demo"
VENUE = "HFM"
log = get_logger(__name__)
BRIDGE = "hfm-demo"
BRIDGE_2 = "hfm-demo-2"
ADAPTER_2 = "hfm_mt5_demo_2"


@dataclass(frozen=True)
class HfmBridge:
    """One MT5 terminal on its own HFM demo account, with its bridge (S74, ADR-028 addendum).
    The primary bridge's prices, candles and terminal status are HFM's market data; every other
    bridge only trades its own account (the owner's daily robot, 2026-11-10)."""

    name: str  # bridge_state / bridge_commands key, and what the bridge reports as "bridge"
    adapter: str  # accounts.broker_adapter of the HFM demo account it trades
    primary: bool  # HFM's own market data (prices, candles, status): one bridge only
    # S119: the broker whose demo it trades, and the source its own prices are stored under
    # (None: the primary's prices serve it, as for HFM's second demo).
    venue: str = "HFM"
    quote_source: str | None = None
    status_source: str | None = None
    # S151a (a review): whether its reports write its venue's shared prices, symbol rules and
    # status, which every robot on that venue reads (R10). Terminals 4 and 5 never do: Robots C and
    # D read Exness's market from terminals 1 to 3, and Robots A and B's data never changes by them.
    feeds_venue: bool = True


# The owner's Exness demo on terminal 3 (S119, ADR-042): a second bridge program on the real
# account's terminal, bound in its own config.json to that one demo account (bridge 15). It
# reports and trades only while the demo is signed in there; the real account's own bridge
# (``BRIDGE_REAL``) stays read-only and is never in this table.
BRIDGE_EXNESS = "exness-demo"
ADAPTER_EXNESS = "exness_mt5_demo"
VENUE_EXNESS = "EXNESS"
QUOTE_SOURCE_EXNESS = "exness_mt5_bridge"
STATUS_SOURCE_EXNESS = "exness_mt5_status"

# Robot A's own Exness demo on terminal 2 (S125, the owner's choice of 2026-11-28, ADR-046):
# terminal 2's bridge, bound in its own config.json to that one demo (bridge 17), with terminal
# 2's own token. Exness's gold prices, as the owner's demo reports them. Terminal 2's HFM demo
# bridge (``BRIDGE_2``) is kept for the account opened on it before (the same token, until the
# terminal's bridge is set up for the Exness demo).
BRIDGE_EXNESS_2 = "exness-demo-2"
ADAPTER_EXNESS_2 = "exness_mt5_demo_2"
# Robot B's own Exness demo on terminal 1 (S125, the same directive): terminal 1's bridge, bound
# to that demo, with terminal 1's own token.
BRIDGE_EXNESS_1 = "exness-demo-1"
ADAPTER_EXNESS_1 = "exness_mt5_demo_1"
# Robots C and D (S151a, the owner's request of 2026-12-22, ADR-061): each on its own new Exness
# demo, on its own new terminal (4 for Robot C, 5 for Robot D), its bridge bound to that one demo,
# with its own token. Dormant until those terminals are set up and C's and D's own setups run.
# They never feed Exness's market (``feeds_venue``): its prices, rules, status and candles keep
# coming from terminals 1 to 3 (``MARKET_BRIDGES``).
BRIDGE_EXNESS_4 = "exness-demo-4"
ADAPTER_EXNESS_4 = "exness_mt5_demo_4"
BRIDGE_EXNESS_5 = "exness-demo-5"
ADAPTER_EXNESS_5 = "exness_mt5_demo_5"

BRIDGES: dict[str, HfmBridge] = {
    BRIDGE: HfmBridge(BRIDGE, ADAPTER, True),
    BRIDGE_2: HfmBridge(BRIDGE_2, ADAPTER_2, False),
    BRIDGE_EXNESS: HfmBridge(
        BRIDGE_EXNESS,
        ADAPTER_EXNESS,
        False,
        VENUE_EXNESS,
        QUOTE_SOURCE_EXNESS,
        STATUS_SOURCE_EXNESS,
    ),
    BRIDGE_EXNESS_1: HfmBridge(
        BRIDGE_EXNESS_1,
        ADAPTER_EXNESS_1,
        False,
        VENUE_EXNESS,
        QUOTE_SOURCE_EXNESS,
        STATUS_SOURCE_EXNESS,
    ),
    BRIDGE_EXNESS_2: HfmBridge(
        BRIDGE_EXNESS_2,
        ADAPTER_EXNESS_2,
        False,
        VENUE_EXNESS,
        QUOTE_SOURCE_EXNESS,
        STATUS_SOURCE_EXNESS,
    ),
    BRIDGE_EXNESS_4: HfmBridge(
        BRIDGE_EXNESS_4,
        ADAPTER_EXNESS_4,
        False,
        VENUE_EXNESS,
        QUOTE_SOURCE_EXNESS,
        STATUS_SOURCE_EXNESS,
        feeds_venue=False,
    ),
    BRIDGE_EXNESS_5: HfmBridge(
        BRIDGE_EXNESS_5,
        ADAPTER_EXNESS_5,
        False,
        VENUE_EXNESS,
        QUOTE_SOURCE_EXNESS,
        STATUS_SOURCE_EXNESS,
        feeds_venue=False,
    ),
}
# The bridges bound to one Exness demo each: the owner's (terminal 3), Robot B's (terminal 1),
# Robot A's (terminal 2), and Robot C's and Robot D's (terminals 4 and 5, S151a).
EXNESS_DEMOS = frozenset(
    {BRIDGE_EXNESS, BRIDGE_EXNESS_1, BRIDGE_EXNESS_2, BRIDGE_EXNESS_4, BRIDGE_EXNESS_5}
)
# S151a (a review): Robot C's and Robot D's demos are opened only by their own robot's setup
# (S151d), never by hand from the Operations page.
ROBOT_OPENED = frozenset({ADAPTER_EXNESS_4, ADAPTER_EXNESS_5})
# S130: the HFM demo bridge each robot's terminal ran before the move (ADR-046). The alarms that
# old bridge raised (an account not its HFM demo, or none) describe a program that no longer runs
# there once the terminal's bound bridge reports its own Exness demo and the old one is silent.
PREDECESSOR = {BRIDGE_EXNESS_1: BRIDGE, BRIDGE_EXNESS_2: BRIDGE_2}
PREDECESSOR_SILENT = timedelta(minutes=2)
# S125 (ADR-046): Exness's gold candles come from one of these at a time, the first that reports
# (each reports only while its own demo is signed in): the robots' terminals first, the owner's
# demo on terminal 3 last. HFM's came from its primary bridge alone.
MARKET_BRIDGES = (BRIDGE_EXNESS_1, BRIDGE_EXNESS_2, BRIDGE_EXNESS)
MARKET_FRESH = timedelta(seconds=15)


async def feeds_market(conn: AsyncConnection, name: str, now: datetime) -> bool:
    """Whether this bridge's prices make the market data's candles now (``hfm_candles.FEED``):
    HFM's primary bridge while the market data is HFM's; while it is Exness's, the first bridge
    of ``MARKET_BRIDGES`` that has reported within ``MARKET_FRESH``. One feed at a time."""
    from cosmic.market import hfm_candles

    spec = BRIDGES.get(name)
    if spec is None or spec.venue.upper() != hfm_candles.FEED.broker.upper():
        return False
    if spec.primary:
        return True
    if name not in MARKET_BRIDGES:
        return False
    for other in MARKET_BRIDGES:
        if other == name:
            return True
        at = await conn.scalar(
            select(bridge_state.c.received_at).where(bridge_state.c.bridge == other)
        )
        if at is not None and now - at <= MARKET_FRESH:
            return False
    return False


def market_bridges() -> tuple[str, ...]:
    """The bridges whose prices are the market data: HFM's primary while it is HFM's."""
    from cosmic.market import hfm_candles

    if hfm_candles.FEED.broker.upper() == VENUE:
        return (BRIDGE,)
    return MARKET_BRIDGES


async def market_bridge(conn: AsyncConnection, now: datetime) -> str:
    """The bridge whose price is gold's market price now: the first of ``market_bridges`` that
    has reported within ``MARKET_FRESH`` (the first when none has)."""
    names = market_bridges()
    for name in names:
        at = await conn.scalar(
            select(bridge_state.c.received_at).where(bridge_state.c.bridge == name)
        )
        if at is not None and now - at <= MARKET_FRESH:
            return name
    return names[0]


def market_symbol(bridge: HfmBridge) -> str:
    """The market data's gold as this bridge's broker lists it (Exness's Pro demo: XAUUSD)."""
    from cosmic.market import hfm_candles

    return symbols_of(bridge).get(hfm_candles.FEED.instrument, hfm_candles.FEED.symbol)


BY_ADAPTER: dict[str, HfmBridge] = {b.adapter: b for b in BRIDGES.values()}
ADAPTERS = frozenset(BY_ADAPTER)  # every HFM demo adapter

# The third terminal (S83): a REAL account, read-only. It is not in BRIDGES: it has no adapter, so
# no order can ever be routed to it; it only reports the account and answers sign-in commands.
BRIDGE_REAL = "hfm-real"


@dataclass(frozen=True)
class Slot:
    """One MT5 terminal on the bridge computer, as Broker Connections sees it (S83)."""

    name: str
    kind: str  # "DEMO": trades its demo account through ``adapter``; "REAL": read-only
    adapter: str | None
    label: str
    # S119: the brokers whose accounts it takes (the real account's terminal: HFM or Exness;
    # the Exness demo bridge: Exness only; the HFM demos: HFM only)
    brokers: frozenset[str] = frozenset({"HFM"})


SLOTS: dict[str, Slot] = {
    # S125: terminal 1 holds Robot B's own Exness demo now, not an HFM one.
    BRIDGE_EXNESS_1: Slot(
        BRIDGE_EXNESS_1,
        "DEMO",
        ADAPTER_EXNESS_1,
        "Terminal 1 · Exness demo (Robot B)",
        frozenset({"EXNESS"}),
    ),
    # S125: terminal 2 holds Robot A's own Exness demo now, not an HFM one.
    BRIDGE_EXNESS_2: Slot(
        BRIDGE_EXNESS_2,
        "DEMO",
        ADAPTER_EXNESS_2,
        "Terminal 2 · Exness demo (Robot A)",
        frozenset({"EXNESS"}),
    ),
    BRIDGE_REAL: Slot(
        BRIDGE_REAL, "REAL", None, "Terminal 3 · real · read-only", frozenset({"HFM", "EXNESS"})
    ),
    # S151a: terminals 4 and 5, Robot C's and Robot D's own Exness demos (dormant until set up).
    BRIDGE_EXNESS_4: Slot(
        BRIDGE_EXNESS_4,
        "DEMO",
        ADAPTER_EXNESS_4,
        "Terminal 4 · Exness demo (Robot C)",
        frozenset({"EXNESS"}),
    ),
    BRIDGE_EXNESS_5: Slot(
        BRIDGE_EXNESS_5,
        "DEMO",
        ADAPTER_EXNESS_5,
        "Terminal 5 · Exness demo (Robot D)",
        frozenset({"EXNESS"}),
    ),
    # The HFM demos the robots had before S125, on the same terminals: kept for the connections
    # saved on them. A terminal set up for its Exness demo no longer reports them.
    BRIDGE: Slot(BRIDGE, "DEMO", ADAPTER, "Terminal 1 · demo (before the move to Exness)"),
    BRIDGE_2: Slot(BRIDGE_2, "DEMO", ADAPTER_2, "Terminal 2 · demo (before the move)"),
    BRIDGE_EXNESS: Slot(
        BRIDGE_EXNESS,
        "DEMO",
        ADAPTER_EXNESS,
        "Terminal 3 · Exness demo (tests the portal)",
        frozenset({"EXNESS"}),
    ),
}


def shown(name: str) -> bool:
    """S139 (Exness only): an HFM demo's bridge is shown, and asked for anything, only while
    HFM's dormant code is on (``exness_only.HFM``)."""
    spec = BRIDGES.get(name)
    return spec is None or spec.venue != VENUE or exness_only.hfm()


def served() -> list[HfmBridge]:
    """The bridges the worker serves (S139: HFM's demos only while HFM's code is on)."""
    return [b for b in BRIDGES.values() if shown(b.name)]


def label(name: str) -> str:
    """A bridge as the owner knows it: its terminal (``SLOTS``), else its name."""
    slot = SLOTS.get(name)
    return slot.label if slot is not None else f"Bridge {name}"


# Commands about the account itself (S83, bridge version 7): sign in, or say who is signed in.
# They go to a terminal whatever account it holds; trading commands only to the opened demo.
CONNECTION_COMMANDS = frozenset({"LOGIN", "VERIFY"})


def account_fingerprint(login: int, server: str) -> str:
    """What the bridge reports instead of the account number: the first 16 hex characters of
    SHA-256 of ``login@server``, exactly as MT5 names the server (bridge ``snapshot``)."""
    return hashlib.sha256(f"{login}@{server}".encode()).hexdigest()[:16]


QUOTE_SOURCE = "hfm_mt5_bridge"
STATUS_SOURCE = "hfm_mt5_status"
QUOTE = "USD"

# Values exported by MetaTrader5 5.0.6231 (docs/integrations/hfm-mt5-demo.md).
DEAL_ENTRY_IN, DEAL_ENTRY_OUT = 0, 1
POSITION_SELL = 1  # MT5 position type of a short
DEAL_REASON_SL = 4
DEAL_REASON_TP = 5  # HFM closed the position at its take-profit (bridge version 7 sends it)
DEAL_TRADES = (0, 1)  # BUY and SELL deals; the others are deposits, credits and the like
DEAL_TYPE_BUY = 0  # a deal that buys: the opening deal of a long position
# MT5's magic number of a trade made by hand (desktop, phone or web): the owner's own, never the
# system's, whose orders always carry one (S59, the owner's choice of 2026-11-04).
HAND = 0
# MT5 deal reasons of a deal made by a person: the desktop terminal, the phone, the web (S71).
# A stop-loss (4) or take-profit (5) is HFM's own, even when it carries magic 0.
MANUAL_REASONS = frozenset({0, 1, 2})
ORDER_STATE_CANCELED, ORDER_STATE_FILLED, ORDER_STATE_REJECTED, ORDER_STATE_EXPIRED = 2, 4, 5, 6

STALE_AFTER = timedelta(seconds=15)
# A report up to this late may be a slow one, not an outage: a read waits a little for the next
# (on the server, 18 of 2,016 checks in the week to 2026-11-04 found it 15-17 s old).
SLOW = timedelta(seconds=30)
SLOW_WAIT = 10.0  # seconds
COMMAND_TTL = timedelta(seconds=20)
WAIT = timedelta(seconds=25)
ATTACHED_SL_VERSION = 2  # the first bridge that sends the stop-loss with the entry
RATES_VERSION = 4  # the first bridge that sends HFM's candles
SHORTS_VERSION = 5  # the first bridge that opens a short and closes it with a buy
HISTORY_VERSION = 6  # the first bridge that reads HFM's older candles (RATES "before")
# 7 (S83): signs in to the account the portal names (LOGIN), says who is signed in (VERIFY),
# checks the expected account before every order, and sends the take-profit with the entry.
LOGIN_VERSION = 7
FAST_VERSION = 8  # the first bridge with the fast lane and an order's time limit (S87)
SEQ_GIVE_UP = timedelta(seconds=60)  # see ``reflects``
SHOWN_WAIT = timedelta(seconds=10)  # see ``HfmBridgeAdapter._shown``
ATTACHED_TP_VERSION = 7
# The first bridge that leaves an entry at the broker until the price rises (BUY) or falls (SELL)
# to its level (S123). An older one would take it as a limit and fill it at once: never sent.
STOP_ENTRY_VERSION = 17
# Why the bridge cannot be traded through (shared with the reconciliation's advice).
MONEY_NOT_HANDLED = "the account's money is in"
OTHER_ACCOUNT = "the bridge reports a different account than the one opened here"
# S141a: the account without its currency: MT5 signed in again by itself and is still loading it
NOT_LOADED = "MT5 is reconnecting and has not loaded the account yet"
# Runs that are not the broker contract: the HFM trade check (S56) proves HFM's behaviour on a
# demo before an account is opened, but it is not the contract that lets one be opened.
NOT_CONTRACT = "hfm-mt5-trade-%"


async def opening_login(conn: AsyncConnection, account_id: object) -> str | None:
    """The fingerprint of the MT5 login an account was opened on, as the audit record of its
    opening holds it (``account.created``, written in the same transaction as the account): the
    account's own binding, never inferred (S139b, Qodo's review of PR #4). None when no single
    such record holds one."""
    rows = (
        await conn.execute(
            select(audit_events.c.payload)
            .where(
                audit_events.c.action == "account.created",
                audit_events.c.entity_type == "account",
                audit_events.c.entity_id == str(account_id),
            )
            .limit(2)
        )
    ).all()
    if len(rows) != 1:
        return None
    found = (rows[0].payload or {}).get("key_fingerprint")
    return str(found) if found else None


async def opened_on(conn: AsyncConnection, adapter: str = ADAPTER) -> str | None:
    """The fingerprint of the MT5 account the open HFM account of ``adapter`` was opened on: the
    login its opening recorded (``opening_login``); for an account opened without one, the
    passed broker contract that let it open. None while no such account is open, or when that is
    unrecorded."""
    row = (
        await conn.execute(
            select(accounts.c.id, accounts.c.created_at).where(
                accounts.c.broker_adapter == adapter,
                accounts.c.kind == "SANDBOX",
                accounts.c.status == "ACTIVE",
            )
        )
    ).first()
    if row is None:
        return None
    own = await opening_login(conn, row.id)
    if own is not None:
        return own
    created = row.created_at
    fp: str | None = await conn.scalar(
        select(broker_contract_runs.c.key_fingerprint)
        .where(
            broker_contract_runs.c.adapter == adapter,
            broker_contract_runs.c.status == "PASSED",
            broker_contract_runs.c.code_version.not_like(NOT_CONTRACT),
            broker_contract_runs.c.finished_at <= created + timedelta(minutes=5),
        )
        .order_by(desc(broker_contract_runs.c.finished_at))
        .limit(1)
    )
    return fp


def report_problem(
    snap: Mapping[str, Any], received_at: datetime, now: datetime, expected: str | None
) -> str | None:
    """Why the bridge's report cannot be traded through, in words; None when it can. The one
    rule for the adapter, and for whatever offers a trade on it. ``expected``: ``opened_on``."""
    age = now - received_at
    if age > STALE_AFTER:
        return f"the bridge last reported {int(age.total_seconds())} s ago"
    return account_problem(snap, expected)


def account_problem(snap: Mapping[str, Any], expected: str | None) -> str | None:
    """Why the bridge's report is not of the account opened here, whatever its age, in words;
    None when it is: ``report_problem`` without its age (S140, Qodo's second review of PR #6:
    the owner's morning report shows a terminal's figures only when they are its robot's)."""
    account = snap.get("account") or {}
    if account.get("trade_mode") != "DEMO":
        return "the MT5 terminal is not on a demo account"
    money = account.get("currency")
    # Fail closed (S56 review): MT5 logged into another account would trade it, and its deals
    # would be read as this account's.
    other = expected is not None and account.get("fingerprint") != expected
    if not money and expected is None:
        # no login on record to recognise it by (Qodo's review of PR #9): never "reconnecting",
        # as ``bridge_sync.reconnecting`` does not excuse it either; said as before S141a
        return (
            f"{MONEY_NOT_HANDLED} an unknown currency; only {QUOTE} accounts are handled here yet"
        )
    if not money:
        return OTHER_ACCOUNT if other else NOT_LOADED
    if money != QUOTE:
        # Fail closed (S55): a Cent account keeps its money in US cents, which would be read as
        # dollars; nothing is sent or reconciled until that is handled.
        return f"{MONEY_NOT_HANDLED} {money}; only {QUOTE} accounts are handled here yet"
    return OTHER_ACCOUNT if other else None


def reflects(snap: Mapping[str, Any], cmd: Any, received_at: datetime) -> bool:
    """Whether this report was read from MT5 after the command had finished there, so that it
    shows what the command did. Bridge 8 numbers both (S87: with the fast lane a result no
    longer arrives with its report): the report must have reached the command's number. A
    number the reports never reach (the bridge computer's clock set back across a restart) is
    given up after ``SEQ_GIVE_UP``. Before bridge 8: the report arrived no earlier than the
    result, as they always travelled together."""
    seq = (cmd.result or {}).get("seq")
    done = snap.get("commands_done")
    if isinstance(seq, list) and isinstance(done, list) and len(seq) == len(done) == 2:
        if (int(done[0]), int(done[1])) >= (int(seq[0]), int(seq[1])):
            return True
        return cmd.finished_at is not None and received_at - cmd.finished_at > SEQ_GIVE_UP
    return (cmd.finished_at or received_at) <= received_at


def nothing_done(result: Mapping[str, Any]) -> bool:
    """Whether the broker refused an order and nothing of it was done. A close over several
    positions of one entry ends at the first position refused (a requote): the positions closed
    before it are in the bridge's ``fills``. Such an order was taken, in part: called refused, the
    part that closed was missing from the books until the accounts were next compared."""
    return result.get("status") == "REJECTED" and not result.get("fills")


def trading_off(snap: Mapping[str, Any]) -> str | None:
    """Why MT5 would refuse an order sent now (None when it would not): not connected to HFM, or
    Algo Trading switched off. The report is still read; only orders are refused."""
    terminal = snap.get("terminal") or {}
    if not terminal.get("connected"):
        return "MT5 has lost its link to the broker"
    if terminal.get("trade_allowed") is not True or terminal.get("tradeapi_disabled") is True:
        return "Algo Trading is off in MT5"
    return None


@dataclass(frozen=True)
class OwnDeal:
    """A deal of a trade the owner made by hand: outside the system's money."""

    ticket: str
    at: datetime
    symbol: str
    result: Decimal  # profit, commission, swap and fee, as HFM booked them


def by_hand(snap: Mapping[str, Any]) -> tuple[set[Any], set[Any]]:
    """(deal tickets, open position tickets) of the trades the owner made by hand.

    A position is the owner's when it was opened without the system's magic number. Its deals are
    decided by that opening, not by their own magic: HFM can close the system's own position by
    its stop-loss with a deal carrying magic 0. A deal by hand on the system's own position (a
    partial close from the phone) stays the system's, so the check with HFM shows it."""
    deals = snap.get("deals") or []
    positions = snap.get("positions") or []
    ours = {d["position_id"] for d in deals if d["entry"] == DEAL_ENTRY_IN and d["magic"] != HAND}
    ours |= {p["ticket"] for p in positions if p["magic"] != HAND}
    own_deals = {
        d["ticket"]
        for d in deals
        if d["magic"] == HAND and d.get("type") in DEAL_TRADES and d["position_id"] not in ours
    }
    return own_deals, {p["ticket"] for p in positions if p["magic"] == HAND}


@dataclass(frozen=True)
class DealRounding:
    """One of the system's closing deals (S141i): the profit the broker booked for it, and the
    exact result of the broker's own prices for it. Exness books each closed trade's profit in
    whole cents (17.79 for a move worth 17.789); the books hold the exact result."""

    ticket: str  # the broker's closing deal: the fill's ``broker_fill_id``
    booked: Decimal  # the deal's profit, as the broker booked it
    exact: Decimal  # (its price - its position's opening price) x the ounces, a short's negated

    @property
    def rounding(self) -> Decimal:
        return self.booked - self.exact


@dataclass(frozen=True)
class HandClose:
    """The owner closed (part of) the system's own position by hand in MT5 (S71): HFM's deal."""

    ticket: str  # HFM's deal
    entry_coid: str  # the system entry whose position it closed
    quantity: Decimal
    price: Decimal
    fee: Decimal  # commission, fee and swap HFM charged on it (never negative)
    filled_at: datetime
    # "HAND": a person closed it (S71); "TAKE_PROFIT": HFM closed it at the take-profit the entry
    # carried (S83, bridge 7). Either way it is HFM's own deal, booked as the trade's exit.
    by: str = "HAND"


def hfm_symbols() -> dict[str, str]:
    """Instrument key → MT5 symbol for every HFM instrument in the registry."""
    return symbols_of(BRIDGES[BRIDGE])


def symbols_of(bridge: HfmBridge) -> dict[str, str]:
    """Instrument key → MT5 symbol for every instrument of the bridge's own broker (S119):
    HFM's XAUUSD for the HFM demos, Exness's own for the Exness demo (XAUUSD, a Pro account)."""
    from cosmic.sources.registry import INSTRUMENTS

    source = bridge.quote_source or QUOTE_SOURCE
    return {
        d.canonical_key: d.listings[source]
        for d in INSTRUMENTS
        if d.venue_key == bridge.venue and source in d.listings
    }


def magic(client_order_id: str) -> int:
    """The MT5 ``magic`` number for one of our orders: the first 63 bits of SHA-256 of its client
    order ID. Orders, deals and positions carry it, so an order is found again without guessing
    (docs/integrations/mt5-python-api.md facts 15, 26)."""
    return int.from_bytes(hashlib.sha256(client_order_id.encode()).digest()[:8], "big") >> 1


def first_stop(entry_client_order_id: str) -> str:
    """The protection step's first stop for an entry: ``ct-<trade>-E`` → ``ct-<trade>-SL1``."""
    return f"{entry_client_order_id.removesuffix('-E')}-SL1"


def bridge_version(snap: Mapping[str, Any]) -> int:
    try:
        return int(str(snap.get("version") or "0"))
    except ValueError:
        return 0


def purpose_of(client_order_id: str) -> tuple[str, str]:
    """(purpose, the entry's client order ID) from our ID: ``…-E``, ``…-SL1``, ``…-TP1``,
    ``…-X1`` (orders of one trade share the trade code)."""
    head, _, tail = client_order_id.rpartition("-")
    if tail == "E":
        return "ENTRY", client_order_id
    for prefix, purpose in (("SL", "STOP_LOSS"), ("TP", "TAKE_PROFIT"), ("X", "EXIT")):
        if tail.startswith(prefix) and tail[len(prefix) :].isdigit():
            return purpose, f"{head}-E"
    raise BrokerOrderNotFoundError(client_order_id)


def _d(value: Any) -> Decimal:
    return Decimal(str(value)) if value is not None else ZERO


CENT = Decimal("0.01")
FLOAT_NOISE = Decimal("1e-9")


def _money(value: Any) -> Decimal:
    """An amount the broker booked in whole cents, as MT5 reports it: a double, so -1.93 can
    come as -1.9300000000000002 (Robot B's deals of 2026-12-17, S141i). Within a billionth of a
    whole cent it is that cent; anything else is kept as it came."""
    raw = _d(value)
    cents = raw.quantize(CENT)
    return cents if abs(raw - cents) < FLOAT_NOISE else raw


def entry_protection(
    snap: Mapping[str, Any],
    entry_client_order_id: str,
    symbol: str,
    quantity: Decimal,
    stop: Decimal | None,
    target: Decimal | None,
) -> str | None:
    """Why the broker's own record of one entry's positions does not show its protection, in
    words; None when it does: every position of the entry carries exactly its ``stop`` (and its
    ``target``, when it has one), and together they hold all of its ``quantity`` still open.
    Read-only, from a report already checked to be of the entry's account (S140, Qodo's second
    review of PR #6: the account's one position state let one protected trade vouch for
    another)."""
    if stop is None:
        return "no stop-loss of it is on record here"
    if target is not None and bridge_version(snap) < ATTACHED_TP_VERSION:
        return "its terminal does not report take-profits"
    m = magic(entry_client_order_id)
    held = [p for p in snap.get("positions") or [] if p.get("magic") == m]
    if not held:
        return "its position is not in its terminal's report"
    if any(_d(p.get("sl")) != stop for p in held):
        return "the broker's record shows another stop-loss, or none"
    if target is not None and any(_d(p.get("tp")) != target for p in held):
        return "the broker's record shows another take-profit, or none"
    spec = (snap.get("symbols") or {}).get(symbol) or {}
    if not spec.get("contract_size"):
        return f"its terminal has not reported {symbol}"
    if sum((_d(p.get("volume")) * _d(spec["contract_size"]) for p in held), ZERO) != quantity:
        return "the broker's record holds another size"
    return None


@dataclass(frozen=True)
class OrderIds:
    by_magic: dict[int, str]  # magic → our client order ID
    stop_of: dict[str, str]  # entry ID → its latest stop's ID
    attached: dict[str, Decimal]  # entry ID → the stop-loss sent with it
    stop_sent: frozenset[str]  # entries whose stop the protection step has sent


class HfmBridgeAdapter:
    def __init__(
        self,
        db: Database,
        clock: Clock,
        symbols: Mapping[str, str],
        *,
        bridge: str = BRIDGE,
        wait: timedelta = WAIT,
        poll_seconds: float = 0.05,  # how often a command's answer is looked for (S87: 0.25)
        slow_wait: float = SLOW_WAIT,
    ) -> None:
        self.db = db
        self.clock = clock
        self.symbols = dict(symbols)  # instrument key → MT5 symbol
        self._instrument = {v: k for k, v in self.symbols.items()}
        self.bridge = bridge
        self.adapter = BRIDGES[bridge].adapter  # the HFM demo account's adapter it serves
        self.wait = wait
        self.poll_seconds = poll_seconds
        self.slow_wait = slow_wait

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            name=self.adapter,
            is_live=False,
            is_simulated=True,  # an MT5 demo account: virtual funds at the broker
            order_types=("LIMIT", "STOP_LIMIT"),
            # GTD: left at the broker as GTC; the server cancels it when its time is up (S123)
            time_in_force=("GTC", "GTD", "IOC"),
            idempotent_client_ids=True,
            bracket_or_oco=False,
            attached_stop=True,  # the position's sl travels with the buy (bridge version 2)
            stops_per_position=True,  # a STOP_LOSS sets or clears the sl of the entry's positions
            stop_fills_at_market=True,  # MT5's sl closes at market once hit
            shorts=True,  # a SELL entry opens a short (bridge version 5)
            attached_take_profit=True,  # the position's tp travels with it (bridge version 7)
            partial_fills=True,
            data_freshness="the bridge's last report (at most 15 s old)",
            precision_source="symbol_info via the bridge (volume step × contract size)",
            rate_limits="one command at a time per bridge sync (about 1 s)",
            fees="commission, fee and swap per deal, as MT5 reports them (demo)",
            venue_status="terminal connected, trading allowed, demo account",
            reconciliation="magic number per order; deals and positions from the bridge",
        )

    # ---- the bridge's report -----------------------------------------------------------------

    async def _row(self) -> Any:
        async with self.db.connect() as conn:
            return (
                await conn.execute(select(bridge_state).where(bridge_state.c.bridge == self.bridge))
            ).first()

    async def _state(self) -> tuple[dict[str, Any], datetime]:
        row = await self._row()
        if row is None:
            raise BrokerUnavailableError("the bridge has never connected")
        if STALE_AFTER < self.clock.now() - row.received_at <= SLOW:
            # Slow, perhaps not silent: wait a little for the next report. A report older than
            # SLOW is an outage, refused at once.
            deadline = time.monotonic() + self.slow_wait
            while time.monotonic() < deadline:
                await asyncio.sleep(self.poll_seconds)
                row = await self._row()
                if self.clock.now() - row.received_at <= STALE_AFTER:
                    break
        async with self.db.connect() as conn:
            expected = await opened_on(conn, self.adapter)
        problem = report_problem(row.snapshot, row.received_at, self.clock.now(), expected)
        if problem is not None:
            raise BrokerUnavailableError(problem)
        return row.snapshot, row.received_at

    async def _expected_account(self) -> str | None:
        """The account every order of this adapter is for: the fingerprint of the MT5 account its
        HFM account was opened on. Bridge 7 checks it again just before sending (S83)."""
        async with self.db.connect() as conn:
            return await opened_on(conn, self.adapter)

    def _contract(self, snap: Mapping[str, Any], symbol: str) -> Decimal:
        spec = (snap.get("symbols") or {}).get(symbol)
        if not spec:
            raise BrokerUnavailableError(f"the bridge has not reported {symbol}")
        return _d(spec["contract_size"])

    def _utc(self, snap: Mapping[str, Any], ms: Any) -> datetime:
        offset = snap.get("server_utc_offset_ms")
        if offset is None:
            raise BrokerUnavailableError("the broker's clock offset is not known yet")
        return datetime.fromtimestamp((int(ms) - int(offset)) / 1000, tz=UTC)

    # ---- commands ----------------------------------------------------------------------------

    async def _command(
        self,
        kind: str,
        payload: dict[str, Any],
        *,
        mutating: bool,
        keep: bool = True,
        expires_at: datetime | None = None,
        times: dict[str, Any] | None = None,
    ) -> Any:
        """``keep=False``: a read-only answer kept elsewhere (HFM's candles are stored as
        candles) is not kept twice: once read, the command's result shrinks to its size.
        ``expires_at``: when it may no longer be handed to the bridge (default: in 20 s).
        ``times``: filled with when the command was handed to the bridge (``sent_at``)."""
        command_id = uuid7()
        now = self.clock.now()
        async with self.db.transaction() as conn:
            await conn.execute(
                bridge_commands.insert().values(
                    id=command_id,
                    bridge=self.bridge,
                    kind=kind,
                    payload=payload,
                    status="PENDING",
                    created_at=now,
                    expires_at=expires_at or now + COMMAND_TTL,
                )
            )
        deadline = time.monotonic() + self.wait.total_seconds()
        while True:
            async with self.db.connect() as conn:
                row = (
                    await conn.execute(
                        select(bridge_commands).where(bridge_commands.c.id == command_id)
                    )
                ).one()
            if times is not None and row.sent_at is not None:
                times["sent_at"] = row.sent_at
            if row.status == "DONE":
                result = row.result or {}
                if mutating:
                    await self._shown(row)
                if not keep:
                    async with self.db.transaction() as conn:
                        await conn.execute(
                            update(bridge_commands)
                            .where(bridge_commands.c.id == command_id)
                            .values(
                                result={
                                    "kept_as": "candles",
                                    "rates": len(result.get("rates") or []),
                                }
                            )
                        )
                return result
            if row.status == "FAILED":
                return {"failed": row.error or "failed at the bridge"}
            if row.status == "EXPIRED":  # never handed out: nothing was sent
                raise BrokerUnavailableError("the bridge did not take the request in time")
            if time.monotonic() > deadline:
                if mutating and row.status == "SENT":
                    raise BrokerAmbiguousError("the bridge did not answer: outcome unknown")
                if row.status == "PENDING":
                    if not await self._taken_back(command_id):
                        continue  # a bridge took it just now: read again what became of it
                    raise BrokerUnavailableError("the bridge did not take the request in time")
                raise BrokerUnavailableError("the bridge did not answer in time")
            await asyncio.sleep(self.poll_seconds)

    async def _taken_back(self, command_id: uuid.UUID) -> bool:
        """A command no bridge has taken, withdrawn for good before it is called unsent: from now
        on none can take it (``bridge_sync`` hands out only what still waits). False when one just
        has: then it may have been sent (S141k)."""
        async with self.db.transaction() as conn:
            row = (
                await conn.execute(
                    update(bridge_commands)
                    .where(
                        bridge_commands.c.id == command_id, bridge_commands.c.status == "PENDING"
                    )
                    .values(status="EXPIRED", finished_at=self.clock.now())
                    .returning(bridge_commands.c.id)
                )
            ).first()
        return row is not None

    async def _shown(self, cmd: Any) -> None:
        """Wait until the stored report shows what this command did (``reflects``). Before the
        fast lane a result arrived with the report read after it, and everything that reads
        the report straight after an order relies on that (the trade check closes what it
        bought by what the report holds). With bridge 8 the result of an order on the fast
        lane arrives first and the bridge sends its report at once after it: so the answer is
        given only when that report is here. The order has long left by then; only its answer
        waits. At most ``SHOWN_WAIT``: after it the readers' own check (``get_order``) holds."""
        deadline = time.monotonic() + SHOWN_WAIT.total_seconds()
        while True:
            row = await self._row()
            if row is not None and reflects(row.snapshot or {}, cmd, row.received_at):
                return
            if time.monotonic() > deadline:
                log.warning("bridge_report_not_caught_up", command=str(cmd.id))
                return
            await asyncio.sleep(self.poll_seconds)

    async def _entry_of(self, client_order_id: str, fallback: str) -> str:
        """The client order ID of the entry an order belongs to, from the order's own record.
        Exit orders carry the exit's trade code but are attached to the entry they close, so
        the entry cannot be read from the order's name; protective orders share the entry's."""
        async with self.db.connect() as conn:
            code = await conn.scalar(
                select(trade_intents.c.trade_code)
                .join(orders_t, orders_t.c.intent_id == trade_intents.c.id)
                .where(orders_t.c.client_order_id == client_order_id)
            )
        return f"ct-{code}-E" if code else fallback

    async def _submits(self) -> list[Any]:
        """Our SUBMIT commands (newest first): payload and result per client order ID."""
        async with self.db.connect() as conn:
            return list(
                await conn.execute(
                    select(bridge_commands)
                    .where(
                        bridge_commands.c.bridge == self.bridge, bridge_commands.c.kind == "SUBMIT"
                    )
                    .order_by(desc(bridge_commands.c.created_at))
                )
            )

    # ---- the contract ------------------------------------------------------------------------

    async def submit_order(self, account_ref: uuid.UUID, req: SubmitRequest) -> SubmitResult:
        symbol = self.symbols.get(req.instrument_key)
        if symbol is None:
            return SubmitResult(False, None, f"{req.instrument_key} is not traded at this broker")
        purpose, guess = purpose_of(req.client_order_id)
        entry = await self._entry_of(req.client_order_id, guess)
        snap, _ = await self._state()
        if purpose == "ENTRY":  # identity, again, just before a new position is sent (S83)
            from cosmic.trading import connections  # built on this module: imported here

            async with self.db.connect() as conn:
                problem = await connections.entry_problem(conn, self.bridge, self.clock.now())
            if problem is not None:
                return SubmitResult(False, None, f"not sent: {problem}")
        lots = req.quantity / self._contract(snap, symbol)
        payload: dict[str, Any] = {
            "client_order_id": req.client_order_id,
            "symbol": symbol,
            "side": req.side,
            "purpose": purpose,
            "order_type": req.order_type,
            "volume": canonical_str(lots),
            "limit_price": canonical_str(req.limit_price),
            "stop_price": canonical_str(req.stop_price) if req.stop_price is not None else None,
            "time_in_force": req.time_in_force,
            "entry_client_order_id": entry,
        }
        if (
            purpose == "ENTRY"
            and req.order_type == "STOP_LIMIT"
            and (req.stop_price is None or bridge_version(snap) < STOP_ENTRY_VERSION)
        ):  # an older bridge would fill it at once, far from where it should wait: nothing sent
            return SubmitResult(
                False,
                None,
                f"the bridge (version {snap.get('version')}) cannot leave an order waiting for "
                f"gold to reach its level; update the bridge program to version "
                f"{STOP_ENTRY_VERSION}",
            )
        if purpose == "ENTRY" and req.side == "SELL" and bridge_version(snap) < SHORTS_VERSION:
            return SubmitResult(  # an older bridge would refuse it, or worse: nothing is sent
                False,
                None,
                f"the bridge (version {snap.get('version')}) cannot open a short; update the "
                f"bridge program to version {SHORTS_VERSION}",
            )
        expected = await self._expected_account()
        if expected is not None:  # bridge 7 refuses the order on any other account (S83)
            payload["expected_account"] = expected
        if (
            purpose == "ENTRY"
            and req.attached_take_profit is not None
            and bridge_version(snap) >= ATTACHED_TP_VERSION
        ):  # an older bridge would drop it: the protection step then keeps watching it
            payload["attached_tp"] = canonical_str(req.attached_take_profit)
        if purpose == "ENTRY" and req.attached_stop is not None:
            if bridge_version(snap) < ATTACHED_SL_VERSION:  # nothing is sent
                return SubmitResult(
                    False,
                    None,
                    f"the bridge (version {snap.get('version')}) cannot send the stop-loss "
                    f"with the entry; update the bridge program to version {ATTACHED_SL_VERSION}",
                )
            payload["attached_sl"] = canonical_str(req.attached_stop)
        expires = None
        if purpose == "ENTRY" and req.send_by is not None and bridge_version(snap) >= FAST_VERSION:
            # S87: an entry that must leave within a time of its prediction. Past it, nothing is
            # sent: not from here, not handed to the bridge (the command expires then), and not
            # by the bridge (``ttl_ms``, what is left when it is handed out, counted there from
            # its arrival: no clock but the bridge's own is needed).
            now = self.clock.now()
            if req.send_by <= now:
                return SubmitResult(
                    False, None, "not sent: its time to leave for the broker had passed (too late)"
                )
            # Never longer than any command waits for its bridge (S141k, Qodo's sixth review of
            # PR #10): the limit may be a news window days ahead, and an order already recorded as
            # not sent was then still taken, and sent, when its terminal came back.
            expires = min(req.send_by, now + COMMAND_TTL)
            payload["ttl_ms"] = int((expires - now).total_seconds() * 1000)
        times: dict[str, Any] = {}
        res = await self._command("SUBMIT", payload, mutating=True, expires_at=expires, times=times)
        status = res.get("status")
        if "failed" in res:
            return SubmitResult(False, None, str(res["failed"])[:200])
        speed = await self._speed(req, res, times)
        refusal = f"{res.get('retcode') or ''} {res.get('comment') or ''}".strip()
        if nothing_done(res):
            return SubmitResult(False, None, refusal or "rejected by the broker", speed)
        if status in ("FILLED", "PARTIAL", "PLACED", "ENDED", "EXPIRED", "REJECTED"):
            venue_id = res.get("order") or ",".join(map(str, res.get("positions") or [])) or "ioc"
            detail = {"status": str(status), **speed}
            if status == "EXPIRED" and res.get("comment"):  # why HFM did not fill it (S107)
                detail["venue_comment"] = str(res["comment"])[:160]
            elif status == "REJECTED":  # refused after a part of it closed: taken, in part
                detail |= {"status": "PARTIAL", "venue_comment": refusal[:160]}
            return SubmitResult(True, str(venue_id), None, detail)
        raise BrokerAmbiguousError(f"the broker's outcome unknown ({status})")

    async def _speed(
        self, req: SubmitRequest, res: Mapping[str, Any], times: Mapping[str, Any]
    ) -> dict[str, str]:
        """How fast a decided entry left for HFM (S87), in milliseconds, for the order's record:
        from its prediction to the hand-out to the bridge (the server's clock), the way there
        (half the round trip the bridge measured), and the bridge's own wait before MT5 was
        asked; and how long HFM then took to answer. Empty when the order carried no decision
        time, or the bridge (before version 8) reported no timing."""
        timing = res.get("timing") or {}
        sent_at = times.get("sent_at")
        if req.decided_at is None or sent_at is None or timing.get("wait_ms") is None:
            return {}
        handed = int((sent_at - req.decided_at).total_seconds() * 1000)
        network = 0
        if timing.get("lane") in ("fast", "direct"):  # "direct": on the direct link (S91)
            # Bridge 10 says the round trip of the path the order came by; before it, the
            # bridge had one path, and its last measurement is that path's.
            rtt = timing.get("rtt_ms")
            if not isinstance(rtt, int):
                async with self.db.connect() as conn:
                    info = await conn.scalar(
                        select(bridge_fast.c.info).where(bridge_fast.c.bridge == self.bridge)
                    )
                rtt = int((info or {}).get("rtt_ms") or 0)
            network = max(rtt // 2, 0)
        waited = int(timing["wait_ms"])
        out = {
            "speed_lane": str(timing.get("lane")),
            "speed_handed_ms": str(handed),
            "speed_network_ms": str(network),
            "speed_bridge_ms": str(waited),
            "speed_total_ms": str(handed + network + waited),
        }
        if timing.get("send_ms") is not None:
            out["speed_hfm_answer_ms"] = str(int(timing["send_ms"]))
        return out

    async def get_order(self, account_ref: uuid.UUID, client_order_id: str) -> VenueOrder:
        purpose, entry = purpose_of(client_order_id)
        snap, received_at = await self._state()
        cmd = next(
            (
                c
                for c in await self._submits()
                if (c.payload or {}).get("client_order_id") == client_order_id
            ),
            None,
        )
        if cmd is None or cmd.status == "EXPIRED":  # never handed to the bridge: nothing sent
            raise BrokerOrderNotFoundError(client_order_id)
        if cmd.status in ("PENDING", "SENT") or not reflects(snap, cmd, received_at):
            raise BrokerUnavailableError("waiting for the bridge's next report")
        p = cmd.payload
        symbol = p["symbol"]
        contract = self._contract(snap, symbol)
        qty = _d(p["volume"]) * contract
        result = cmd.result or {}
        deals = snap.get("deals") or []
        reason: str | None = None
        if purpose == "ENTRY":
            m = magic(client_order_id)
            filled = sum(
                (
                    _d(d["volume"]) * contract
                    for d in deals
                    if d["magic"] == m and d["entry"] == DEAL_ENTRY_IN
                ),
                ZERO,
            )
            pending = [o for o in snap.get("orders") or [] if o["magic"] == m]
            history = [o for o in snap.get("history_orders") or [] if o["magic"] == m]
            if pending:
                status = VenueOrderStatus.PARTIALLY_FILLED if filled else VenueOrderStatus.OPEN
            elif filled >= qty:
                status = VenueOrderStatus.FILLED
            elif history and history[-1]["state"] == ORDER_STATE_CANCELED:
                status = VenueOrderStatus.CANCELLED
            elif history and history[-1]["state"] in (ORDER_STATE_REJECTED, ORDER_STATE_EXPIRED):
                status = VenueOrderStatus.EXPIRED
            elif result.get("status") == "EXPIRED" or cmd.status == "FAILED":
                status, reason = VenueOrderStatus.EXPIRED, result.get("comment") or cmd.error
            elif result.get("status") == "REJECTED":
                status, reason = VenueOrderStatus.REJECTED, result.get("comment")
            elif filled:
                status = VenueOrderStatus.PARTIALLY_FILLED
            else:
                raise BrokerAmbiguousError(
                    f"{client_order_id} is neither open nor finished at the broker"
                )
        elif purpose == "STOP_LOSS":
            em = magic(entry)
            positions = [p_ for p_ in snap.get("positions") or [] if p_["magic"] == em]
            entry_positions = {
                d["position_id"] for d in deals if d["magic"] == em and d["entry"] == DEAL_ENTRY_IN
            }
            stopped = [
                d
                for d in deals
                if d["reason"] == DEAL_REASON_SL and d["position_id"] in entry_positions
            ]
            filled = sum((_d(d["volume"]) * contract for d in stopped), ZERO)
            stop = _d(p.get("stop_price"))
            if result.get("status") == "REJECTED" or cmd.status == "FAILED":
                status, reason = VenueOrderStatus.REJECTED, result.get("comment") or cmd.error
            elif positions and any(_d(x["sl"]) == stop for x in positions):
                status = VenueOrderStatus.OPEN
                qty = sum((_d(x["volume"]) * contract for x in positions), ZERO) + filled
            elif filled:
                status, qty = VenueOrderStatus.FILLED, filled
            else:  # removed, or the position was closed by an exit: the stop is gone
                status = VenueOrderStatus.CANCELLED
        else:  # EXIT or TAKE_PROFIT: immediate or cancel
            m = magic(client_order_id)
            filled = sum(
                (
                    _d(d["volume"]) * contract
                    for d in deals
                    if d["magic"] == m and d["entry"] == DEAL_ENTRY_OUT
                ),
                ZERO,
            )
            if filled >= qty:
                status = VenueOrderStatus.FILLED
            elif nothing_done(result) or cmd.status == "FAILED":
                status, reason = VenueOrderStatus.REJECTED, result.get("comment") or cmd.error
            else:
                status = VenueOrderStatus.EXPIRED  # IOC: what did not fill at once never will
        return VenueOrder(
            client_order_id=client_order_id,
            venue_order_id=str(result.get("order") or client_order_id),
            instrument_key=self._instrument.get(symbol, symbol),
            side=p["side"],
            status=status,
            quantity=qty,
            filled_qty=filled,
            limit_price=_d(p["limit_price"]),
            reject_reason=reason,
        )

    async def cancel_order(self, account_ref: uuid.UUID, client_order_id: str) -> None:
        purpose, entry = purpose_of(client_order_id)
        if purpose in ("EXIT", "TAKE_PROFIT"):
            return  # immediate or cancel: nothing rests
        await self._state()  # a silent bridge fails fast instead of holding the cycle 25 s
        symbol = next(
            (
                c.payload["symbol"]
                for c in await self._submits()
                if (c.payload or {}).get("client_order_id") == client_order_id
            ),
            None,
        )
        if symbol is None:
            raise BrokerOrderNotFoundError(client_order_id)
        payload = {
            "client_order_id": client_order_id,
            "purpose": purpose,
            "symbol": symbol,
            "entry_client_order_id": entry,
        }
        expected = await self._expected_account()
        if expected is not None:
            payload["expected_account"] = expected
        res = await self._command("CANCEL", payload, mutating=True)
        if res.get("status") in ("CANCELLED", "NOT_OPEN"):
            return
        raise BrokerAmbiguousError(f"cancel not confirmed by the broker: {res}")

    async def _ids(self) -> OrderIds:
        """Our orders as the bridge's commands name them. A stop-loss sent with an entry is
        the entry's first stop (``…-SL1``) until the protection step sends that order, seconds
        after the fill."""
        by_magic: dict[int, str] = {}
        stop_of: dict[str, str] = {}
        attached: dict[str, Decimal] = {}
        stop_sent: set[str] = set()
        for c in reversed(await self._submits()):  # oldest first: the latest stop wins
            p = c.payload or {}
            coid = p.get("client_order_id")
            if not coid:
                continue
            by_magic[magic(coid)] = coid
            if p.get("purpose") == "STOP_LOSS":
                stop_of[p["entry_client_order_id"]] = coid
                stop_sent.add(p["entry_client_order_id"])
            elif p.get("purpose") == "ENTRY" and p.get("attached_sl") is not None:
                attached[coid] = _d(p["attached_sl"])
                stop_of.setdefault(coid, first_stop(coid))
        return OrderIds(by_magic, stop_of, attached, frozenset(stop_sent))

    async def list_open_orders(self, account_ref: uuid.UUID) -> list[VenueOrder]:
        snap, _ = await self._state()
        ids = await self._ids()
        by_magic, stop_of = ids.by_magic, ids.stop_of
        out: list[VenueOrder] = []
        _, own_positions = by_hand(snap)
        for o in snap.get("orders") or []:
            if o["magic"] == HAND:
                continue  # the owner's own order, placed by hand
            contract = self._contract(snap, o["symbol"])
            out.append(
                VenueOrder(
                    client_order_id=by_magic.get(o["magic"], f"mt5:{o['ticket']}"),
                    venue_order_id=str(o["ticket"]),
                    instrument_key=self._instrument.get(o["symbol"], o["symbol"]),
                    side="BUY",
                    status=VenueOrderStatus.OPEN,
                    quantity=_d(o["volume_current"]) * contract,
                    filled_qty=ZERO,
                    limit_price=_d(o["price_open"]),
                    reject_reason=None,
                )
            )
        for pos in snap.get("positions") or []:
            if _d(pos["sl"]) <= 0 or pos["ticket"] in own_positions:
                continue
            entry = by_magic.get(pos["magic"])
            own = ids.attached.get(entry or "")
            if own is not None and entry not in ids.stop_sent and _d(pos["sl"]) == own:
                continue  # the entry's own stop, until the protection step sends it
            stop = stop_of.get(entry or "", f"mt5:sl:{pos['ticket']}")
            contract = self._contract(snap, pos["symbol"])
            out.append(
                VenueOrder(
                    client_order_id=stop,
                    venue_order_id=f"sl:{pos['ticket']}",
                    instrument_key=self._instrument.get(pos["symbol"], pos["symbol"]),
                    side="SELL",
                    status=VenueOrderStatus.OPEN,
                    quantity=_d(pos["volume"]) * contract,
                    filled_qty=ZERO,
                    limit_price=_d(pos["sl"]),
                    reject_reason=None,
                )
            )
        return out

    async def get_fills(self, account_ref: uuid.UUID, since: datetime | None) -> list[VenueFill]:
        snap, _ = await self._state()
        ids = await self._ids()
        by_magic, stop_of = ids.by_magic, ids.stop_of
        deals = snap.get("deals") or []
        own_deals, _ = by_hand(snap)
        entry_of_position = {
            d["position_id"]: by_magic.get(d["magic"]) for d in deals if d["entry"] == DEAL_ENTRY_IN
        }
        fills: list[VenueFill] = []
        for d in deals:
            if (
                d["entry"] not in (DEAL_ENTRY_IN, DEAL_ENTRY_OUT)
                or d["symbol"] not in self._instrument
                or d["ticket"] in own_deals
            ):
                continue
            if d["reason"] == DEAL_REASON_SL:
                coid = stop_of.get(
                    entry_of_position.get(d["position_id"]) or "", f"mt5:{d['order']}"
                )
            elif d["reason"] == DEAL_REASON_TP:
                # HFM's own take-profit closed it (S83): booked as the trade's exit by the
                # reconciliation (``hand_closes``), never read as a fill of the entry itself.
                coid = f"mt5:tp:{d['order']}"
            else:
                coid = by_magic.get(d["magic"], f"mt5:{d['order']}")
            filled_at = self._utc(snap, d["time_msc"])
            if since is not None and filled_at < since:
                continue
            charges = _d(d.get("commission")) + _d(d.get("fee")) + _d(d.get("swap"))
            fills.append(
                VenueFill(
                    venue_fill_id=str(d["ticket"]),
                    client_order_id=coid,
                    quantity=_d(d["volume"]) * self._contract(snap, d["symbol"]),
                    price=_d(d["price"]),
                    fee=max(
                        -charges, ZERO
                    ),  # a net credit cannot be a fee; reconciliation shows it
                    fee_asset=QUOTE,
                    liquidity="TAKER",
                    filled_at=filled_at,
                )
            )
        fills.sort(key=lambda f: f.filled_at)
        return fills

    async def get_balances(self, account_ref: uuid.UUID) -> list[VenueBalance]:
        snap, _ = await self._state()
        account = snap.get("account") or {}
        held: dict[str, Decimal] = {}
        open_cost = ZERO
        _, own_positions = by_hand(snap)
        for pos in snap.get("positions") or []:
            if pos["ticket"] in own_positions:
                continue  # the owner's own: its money is in the balance only once it closes
            key = self._instrument.get(pos["symbol"])
            contract = self._contract(snap, pos["symbol"])
            # A short (S66) is held below zero, and its sale brought cash in: the books' terms.
            qty = _d(pos["volume"]) * contract * (-1 if pos.get("type") == POSITION_SELL else 1)
            open_cost += qty * _d(pos["price_open"])
            base = key.split(":", 1)[1].split("/", 1)[0] if key else f"mt5:{pos['symbol']}"
            held[base] = held.get(base, ZERO) + qty
        cash = _d(account.get("balance")) - open_cost
        out = [VenueBalance(QUOTE, cash, cash)]
        out += [VenueBalance(asset, qty, qty) for asset, qty in sorted(held.items())]
        return out

    async def hand_closes(self, account_ref: uuid.UUID) -> list[HandClose]:
        """Deals made by a person (the terminal, the phone, the web) that closed a position the
        system opened: the owner closed the system's trade by hand. Only from HFM's own records;
        the system's own stop-outs tagged with magic 0 are not among them."""
        snap, _ = await self._state()
        ids = await self._ids()
        deals = snap.get("deals") or []
        opened_by = {
            d["position_id"]: d["magic"]
            for d in deals
            if d["entry"] == DEAL_ENTRY_IN and d["magic"] != HAND
        }
        out: list[HandClose] = []
        for d in deals:
            reason = int(d.get("reason", -1))
            by_person = d["magic"] == HAND and reason in MANUAL_REASONS
            at_tp = reason == DEAL_REASON_TP  # HFM's take-profit, whatever magic it carries
            if (
                d["entry"] != DEAL_ENTRY_OUT
                or d.get("type") not in DEAL_TRADES
                or not (by_person or at_tp)
            ):
                continue
            m = opened_by.get(d["position_id"])
            coid = ids.by_magic.get(m) if m is not None else None
            if coid is None:
                continue  # not a position the system opened
            charges = _d(d.get("commission")) + _d(d.get("fee")) + _d(d.get("swap"))
            out.append(
                HandClose(
                    str(d["ticket"]),
                    coid,
                    _d(d["volume"]) * self._contract(snap, d["symbol"]),
                    _d(d["price"]),
                    max(-charges, ZERO),
                    self._utc(snap, d["time_msc"]),
                    "TAKE_PROFIT" if at_tp else "HAND",
                )
            )
        return out

    async def deal_roundings(self, account_ref: uuid.UUID) -> list[DealRounding]:
        """Each closing deal of the system's own positions in the report, with the profit the
        broker booked for it and the exact result of its prices (S141i, the owner's decision of
        2026-12-18: Robot B was stopped that day by two such roundings adding up to a cent). A
        trade the owner made by hand is left out (its result is theirs, booked as the broker
        booked it), and so is a deal whose position was not opened by one deal of the same gold
        in the report: its exact result cannot be told from the broker's own prices."""
        snap, _ = await self._state()
        deals = snap.get("deals") or []
        own, _ = by_hand(snap)
        opened: dict[Any, list[Mapping[str, Any]]] = {}
        for d in deals:
            if d["entry"] == DEAL_ENTRY_IN and d.get("type") in DEAL_TRADES:
                opened.setdefault(d["position_id"], []).append(d)
        out: list[DealRounding] = []
        for d in deals:
            if (
                d["entry"] != DEAL_ENTRY_OUT
                or d.get("type") not in DEAL_TRADES
                or d["ticket"] in own
                or d["symbol"] not in self._instrument
            ):
                continue
            ins = opened.get(d["position_id"]) or []
            if len(ins) != 1 or ins[0]["symbol"] != d["symbol"] or ins[0]["type"] == d["type"]:
                continue
            move = (_d(d["price"]) - _d(ins[0]["price"])) * (
                _d(d["volume"]) * self._contract(snap, d["symbol"])
            )
            exact = move if ins[0]["type"] == DEAL_TYPE_BUY else -move
            out.append(DealRounding(str(d["ticket"]), _money(d.get("profit")), exact))
        return out

    async def own_deals(self, account_ref: uuid.UUID, since: datetime) -> list[OwnDeal]:
        """The owner's deals by hand since ``since``, each with what it did to HFM's balance; the
        reconciliation books them outside the system's money (S59)."""
        snap, _ = await self._state()
        own, _ = by_hand(snap)
        out: list[OwnDeal] = []
        for d in snap.get("deals") or []:
            if d["ticket"] not in own:
                continue
            at = self._utc(snap, d["time_msc"])
            if at < since:
                continue
            result = sum(
                (_d(d.get(k)) for k in ("profit", "commission", "swap", "fee")), start=ZERO
            )
            out.append(OwnDeal(str(d["ticket"]), at, str(d.get("symbol") or ""), result))
        return sorted(out, key=lambda o: o.at)

    async def rates(
        self, symbol: str, timeframe: str, count: int, *, before: int | None = None
    ) -> list[list[Any]]:
        """HFM's own candles from MT5 (bridge version 4, read-only): [server time (s), open,
        high, low, close, tick volume], oldest first. The latest ``count``; or, with ``before``
        (HFM's server time in seconds, bridge version 6), the ``count`` up to that time."""
        snap, _ = await self._state()
        need = RATES_VERSION if before is None else HISTORY_VERSION
        if bridge_version(snap) < need:
            raise BrokerUnavailableError(
                f"the bridge (version {snap.get('version')}) cannot send "
                f"{'candles' if before is None else 'older candles'}; update the bridge program "
                f"to version {need}"
            )
        payload: dict[str, Any] = {"symbol": symbol, "timeframe": timeframe, "count": count}
        if before is not None:
            payload["before"] = before
        res = await self._command("RATES", payload, mutating=False, keep=False)
        rows: list[list[Any]] = list(res.get("rates") or [])
        return rows

    async def take_profit_state(self, entry_client_order_id: str, price: Decimal) -> str:
        """Whether HFM holds this entry's take-profit (S83, S85), from HFM's own position record:
        - "HELD": every position of the entry carries exactly ``price``;
        - "TAKEN": HFM closed one at its take-profit (booked as the trade's exit);
        - "NONE": a position is open at HFM without it, or with another: an alarm (S85);
        - "PENDING": no position of the entry in the report (not reported yet, or just closed);
        - "UNSUPPORTED": a bridge before version 7 does not send it; the robot watches the
          target itself."""
        snap, _ = await self._state()
        if bridge_version(snap) < ATTACHED_TP_VERSION:
            return "UNSUPPORTED"
        m = magic(entry_client_order_id)
        deals = snap.get("deals") or []
        opened = {
            d["position_id"] for d in deals if d["magic"] == m and d["entry"] == DEAL_ENTRY_IN
        }
        if any(d["reason"] == DEAL_REASON_TP and d["position_id"] in opened for d in deals):
            return "TAKEN"
        held = [p for p in snap.get("positions") or [] if p["magic"] == m]
        if not held:
            return "PENDING"
        return "HELD" if all(_d(p.get("tp")) == price for p in held) else "NONE"

    async def unavailable_reason(self) -> str | None:
        """Why the bridge cannot be traded through now, in words; None when it can be read."""
        try:
            await self._state()
        except BrokerUnavailableError as exc:
            return str(exc)
        return None

    async def venue_status(self) -> str:
        try:
            snap, _ = await self._state()
        except BrokerUnavailableError:
            return "UNKNOWN"
        return "DEGRADED" if trading_off(snap) is not None else "OPERATIONAL"

    async def report(self) -> dict[str, Any]:
        """The bridge's latest report (fresh, demo account) — for the contract check."""
        snap, _ = await self._state()
        return snap

    async def account_fingerprint(self) -> str:
        snap, _ = await self._state()
        fp = (snap.get("account") or {}).get("fingerprint")
        if not fp:
            raise BrokerUnavailableError("the bridge did not report the account fingerprint")
        return str(fp)
