"""One story of Robots A and B told through the real ``gold.sim_tick`` handler (S151e, ADR-061), for
``test_s151e_robots_a_b_unchanged``: what each decides, records, says and hands to its bridge, and
the statements it runs up to its hand-off, with everything that is random or a time of this machine
taken out."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event, select

from cosmic.core.config import Settings
from cosmic.core.ids import uuid7
from cosmic.db.engine import Database
from cosmic.db.schema import notifications
from cosmic.db.schema_execution import approval_packets, trade_intents
from cosmic.db.schema_gold import gold_hfm_decisions
from cosmic.db.schema_trading import bridge_commands, equity_snapshots
from cosmic.gold import controls, edge, robot_setup, trend_test
from cosmic.gold import jobs as gold_jobs
from cosmic.market import usual_gap
from cosmic.trading import mandates, news, venue_balance
from cosmic.trading.accounts import get_account
from cosmic.trading.policy import active_policy
from cosmic.worker.registry import Registry
from tests.helpers import principal_for
from tests.mt5_emulator import MT5Emulator
from tests.trading.test_gold_m1 import _setup
from tests.trading.test_gold_trend_test import FALLING_HOURS, RISING_HOURS, TURN_DOWN, TURN_UP
from tests.trading.test_hfm import Hfm, paxg
from tests.trading.test_robots_on_exness import (
    BRIDGE_EXNESS_1,
    BRIDGE_EXNESS_2,
    _account_stop,
    _exness,
    _exness_world,
    _later,
    _start,
    _terminals,
)

# What differs from run to run and says nothing of a robot: ids, codes, hashes, nonces.
RANDOM = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"|\b(?=[0-9]*[a-f])[0-9a-f]{16,64}\b"  # a hash, never an amount: those have digits only
    r"|(?<=T-\d{8}-)[A-Z0-9]{4}\b"  # a trade's code
)
OWN_TIMES = {"ttl_ms", "nonce", "trade_code", "client_order_id", "magic", "comment"}


def plain(value: Any) -> Any:
    """``value`` as JSON, its random parts replaced."""
    if isinstance(value, dict):
        return {str(k): "<own>" if k in OWN_TIMES else plain(v) for k, v in sorted(value.items())}
    if isinstance(value, list | tuple):
        return [plain(v) for v in value]
    if value is None or isinstance(value, bool | int):
        return value
    return RANDOM.sub("<id>", str(value))


def since(value: Any, version: int) -> Any:
    """``value`` with each risk policy version counted from ``version``, the story's first: every
    START writes one, Robots C's and D's too."""
    if isinstance(value, dict):
        return {
            k: v - version if k == "policy_version" and isinstance(v, int) else since(v, version)
            for k, v in value.items()
        }
    return [since(v, version) for v in value] if isinstance(value, list) else value


@dataclass
class Told:
    """The story so far, and what each step of the robots did."""

    h: Hfm
    emus: dict[str, MT5Emulator]
    a: mandates.Mandate
    b: mandates.Mandate
    run: Callable[[], Awaitable[None]]
    sql: dict[str, list[str]]
    order: list[str]
    version: int  # the risk policy's, as the story begins
    seen: set[Any] = field(default_factory=set)
    chapters: dict[str, Any] = field(default_factory=dict)

    async def _new(self, conn: Any, table: Any, *where: Any) -> list[dict[str, Any]]:
        rows = (await conn.execute(select(table).where(*where).order_by(table.c.id))).mappings()
        new = [dict(r) for r in rows if (table.name, r["id"]) not in self.seen]
        self.seen |= {(table.name, r["id"]) for r in new}
        return new

    async def news_of(self) -> dict[str, Any]:
        """Every row of Robots A and B written since the last look."""
        accounts = {self.a.account_id, self.b.account_id}
        runs = {self.a.id: "A", self.b.id: "B"}
        i, d = trade_intents.c, gold_hfm_decisions.c
        async with self.h.env.db.connect() as conn:
            decisions = await self._new(conn, gold_hfm_decisions, d.mandate_id.in_(runs))
            intents = await self._new(conn, trade_intents, i.account_id.in_(accounts))
            ids = [x["id"] for x in intents]
            packets = await self._new(conn, approval_packets, approval_packets.c.intent_id.in_(ids))
            commands = await self._new(
                conn,
                bridge_commands,
                bridge_commands.c.bridge.in_([BRIDGE_EXNESS_1, BRIDGE_EXNESS_2]),
                bridge_commands.c.kind == "SUBMIT",
            )
            said = await self._new(conn, notifications)
            status = {}
            for key, m in (("A", self.a), ("B", self.b)):
                ctl = await controls.get(conn, m.id)
                assert ctl is not None
                status[key] = [ctl.status, plain(ctl.status_reason)]
        for row in decisions:
            row["robot"] = runs[row["mandate_id"]]
        for row in (*decisions, *intents, *packets, *commands, *said):
            # the database's own clock, and the state a later job moves on
            for own in ("created_at", "updated_at", "sent_at", "finished_at", "delivered_at"):
                row.pop(own, None)
        for row in commands:
            for later in ("status", "result", "error"):
                row.pop(later, None)
        mine = [
            {k: plain(n[k]) for k in ("channel", "kind", "payload", "dedup_key")}
            for n in said
            if not re.search(r"Robot [CD]\b|exness-demo-[45]", json.dumps(plain(n)))
        ]
        return {
            "decisions": sorted((plain(x) for x in decisions), key=lambda x: str(x["robot"])),
            "intents": sorted((plain(x) for x in intents), key=lambda x: str(x["plain_summary"])),
            "packets": sorted((plain(x) for x in packets), key=lambda x: json.dumps(x)),
            "commands": sorted((plain(x) for x in commands), key=lambda x: str(x["bridge"])),
            "said": sorted(mine, key=lambda x: json.dumps(x)),
            "status": status,
        }

    async def chapter(self, name: str, *, decides: str = "A") -> None:
        """The handler run until ``decides`` have decided on the candles there now."""
        await self.news_of()  # what the setting of this chapter wrote is not the robots'
        self.sql.clear()
        self.order.clear()
        edge.forget()
        usual_gap.forget()  # kept 30 minutes for every robot: whoever asked last measured it
        for _ in range(50):
            await self.run()
            if set(decides) <= self.sql.keys():
                break
            await _later(self.h, self.emus, 0)
        assert set(decides) <= self.sql.keys(), f"{name}: {self.order} never decided"
        assert all(len(x) > 20 for x in self.sql.values()), "no statements were seen"
        got = await self.news_of()
        got["order"] = list(self.order)
        got["statements"] = {k: list(v) for k, v in sorted(self.sql.items())}
        self.chapters[name] = since(got, self.version)


async def learning_run(h: Hfm, settings: Settings, run: mandates.Mandate) -> mandates.Mandate:
    """Robot A's START on its demo's 10,000 USD, as its page does it."""
    now, p = h.env.clock.now(), principal_for(h.env.owner, h.env.clock)
    async with h.env.db.transaction() as conn:
        account = await get_account(conn, account_id=run.account_id)
        await venue_balance.accept_if_needed(conn, account, actor=p.actor, now=now)
        money = await venue_balance.manage_all(
            conn, account, actor=p.actor, now=now, clock=h.env.clock, why="its learning run"
        )
        await trend_test.own_limits(
            conn, principal=p, alias=account.alias, now=now, settings=settings, learning=True
        )
        await trend_test.start(
            conn, account=account, now=now, settings=settings, principal=p, money=money
        )
    async with h.env.db.connect() as conn:
        (m,) = await robot_setup.running(conn, now, robot_setup.ROBOT_A)
    assert m.capital == D(10_000)
    await h.env.svc.reconciler.reconcile(m.account_id, trigger="test")
    return m


async def story(
    settings: Settings,
    db: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    more: dict[str, MT5Emulator] | None = None,
    beside: Callable[[Hfm, dict[str, Any]], Awaitable[list[mandates.Mandate]]] | None = None,
) -> tuple[dict[str, Any], Hfm]:
    """The chapters, each with what Robots A and B did in it. ``more`` and ``beside``: other
    terminals, and what is started on them before the first chapter (Robots C and D), whose accounts
    are then checked with A's and B's."""
    h, emus, adapters, w = await _exness_world(settings, db, more=more)
    t1 = emus[BRIDGE_EXNESS_1]
    t2 = emus[BRIDGE_EXNESS_2] = _exness(22_220_002, D(10_000))
    t2.now_ms = t1.now_ms
    clock = h.env.clock
    mine: ContextVar[list[str] | None] = ContextVar("story", default=None)
    sql: dict[str, list[str]] = {}
    order: list[str] = []

    def statement(_conn: Any, _cursor: Any, text_: str, *_: Any) -> None:
        said = mine.get()
        if said is None or (said and said[-1] == "HANDED"):
            return
        line = " ".join(text_.split())
        said.append(f"{hashlib.sha256(line.encode()).hexdigest()[:12]} {line[:60]}")
        if line.upper().startswith("INSERT INTO BRIDGE_COMMANDS"):
            said.append("HANDED")

    def watched(key: str, step: Any) -> Any:
        async def one(*args: Any, **kwargs: Any) -> Any:
            said: list[str] = []
            token = mine.set(said)
            try:
                decided = await step(*args, **kwargs)
            finally:
                mine.reset(token)
            if decided:
                sql[key] = said
                order.append(f"{key}:{','.join(d.rsplit(':', 1)[1] for d in decided)}")
            return decided

        return one

    monkeypatch.setattr(gold_jobs, "CHECKS", 1)
    monkeypatch.setattr(gold_jobs, "HAND_OVER", 0.0)
    monkeypatch.setattr(gold_jobs, "hfm_now", watched("B", gold_jobs.hfm_now))
    monkeypatch.setattr(gold_jobs, "test_now", watched("A", gold_jobs.test_now))
    registry = Registry()
    gold_jobs.register(registry, h.ctx)

    async def run() -> None:
        await registry.handlers["gold.sim_tick"](h.ctx, {})

    assert db.lane is not None
    for engine in (db.engine, db.lane):  # both made for this test, and gone with it
        event.listen(engine.sync_engine, "before_cursor_execute", statement)

    async with _terminals(h, emus, tmp_path) as (_, silent):
        a = await _start(h, robot_setup.ROBOT_A, adapters[BRIDGE_EXNESS_2], settings)
        a = await learning_run(h, settings, a)
        b = await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        others: list[mandates.Mandate] = []
        if beside is not None:
            others = await beside(h, {"emus": emus, "adapters": adapters, "silent": silent})
        async with db.connect() as conn:
            version, _ = await active_policy(conn)
        told = Told(h, emus, a, b, run, sql, order, version)

        async def quarter(hours: Any = RISING_HOURS, turn: Any = TURN_UP) -> None:
            """The next 15-minute candle, with this signal; every account checked."""
            now = clock.now()
            to = now.replace(minute=now.minute // 15 * 15, second=1) + timedelta(minutes=15)
            await _later(h, emus, int((to - now).total_seconds()))
            await w.candles("1h", hours, 3.0)
            await w.candles("15m", turn, 3.0)
            await paxg(db, clock, "4100.10", "4100.40")
            for m in (a, b, *others):
                await h.env.svc.reconciler.reconcile(m.account_id, trigger="test")

        async def booked() -> None:
            for _ in range(4):
                await h.env.svc.execution.run_cycle()

        async def closed(bid: str, ask: str) -> None:
            """Exness closes what is open at its stop or target; then the price is back."""
            for e in emus.values():
                e.move("XAUUSD", bid, ask)
                e.now_ms -= 1000
            await _later(h, emus, 2)
            await booked()
            for e in emus.values():
                assert not e.positions
                e.move("XAUUSD", "4100.10", "4100.40")
                e.now_ms -= 1000
            await _later(h, emus, 2)
            await paxg(db, clock, "4100.10", "4100.40")

        async def minute(sign: int) -> None:
            """The next 1-minute candle, with a setup of Robot B's."""
            now = clock.now()
            to = now.replace(second=1) + timedelta(minutes=1)
            await _later(h, emus, int((to - now).total_seconds()))
            await _setup(w, sign)
            await paxg(db, clock, "4100.10", "4100.40")

        await quarter(turn=[4400.0] * 68)
        await told.chapter("A: no signal")
        await minute(1)
        await told.chapter("B: a buy", decides="B")
        await booked()
        await closed("4110.00", "4110.30")
        await quarter()
        await told.chapter("A: a buy")
        await booked()
        assert t2.positions
        await quarter()
        await told.chapter("A: a signal while it holds one")
        await _later(h, emus, 24 * 3600)
        await quarter()
        await told.chapter("A: out after 24 hours")
        await booked()
        assert not t2.positions
        await quarter(FALLING_HOURS, TURN_DOWN)
        await told.chapter("A: a sell")
        await booked()
        assert t2.positions
        await closed("4060.00", "4060.30")
        await minute(-1)
        await told.chapter("B: a sell", decides="B")
        await booked()
        if t1.positions:
            await closed("4090.00", "4090.30")
        with monkeypatch.context() as patch:
            patch.setattr(news, "window_at", lambda _now: news.RELEASES[0])
            await quarter()
            await told.chapter("both: a news window")
        for m in (a, b):
            async with db.transaction() as conn:
                await controls.set_status(
                    conn,
                    m.id,
                    controls.PAUSED,
                    "paused by the owner",
                    now=clock.now(),
                    actor=controls.ACTOR,
                )
        await quarter()
        await told.chapter("both: paused")
        for m in (a, b):
            async with db.transaction() as conn:
                await controls.set_status(
                    conn, m.id, controls.RUNNING, "resumed", now=clock.now(), actor=controls.ACTOR
                )
        await _account_stop(
            h, settings, robot_setup.ROBOT_A.alias, D(30), max_order_notional=D(5000)
        )
        await quarter()
        await told.chapter("A: refused by the risk checks")
        await _account_stop(h, settings, robot_setup.ROBOT_A.alias, D(30))
        await _later(h, emus, 60)
        async with db.transaction() as conn:
            await conn.execute(
                equity_snapshots.insert().values(
                    id=uuid7(),
                    account_id=a.account_id,
                    taken_at=clock.now(),
                    equity=D(20_000),
                    cash=D(20_000),
                    positions_value=D(0),
                    price_label="DELAYED",
                    is_simulated=False,
                )
            )
        await quarter()
        await told.chapter("A: stopped for good")
    return told.chapters, h
