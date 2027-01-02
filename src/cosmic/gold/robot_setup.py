"""Each robot's own demo sets itself up, and START when ready (S111, Robot A; S125, ADR-046, both
robots: the owner's directive of 2026-11-28, "permanently migrate both Robot A and Robot B to
Exness"). Robot B's own demo is an Exness demo on terminal 1 and Robot A's on terminal 2, each
through that terminal's bridge, bound in its own config to that demo; Robot C's on terminal 4 and
Robot D's on terminal 5 since S151d (ADR-061), which open but do not start here: their START is on
their own cards (``trend_cd_start``, S151e), and so is Robot B's once its 1-minute rule is closed
(Gold's Clock, GC-2, ADR-065; ``end_closed_rules`` ends that rule's last run). While the market
data is HFM's (``hfm_candles.FEED``), Robot A's own demo is its HFM demo on terminal 2, as before
S125.

Every minute (``gold.robot_setup``), for each robot whose own demo account is not open yet:

1. **Its terminal:** its bridge must be reporting a DEMO account in US dollars that no other
   robot's account was opened on (each robot its own account, the owner's choice of
   2026-11-21). Otherwise it waits and tells the owner why, once a day. Robot C's and Robot
   D's terminal must also say it is bound to its own demo (``only_account``), and no other
   terminal may be reporting that same login: their account opens once, on what it reads.
2. **The market:** while gold's market is closed (no fresh price on that terminal) it waits: the
   broker refuses any order then ("Market closed"), the check's too.
3. **Its safety check** (the broker contract, ``hfm_check.run_contract``): one buy limit far below
   the price that cannot fill, with the broker holding its stop-loss, found again, cancelled,
   and the balance read; recorded as evidence. A failed check is tried again after ``RETRY``.
4. **Its account:** with that check PASSED for this very MT5 account, the account opens (its
   money up to the robot's 100 USD managed; Robot C's and Robot D's demo's whole balance, when
   their START would accept it, ``Spec.opening``), through every gate of
   ``sandbox.open_sandbox_account``.

Then, **START when ready:** when the owner approved in advance, with their code, that this robot
starts the moment its demo is ready (``arm``), it starts (every check of a grant included); the
approval ends STARTED, or REFUSED with why; it lapses after ``LIFE``. Without one, the owner is
told the demo is ready for their START.

**The move (S125):** once a robot's own Exness account is open, its run on its earlier HFM demo
ends and that HFM account is DISABLED, only while nothing of the robot is open or on its way
there (ending it only takes authority away; the books are kept).

The owner is told on Telegram at each step. Nothing here trades: a trade comes only from the
robot's own rule once it runs. Real accounts are never set up here (live trading has its own,
separate authorization).
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.audit.service import Actor, record
from cosmic.core.clock import Clock
from cosmic.core.config import Settings
from cosmic.core.errors import (
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    ValidationFailedError,
)
from cosmic.core.ids import uuid7
from cosmic.core.logs import get_logger
from cosmic.core.money import ZERO
from cosmic.db.engine import Database
from cosmic.db.schema_gold import robot_starts
from cosmic.db.schema_trading import accounts, bridge_state
from cosmic.gold import controls, hfm_demo, sim, trend_cd, trend_test
from cosmic.gold import home as homes
from cosmic.identity.service import Principal
from cosmic.market import data as md
from cosmic.market import hfm_candles
from cosmic.notify.outbox import notify_owners
from cosmic.trading import accounts as accounts_mod
from cosmic.trading import connections, mandates
from cosmic.trading.accounts import Account, get_account
from cosmic.trading.brokers.base import BrokerUnavailableError
from cosmic.trading.brokers.hfm_check import CONTRACT_VERSION, run_contract
from cosmic.trading.brokers.mt5_bridge import (
    ADAPTER,
    ADAPTER_2,
    ADAPTER_EXNESS,
    ADAPTER_EXNESS_1,
    ADAPTER_EXNESS_2,
    ADAPTER_EXNESS_4,
    ADAPTER_EXNESS_5,
    BRIDGE,
    BRIDGE_2,
    BRIDGE_EXNESS_1,
    BRIDGE_EXNESS_2,
    BRIDGE_EXNESS_4,
    BRIDGE_EXNESS_5,
    BRIDGES,
    QUOTE,
    SLOTS,
    HfmBridgeAdapter,
    symbols_of,
)
from cosmic.trading.sandbox import (
    latest_contract_run,
    mt5_account_holder,
    open_sandbox_account,
    record_contract_run,
)

log = get_logger(__name__)

ACTOR = Actor.system("robot_setup")
LIFE = timedelta(days=3)  # a START when ready lapses after this
RETRY = timedelta(minutes=15)  # a failed safety check is tried again after this
STARTED, REFUSED, CANCELLED, EXPIRED = "STARTED", "REFUSED", "CANCELLED", "EXPIRED"
HFM_DEMOS = frozenset({ADAPTER, ADAPTER_2})  # the robots' demos before S125, retired by the move
# Whose own demo each adapter's account is, for the owner's words.
HOLDERS = {
    ADAPTER: "Robot B's",
    ADAPTER_2: "Robot A's",
    ADAPTER_EXNESS_1: "Robot B's",
    ADAPTER_EXNESS_2: "Robot A's",
    ADAPTER_EXNESS_4: "Robot C's",
    ADAPTER_EXNESS_5: "Robot D's",
    ADAPTER_EXNESS: "your own demo on terminal 3",
}
# Robots C and D, and Gold's Clock: no START when ready, nor any START from here (``arm``,
# ``_start``, ``Spec.start``): only their card's, with the owner's code (``trend_cd_start``, S151e).
NO_START = "{name}'s START comes with its own card: it starts only with START there, with your code"
_running = asyncio.Lock()  # one setup step at a time in the worker (a check takes seconds)

Start = Callable[..., Awaitable[uuid.UUID]]


async def _no_start(*_args: Any, **_kwargs: Any) -> uuid.UUID:
    raise ConflictError(NO_START.format(name="This robot"))


@dataclass(frozen=True)
class Spec:
    """One robot's own demo and what its START grants."""

    key: str  # robot_starts.robot
    name: str  # as the owner knows it
    alias: str  # its own demo account, as it opens
    adapter: str
    bridge: str
    terminal: str  # "terminal 1", as the owner knows it
    broker: str  # "Exness" or "HFM"
    rule: str  # its mandate's rule
    other: str  # the other robot, for the owner's words
    profile: trend_cd.RobotProfile | None = None  # Robots C and D (S151d), Gold's Clock (GC-2)

    @property
    def follows_a(self) -> bool:
        """Robot A's rule at its own shares (Robots C and D): it decides at Robot A's price, and
        closes as Robot A does. Gold's Clock has a rule and a price of its own."""
        return self.profile is not None and not self.profile.clock

    @property
    def gold(self) -> str:
        return homes.EXNESS_GOLD if self.broker == "Exness" else homes.HFM_GOLD

    def terms(self) -> mandates.MandateTerms:
        if self.profile is not None:  # never Robot A's 100 USD terms
            raise ConflictError(NO_START.format(name=self.name))
        if self.rule == mandates.GOLD_M1:
            return hfm_demo.robot_b_terms(self.alias, self.gold)
        return trend_test.terms_for(self.alias, self.gold)

    @property
    def start(self) -> Start:
        if self.profile is not None:
            return _no_start
        return hfm_demo.start_robot_b if self.rule == mandates.GOLD_M1 else trend_test.start

    def opening(self, free: Decimal) -> tuple[Decimal, str | None]:
        """The money its account opens with, of ``free`` US dollars, and why none. Robots A and B:
        up to their terms' 100 USD. Those with a profile (Robots C and D): their demo's whole
        balance (their grant takes no other amount, S151c), and only what their START would
        accept."""
        if self.profile is None:
            return min(free, self.terms().capital or ZERO), None
        try:
            trend_cd.terms_for(self.profile, free)
        except ConflictError as exc:
            return ZERO, str(exc)
        return free, None

    def shown(self, terms: mandates.MandateTerms) -> dict[str, str]:
        shown = {
            "account": self.alias,
            "amount": str(terms.capital),
            "max_loss_per_trade": str(terms.max_loss_per_trade),
            # its rule's own day where it has one (the owner, 2026-12-14)
            "daily_loss_limit": str(
                mandates.RULE_DAILY_LOSS_LIMIT.get(terms.strategy_key, terms.daily_loss_limit)
            ),
            "total_loss_limit": str(terms.total_limit),
        }
        if self.rule == mandates.GOLD_M1:  # S134: a share of its balance at each trade
            shown["risk_pct"] = str(terms.risk_pct)
        else:
            shown["ounces"] = "1"
        if self.rule == mandates.GOLD_TREND_BUY:
            shown["drawdown_pct"] = str(trend_test.DRAWDOWN_PCT)
        return shown

    def size_words(self, risk_pct: object) -> str:
        """A trade's size in the owner's words: Robot B's share of its balance (S134), Robot A's
        1 ounce."""
        if self.rule == mandates.GOLD_M1:
            return f"{risk_pct} % of its balance a trade"
        return "1 ounce a trade"


ROBOT_A_HFM = Spec(
    "ROBOT_A",
    "Robot A",
    "hfm-demo-2",
    ADAPTER_2,
    BRIDGE_2,
    "terminal 2",
    "HFM",
    mandates.GOLD_TREND_BUY,
    "Robot B",
)
ROBOT_A = Spec(
    "ROBOT_A",
    "Robot A",
    "exness-demo-2",
    ADAPTER_EXNESS_2,
    BRIDGE_EXNESS_2,
    "terminal 2",
    "Exness",
    mandates.GOLD_TREND_BUY,
    "Robot B",
)
ROBOT_B = Spec(
    "ROBOT_B",
    "Robot B",
    "exness-demo-1",
    ADAPTER_EXNESS_1,
    BRIDGE_EXNESS_1,
    "terminal 1",
    "Exness",
    mandates.GOLD_M1,
    "Robot A",
)


def _own_demo(p: trend_cd.RobotProfile, bridge: str) -> Spec:
    """A robot's own demo from its profile (written once, S151c): Robot C's, Robot D's, and Robot
    B's for Gold's Clock."""
    return Spec(
        p.robot,
        p.label,
        p.alias,
        p.adapter,
        bridge,
        p.terminal,
        "Exness",
        p.key,
        "another robot",
        profile=p,
    )


ROBOT_C = _own_demo(trend_cd.ROBOT_C, BRIDGE_EXNESS_4)
ROBOT_D = _own_demo(trend_cd.ROBOT_D, BRIDGE_EXNESS_5)
ROBOT_B_CLOCK = _own_demo(trend_cd.ROBOT_B_CLOCK, BRIDGE_EXNESS_1)


def robots() -> tuple[Spec, ...]:
    """The robots that set their own demo up, at the market data's broker (``FEED``); Robot A
    first. Robots C and D only open their accounts here; their START is their card's. Robot B is
    Gold's Clock from the day its 1-minute rule is closed (``mandates.ENDED_RULES``)."""
    if hfm_candles.FEED.broker == "HFM":
        return (ROBOT_A_HFM,)
    b = ROBOT_B_CLOCK if mandates.GOLD_M1 in mandates.ENDED_RULES else ROBOT_B
    return (ROBOT_A, b, ROBOT_C, ROBOT_D)


def card_of(alias: str) -> str:
    """The anchor of a robot's own card on My Gold Auto-Trader, by its account (S141a, Qodo's
    review of PR #9): Robot B's own Exness card when the robot trades its account and the card is
    shown (the market data is Exness's), Robots C's and D's own (S151e); HFM's section
    otherwise."""
    if any(s.key == ROBOT_B.key and s.alias == alias for s in robots()):
        return "robot-b-h"
    for s in robots():
        if s.profile is not None and s.alias == alias:
            return "robot-c-h" if s.key == ROBOT_C.key else "robot-d-h"
    return "hfm-h"


def robot_a() -> Spec:
    return robots()[0]


def spec_of(key: str) -> Spec:
    for s in robots():
        if s.key == key:
            return s
    raise ValidationFailedError(f"no such robot: {key}")


def __getattr__(name: str) -> Any:
    """``ALIAS`` and ``ROBOT``: Robot A's own (its earlier callers' names)."""
    if name == "ALIAS":
        return robot_a().alias
    if name == "ROBOT":
        return robot_a().key
    raise AttributeError(name)


@dataclass(frozen=True)
class Setup:
    """Where a robot's own demo is in its setup, for its panel."""

    stage: str  # WAITING, CHECKING, READY, RUNNING
    text: str
    armed: Any | None = None  # the owner's START when ready, while it waits


async def _tell(conn: AsyncConnection, key: str, text: str, now: datetime) -> None:
    await notify_owners(conn, kind="gold_sim", payload={"text": text}, now=now, dedup_key=key)


async def _price(conn: AsyncConnection, now: datetime, spec: Spec) -> sim.Price | None:
    """The robot's own demo's gold price now, from its terminal's own report (None: its market
    is closed, or its terminal is silent). On HFM: HFM's market price, as before S125."""
    if spec.broker == "HFM":
        return await sim.price_now(conn, now, bridge=BRIDGE, symbol="XAUUSD")
    symbol = symbols_of(BRIDGES[spec.bridge]).get(spec.gold, "XAUUSD")
    return await sim.price_now(conn, now, bridge=spec.bridge, symbol=symbol)


async def own_account(conn: AsyncConnection, spec: Spec | None = None) -> uuid.UUID | None:
    """The robot's own demo account, once open."""
    spec = spec or robot_a()
    return await conn.scalar(
        select(accounts.c.id).where(
            accounts.c.broker_adapter == spec.adapter,
            accounts.c.kind == "SANDBOX",
            accounts.c.status == "ACTIVE",
        )
    )


async def _mandates(conn: AsyncConnection, now: datetime, spec: Spec) -> list[mandates.Mandate]:
    return [m for m in await mandates.active_mandates(conn, now) if m.strategy_key == spec.rule]


async def running(
    conn: AsyncConnection, now: datetime, spec: Spec | None = None
) -> list[mandates.Mandate]:
    """The robot's mandates on its own demo account (S125: one on its earlier HFM demo is not
    the robot running here; ``retire`` ends it)."""
    spec = spec or robot_a()
    home = await own_account(conn, spec)
    return [m for m in await _mandates(conn, now, spec) if m.account_id == home]


async def _flat(conn: AsyncConnection, account: Account, m: mandates.Mandate) -> bool:
    """Nothing of this mandate is open or on its way on this account."""
    inst = await md.instrument_by_key(conn, homes.of(account).gold)
    held = await hfm_demo._held_entries(conn, account, inst.id, {str(m.id)})
    return not held and not await hfm_demo._in_flight(conn, account, inst.id)


async def retire(conn: AsyncConnection, now: datetime, spec: Spec | None = None) -> int:
    """S125, S128: once the owner's START has the robot running on its own Exness account,
    its run on another account (its earlier HFM demo) opens nothing more: PAUSED while a trade
    of it is still open or on its way there (the broker holds that trade's stop and target),
    then ended, and that HFM demo account DISABLED. Its own demo account merely open (no
    START yet) never stops the run it has: the owner decides the move with their START. The
    owner is told once. How many runs ended."""
    spec = spec or robot_a()
    if spec.broker == "HFM" or not await running(conn, now, spec):
        return 0
    home = await own_account(conn, spec)
    moved = (
        f"{spec.name} moved to its own Exness demo on {spec.terminal} (the owner's START, after "
        "their directive of 2026-11-28)"
    )
    ended = 0
    for m in await _mandates(conn, now, spec):
        if m.account_id == home:
            continue
        account = await get_account(conn, account_id=m.account_id)
        if not await _flat(conn, account, m):
            ctl = await controls.get(conn, m.id)
            if ctl is not None and ctl.status == controls.RUNNING:
                await controls.set_status(
                    conn,
                    m.id,
                    controls.PAUSED,
                    f"{moved}: it opens nothing more on {account.alias}; its open trade keeps "
                    "the stop-loss and take-profit the broker holds, and this run ends once it "
                    "has closed",
                    now=now,
                    actor=ACTOR,
                )
            continue
        await mandates.end(conn, mandate_id=m.id, status="REVOKED", by=ACTOR, reason=moved, now=now)
        disabled = False
        if account.broker_adapter in HFM_DEMOS and account.kind == "SANDBOX":
            try:
                async with conn.begin_nested():
                    disabled = await accounts_mod.disable(
                        conn, account_id=account.id, actor=ACTOR, reason=moved, now=now
                    )
            except ConflictError:
                disabled = False  # another run still on it: it stays as it is
        await _tell(
            conn,
            f"robot-setup:retired:{m.id}",
            f"{spec.name.upper()} — its run on its earlier demo ({account.alias}) has ended: "
            f"{moved}. Nothing was open there."
            + (" That demo account is closed in the books (kept as they are)." if disabled else ""),
            now,
        )
        ended += 1
    return ended


async def end_closed_rules(conn: AsyncConnection, now: datetime) -> int:
    """GC-2: a run of a rule the owner has closed (``mandates.ENDED_RULES``) ends by itself, once
    nothing of it is open or on its way; until then it opens nothing more. Its trades, decisions and
    results stay as they are. The owner is told once. How many ended."""
    ended = 0
    for m in await mandates.active_mandates(conn, now):
        if m.strategy_key not in mandates.ENDED_RULES:
            continue
        rule = mandates.AUTO_RULES[m.strategy_key]
        why = f"the owner closed this rule ({rule}): its record is kept"
        account = await get_account(conn, account_id=m.account_id)
        if not await _flat(conn, account, m):
            ctl = await controls.get(conn, m.id)
            if ctl is not None and ctl.status == controls.RUNNING:
                await controls.set_status(
                    conn,
                    m.id,
                    controls.PAUSED,
                    f"{why}; its open trade keeps the stop-loss and take-profit the broker holds, "
                    "and this run ends once it has closed",
                    now=now,
                    actor=ACTOR,
                )
            continue
        if await mandates.end(
            conn, mandate_id=m.id, status="REVOKED", by=ACTOR, reason=why, now=now, quiet=True
        ):
            name = controls.ROBOT_NAMES.get(m.strategy_key, "a robot").split(" (")[0]
            await _tell(
                conn,
                f"robot-setup:rule-closed:{m.id}",
                f"{name.upper()} — its old rule is closed, as you decided: {rule}. Nothing was "
                "open. Its trades and results stay in the books, apart from the new rule's.",
                now,
            )
            ended += 1
    return ended


async def waiting(conn: AsyncConnection, spec: Spec | None = None) -> Any | None:
    """The owner's START when ready for this robot that has not ended yet (it may be past its
    time: the next setup step ends it)."""
    spec = spec or robot_a()
    return (
        await conn.execute(
            select(robot_starts).where(
                robot_starts.c.robot == spec.key, robot_starts.c.ended.is_(None)
            )
        )
    ).first()


async def _end(
    conn: AsyncConnection,
    row_id: uuid.UUID,
    how: str,
    now: datetime,
    *,
    actor: Actor = ACTOR,
    mandate_id: uuid.UUID | None = None,
    reason: str | None = None,
) -> None:
    await conn.execute(
        update(robot_starts)
        .where(robot_starts.c.id == row_id, robot_starts.c.ended.is_(None))
        .values(ended=how, ended_at=now, mandate_id=mandate_id, reason=(reason or None))
    )
    await record(
        conn,
        action=f"robot.start_in_advance_{how.lower()}",
        actor=actor,
        occurred_at=now,
        entity_type="robot_start",
        entity_id=row_id,
        payload={"mandate_id": str(mandate_id) if mandate_id else None, "reason": reason},
    )


async def arm(
    conn: AsyncConnection, *, principal: Principal, now: datetime, spec: Spec | None = None
) -> uuid.UUID:
    """The owner's START when ready (their code is checked by the caller): the robot starts on
    its own demo the moment that demo is ready, with the terms kept here, once."""
    spec = spec or robot_a()
    if spec.profile is not None:  # Robots C and D start only from their card
        raise ConflictError(NO_START.format(name=spec.name))
    if await running(conn, now, spec):
        raise ConflictError(f"{spec.name} is running already")
    if await waiting(conn, spec) is not None:
        raise ConflictError(f"your START when ready for {spec.name} is already waiting")
    terms = spec.terms()
    start_id = uuid7()
    shown = spec.shown(terms)
    await conn.execute(
        robot_starts.insert().values(
            id=start_id,
            robot=spec.key,
            owner_id=principal.user_id,
            armed_at=now,
            armed_by=f"{principal.actor.type.value}:{principal.actor.id}",
            expires_at=now + LIFE,
            terms=shown,
        )
    )
    await record(
        conn,
        action="robot.start_approved_in_advance",
        actor=principal.actor,
        occurred_at=now,
        entity_type="robot_start",
        entity_id=start_id,
        payload={**shown, "robot": spec.key, "expires_at": (now + LIFE).isoformat()},
    )
    await _tell(
        conn,
        f"robot-start:{start_id}:armed",
        f"{spec.name.upper()} — START WHEN READY approved with your code: {spec.name} starts by "
        f"itself on its own {spec.broker} demo ({spec.terminal}) the moment it is ready (its "
        "safety check passed and its account opened, as soon as gold's market is open), with "
        f"{spec.size_words(terms.risk_pct)}, at most {terms.max_loss_per_trade:,.2f} USD at risk, "
        f"{mandates.RULE_DAILY_LOSS_LIMIT.get(terms.strategy_key, terms.daily_loss_limit):,.2f} "
        f"a day and a stop after {terms.total_limit:,.2f} lost. "
        f"It lapses on {now + LIFE:%d %b %H:%M} UTC; you can cancel it on the gold page.",
        now,
    )
    return start_id


async def cancel(
    conn: AsyncConnection, *, actor: Actor, now: datetime, why: str, spec: Spec | None = None
) -> bool:
    """The owner's START when ready ends without starting: taken back, or the robot started by
    the owner's own START. True when one was waiting."""
    row = await waiting(conn, spec or robot_a())
    if row is None:
        return False
    await _end(conn, row.id, CANCELLED, now, actor=actor, reason=why)
    return True


async def _terminal(
    conn: AsyncConnection, now: datetime, spec: Spec
) -> tuple[dict[str, Any] | None, str]:
    """The robot's terminal's account as its bridge reports it now, or None and why not. An
    Exness bridge is bound to the robot's own demo (bridge 17): it reports nothing while any
    other account is signed in there."""
    row = (
        await conn.execute(
            select(bridge_state.c.received_at, bridge_state.c.snapshot).where(
                bridge_state.c.bridge == spec.bridge
            )
        )
    ).first()
    t = spec.terminal
    if row is None or now - row.received_at > connections.FRESH:
        if spec.broker == "Exness":
            return None, (
                f"{t} ({spec.name}'s own MT5 on the Windows computer) is not reporting "
                f"{spec.name}'s Exness demo: sign that demo in on {t} (File → Open an Account → "
                "Exness), and its bridge is then set up for it"
            )
        return None, (
            f"{t} ({spec.name}'s own MT5 on the Windows computer) is not reporting; it starts by "
            "itself with the computer"
        )
    account = dict((row.snapshot or {}).get("account") or {})
    if not account:
        return None, (
            f"{t} is signed in to no account: sign it in to {spec.name}'s own demo (File → "
            "Login to Trade Account)"
        )
    if account.get("trade_mode") != "DEMO" or account.get("currency") != QUOTE:
        return None, f"{t} is not signed in to a demo account in US dollars"
    fingerprint = str(account.get("fingerprint") or "")
    if spec.profile is not None:
        problem = await _not_its_own(conn, now, spec, row.snapshot or {}, fingerprint)
        if problem is not None:
            return None, problem
    held = await mt5_account_holder(conn, fingerprint, spec.adapter)
    if held is not None:
        other, adapter = held
        return None, (
            f"{t} is signed in to {other}'s account ({HOLDERS[adapter]}): each robot has its own "
            f"account, so sign {t} in to {spec.name}'s own demo"
        )
    return account, ""


async def _not_its_own(
    conn: AsyncConnection, now: datetime, spec: Spec, snapshot: dict[str, Any], fingerprint: str
) -> str | None:
    """Robots C and D (S151d): why what their terminal reports cannot be taken as their own demo,
    or None. Their account opens once, by itself and for good on the login it reads (its name
    cannot be opened again, and another login there later is a security alarm that stops every
    account), so the terminal must say it is bound to its own demo, name its login, and no
    other terminal may be reporting that login now."""
    t = spec.terminal
    if (snapshot.get("terminal") or {}).get("only_account") is not True:
        return (
            f"{t}'s bridge is not bound to {spec.name}'s own demo yet (only_account in its "
            "config on the Windows computer): its account opens once it is"
        )
    if not fingerprint:
        return f"{t}'s report names no MT5 login"
    others = await conn.execute(
        select(bridge_state.c.bridge, bridge_state.c.received_at, bridge_state.c.snapshot)
        .where(bridge_state.c.bridge != spec.bridge)
        .order_by(bridge_state.c.bridge)
    )
    for r in others:
        account = (r.snapshot or {}).get("account") or {}
        if now - r.received_at <= connections.FRESH and account.get("fingerprint") == fingerprint:
            where = SLOTS[r.bridge].label if r.bridge in SLOTS else r.bridge
            return (
                f"{where} reports the same MT5 login as {t}: each robot has its own account, "
                f"so sign {t} in to {spec.name}'s own demo"
            )
    return None


async def status(conn: AsyncConnection, now: datetime, spec: Spec | None = None) -> Setup:
    """For the panel: where the robot's own demo is in its setup."""
    spec = spec or robot_a()
    armed = await waiting(conn, spec)
    if await running(conn, now, spec):
        return Setup("RUNNING", f"{spec.name} is running on its own {spec.broker} demo")
    open_alias = await conn.scalar(
        select(accounts.c.alias).where(
            accounts.c.broker_adapter == spec.adapter,
            accounts.c.kind == "SANDBOX",
            accounts.c.status == "ACTIVE",
        )
    )
    if open_alias is not None:
        return Setup("READY", f"its own demo account ({open_alias}) is open", armed)
    account, why = await _terminal(conn, now, spec)
    if account is None:
        return Setup("WAITING", why, armed)
    run = await latest_contract_run(conn, adapter=spec.adapter)
    if await _price(conn, now, spec) is None:
        return Setup(
            "WAITING",
            f"{spec.terminal} is signed in to {spec.name}'s own demo; gold's market is closed, "
            "so its safety check runs by itself when it opens",
            armed,
        )
    if (
        run is not None
        and run.status == "FAILED"
        and run.key_fingerprint == account.get("fingerprint")
    ):
        failed = next((s["name"] for s in run.steps if not s["passed"]), "a step")
        return Setup(
            "CHECKING",
            f"its safety check failed at {run.finished_at:%H:%M} UTC ({failed}); it tries "
            f"again at {run.finished_at + RETRY:%H:%M} UTC",
            armed,
        )
    if (
        spec.profile is not None
        and run is not None
        and run.status == "PASSED"
        and run.key_fingerprint == account.get("fingerprint")
    ):
        # S151d (its review): no check runs any more; its balance or its used name keeps it closed
        balance = account.get("balance")
        _, refused = spec.opening(Decimal(str(balance))) if balance is not None else (ZERO, None)
        return Setup(
            "CHECKING",
            "its safety check passed; its account is not open yet: "
            + (refused or f'today\'s "{spec.name.upper()} SETUP" message says why, if it stays so'),
            armed,
        )
    return Setup("CHECKING", "its safety check runs now, by itself", armed)


async def tick(
    db: Database,
    clock: Clock,
    settings: Settings,
    adapter: HfmBridgeAdapter | None = None,
    spec: Spec | None = None,
) -> str | None:
    """One setup step of one robot (the worker, every minute, for each robot); what it did, or
    None. ``adapter``: its terminal's, as the worker's trading services hold it (made here when
    not given)."""
    if _running.locked():
        return None
    async with _running:
        return await _tick(db, clock, settings, adapter, spec or robot_a())


async def _tick(
    db: Database, clock: Clock, settings: Settings, given: HfmBridgeAdapter | None, spec: Spec
) -> str | None:
    now = clock.now()
    name, t = spec.name, spec.terminal
    upper = name.upper()
    async with db.transaction() as conn:
        armed = await waiting(conn, spec)
        if armed is not None and now >= armed.expires_at:
            await _end(conn, armed.id, EXPIRED, now, reason="its demo was not ready in time")
            await _tell(
                conn,
                f"robot-start:{armed.id}:expired",
                f"{upper} — your START WHEN READY lapsed after 3 days: its own demo was not "
                "ready. Approve it again on the gold page when you want.",
                now,
            )
            armed = None
        await retire(conn, now, spec)
        if spec.profile is not None and spec.profile.clock:
            await end_closed_rules(conn, now)
        if await running(conn, now, spec):
            if armed is not None:
                await _end(conn, armed.id, CANCELLED, now, reason=f"{name} was running already")
            return None
        opened = await own_account(conn, spec)
        if opened is not None:
            return await _start(conn, opened, armed, now, settings, spec)
        terminal, why = await _terminal(conn, now, spec)
        if terminal is None:
            await _tell(
                conn,
                f"robot-setup:{spec.key}:{why[:60]}:{now:%Y-%m-%d}",
                f"{upper} SETUP — {why}.",
                now,
            )
            return "waiting"
        fingerprint = str(terminal.get("fingerprint") or "")
        if await _price(conn, now, spec) is None:
            return "market closed"
        run = await latest_contract_run(conn, adapter=spec.adapter)
        passed = run is not None and run.status == "PASSED" and run.key_fingerprint == fingerprint
        if (
            not passed
            and run is not None
            and run.key_fingerprint == fingerprint
            and (now - run.finished_at < RETRY)
        ):
            return "check failed; waiting to try again"
    bridge = BRIDGES[spec.bridge]
    adapter = given or HfmBridgeAdapter(db, clock, symbols_of(bridge), bridge=spec.bridge)
    if not passed:
        started = clock.now()
        steps = await run_contract(adapter)
        finished = clock.now()
        async with db.transaction() as conn:
            _, passed = await record_contract_run(
                conn,
                steps=steps,
                key_fingerprint=fingerprint,
                code_version=CONTRACT_VERSION,
                started_at=started,
                finished_at=finished,
                actor=ACTOR,
                adapter=spec.adapter,
            )
            if not passed:
                failed = next((s for s in steps if not s.passed), None)
                what = (
                    f"{failed.name}" + (f" ({failed.detail[:120]})" if failed.detail else "")
                    if failed is not None
                    else "no step ran"
                )
                await _tell(
                    conn,
                    f"robot-setup:{spec.key}:check-failed:{failed.name if failed else ''}:"
                    f"{now:%Y-%m-%d}",
                    f"{upper} SETUP — {t}'s safety check failed: {what}. Nothing was traded. It "
                    f"tries again by itself every {RETRY.seconds // 60} minutes while the market "
                    "is open.",
                    finished,
                )
                return "check failed"
            await _tell(
                conn,
                f"robot-setup:check-passed:{fingerprint}",
                f"{upper} SETUP — {t}'s safety check PASSED on {name}'s own demo: a test order "
                "far below the price (it could not fill) was placed with its stop-loss held by "
                f"{spec.broker}, found and cancelled. Its account opens now.",
                finished,
            )
    try:
        balances = await adapter.get_balances(uuid.UUID(int=0))
    except BrokerUnavailableError as exc:
        log.info("robot_setup_balances_unavailable", reason=str(exc)[:200])
        return "balances unavailable"
    free = next((b.available for b in balances if b.asset == QUOTE), ZERO)
    managed, refused = spec.opening(free)
    now = clock.now()
    where = "your Exness Personal Area" if spec.broker == "Exness" else "myHF"
    async with db.transaction() as conn:
        if managed <= ZERO:
            await _tell(
                conn,
                f"robot-setup:{spec.key}:no-money:{now:%Y-%m-%d}",
                f"{upper} SETUP — {name}'s own demo holds no free US dollars: top it up to 100 "
                f"USD in {where}."
                if refused is None
                else f"{upper} SETUP — {name}'s own demo account does not open yet: {refused}. "
                f"Set its balance to {(spec.profile or trend_cd.ROBOT_C).amount:,.0f} USD in "
                f"{where}.",
                now,
            )
            return "no money"
        try:
            async with conn.begin_nested():
                account_id = await open_sandbox_account(
                    conn,
                    alias=spec.alias,
                    managed_capital=managed,
                    balances=balances,
                    key_fingerprint=fingerprint,
                    now=now,
                    actor=ACTOR,
                    adapter=spec.adapter,
                )
        except (ConflictError, NotFoundError, ValidationFailedError) as exc:
            await _tell(
                conn,
                f"robot-setup:{spec.key}:open-refused:{now:%Y-%m-%d}",
                f"{upper} SETUP — its demo account did not open: {exc}.",
                now,
            )
            return "open refused"
        armed = await waiting(conn, spec)
        await _tell(
            conn,
            f"robot-setup:opened:{account_id}",
            f"{upper} SETUP — {name}'s own demo account is open ({spec.alias}, {managed:,.2f} USD "
            + ("managed). " if spec.profile is None else "managed, its demo's whole balance). ")
            + (
                f"{name} trades nothing until its START: press START {name} on its own card on "
                "the gold page, with your code, when you want it to trade."
                if spec.profile is not None
                else f"{name} starts now: you approved it in advance."
                if armed is not None
                else f"Press START {name} on the gold page, with your code, when you want it to "
                "trade."
            ),
            now,
        )
        await retire(conn, now, spec)
        return await _start(conn, account_id, armed, now, settings, spec) or "account opened"


async def _start(
    conn: AsyncConnection,
    account_id: uuid.UUID,
    armed: Any | None,
    now: datetime,
    settings: Settings,
    spec: Spec,
) -> str | None:
    """The robot starts from the owner's approval in advance, when there is one."""
    if armed is None:
        return None
    if spec.profile is not None:  # S151d: nothing arms these robots; if a row is there, it ends
        await _end(conn, armed.id, REFUSED, now, reason=NO_START.format(name=spec.name))
        return None
    account = await get_account(conn, account_id=account_id)
    upper = spec.name.upper()
    try:
        async with conn.begin_nested():
            mandate_id = await spec.start(
                conn,
                account=account,
                now=now,
                settings=settings,
                owner=armed.owner_id,
                actor=ACTOR,
            )
    except (ConflictError, ValidationFailedError, PermissionDeniedError) as exc:
        await _end(conn, armed.id, REFUSED, now, reason=str(exc)[:300])
        await _tell(
            conn,
            f"robot-start:{armed.id}:refused",
            f"{upper} did not start: {exc}. Your START WHEN READY ended; nothing was traded.",
            now,
        )
        return "start refused"
    await _end(conn, armed.id, STARTED, now, mandate_id=mandate_id)
    await retire(conn, now, spec)  # S128: its earlier run opens nothing more from now on
    # the run it was granted, of its money now: the terms approved in advance were worded for
    # 100 USD (the review of S141k, PAGE-3)
    m = await mandates.get_mandate(conn, mandate_id)
    share = f"{m.risk_pct.normalize():f}" if m.risk_pct is not None else "—"
    money = f"{m.capital:,.2f} USD, " if m.capital is not None else ""
    await _tell(
        conn,
        f"robot-start:{armed.id}:started",
        f"{upper} STARTED on its own {spec.broker} demo ({account.alias}), as you approved in "
        f"advance on {armed.armed_at:%d %b %H:%M} UTC: {money}{spec.size_words(share)}, BUY or "
        f"SELL at its signal, at most {m.max_loss_per_trade:,.2f} USD at risk a trade, "
        f"{m.day_limit:,.2f} a day, a stop after {m.total_limit:,.2f} USD lost. Learning mode on "
        "the demo: it takes every signal of its own rule by itself.",
        now,
    )
    return "started"
