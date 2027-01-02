"""Demo mandates (ADR-030): a bounded standing approval for the demo auto-trader.

The owner grants it once, with a fresh authenticator code, for ONE simulated account (PAPER or
SANDBOX; the database refuses any other). While it is active and unexpired, the auto-trader's
own proposals on that account are approved here instead of by a person, but only when:

- the proposal was made by the auto-trader under this mandate, on its account and instruments;
- the authority mode allows new exposure (an entry), and every risk check already passed;
- the estimated loss at the stop is at most the mandate's maximum loss per trade;
- today's mandate entries, the account's open positions and today's realised loss are within
  the mandate's limits;
- size to the evidence (addendum 4): after the auto-trader's result under the mandate falls
  five losing trades' worth below its best point, entries are sized to half the per-trade
  limit, until the drop is back under two and a half trades' worth;
- the total loss stop (addendum 3): what the auto-trader has lost under this mandate, plus a
  full loss on this trade and on every open position, stays within the mandate's total loss
  limit. Once its losses leave no room for another trade and nothing is open, the mandate
  ends STOPPED: the auto-trader switched itself off to protect the owner's money.

An exit of what the auto-trader bought is approved whenever the mandate is active: it only
reduces exposure. Revoking or expiry stops everything at once; open positions keep their
broker stop and are then the owner's to manage. Every decision is audited and reported.
"""

from __future__ import annotations

import secrets
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.audit.service import Actor, record
from cosmic.core.config import Settings
from cosmic.core.errors import ConflictError, NotFoundError, PermissionDeniedError
from cosmic.core.ids import uuid7
from cosmic.core.money import ZERO
from cosmic.db.schema import users
from cosmic.db.schema_execution import (
    approvals,
    mandate_renewal_stops,
    orders,
    post_trade_reviews,
    trade_intents,
    trading_mandates,
)
from cosmic.db.schema_trading import accounts, positions
from cosmic.identity.capabilities import Capability, capabilities_for_roles
from cosmic.identity.service import Principal, require
from cosmic.market import data as md
from cosmic.notify.outbox import notify_owners
from cosmic.trading import live, swap
from cosmic.trading.accounts import Account, get_account, list_accounts
from cosmic.trading.authority import get_state
from cosmic.trading.context_builder import account_state
from cosmic.trading.modes import (
    SIMULATED_ACCOUNT_KINDS,
    Operation,
    account_fields,
    friendly,
    mode_permits,
)
from cosmic.trading.policy import RiskPolicyParams, active_policy
from cosmic.trading.proposals import get_intent, latest_packet, set_intent_status

ACTOR = Actor.system("mandate")
RENEW_ACTOR = Actor.system("rehearsal-renewal")  # renews a run under the owner's own choice
Timeframe = Literal["1h", "1d"]
HOURLY: Literal["1h"] = "1h"
DAILY: Literal["1d"] = "1d"
# The bars a mandate's rule runs on (migration 0015), in the owner's words, and how long a
# mandate lasts unless the owner says otherwise.
TIMEFRAMES: dict[str, str] = {HOURLY: "1-hour bars", DAILY: "daily bars"}
DEFAULT_DAYS: dict[str, int] = {HOURLY: 30, DAILY: 90}
# Rules the auto-trader may run, by key, with their names: a reviewed code change (ADR-030).
AUTO_RULES: dict[str, str] = {
    "gold_reading": "gold reading (1-minute, hourly and daily candles)",
    "gold_daily": "gold daily breakout (Turtle 55/20 on the broker's daily candles)",
    "gold_m1": "gold, 1-minute entries in the 5- and 15-minute trend (probability model)",
    "gold_trend_buy": (
        "Robot A: gold, BUY in the 4-hour and 1-hour uptrend, SELL in the downtrend "
        "(15-minute trigger)"
    ),
    "turtle_20_10": "Turtle system 1 (20/10 breakout)",
    "turtle_55_20": "Turtle system 2 (55/20 breakout)",
    "ema_200_trend": "Price above its 200-day average",
    "trend_ensemble_6": "Trend ensemble (six trend rules)",
    "gold_clock": (
        "Robot B: Gold's Clock, BUY at 11:00 and out at 02:00 New York "
        "(EXPERIMENT: no evidence in the lab)"
    ),
    # S151c: last, so the first rule (the gold reading) stays the auto-trader pages' default.
    "gold_trend_c": (
        "Robot C: gold, Robot A's 4-hour trend and 15-minute trigger, 2 % of its balance a trade"
    ),
    "gold_trend_d": (
        "Robot D: gold, Robot A's 4-hour trend and 15-minute trigger, 10 % of its balance a trade"
    ),
}
# The gold reading (S64, ADR-037 addendum): decided by ``cosmic.gold`` on HFM's own candles, on
# the HFM demo's gold only; granted from My Gold Auto-Trader, never offered on the older setup
# pages, and skipped by the research auto-trader (it is not in the strategy catalog).
GOLD_READING = "gold_reading"
# The daily gold robot (S75): the Turtle breakout on HFM's own daily candles, on the second HFM
# demo account only (its own MT5 and bridge, S74). One ounce at today's daily range can lose
# about 11 % of 2,000 at its stop, which the owner chose (2026-11-10); so its risk per trade may
# be up to GOLD_DAILY_MAX_RISK, on that demo account only (virtual money).
GOLD_DAILY = "gold_daily"
GOLD_DAILY_ADAPTER = "hfm_mt5_demo_2"
GOLD_DAILY_MAX_RISK = Decimal(15)
# Robot A on its own HFM demo (S110, the owner's choice of 2026-11-20, "real demo orders at 1 oz"):
# HFM's smallest gold trade at the TEST rule's stop is about 10 to 25 USD of the 100 USD demo, so
# its risk per trade may be up to this, on that demo account only (virtual money).
GOLD_TREND_MAX_RISK = Decimal(30)
# Robot B on its own demo (S134, the owner's choice of 2026-12-04, "take 10 % of the balance for
# each trade"): its risk per trade may be up to this, on its own demo account only (virtual
# money); above MAX_RISK it is a share of the balance at each trade (``gold.hfm_demo``).
GOLD_M1_MAX_RISK = Decimal(10)
MAX_RISK = Decimal(5)  # every other rule's risk per trade, in %
REPLACED_REASON = "replaced by new settings"  # a newer grant on the account took over
UNTIL_STOPPED_DAYS = 3650  # the gold reading on the HFM demo: until the owner stops it
MAX_DAYS = 90  # every other mandate
GOLD_READING_MARKETS = frozenset({"CFD:XAU/USD@HFM"})
# The HFM demo terminals the gold reading may trade (S83: the account assigned to the Demo
# Robot in Broker Connections, on terminal 1 or 2; mt5_bridge.ADAPTERS).
GOLD_READING_ADAPTERS = frozenset({"hfm_mt5_demo", "hfm_mt5_demo_2"})
# The 1-minute rule (S85, the owner's directive of 2026-11-11): entries on HFM's 1-minute candles
# in the 5- and 15-minute trend, each with a measured probability (``cosmic.gold.probability``),
# a fixed stop of 1.90 and target of 4.00 an ounce. On an HFM demo account only. Its mandate
# keeps the "1h" label of the gold reading it replaces (the column's values are '1h' and '1d');
# nothing reads its bars from it.
GOLD_M1 = "gold_m1"
GOLD_HFM_RULES = (GOLD_READING, GOLD_M1)  # My Gold Auto-Trader on the HFM demo, either rule
# The TEST robot (S98, the owner's choice of 2026-11-17): a forward test of the gold lab's best
# candidate (Run 8, trial 24; not a proven edge), on the second HFM demo account only (terminal
# 2). Since S110 it is Robot A on its own demo: BUY and SELL, HFM's smallest trade (1 ounce), up
# to GOLD_TREND_MAX_RISK a trade (the owner's choice of 2026-11-20). Automatic. Its mandate keeps
# the "1h" label; it reads HFM's 15-minute and 1-hour candles.
GOLD_TREND_BUY = "gold_trend_buy"
# Robot A's demos (S125, the owner's choice of 2026-11-28, ADR-046): its own Exness demo on
# terminal 2 now, its HFM demo there before; each the gold of its own broker.
ROBOT_A_ADAPTERS = frozenset({"hfm_mt5_demo_2", "exness_mt5_demo_2"})
ROBOT_A_GOLD = {"hfm_mt5_demo_2": "CFD:XAU/USD@HFM", "exness_mt5_demo_2": "CFD:XAU/USD@EXNESS"}
# The gold the robots trade on their own candles, not on a stored signal series (S125).
ROBOT_OWN_SERIES = frozenset({"CFD:XAU/USD@EXNESS"})
# Robot B's demos (S125): its own Exness demo on terminal 1 now, its HFM demo there before.
ROBOT_B_GOLD = {
    "hfm_mt5_demo": "CFD:XAU/USD@HFM",
    "hfm_mt5_demo_2": "CFD:XAU/USD@HFM",
    "exness_mt5_demo_1": "CFD:XAU/USD@EXNESS",
}
# Robots C and D (S151c; the owner's request and answers of 2026-12-22, ADR-061): Robot A's rule
# and signals (its 4-hour trend and 15-minute trigger: the same entries at the same time), each
# under its own key on its own Exness Pro demo. Their risk a trade is a share of the balance at
# each trade, never above their cap; their daily stop a share of the balance at 00:00 UTC; their
# stop for good a drop below their best. Demo only: a grant only on a SANDBOX account on their
# own terminal's adapter (``_grant``). The database lets gold_trend_d risk up to 10 % (migration
# 0045) but cannot see the account, so the grant is that lock.
GOLD_TREND_C = "gold_trend_c"
GOLD_TREND_D = "gold_trend_d"
ROBOT_C_ADAPTER = "exness_mt5_demo_4"  # mt5_bridge.ADAPTER_EXNESS_4 (pinned by a test)
ROBOT_D_ADAPTER = "exness_mt5_demo_5"  # mt5_bridge.ADAPTER_EXNESS_5
ROBOT_CD_GOLD = "CFD:XAU/USD@EXNESS"
# Gold's Clock (GC-1; the owner's request of 2027-01-01 and "yes to the plan" of 2027-01-02,
# ADR-065): Robot B's rule from then on (``gold.golds_clock``), a demo EXPERIMENT: the lab found no
# evidence for it. Its limits are shares of its balance too, so it is a ``ShareRobot`` as Robots C
# and D; it trades other signals than Robot A, so it is none of ``ROBOTS_CD``.
GOLD_CLOCK = "gold_clock"
ROBOT_B_ADAPTER = "exness_mt5_demo_1"  # mt5_bridge.ADAPTER_EXNESS_1
# Rules the owner has closed for good: their records are kept, no run of theirs starts again.
# Robot B's 1-minute rule, since GC-3 (the owner's request of 2027-01-01: "old M1 record kept
# apart"): its run ends by itself once it holds nothing (``robot_setup.end_closed_rules``).
ENDED_RULES: frozenset[str] = frozenset({GOLD_M1})


@dataclass(frozen=True)
class ShareRobot:
    """The own settings of a robot whose limits are shares of its balance: Robots C and D, the
    owner's of 2026-12-22, and Robot B's Gold's Clock, the owner's of 2027-01-02. Every other
    module takes them from here (``gold.trend_cd``, ``gold.controls``), so they are written once."""

    label: str
    adapter: str
    terminal: str
    risk_pct: Decimal  # of its balance at each trade
    loss_cap: Decimal  # USD a trade at most
    day_pct: Decimal  # of its balance at 00:00 UTC
    stop_pct: Decimal  # below its best since START: it stops for good
    a_day: int | None = None  # its trades a day at most; None: as many as its rule gives


ROBOTS_CD: dict[str, ShareRobot] = {
    GOLD_TREND_C: ShareRobot(
        "Robot C", ROBOT_C_ADAPTER, "terminal 4", Decimal(2), Decimal(200), Decimal(6), Decimal(50)
    ),
    GOLD_TREND_D: ShareRobot(
        "Robot D",
        ROBOT_D_ADAPTER,
        "terminal 5",
        Decimal(10),
        Decimal(1000),
        Decimal(30),
        Decimal(80),
    ),
}
# Each demo account of Robots C and D takes no other rule (S151c).
ROBOT_CD_BY_ADAPTER = {r.adapter: key for key, r in ROBOTS_CD.items()}
# Every robot whose limits are shares of its balance: Robots C and D, and Gold's Clock (at most
# 0.5 % of its balance a trade and never above 500 USD, one trade a day; 1 % a day; for good 15 %
# below its best).
SHARE_ROBOTS: dict[str, ShareRobot] = {
    **ROBOTS_CD,
    GOLD_CLOCK: ShareRobot(
        "Robot B",
        ROBOT_B_ADAPTER,
        "terminal 1",
        Decimal("0.5"),
        Decimal(500),
        Decimal(1),
        Decimal(15),
        a_day=1,
    ),
}


def own_rule(adapter: str | None) -> str | None:
    """The only rule a robot's own demo account takes, by its terminal; None: any the other
    checks allow. Robot B's demo takes Gold's Clock alone once its 1-minute rule is closed."""
    if adapter == ROBOT_B_ADAPTER:
        return GOLD_CLOCK if GOLD_M1 in ENDED_RULES else None
    return ROBOT_CD_BY_ADAPTER.get(adapter or "")


# Which rule runs on which bars. The daily rules (addendum 5, 2026-10-24) are those the research
# for a $100 gold account favoured; they are forward tests on simulated money, not proven edges
# (ADR-031 addendum: real money needs a rule that EARNED it).
RULES_BY_TIMEFRAME: dict[str, tuple[str, ...]] = {
    HOURLY: ("turtle_20_10",),
    DAILY: ("turtle_20_10", "turtle_55_20", "ema_200_trend", "trend_ensemble_6"),
}
# When each timeframe's rules were registered: their forward record counts from here (S47).
RULES_REGISTERED: dict[str, datetime] = {DAILY: datetime(2026, 10, 24, tzinfo=UTC)}
RENEW_REMINDERS = (1, 7)  # days before a mandate ends: the owner is told once at each
REHEARSAL_PREFIX = "rehearsal-"  # accounts of the $100 rehearsal (ADR-035)
# Where each tradable instrument's signal comes from: the venue's own bars where they exist,
# otherwise the closest stored series (HFM CFDs have no stored bars).
AUTO_SIGNAL_SERIES: dict[str, str] = {
    "CFD:BTC/USD@HFM": "SPOT:BTC/USDT@BINANCE",
    "CFD:XAU/USD@HFM": "SPOT:PAXG/USDT@BINANCE",
    "CFD:XAU/USD@HFM_CENT": "SPOT:PAXG/USDT@BINANCE",  # paper, HFM Cent terms (S38)
    "SPOT:BTC/USDT@BINANCE": "SPOT:BTC/USDT@BINANCE",
    "SPOT:PAXG/USDT@BINANCE": "SPOT:PAXG/USDT@BINANCE",
}
# Binance is paused (the owner, 2026-11-04: "HFM gold only ... never use Binance gold prices as
# the execution reference"; ADR-037): no auto-trader acts on a market on these venues, or on one
# whose signal is their prices. Every record is kept; emptying this resumes them.
PAUSED_VENUES: frozenset[str] = frozenset({"BINANCE", "BINANCE_TESTNET"})


def paused(instrument_key: str) -> str | None:
    """Why the auto-trader does not act on this market now, or None."""
    for key in (instrument_key, AUTO_SIGNAL_SERIES.get(instrument_key, instrument_key)):
        venue = key.rsplit("@", 1)[-1]
        if venue in PAUSED_VENUES:
            return f"paused: it reads or trades {venue}, which the owner paused (gold only)"
    return None


# Care levels: the share of the owner's money a trade may lose at its stop.
CARE_LEVELS: dict[str, tuple[Decimal, str]] = {
    "CAREFUL": (Decimal("0.5"), "Careful — each trade risks at most 0.5 % of your money"),
    "NORMAL": (Decimal("1"), "Normal — each trade risks at most 1 % of your money"),
    "BOLD": (Decimal("2"), "Bold — each trade risks at most 2 % of your money"),
}
# A real-money daily proposal is decided just after 00:00 UTC (03:00 in Addis Ababa) and lasts
# through the owner's day (ADR-034); a simulated one keeps the policy's lifetime.
LIVE_ASK_TTL = timedelta(hours=18)
DAILY_STOP_TRADES = 3  # no new trades after a day's loss of three full losing trades
TOTAL_STOP_TRADES = 10  # it stops for good after losing ten trades' worth under one mandate
IN_FLIGHT = ("PROPOSED", "APPROVED", "EXECUTING", "REQUIRES_REAPPROVAL")  # entries that may fill
HALVE_AFTER = Decimal(5)  # trades' worth below its best result: half size from then on
RESTORE_BELOW = Decimal("2.5")  # back to full size once the drop is smaller than this
MONEY_TRADES_PER_DAY = 5
# The rules whose daily cap counts only the entries that filled (S139c, the owner's choice (b) of
# 2026-12-07): Robot B's. One real trade had used all five of its approvals that day, the others
# requoted or expired at Exness, and it was blocked from 09:03 UTC. An entry still on its way
# counts until it is known not to fill, so the cap is never passed. Every other rule counts its
# approved entries, as before. GC-1: Gold's Clock too, whose one trade a day may take a few tries
# in its first minute.
CAP_COUNTS_FILLS = frozenset({GOLD_M1, GOLD_CLOCK})
# The robots' own day (the owner's decisions of 2026-12-14, final), for both robots, on demo and
# on real alike: settings of each robot's rule, never of an account kind, so a switch to real
# money needs no change here.
# - No daily trade cap: they take every valid setup, all day.
# - The only daily stop is money lost in the day: Robot A 100 USD, Robot B 30 USD. After it, no
#   new trade until 00:00 UTC; a trade already open keeps its stop and target at the broker.
# - Losses in a row never stop them (the daily loss limit does that job). The account's own lock
#   after 10 losses in a row (the risk policy) stays, the last safety lock.
# Their sizing, their open trades at most, their stop for good below their best, one direction at
# a time, the news guard, the broker-held stop and target and every risk check are unchanged.
# S151c: Robots C and D have the same own day, with their daily stop a share of their balance at
# 00:00 UTC (``RULE_DAILY_LOSS_PCT``, the owner's answer of 2026-12-22), never a fixed amount:
# they are not in ``RULE_DAILY_LOSS_LIMIT``, and their stored daily term is a record only.
# GC-1: so does Gold's Clock, except that its rule is one trade a day, which its cap holds it to.
ROBOT_RULES = frozenset({GOLD_M1, GOLD_TREND_BUY, *SHARE_ROBOTS})
NO_DAILY_TRADE_CAP = ROBOT_RULES - {key for key, r in SHARE_ROBOTS.items() if r.a_day}
RULE_DAILY_LOSS_LIMIT: dict[str, Decimal] = {GOLD_M1: Decimal(30), GOLD_TREND_BUY: Decimal(100)}
RULE_DAILY_LOSS_PCT: dict[str, Decimal] = {key: r.day_pct for key, r in SHARE_ROBOTS.items()}
NO_LOSS_STREAK_STOP = ROBOT_RULES
MONEY_OPEN_POSITIONS = 2
# A CFD is held on margin, not paid in full (S60, the owner's choice of 2026-11-04): the
# auto-trader may hold up to this many times its money in a CFD (HFM asks 1/1,000 of the value as
# margin on the owner's demo). A guard, not a size: each trade is sized by the loss at its stop.
# Anything else (a spot coin) stays fully paid, as ADR-028 has it.
CFD_EXPOSURE = Decimal(10)
# The 1-minute rule's stop is 1.90 an ounce, so 2 USD of risk is one ounce: about 40 times a
# 100 USD amount. The owner chose it knowingly for the demo (2026-11-11, "Practice trades I
# approve": "the safety cap would be raised for the demo"). It can be granted on a demo only.
# Robot A on its own demo holds the same ounce (S110, the owner's "real demo orders at 1 oz"),
# granted on the second HFM demo only.
M1_EXPOSURE = Decimal(50)
# Robot B at 10 % of its balance a trade (S134, the owner's choice of 2026-12-04): about 4 to 5
# ounces a trade at its 2.00 stop, two at once, so up to about 400 times 100 USD of gold; the same
# ceiling as its demo's own margin limit in the risk policy (``gold.hfm_demo.ROBOT_B_LEVERAGE``).
M1_SHARE_EXPOSURE = Decimal(500)
SMALLEST_RISK = Decimal("0.01")  # a trade may risk a cent or more (was 1.00 before S60)
MAX_DAILY_TERM = Decimal(5000)  # a mandate's daily term at most, as granted


def exposure(
    instruments: Sequence[str],
    strategy_key: str | None = None,
    risk_pct: Decimal | None = None,
) -> Decimal:
    """How many times its money an auto-trader on these markets may hold: CFD_EXPOSURE when
    every one is a CFD, else 1 (fully paid); M1_EXPOSURE for the 1-minute gold rule and Robot A
    on its own demo (demo only: one ounce at 100 USD); M1_SHARE_EXPOSURE for the 1-minute rule
    above MAX_RISK (S134: Robot B at 10 % of its balance a trade, on its own demo only);
    M1_EXPOSURE for Robots C and D too (S151c, demo only: 500,000 USD of gold on Robot D's
    10,000, its own ceiling; each of them is held to its own demo's limits in the policy); 1 for
    Gold's Clock (GC-1: never more gold than its own money can pay)."""
    if strategy_key == GOLD_CLOCK:
        return Decimal(1)
    if strategy_key == GOLD_M1 and risk_pct is not None and risk_pct > MAX_RISK:
        return M1_SHARE_EXPOSURE
    if strategy_key in (GOLD_M1, GOLD_TREND_BUY) or strategy_key in ROBOTS_CD:
        return M1_EXPOSURE
    return (
        CFD_EXPOSURE
        if instruments and all(k.startswith("CFD:") for k in instruments)
        else Decimal(1)
    )


Mode = Literal["AUTO", "ASK"]


class MandateTerms(BaseModel):
    """What the owner grants. Conservative bounds; the database checks them again."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    account_alias: str = Field(min_length=2, max_length=42)
    strategy_key: str
    instruments: tuple[str, ...] = Field(min_length=1, max_length=5)
    max_loss_per_trade: Decimal = Field(gt=0, le=1000)
    max_trades_per_day: int = Field(ge=1, le=20)
    max_open_positions: int = Field(ge=1, le=5)
    daily_loss_limit: Decimal = Field(gt=0, le=MAX_DAILY_TERM)
    # 90 days at most, except the gold reading on the HFM demo: it runs until the owner stops
    # it (S67, "no unnecessary expiry"), on virtual money only (checked at the grant).
    days: int = Field(ge=1, le=3650)
    # Granted from money (migration 0012): the money it may use and the care level.
    capital: Decimal | None = Field(default=None, gt=0, le=1_000_000)
    risk_pct: Decimal | None = Field(default=None, ge=Decimal("0.1"), le=GOLD_TREND_MAX_RISK)
    mode: Mode = "AUTO"
    # Migration 0013: the most it may lose in total; ten trades' worth when not given.
    total_loss_limit: Decimal | None = Field(default=None, gt=0, le=1_000_000)
    timeframe: Timeframe = HOURLY  # migration 0015
    # Migration 0019 (S49): the run renews itself on the same terms when it ends (the $100
    # rehearsal on simulated money only).
    auto_renew: bool = False

    @model_validator(mode="after")
    def _risk_within_the_rule(self) -> MandateTerms:
        if self.risk_pct is not None and self.risk_pct > max_risk(self.strategy_key):
            raise ValueError(
                f"the risk per trade must be at most {max_risk(self.strategy_key):f} %"
            )
        return self

    @property
    def total_limit(self) -> Decimal:
        return self.total_loss_limit or self.max_loss_per_trade * TOTAL_STOP_TRADES


def _share(money: Decimal, pct: Decimal) -> Decimal:
    """``pct`` of ``money``, in cents rounded down: never a cent more than the % (S151c)."""
    return (money * pct / 100).quantize(Decimal("0.01"), ROUND_DOWN)


def share_day_term(capital: Decimal, day_pct: Decimal) -> Decimal:
    """A share robot's stored daily term (``SHARE_ROBOTS``): its daily % of its START money, at
    most the term's ceiling (``MAX_DAILY_TERM``). A record of START only: their daily stop is their
    % of their balance at 00:00 UTC (R08, ``trend_cd.day_room``), never this (S151c)."""
    return min(_share(capital, day_pct), MAX_DAILY_TERM)


def max_risk(strategy_key: str) -> Decimal:
    """The most a trade may risk, in % of the money: 5, or 15 for the daily gold robot (S75), or
    30 for Robot A on its own HFM demo (S110), or 10 for Robot B on its own demo (S134), or 2 and
    10 for Robots C and D on theirs (S151c), or 0.5 for Gold's Clock (GC-1)."""
    if strategy_key in SHARE_ROBOTS:
        return SHARE_ROBOTS[strategy_key].risk_pct
    return {
        GOLD_DAILY: GOLD_DAILY_MAX_RISK,
        GOLD_TREND_BUY: GOLD_TREND_MAX_RISK,
        GOLD_M1: GOLD_M1_MAX_RISK,
    }.get(strategy_key, MAX_RISK)


def terms_from_money(
    *,
    account_alias: str,
    money: Decimal,
    care: str,
    mode: Mode,
    instruments: tuple[str, ...],
    strategy_key: str = "turtle_20_10",
    timeframe: Timeframe = HOURLY,
    days: int | None = None,
    risk_pct: Decimal | None = None,
    open_positions: int | None = None,
    daily_loss: Decimal | None = None,
    total_loss: Decimal | None = None,
) -> MandateTerms:
    """The owner says how much money and how careful; the limits follow from that. Since S60
    they may also say the risk per trade (``risk_pct``, 0.1 to 5 %, instead of a care level),
    the most positions open at once (1 to 5) and the most a day may lose (from one trade's
    worth to the total stop). Since S110 also the total stop (``total_loss``: from one trade's
    worth to ten; ten trades' worth when not given)."""
    if risk_pct is None:
        if care not in CARE_LEVELS:
            raise ConflictError(f"unknown care level {care}")
        pct = CARE_LEVELS[care][0]
    elif not Decimal("0.1") <= risk_pct <= max_risk(strategy_key):
        raise ConflictError(
            f"the risk per trade must be between 0.1 % and {max_risk(strategy_key):f} %"
        )
    else:
        pct = risk_pct
    per_trade = (money * pct / 100).quantize(Decimal("0.01"), ROUND_DOWN)
    if per_trade < SMALLEST_RISK:
        raise ConflictError("that is too little money: a trade could risk less than 0.01")
    if open_positions is not None and not 1 <= open_positions <= 5:
        raise ConflictError("the most positions open at once must be 1 to 5")
    total = per_trade * TOTAL_STOP_TRADES
    if total_loss is not None:
        if not per_trade <= total_loss <= total:
            raise ConflictError(
                f"the total stop must be from {per_trade:,.2f} (one trade's worth) to "
                f"{total:,.2f} (ten trades' worth)"
            )
        total = total_loss
    if daily_loss is not None and not per_trade <= daily_loss <= total:
        raise ConflictError(
            f"the most a day may lose must be from {per_trade:,.2f} (one trade's worth) to "
            f"{total:,.2f} (the total stop)"
        )
    return MandateTerms(
        account_alias=account_alias,
        strategy_key=strategy_key,
        instruments=instruments,
        max_loss_per_trade=per_trade,
        max_trades_per_day=MONEY_TRADES_PER_DAY,
        max_open_positions=open_positions or MONEY_OPEN_POSITIONS,
        daily_loss_limit=daily_loss if daily_loss is not None else per_trade * DAILY_STOP_TRADES,
        days=days or DEFAULT_DAYS[timeframe],
        capital=money,
        risk_pct=pct,
        mode=mode,
        total_loss_limit=total,
        timeframe=timeframe,
    )


@dataclass(frozen=True)
class Mandate:
    id: uuid.UUID
    account_id: uuid.UUID
    strategy_key: str
    timeframe: str
    instruments: tuple[str, ...]
    max_loss_per_trade: Decimal
    max_trades_per_day: int
    max_open_positions: int
    daily_loss_limit: Decimal
    status: str
    granted_by: uuid.UUID
    granted_at: datetime
    expires_at: datetime
    ended_at: datetime | None
    end_reason: str | None
    capital: Decimal | None = None
    risk_pct: Decimal | None = None
    mode: str = "AUTO"
    total_loss_limit: Decimal | None = None
    auto_renew: bool = False  # S49: it renews itself when it ends
    renews: uuid.UUID | None = None  # S49: the run it continues, renewed by itself

    def active(self, now: datetime) -> bool:
        return self.status == "ACTIVE" and self.expires_at > now

    @property
    def bars(self) -> str:
        """The bars its rule runs on, in words."""
        return TIMEFRAMES.get(self.timeframe, self.timeframe)

    @property
    def total_limit(self) -> Decimal:
        """The most it may lose in total; ten trades' worth for mandates granted before 0013."""
        return self.total_loss_limit or self.max_loss_per_trade * TOTAL_STOP_TRADES

    @property
    def day_limit(self) -> Decimal:
        """Its daily loss limit: its rule's own (``RULE_DAILY_LOSS_LIMIT``: Robot A 100 USD,
        Robot B 30 USD, the owner's decisions of 2026-12-14), else the term as granted. The
        stored term is kept."""
        return RULE_DAILY_LOSS_LIMIT.get(self.strategy_key, self.daily_loss_limit)

    @property
    def total_stops(self) -> bool:
        """Whether its total loss limit stops it for good (``stop_due``, ``entry_refusal``):
        every rule's, except Robots C's and D's, whose only stop for good is their own 50 % /
        80 % below their best (``trend_cd.breaker``, R08's drawdown on their demo's own row; the
        owner's answers of 2026-12-22), and Gold's Clock's (15 %, the owner's of 2027-01-02).
        Their stored total is a record of START (S151c, the reviews: a START below 5,000 for D
        would else be ended by it first)."""
        return self.strategy_key not in SHARE_ROBOTS

    @property
    def own_day(self) -> bool:
        """One of the robots (``ROBOT_RULES``): its daily loss limit its only daily stop, losses in
        a row never a stop (the owner's decisions of 2026-12-14)."""
        return self.strategy_key in ROBOT_RULES

    @property
    def daily_cap(self) -> int | None:
        """Its trades a day at most; None for a rule without a daily cap (``NO_DAILY_TRADE_CAP``,
        the robots': the owner's decision of 2026-12-14; Gold's Clock's rule is one a day). The
        stored term is kept as granted."""
        return None if self.strategy_key in NO_DAILY_TRADE_CAP else self.max_trades_per_day

    @property
    def money_cap(self) -> Decimal | None:
        """The most its open trades may be worth: its money, times ``exposure`` for CFDs."""
        if self.capital is None:
            return None
        return self.capital * exposure(self.instruments, self.strategy_key, self.risk_pct)


def _mandate(row: Any) -> Mandate:
    return Mandate(
        id=row.id,
        account_id=row.account_id,
        strategy_key=row.strategy_key,
        timeframe=row.timeframe,
        instruments=tuple(row.instruments),
        max_loss_per_trade=row.max_loss_per_trade,
        max_trades_per_day=row.max_trades_per_day,
        max_open_positions=row.max_open_positions,
        daily_loss_limit=row.daily_loss_limit,
        status=row.status,
        granted_by=row.granted_by,
        granted_at=row.granted_at,
        expires_at=row.expires_at,
        ended_at=row.ended_at,
        end_reason=row.end_reason,
        capital=row.capital,
        risk_pct=row.risk_pct,
        mode=row.mode,
        total_loss_limit=row.total_loss_limit,
        auto_renew=row.auto_renew,
        renews=row.renews,
    )


async def get_mandate(conn: AsyncConnection, mandate_id: uuid.UUID) -> Mandate:
    row = (
        await conn.execute(select(trading_mandates).where(trading_mandates.c.id == mandate_id))
    ).first()
    if row is None:
        raise NotFoundError("unknown mandate")
    return _mandate(row)


async def active_mandates(conn: AsyncConnection, now: datetime) -> list[Mandate]:
    """Oldest first, so every page and report lists them in the same order."""
    rows = await conn.execute(
        select(trading_mandates)
        .where(trading_mandates.c.status == "ACTIVE", trading_mandates.c.expires_at > now)
        .order_by(trading_mandates.c.granted_at, trading_mandates.c.id)
    )
    return [_mandate(r) for r in rows]


async def ended_runs(conn: AsyncConnection) -> list[Mandate]:
    """Runs that ended at their expiry on simulated money whose rule may still hold a trade
    that nothing takes over (S50): no later run on the account with the same rule on the same
    market (a later run of another rule leaves this one's trade on its own), and not a run that
    renews itself (S49: its renewal takes the trade over, or the owner is told why not). A run
    the owner ended, or one that stopped itself for good (which needs nothing open), is not
    among them; neither is real money, which ends with its activation (ADR-034)."""
    tm, later = trading_mandates, trading_mandates.alias("later")
    rows = await conn.execute(
        select(tm)
        .join(accounts, accounts.c.id == tm.c.account_id)
        .where(
            tm.c.status == "EXPIRED",
            accounts.c.kind.in_(sorted(SIMULATED_ACCOUNT_KINDS)),
            ~exists().where(
                later.c.account_id == tm.c.account_id,
                later.c.granted_at > tm.c.granted_at,
                later.c.strategy_key == tm.c.strategy_key,
                later.c.instruments.overlap(tm.c.instruments),
            ),
            or_(
                tm.c.auto_renew.is_(False),
                exists().where(mandate_renewal_stops.c.mandate_id == tm.c.id),
            ),
        )
        .order_by(tm.c.granted_at, tm.c.id)
    )
    return [_mandate(r) for r in rows]


async def recent_mandates(
    conn: AsyncConnection, limit: int = 5, *, account_id: uuid.UUID | None = None
) -> list[Mandate]:
    """Newest first; only ``account_id``'s when given."""
    q = select(trading_mandates)
    if account_id is not None:
        q = q.where(trading_mandates.c.account_id == account_id)
    rows = await conn.execute(q.order_by(trading_mandates.c.granted_at.desc()).limit(limit))
    return [_mandate(r) for r in rows]


def proposal_ttl(account_kind: str, timeframe: str) -> timedelta | None:
    """How long an auto-trader proposal lasts: through the owner's day for a real-money daily
    one (ADR-034), else the risk policy's lifetime (None)."""
    if account_kind not in SIMULATED_ACCOUNT_KINDS and timeframe == DAILY:
        return LIVE_ASK_TTL
    return None


async def grant(
    conn: AsyncConnection,
    *,
    principal: Principal,
    terms: MandateTerms,
    now: datetime,
    settings: Settings,
    replace: bool = False,
    rehearsal: bool = False,
) -> uuid.UUID:
    """The owner grants a mandate (APPROVE_TRADE with a fresh authenticator code).
    ``replace``: end the account's active mandate first, in the same transaction.
    ``rehearsal``: the grant comes from the $100 rehearsal (``trading.rehearsal``), the only
    path that may grant on a rehearsal account, so its floor and terms cannot be bypassed."""
    require(principal, Capability.APPROVE_TRADE, now=now, settings=settings)
    return await _grant(
        conn,
        owner=principal.user_id,
        actor=principal.actor,
        terms=terms,
        now=now,
        settings=settings,
        replace=replace,
        rehearsal=rehearsal,
    )


async def grant_approved_in_advance(
    conn: AsyncConnection,
    *,
    owner: uuid.UUID,
    actor: Actor,
    terms: MandateTerms,
    now: datetime,
    settings: Settings,
    replace: bool = False,
) -> uuid.UUID:
    """A grant the owner approved in advance with their code (S111, ``gold.robot_setup``: a robot
    started the moment its own demo is ready), carried out later by the worker: a robot's rule
    only (``ROBOT_RULES``), and only while that owner may still approve trades (as a rehearsal's
    renewal, S49). Every check of a grant runs as for the owner's own."""
    if terms.strategy_key not in ROBOT_RULES:
        raise ConflictError("only a robot is started from an approval given in advance")
    row = (
        await conn.execute(select(users.c.is_active, users.c.roles).where(users.c.id == owner))
    ).first()
    if (
        row is None
        or not row.is_active
        or Capability.APPROVE_TRADE not in capabilities_for_roles(row.roles)
    ):
        raise ConflictError("the owner who approved the start can no longer approve trades")
    return await _grant(
        conn,
        owner=owner,
        actor=actor,
        terms=terms,
        now=now,
        settings=settings,
        replace=replace,
        rehearsal=False,
    )


async def _grant(
    conn: AsyncConnection,
    *,
    owner: uuid.UUID,
    actor: Actor,
    terms: MandateTerms,
    now: datetime,
    settings: Settings,
    replace: bool,
    rehearsal: bool,
) -> uuid.UUID:
    if terms.account_alias.startswith(REHEARSAL_PREFIX) != rehearsal:
        raise ConflictError(
            "a $100 rehearsal account is started and renewed only from Start with $100"
            if not rehearsal
            else "the rehearsal's grant must be for its own account"
        )
    if terms.auto_renew and not rehearsal:
        raise ConflictError("only a $100 rehearsal renews itself")
    account = await get_account(conn, alias=terms.account_alias)
    activation = None
    if account.kind not in SIMULATED_ACCOUNT_KINDS:
        # Real money (ADR-034): it only ever asks, on daily bars, within the owner's live
        # activation (the database also refuses AUTO, no activation, money above its cap and
        # an expiry past its own; migration 0016). The authority lock keeps a revoke that is
        # under way from missing this grant.
        await get_state(conn, lock="share")
        activation = await live.active_activation(conn, account.id, now)
        if (
            account.kind != "LIVE"
            or terms.mode != "ASK"
            or terms.timeframe != DAILY
            or activation is None
        ):
            raise PermissionDeniedError(
                "on a real-money account the auto-trader may only ask before each trade, on "
                "daily bars, within your live activation"
            )
        if terms.capital is None or terms.capital > activation.cap:
            raise ConflictError(
                f"the money for the auto-trader cannot be more than the live activation's cap "
                f"({activation.cap:,.2f})"
            )
    if account.status != "ACTIVE":
        raise ConflictError(f"account {account.alias} is {account.status}")
    if terms.strategy_key not in AUTO_RULES:
        raise ConflictError(f"rule {terms.strategy_key} is not available to the auto-trader")
    if terms.strategy_key in ENDED_RULES:
        raise ConflictError(
            f"the owner closed this rule ({AUTO_RULES[terms.strategy_key]}): its record is kept, "
            "and no run of it starts again"
        )
    gold = terms.strategy_key in (GOLD_READING, GOLD_DAILY, GOLD_M1, GOLD_TREND_BUY) or (
        terms.strategy_key in SHARE_ROBOTS
    )
    owner_of = own_rule(account.broker_adapter)
    if owner_of is not None and terms.strategy_key != owner_of:  # S151c: its robot's alone
        raise ConflictError(
            f"this demo account is {SHARE_ROBOTS[owner_of].label}'s own, on "
            f"{SHARE_ROBOTS[owner_of].terminal}: it takes no other rule"
        )
    cd = SHARE_ROBOTS.get(terms.strategy_key)
    if cd is not None and (
        account.kind != "SANDBOX"
        or account.broker_adapter != cd.adapter
        or terms.timeframe != HOURLY
        or terms.mode != "AUTO"
        or set(terms.instruments) != {ROBOT_CD_GOLD}
        or terms.capital is None
        or terms.risk_pct != cd.risk_pct
        or terms.max_open_positions != 1
        or terms.max_loss_per_trade != cd.loss_cap
        or terms.daily_loss_limit != share_day_term(terms.capital, cd.day_pct)
        or terms.total_loss_limit != terms.capital
        or terms.days != UNTIL_STOPPED_DAYS
        or terms.auto_renew
        or (cd.a_day is not None and terms.max_trades_per_day != cd.a_day)
        or (terms.strategy_key == GOLD_CLOCK and owner_of != GOLD_CLOCK)  # M1 is still its rule
    ):
        raise ConflictError(
            f"{cd.label} trades Exness gold automatically, on its own demo account on "
            f"{cd.terminal} only, on the terms its START sets ({cd.risk_pct:f} % of its balance "
            f"a trade, at most {cd.loss_cap:,.2f}, one trade at a time)"
        )
    if terms.strategy_key == GOLD_TREND_BUY and (
        terms.timeframe != HOURLY
        or terms.mode != "AUTO"
        or account.broker_adapter not in ROBOT_A_ADAPTERS
        or set(terms.instruments) != {ROBOT_A_GOLD[account.broker_adapter]}
        or account.kind != "SANDBOX"
    ):
        raise ConflictError(
            "Robot A trades its own broker's gold automatically, on its own demo account "
            "on terminal 2 only"
        )
    if terms.strategy_key == GOLD_M1 and (
        terms.timeframe != HOURLY
        or account.broker_adapter not in ROBOT_B_GOLD
        or set(terms.instruments) != {ROBOT_B_GOLD[account.broker_adapter]}
        or account.kind != "SANDBOX"
    ):
        raise ConflictError(
            "Robot B trades its own broker's gold, on its own demo account on terminal 1 only"
        )
    if terms.strategy_key == GOLD_READING and (
        terms.timeframe != HOURLY
        or not set(terms.instruments) <= GOLD_READING_MARKETS
        or account.broker_adapter not in GOLD_READING_ADAPTERS
        or account.kind != "SANDBOX"
    ):
        raise ConflictError("the gold reading trades gold on a demo account only")
    if terms.strategy_key == GOLD_DAILY and (
        terms.timeframe != DAILY
        or terms.mode != "AUTO"
        or not set(terms.instruments) <= GOLD_READING_MARKETS
        or account.broker_adapter != GOLD_DAILY_ADAPTER
        or account.kind != "SANDBOX"
    ):
        raise ConflictError(
            "the daily gold robot trades gold automatically, on the second demo account only"
        )
    if terms.days > MAX_DAYS and not (gold and account.kind in SIMULATED_ACCOUNT_KINDS):
        raise ConflictError(f"a mandate lasts at most {MAX_DAYS} days")
    if not gold and terms.strategy_key not in RULES_BY_TIMEFRAME[terms.timeframe]:
        raise ConflictError(
            f"rule {AUTO_RULES[terms.strategy_key]} does not run on {TIMEFRAMES[terms.timeframe]}"
        )
    if terms.timeframe == DAILY and terms.mode == "ASK" and activation is None:
        raise ConflictError(
            "ask-first works with hourly rules only: a daily rule decides just after 00:00 UTC "
            "and its proposal would expire before you could answer"
        )
    for key in terms.instruments:
        # S125 (ADR-046): the robots read their own broker's candles (``hfm_candles.FEED``),
        # Exness's since the move; the other rules read a stored series.
        if key not in AUTO_SIGNAL_SERIES and not (gold and key in ROBOT_OWN_SERIES):
            raise ConflictError(f"{key} has no signal series for the auto-trader")
        inst = await md.instrument_by_key(conn, key)
        if inst.venue_key != account.venue_key or not inst.tradable:
            raise ConflictError(f"{key} is not tradable on {account.alias}")
    current = (
        await conn.execute(
            select(trading_mandates.c.id, trading_mandates.c.strategy_key).where(
                trading_mandates.c.account_id == account.id, trading_mandates.c.status == "ACTIVE"
            )
        )
    ).first()
    existing = current.id if current is not None else None
    if existing is not None and not replace:
        raise ConflictError("this account already has an active mandate; revoke it first")
    if terms.total_limit < terms.max_loss_per_trade:
        raise ConflictError("the total loss limit must allow at least one full losing trade")
    if terms.capital is not None:
        equity = (await account_state(conn, account, now)).equity
        if equity is not None and terms.capital > equity:
            raise ConflictError(
                f"{account.alias} holds {equity:,.2f}; the money for the auto-trader cannot be more"
            )
        if cd is not None and terms.capital != equity:
            # S151c (the review): its total stop is its money, and its stop for good counts from
            # its demo's best; with less than the whole balance the total stop would end it
            # first (5,000 of 10,000: 49 % down), against the owner's "only 50 % / 80 %".
            # GC-1: Gold's Clock the same, and its size is a share of the whole balance.
            raise ConflictError(
                f"{cd.label} starts with its demo's whole balance ("
                + ("not known now" if equity is None else f"{equity:,.2f}")
                + f"), not {terms.capital:,.2f}"
            )
    if existing is not None:
        await end(
            conn,
            mandate_id=existing,
            status="REVOKED",
            by=actor,
            reason=REPLACED_REASON,
            now=now,
            replaced=True,
        )
    expires = now + timedelta(days=terms.days)
    if activation is not None:  # it ends when real money does
        expires = min(expires, activation.expires_at)
    return await _insert(
        conn,
        account,
        terms,
        granted_by=owner,
        actor=actor,
        now=now,
        expires=expires,
        replaced=None if current is None else current.strategy_key,
    )


async def _insert(
    conn: AsyncConnection,
    account: Account,
    terms: MandateTerms,
    *,
    granted_by: uuid.UUID,
    actor: Actor,
    now: datetime,
    expires: datetime,
    renews: Mandate | None = None,
    replaced: str | None = None,
) -> uuid.UUID:
    """Store a granted (or renewed) mandate, record it and tell the owner. ``replaced``: the
    rule of the mandate this one replaced at once, if any."""
    mandate_id = uuid7()
    await conn.execute(
        trading_mandates.insert().values(
            id=mandate_id,
            account_id=account.id,
            strategy_key=terms.strategy_key,
            timeframe=terms.timeframe,
            instruments=list(terms.instruments),
            max_loss_per_trade=terms.max_loss_per_trade,
            max_trades_per_day=terms.max_trades_per_day,
            max_open_positions=terms.max_open_positions,
            daily_loss_limit=terms.daily_loss_limit,
            status="ACTIVE",
            granted_by=granted_by,
            granted_at=now,
            expires_at=expires,
            capital=terms.capital,
            risk_pct=terms.risk_pct,
            mode=terms.mode,
            total_loss_limit=terms.total_limit,
            auto_renew=terms.auto_renew,
            renews=renews.id if renews is not None else None,
        )
    )
    fields = account_fields(account.alias, account.kind, account.broker_adapter)
    await record(
        conn,
        action="mandate.renewed" if renews is not None else "mandate.granted",
        actor=actor,
        occurred_at=now,
        entity_type="mandate",
        entity_id=mandate_id,
        payload={
            **terms.model_dump(mode="json"),
            "total_loss_limit": str(terms.total_limit),  # as stored, also when not given
            **fields,
            "expires_at": expires,
            **({"renews": str(renews.id)} if renews is not None else {}),
        },
    )
    cd_words = SHARE_ROBOTS.get(terms.strategy_key)  # S151c: the share robots' own words
    started = (
        f"Your $100 rehearsal on {fields['account_ref']} renewed itself, as you chose when you "
        f"started it: a new run until {expires:%Y-%m-%d %H:%M} UTC"
        if renews is not None
        else f"Settings changed for {fields['account_ref']}; the auto-trader stays ON until "
        f"{expires:%Y-%m-%d %H:%M} UTC"
        if replaced == terms.strategy_key
        else f"Auto-trader ON for {fields['account_ref']} until {expires:%Y-%m-%d %H:%M} UTC, "
        f"replacing the earlier one ({AUTO_RULES.get(replaced, replaced)})"
        if replaced is not None
        else f"Auto-trader ON for {fields['account_ref']} until {expires:%Y-%m-%d %H:%M} UTC"
    )
    await notify_owners(
        conn,
        kind="mandate_changed",
        now=now,
        dedup_key=f"mandate:{mandate_id}:granted",
        payload={
            **fields,
            "text": (
                started
                + (f", with {terms.capital:,.2f} of your money" if terms.capital else "")
                + (
                    ". It asks you before each trade (TIME TO TRADE)."
                    if terms.mode == "ASK"
                    else ". It trades by itself."
                )
                + f" Rule {AUTO_RULES[terms.strategy_key]}"
                + (
                    ""
                    if terms.strategy_key == GOLD_M1 or terms.strategy_key in SHARE_ROBOTS
                    else f" on {TIMEFRAMES[terms.timeframe]}"
                )
                + f", {', '.join(friendly(k) for k in terms.instruments)}; at most "
                + (  # Robots C's and D's share is in their rule's name
                    f"{cd_words.risk_pct:f} % of its balance lost a trade and never above "
                    f"{terms.max_loss_per_trade:,.2f}, "
                    if cd_words is not None and terms.strategy_key not in ROBOTS_CD
                    else f"{terms.max_loss_per_trade:,.2f} loss per trade, "
                )
                + (
                    "no daily trade cap"
                    if terms.strategy_key in NO_DAILY_TRADE_CAP
                    else "one trade a day"
                    if terms.max_trades_per_day == 1
                    else f"{terms.max_trades_per_day} trades a day"
                )
                + f", {terms.max_open_positions} open positions; "
                + (
                    f"no new trades in a day after losing {cd_words.day_pct:f} % of its balance "
                    f"at 00:00 UTC; it stops for good {cd_words.stop_pct:f} % below its best."
                    if cd_words is not None
                    else "no new trades after a "
                    f"{RULE_DAILY_LOSS_LIMIT.get(terms.strategy_key, terms.daily_loss_limit):,.2f} "
                    "loss in a day; it stops for good after losing "
                    f"{terms.total_limit:,.2f} in total."
                )
                + (" It renews itself when it ends." if terms.auto_renew else "")
            ),
        },
    )
    return mandate_id


async def renewal_stopped(conn: AsyncConnection, mandate_id: uuid.UUID) -> bool:
    found = await conn.scalar(
        select(mandate_renewal_stops.c.mandate_id).where(
            mandate_renewal_stops.c.mandate_id == mandate_id
        )
    )
    return found is not None


async def _lock(conn: AsyncConnection, mandate_id: uuid.UUID) -> Mandate:
    """The mandate, its row locked to the end of the transaction: a renewal and a "stop
    renewing" of the same run wait for each other, so neither misses the other."""
    row = (
        await conn.execute(
            select(trading_mandates).where(trading_mandates.c.id == mandate_id).with_for_update()
        )
    ).first()
    if row is None:
        raise NotFoundError("unknown mandate")
    return _mandate(row)


async def _successor(conn: AsyncConnection, mandate_id: uuid.UUID) -> uuid.UUID | None:
    found = await conn.scalar(
        select(trading_mandates.c.id).where(trading_mandates.c.renews == mandate_id)
    )
    return uuid.UUID(str(found)) if found is not None else None


async def renew(
    conn: AsyncConnection, prev: Mandate, terms: MandateTerms, now: datetime
) -> uuid.UUID:
    """Continue ``prev``, a $100 rehearsal's run that expired with renewal chosen by the owner
    when it was granted (S49): a new run on ``terms`` (the same rule, from the money held now,
    never a lower floor), granted under that choice; it takes over any trade the rule still
    holds. The database checks again that it keeps the owner's terms (migration 0019)."""
    prev = await _lock(conn, prev.id)  # a "stop renewing" under way decides first
    if not prev.auto_renew or prev.status != "EXPIRED":
        raise ConflictError(
            "only a run that ended at its expiry, with renewal chosen, renews itself"
        )
    if (
        not terms.auto_renew
        or terms.strategy_key != prev.strategy_key
        or terms.timeframe != prev.timeframe
        or terms.instruments != prev.instruments
        or terms.mode != prev.mode
    ):
        raise ConflictError("a renewal keeps the run's own terms")
    if await renewal_stopped(conn, prev.id):
        raise ConflictError("you stopped this run's renewal")
    if await _successor(conn, prev.id) is not None:
        raise ConflictError("this run has already been renewed")
    account = await get_account(conn, account_id=prev.account_id)
    if account.kind != "PAPER" or not account.alias.startswith(REHEARSAL_PREFIX):
        raise ConflictError("only a $100 rehearsal on simulated money renews itself")
    if account.status != "ACTIVE":
        raise ConflictError(f"account {account.alias} is {account.status}")
    if terms.strategy_key not in RULES_BY_TIMEFRAME.get(terms.timeframe, ()):
        raise ConflictError(f"rule {terms.strategy_key} is no longer offered on these bars")
    for key in terms.instruments:
        inst = await md.instrument_by_key(conn, key)
        if inst.venue_key != account.venue_key or not inst.tradable:
            raise ConflictError(f"{key} is not tradable on {account.alias} now")
    owner = (
        await conn.execute(
            select(users.c.is_active, users.c.roles).where(users.c.id == prev.granted_by)
        )
    ).first()
    if (
        owner is None
        or not owner.is_active
        or Capability.APPROVE_TRADE not in capabilities_for_roles(owner.roles)
    ):
        raise ConflictError("the owner who chose renewal can no longer approve trades")
    running = await conn.scalar(
        select(trading_mandates.c.id).where(
            trading_mandates.c.account_id == account.id, trading_mandates.c.status == "ACTIVE"
        )
    )
    if running is not None:
        raise ConflictError("the rehearsal is already running")
    return await _insert(
        conn,
        account,
        terms,
        granted_by=prev.granted_by,
        actor=RENEW_ACTOR,
        now=now,
        expires=now + timedelta(days=terms.days),
        renews=prev,
    )


async def stop_renewing(
    conn: AsyncConnection,
    *,
    principal: Principal,
    mandate_id: uuid.UUID,
    reason: str,
    now: datetime,
) -> uuid.UUID:
    """The owner stops a rehearsal from renewing itself (S49): the run (or, if it has just
    renewed itself, the run that continues it) goes on to its end and is not renewed. Like
    stopping, it only removes authority, so no fresh code is needed. Returns the run stopped."""
    if not principal.has(Capability.APPROVE_TRADE):
        raise PermissionDeniedError("missing capability APPROVE_TRADE")
    m = await _lock(conn, mandate_id)
    while (later := await _successor(conn, m.id)) is not None:  # renewed meanwhile
        m = await _lock(conn, later)
    if not m.auto_renew:
        raise ConflictError("this run does not renew itself")
    if await renewal_stopped(conn, m.id):
        raise ConflictError("its renewal is already stopped")
    await conn.execute(
        mandate_renewal_stops.insert().values(
            mandate_id=m.id,
            stopped_by=principal.user_id,
            stopped_at=now,
            reason=reason.strip()[:500] or "stopped by the owner",
        )
    )
    account = await get_account(conn, account_id=m.account_id)
    await record(
        conn,
        action="mandate.renewal_stopped",
        actor=principal.actor,
        occurred_at=now,
        entity_type="mandate",
        entity_id=m.id,
        payload=account_fields(account.alias, account.kind, account.broker_adapter),
    )
    return m.id


async def end(
    conn: AsyncConnection,
    *,
    mandate_id: uuid.UUID,
    status: str,
    by: Actor,
    reason: str,
    now: datetime,
    replaced: bool = False,
    quiet: bool = False,
) -> bool:
    """End an active mandate (REVOKED, EXPIRED or STOPPED). False if it had already ended.
    ``replaced``: new settings take its place at once; the owner hears one "settings changed"
    from the new one, not "OFF" and then "ON" (the owner, 2026-11-04). ``quiet``: audited, told
    to no one (S139b: a dormant broker's run, whose broker stays out of sight)."""
    ended = await conn.execute(
        update(trading_mandates)
        .where(trading_mandates.c.id == mandate_id, trading_mandates.c.status == "ACTIVE")
        .values(status=status, ended_at=now, ended_by=f"{by.type.value}:{by.id}", end_reason=reason)
    )
    if ended.rowcount != 1:
        return False
    m = await get_mandate(conn, mandate_id)
    a = await get_account(conn, account_id=m.account_id)
    fields = account_fields(a.alias, a.kind, a.broker_adapter)
    await record(
        conn,
        action=f"mandate.{status.lower()}",
        actor=by,
        occurred_at=now,
        entity_type="mandate",
        entity_id=mandate_id,
        payload={"reason": reason, **fields},
    )
    if a.kind not in SIMULATED_ACCOUNT_KINDS:  # real money: its waiting proposals end with it
        await live.end_asked_proposals(
            conn,
            mandate_id=mandate_id,
            reason=f"the real-money auto-trader stopped ({status.lower()}: {reason})",
            now=now,
        )
    if replaced or quiet:
        return True
    await notify_owners(
        conn,
        kind="mandate_changed",
        now=now,
        dedup_key=f"mandate:{mandate_id}:{status}",
        payload={
            **fields,
            "text": f"Auto-trader OFF for {fields['account_ref']} ({status.lower()}: {reason}). "
            "No new auto trades; open positions keep their stop and are yours to manage.",
        },
    )
    return True


async def revoke(
    conn: AsyncConnection,
    *,
    principal: Principal,
    mandate_id: uuid.UUID,
    reason: str,
    now: datetime,
) -> bool:
    """Revoking only removes authority, so no fresh code is needed."""
    if not principal.has(Capability.APPROVE_TRADE):
        raise PermissionDeniedError("missing capability APPROVE_TRADE")
    return await end(
        conn,
        mandate_id=mandate_id,
        status="REVOKED",
        by=principal.actor,
        reason=reason[:500] or "revoked by the owner",
        now=now,
    )


async def expire_due(conn: AsyncConnection, now: datetime) -> int:
    ids = [
        r.id
        for r in await conn.execute(
            select(trading_mandates.c.id).where(
                trading_mandates.c.status == "ACTIVE", trading_mandates.c.expires_at <= now
            )
        )
    ]
    for mid in ids:
        await end(conn, mandate_id=mid, status="EXPIRED", by=ACTOR, reason="expired", now=now)
    return len(ids)


async def remind_renewals(conn: AsyncConnection, now: datetime) -> int:
    """Tell the owner, once at each of ``RENEW_REMINDERS`` days before the end, that a mandate
    is ending: a daily rule's trade can outlive it, and an ended mandate opens nothing new
    (open trades keep their stop). Only mandates granted for longer than that are reminded."""
    told = 0
    for m in await active_mandates(conn, now):
        left = m.expires_at - now
        for days in RENEW_REMINDERS:  # the nearest reminder that is due
            if left > timedelta(days=days) or m.expires_at - m.granted_at <= timedelta(days=days):
                continue
            a = await get_account(conn, account_id=m.account_id)
            fields = account_fields(a.alias, a.kind, a.broker_adapter)
            await notify_owners(
                conn,
                kind="mandate_changed",
                now=now,
                dedup_key=f"mandate:{m.id}:renew:{days}",
                payload={
                    **fields,
                    "text": (
                        f"Your auto-trader on {fields['account_ref']} ends on "
                        f"{m.expires_at:%Y-%m-%d %H:%M} UTC and then renews itself, as you "
                        "chose: a trade it still holds is taken over by the new run. To stop "
                        "that, use Stop renewing on Start with $100."
                        if m.auto_renew and not await renewal_stopped(conn, m.id)
                        else f"Your auto-trader on {fields['account_ref']} ends on "
                        f"{m.expires_at:%Y-%m-%d %H:%M} UTC. To keep it running, renew it under "
                        + (
                            "Start with $100"
                            if a.alias.startswith(REHEARSAL_PREFIX)
                            else "Auto-trader → Change money or settings"
                        )
                        + ", with your code. A trade still open then keeps its stop, and when "
                        "its rule says sell you are told, to close it yourself if you agree."
                    ),
                },
            )
            told += 1
            break
    return told


async def stop_due(conn: AsyncConnection, now: datetime) -> int:
    """The total loss stop: end, as STOPPED, each active mandate whose losses leave no room for
    another full losing trade, once nothing is open on its account."""
    stopped = 0
    for m in await active_mandates(conn, now):
        if not m.total_stops:  # S151c: the share robots, their own stop for good only
            continue
        u = await usage(conn, m, now)
        lost = -u.realized_total
        if u.open_positions:
            continue
        kept = await swap_reserve(conn, m, now)
        if lost + m.max_loss_per_trade + kept <= m.total_limit:
            continue
        reason = (
            f"it lost {lost:,.2f} in total, and one more full loss ({m.max_loss_per_trade:,.2f})"
            + (f" with the overnight swap it could pay ({kept:,.2f})" if kept else "")
            + f" would pass your total loss limit of {m.total_limit:,.2f}"
        )
        if await end(conn, mandate_id=m.id, status="STOPPED", by=ACTOR, reason=reason, now=now):
            stopped += 1
    return stopped


async def next_trade_swap(
    conn: AsyncConnection,
    capital: Decimal | None,
    instruments: Sequence[str],
    now: datetime,
    policy: RiskPolicyParams,
) -> Decimal:
    """What one more trade as large as the risk policy allows would pay in overnight swap over
    ``swap.RESERVE_NIGHTS`` (S54)."""
    largest = policy.max_order_notional
    if capital is not None:
        largest = min(largest, capital * policy.max_concentration_pct / 100)
    return await swap.ahead(conn, instruments, largest, now)


async def swap_reserve(
    conn: AsyncConnection, m: Mandate, now: datetime, policy: RiskPolicyParams | None = None
) -> Decimal:
    """What the stop for good keeps aside for overnight swap on a $100 rehearsal (S54, the
    owner's choice): the swap its open CFD positions have run up, and what one more trade as
    large as the risk policy allows would pay. Zero where no swap is charged, and on every other
    account (the owner chose it for the rehearsals)."""
    account = await get_account(conn, account_id=m.account_id)
    if not account.alias.startswith(REHEARSAL_PREFIX):
        return ZERO
    if policy is None:
        _, policy = await active_policy(conn)
    kept = await swap.accrued(conn, m.account_id, now)
    kept += await next_trade_swap(conn, m.capital, m.instruments, now, policy)
    return kept.quantize(Decimal("0.01"), ROUND_UP)


@dataclass(frozen=True)
class Sizing:
    """Size to the evidence: full size, or half after a deep drop (addendum 4)."""

    factor: Decimal  # 1 or 0.5 of the per-trade limit
    drop: Decimal  # how far the running result is below its best point (≥ 0)
    switched_after: int | None  # the closed trade after which the size last changed

    @property
    def half(self) -> bool:
        return self.factor < 1


def sizing(results: Sequence[Decimal], per_trade: Decimal) -> Sizing:
    """Replay the closed trades' results in order: half size from a drop of ``HALVE_AFTER``
    trades' worth below the best running result, full again below ``RESTORE_BELOW``."""
    running = peak = ZERO
    half = False
    switched: int | None = None
    for i, r in enumerate(results, 1):
        running += r
        peak = max(peak, running)
        drop = peak - running
        if not half and drop >= HALVE_AFTER * per_trade:
            half, switched = True, i
        elif half and drop < RESTORE_BELOW * per_trade:
            half, switched = False, i
    return Sizing(Decimal("0.5") if half else Decimal(1), peak - running, switched)


async def results(conn: AsyncConnection, m: Mandate) -> list[Decimal]:
    """The auto-trader's closed trades under ``m``, their results after fees, oldest first."""
    rows = await conn.execute(
        select(post_trade_reviews.c.realized_pnl)
        .select_from(post_trade_reviews)
        .join(trade_intents, trade_intents.c.id == post_trade_reviews.c.intent_id)
        .where(
            trade_intents.c.account_id == m.account_id,
            trade_intents.c.details["mandate_id"].astext == str(m.id),
        )
        .order_by(post_trade_reviews.c.created_at)
    )
    return [Decimal(str(r.realized_pnl or 0)) for r in rows]


async def sizing_now(conn: AsyncConnection, m: Mandate) -> Sizing:
    return sizing(await results(conn, m), m.max_loss_per_trade)


async def tell_size_changes(conn: AsyncConnection, now: datetime) -> int:
    """Tell the owner, once, when an auto-trader moves to half size or back to full."""
    told = 0
    for m in await active_mandates(conn, now):
        if m.strategy_key in SHARE_ROBOTS:  # S151c: they never trade at half size
            continue
        s = await sizing_now(conn, m)
        if s.switched_after is None:
            continue
        a = await get_account(conn, account_id=m.account_id)
        fields = account_fields(a.alias, a.kind, a.broker_adapter)
        text = (
            f"Your auto-trader on {fields['account_ref']} now trades at HALF size: its result is "
            f"{s.drop:,.2f} below its best point ({HALVE_AFTER} losing trades' worth or more). "
            f"It returns to full size when the drop is below "
            f"{RESTORE_BELOW * m.max_loss_per_trade:,.2f}."
            if s.half
            else f"Your auto-trader on {fields['account_ref']} is back to FULL size: its result "
            f"recovered to {s.drop:,.2f} below its best point."
        )
        await notify_owners(
            conn,
            kind="mandate_changed",
            now=now,
            dedup_key=f"mandate:{m.id}:size:{s.switched_after}:{s.factor}",
            payload={**fields, "text": text},
        )
        told += 1
    return told


@dataclass(frozen=True)
class Usage:
    trades_today: int
    open_positions: int
    realized_today: Decimal  # negative for a loss
    open_value: Decimal = ZERO  # cost of the open positions, held fully paid (ADR-028)
    realized_total: Decimal = ZERO  # the auto-trader's own result under this mandate


def day_start(now: datetime) -> datetime:
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def too_late(details: Mapping[str, Any] | None, now: datetime) -> bool:
    """Whether an entry's time to leave for its broker has passed: its decision and the time it
    had to leave within (S87, ``decided_at`` and ``send_within_ms`` in its details), as the
    execution reads them. An entry without them has no such time."""
    try:
        decided = datetime.fromisoformat(str((details or {})["decided_at"]))
        within = timedelta(milliseconds=int((details or {})["send_within_ms"]))
    except (KeyError, TypeError, ValueError):
        return False
    return now > decided + within


async def usage(
    conn: AsyncConnection, m: Mandate, now: datetime, *, exclude: uuid.UUID | None = None
) -> Usage:
    """Today (UTC) under this mandate: its entries, the account's open positions (all of
    them, so a manual trade counts too) and the account's realised result; and the
    auto-trader's own realised result under this mandate since it started.

    Its entries are those approved today; for a rule in ``CAP_COUNTS_FILLS`` (Robot B's, S139c)
    only those that filled or may still fill: one requoted, expired or refused at the broker
    never uses up its daily cap, nor one never handed on for sending whose time to leave has
    passed (``too_late``: it is never sent). One handed on keeps its place until its outcome is
    known, even past that time.

    An entry of this mandate that is proposed, approved or executing but not filled yet counts
    as open, with its value at its limit price: it may still fill, so the limits (and the total
    loss stop's worst case) must already include it. ``exclude`` leaves out the proposal being
    decided, which the checks add themselves."""
    start = day_start(now)
    approved = approvals.join(trade_intents, trade_intents.c.id == approvals.c.intent_id)
    today = (
        approvals.c.mandate_id == m.id,
        approvals.c.decided_at >= start,
        trade_intents.c.effect.in_(["OPEN", "INCREASE"]),  # entries, buys or shorts (S66)
    )
    if m.strategy_key in CAP_COUNTS_FILLS:  # S139c: a fill, or one that may still fill
        has_fill = exists().where(
            orders.c.intent_id == trade_intents.c.id,
            orders.c.purpose == "ENTRY",
            orders.c.filled_qty > 0,
        )
        handed_on = exists().where(
            orders.c.intent_id == trade_intents.c.id, orders.c.purpose == "ENTRY"
        )
        on_its_way = trade_intents.c.status.in_(IN_FLIGHT)
        trades = (
            await conn.scalar(
                select(func.count()).select_from(approved).where(*today, or_(has_fill, on_its_way))
            )
            or 0
        )
        # Qodo's review of S139c: approved, never handed on for sending, and past its time to
        # leave: never sent (the bridge refuses it, S87), so its place is free now, not only
        # once the next execution cycle has written so.
        unsent = await conn.execute(
            select(trade_intents.c.details)
            .select_from(approved)
            .where(*today, on_its_way, ~has_fill, ~handed_on)
        )
        trades -= sum(1 for r in unsent if too_late(r.details, now))
    else:
        trades = await conn.scalar(select(func.count()).select_from(approved).where(*today)) or 0
    held = (
        await conn.execute(
            select(
                func.count(),
                func.coalesce(func.sum(func.abs(positions.c.quantity * positions.c.avg_cost)), 0),
            )
            .select_from(positions)
            .where(positions.c.account_id == m.account_id, positions.c.quantity != 0)
        )
    ).one()
    realized = await conn.scalar(
        select(func.coalesce(func.sum(post_trade_reviews.c.realized_pnl), 0))
        .select_from(post_trade_reviews)
        .join(trade_intents, trade_intents.c.id == post_trade_reviews.c.intent_id)
        .where(trade_intents.c.account_id == m.account_id, post_trade_reviews.c.created_at >= start)
    )
    total = await conn.scalar(
        select(func.coalesce(func.sum(post_trade_reviews.c.realized_pnl), 0))
        .select_from(post_trade_reviews)
        .join(trade_intents, trade_intents.c.id == post_trade_reviews.c.intent_id)
        .where(
            trade_intents.c.account_id == m.account_id,
            trade_intents.c.details["mandate_id"].astext == str(m.id),
        )
    )
    held_ids = {
        r.instrument_id
        for r in await conn.execute(
            select(positions.c.instrument_id).where(
                positions.c.account_id == m.account_id, positions.c.quantity != 0
            )
        )
    }
    filled = (
        select(func.coalesce(func.sum(orders.c.filled_qty), 0))
        .where(orders.c.intent_id == trade_intents.c.id, orders.c.purpose == "ENTRY")
        .scalar_subquery()
    )
    pending = select(
        trade_intents.c.instrument_id,
        trade_intents.c.quantity,
        trade_intents.c.limit_price,
        filled.label("filled"),
    ).where(
        trade_intents.c.account_id == m.account_id,
        trade_intents.c.effect.in_(["OPEN", "INCREASE"]),  # entries, buys or shorts (S66)
        trade_intents.c.status.in_(IN_FLIGHT),
        trade_intents.c.details["mandate_id"].astext == str(m.id),
    )
    if exclude is not None:
        pending = pending.where(trade_intents.c.id != exclude)
    waiting_ids: set[uuid.UUID] = set()
    waiting_value = ZERO
    for r in await conn.execute(pending):
        rest = r.quantity - Decimal(str(r.filled or 0))  # a partial fill is already a position
        if rest > ZERO:
            waiting_ids.add(r.instrument_id)
            waiting_value += rest * r.limit_price
    return Usage(
        int(trades or 0),
        len(held_ids | waiting_ids),
        Decimal(str(realized or ZERO)),
        Decimal(str(held[1] or ZERO)) + waiting_value,
        Decimal(str(total or ZERO)),
    )


def entry_refusal(
    m: Mandate,
    u: Usage,
    est_max_loss: Decimal | None,
    notional: Decimal | None = None,
    swap_kept: Decimal = ZERO,
) -> str | None:
    """Why a new entry is outside the mandate, or None. Pure, so every limit is testable.
    ``swap_kept``: the overnight swap the stop for good keeps aside (``swap_reserve``)."""
    if est_max_loss is None:
        return "the trade has no protective stop, so its loss is not bounded"
    if est_max_loss > m.max_loss_per_trade:
        return f"its loss at the stop ({est_max_loss:.2f}) exceeds {m.max_loss_per_trade:.2f}"
    if m.daily_cap is not None and u.trades_today >= m.daily_cap:
        if m.daily_cap == 1:
            return "today's one trade is made"
        return f"today's {m.daily_cap} auto trades are used"
    if u.open_positions >= m.max_open_positions:
        return (
            f"{u.open_positions} position(s) are open or waiting to fill "
            f"(at most {m.max_open_positions})"
        )
    # S151c: the share robots stop for the day at a share of their balance at 00:00 UTC, which
    # the risk check (R08, their demo's own %) and their own step judge; their stored term is
    # a record of START, never a fixed third stop below the owner's %.
    if m.strategy_key not in RULE_DAILY_LOSS_PCT and u.realized_today <= -m.day_limit:
        return f"today's loss ({u.realized_today:.2f}) reached the {m.day_limit:.2f} limit"
    worst = -u.realized_total + swap_kept + (u.open_positions + 1) * m.max_loss_per_trade
    if m.total_stops and worst > m.total_limit:
        return (
            "a full loss on this trade and on the open ones"
            + (f", with the overnight swap they could pay ({swap_kept:,.2f})," if swap_kept else "")
            + f" would take the total loss past your limit of {m.total_limit:,.2f} (lost so far "
            f"{max(-u.realized_total, ZERO):,.2f})"
        )
    cap = m.money_cap
    if (
        m.capital is not None
        and cap is not None
        and notional is not None
        and (u.open_value + notional > cap)
    ):
        times = exposure(m.instruments, m.strategy_key, m.risk_pct)
        return (
            f"this trade ({notional:,.2f}) and the open positions ({u.open_value:,.2f}) would "
            + (
                f"be worth more than {times:f} times your {m.capital:,.2f} ({cap:,.2f})"
                if times != 1
                else f"be worth more than your {m.capital:,.2f}"
            )
        )
    return None


async def _refusal(
    conn: AsyncConnection, intent: Any, m: Mandate, packet: Any, now: datetime
) -> str | None:
    """Every check a mandated proposal must pass, or why it fails."""
    if (intent.details or {}).get("mandate_id") != str(m.id) or intent.created_by_kind == "USER":
        return "it was not proposed by the auto-trader under this mandate"
    if not m.active(now):
        return "the mandate is no longer active"
    if intent.account_id != m.account_id:
        return "it is for another account"
    inst_key = packet.packet["instrument"]["canonical_key"]
    if inst_key not in m.instruments:
        return f"{inst_key} is not in the mandate"
    policy_version, _ = await active_policy(conn)
    if policy_version != packet.policy_version:
        return "the risk policy changed after the proposal was made"
    if intent.effect in ("REDUCE", "CLOSE"):
        return None  # an exit only reduces exposure (a sell for a long, a buy for a short)
    state = await get_state(conn)
    account = await get_account(conn, account_id=intent.account_id)
    ok, reason = mode_permits(state.mode, Operation.OPEN_EXPOSURE, account_kind=account.kind)
    if not ok:
        return f"mode {state.mode.value}: {reason}"
    raw = (packet.packet.get("risk") or {}).get("estimated_max_loss")
    notional = (packet.packet.get("order") or {}).get("max_notional")
    return entry_refusal(
        m,
        await usage(conn, m, now, exclude=intent.id),
        Decimal(str(raw)) if raw is not None else None,
        Decimal(str(notional)) if notional is not None else None,
        await swap_reserve(conn, m, now),
    )


async def _refuse(
    conn: AsyncConnection,
    intent: Any,
    action: str,
    fields: dict[str, object],
    why: str,
    now: datetime,
) -> tuple[bool, str]:
    """A refused entry is set BLOCKED with the reason; a refused exit stays PROPOSED for the
    owner. Either way the owner is told."""
    if intent.effect in ("OPEN", "INCREASE"):  # an entry, a buy or a short (S66)
        await set_intent_status(conn, intent.id, "BLOCKED", f"demo mandate: {why}", now)
    await notify_owners(
        conn,
        kind="auto_trade_skipped",
        now=now,
        dedup_key=f"auto_skip:{intent.id}",
        payload={**fields, "trade_code": intent.trade_code, "action": action, "reason": why},
    )
    return False, why


async def approve(
    conn: AsyncConnection, *, intent_id: uuid.UUID, mandate: Mandate, now: datetime
) -> tuple[bool, str]:
    """AUTO mode: approve the auto-trader's proposal under ``mandate``, or refuse with the
    reason."""
    intent = await get_intent(conn, intent_id, lock=True)
    m = await get_mandate(conn, mandate.id)
    if intent.status != "PROPOSED":
        return False, f"the proposal is {intent.status}"
    packet = await latest_packet(conn, intent.id)
    a = await get_account(conn, account_id=intent.account_id)
    fields = account_fields(a.alias, a.kind, a.broker_adapter)
    action = packet.packet["plain_language"]["action"]
    why = await _refusal(conn, intent, m, packet, now)
    if why is not None:
        return await _refuse(conn, intent, action, fields, why, now)
    _, policy = await active_policy(conn)
    expires = min(now + timedelta(seconds=policy.approval_ttl_seconds), intent.intent_expires_at)
    approval_id = uuid7()
    await conn.execute(
        approvals.insert().values(
            id=approval_id,
            intent_id=intent.id,
            packet_id=packet.id,
            packet_hash=packet.packet_hash,
            decision="APPROVED",
            operator_user_id=m.granted_by,  # the owner who granted the mandate
            channel="MANDATE",
            mandate_id=m.id,
            nonce=secrets.token_urlsafe(24),
            policy_version=packet.policy_version,
            decided_at=now,
            expires_at=expires,
            status="ACTIVE",
            note=f"demo mandate {m.id}",
        )
    )
    await set_intent_status(conn, intent.id, "APPROVED", "approved under the demo mandate", now)
    await record(
        conn,
        action="approval.approved",
        actor=ACTOR,
        occurred_at=now,
        entity_type="trade_intent",
        entity_id=intent.id,
        payload={
            **fields,
            "approval_id": approval_id,
            "packet_hash": packet.packet_hash,
            "packet_version": packet.version,
            "channel": "MANDATE",
            "mandate_id": m.id,
            "expires_at": expires,
            "policy_version": packet.policy_version,
        },
    )
    raw = (packet.packet.get("risk") or {}).get("estimated_max_loss")
    plan = intent.management_plan or {}
    await notify_owners(
        conn,
        kind="auto_trade",
        now=now,
        dedup_key=f"auto_trade:{intent.id}",
        payload={
            **fields,
            "trade_code": intent.trade_code,
            "action": action,
            "max_loss": raw,
            "rule": AUTO_RULES.get(m.strategy_key, m.strategy_key),
            "bars": m.bars,
            # S136: the trade itself, for the robots' messages in plain words
            "side": intent.side,
            "effect": intent.effect,
            "quantity": intent.quantity,
            "limit_price": intent.limit_price,
            "stop_price": (plan.get("stop_loss") or {}).get("stop_price"),
            "take_profit": plan.get("take_profit_price"),
        },
    )
    return True, "approved"


async def ask(
    conn: AsyncConnection, *, intent_id: uuid.UUID, mandate: Mandate, now: datetime
) -> tuple[bool, str]:
    """ASK mode: the same checks, then the owner is asked ("TIME TO TRADE") through the normal
    approval: the proposal card with its buttons on Telegram and in the portal. The mandate
    approves nothing itself."""
    intent = await get_intent(conn, intent_id, lock=True)
    m = await get_mandate(conn, mandate.id)
    if intent.status != "PROPOSED":
        return False, f"the proposal is {intent.status}"
    packet = await latest_packet(conn, intent.id)
    a = await get_account(conn, account_id=intent.account_id)
    fields = account_fields(a.alias, a.kind, a.broker_adapter)
    action = packet.packet["plain_language"]["action"]
    why = await _refusal(conn, intent, m, packet, now)
    if why is not None:
        return await _refuse(conn, intent, action, fields, why, now)
    await notify_owners(
        conn,
        kind="approval_requested",
        now=now,
        dedup_key=f"approval:{intent.id}",
        payload={
            **fields,
            "trade_code": intent.trade_code,
            "intent_id": intent.id,
            "summary": packet.packet["plain_language"],
            "expires_at": intent.intent_expires_at,
            "time_to_trade": True,
        },
    )
    return True, "asked"


async def view(conn: AsyncConnection, now: datetime) -> dict[str, Any]:
    """For the Operations page: active mandates with today's use, recently ended ones, and
    what may be granted (simulated accounts and their auto-trader instruments)."""
    active = []
    for m in await active_mandates(conn, now):
        a = await get_account(conn, account_id=m.account_id)
        active.append(
            {
                "m": m,
                "account_ref": account_fields(a.alias, a.kind, a.broker_adapter)["account_ref"],
                "rule": AUTO_RULES.get(m.strategy_key, m.strategy_key),
                "usage": await usage(conn, m, now),
            }
        )
    choices = []
    for a in await list_accounts(conn):
        if a.kind not in SIMULATED_ACCOUNT_KINDS or a.status != "ACTIVE":
            continue
        if a.alias.startswith(REHEARSAL_PREFIX):  # only Start with $100 grants on it
            continue
        keys = []
        for key in AUTO_SIGNAL_SERIES:
            try:
                inst = await md.instrument_by_key(conn, key)
            except NotFoundError:
                continue
            if inst.venue_key == a.venue_key and inst.tradable:
                keys.append(key)
        if keys:
            choices.append(
                {
                    "alias": a.alias,
                    "account_ref": account_fields(a.alias, a.kind, a.broker_adapter)["account_ref"],
                    "instruments": keys,
                }
            )
    ended = [m for m in await recent_mandates(conn) if m.status != "ACTIVE"]
    return {
        "active": active,
        "choices": choices,
        "rules": AUTO_RULES,
        "timeframes": TIMEFRAMES,
        "rules_by_timeframe": RULES_BY_TIMEFRAME,
        "ended": ended,
    }
