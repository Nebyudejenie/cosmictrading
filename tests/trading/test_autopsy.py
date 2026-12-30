"""TA-1 (the owner's request of 2026-12-25, ADR-063): each closed trade of the robots gets its card,
its facts against what its terminal's own records say, and its one label; and the portal's page."""

from __future__ import annotations

import re
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from html import unescape
from typing import Any

import pytest
from sqlalchemy import event, func, select

from cosmic.audit.service import Actor
from cosmic.core.config import Settings
from cosmic.core.ids import uuid7
from cosmic.db.schema_execution import orders as orders_t
from cosmic.db.schema_execution import post_trade_reviews
from cosmic.db.schema_trading import broker_connections
from cosmic.gold import hfm_demo
from cosmic.market import data as md
from cosmic.notify.alerts import Alert
from cosmic.ops.incidents import Category, raise_incident, resolve_by_key
from cosmic.reporting import autopsy as a
from cosmic.reporting import autopsy_facts, autopsy_week, race
from cosmic.trading import orders
from cosmic.trading.accounts import get_account
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_1, BRIDGE_EXNESS_2
from cosmic.trading.exits import propose_close
from cosmic.web.app import create_app
from cosmic.web.filters import fmt_signed
from tests.e2e.test_accessibility import audit
from tests.helpers import client_for, full_login
from tests.telegram_screens import said
from tests.trading.test_gold_m1 import _setup
from tests.trading.test_robots_c_d_step import TERMINAL, Four
from tests.trading.test_robots_c_d_step import four as four

pytestmark = [
    pytest.mark.keeps_binance_paused,
    pytest.mark.exness_market,
    pytest.mark.hfm_dormant,
]
CENT = D("0.01")
AT = {**TERMINAL, "B": BRIDGE_EXNESS_1}


@pytest.fixture(autouse=True)
def _own_days(monkeypatch: pytest.MonkeyPatch) -> None:
    """The robots' own day, which began on 2026-12-15, on this world's day too."""
    monkeypatch.setattr(autopsy_facts, "OWN_DAY_FROM", datetime(2026, 1, 1, tzinfo=UTC))


async def _wait(f: Four, seconds: int) -> None:
    from tests.trading.test_robots_on_exness import _later

    await _later(f.h, f.emus, seconds)


def _price(f: Four, bid: D, *keys: str) -> None:
    """Gold at this price on these robots' terminals; their clocks as they were."""
    for key in keys:
        emu = f.emus[AT[key]]
        emu.move("XAUUSD", str(bid), str(bid + D("0.30")))
        emu.now_ms -= 1000


async def _reviewed(f: Four, n: int) -> None:
    for _ in range(20):
        await f.booked()
        async with f.db.connect() as conn:
            if await conn.scalar(select(func.count()).select_from(post_trade_reviews)) == n:
                return
        for m in f.runs.values():
            await f.h.env.svc.reconciler.reconcile(m.account_id, trigger="test")
        await _wait(f, 1)
    raise AssertionError(f"not {n} trades reviewed")


def _net(emu: Any, ticket: int) -> D:
    """The trade's result in its broker's own deals, after commission and swap."""
    deals = [d for d in emu.deals if d.get("position_id") == ticket]
    return sum((D(str(d[k])) for d in deals for k in ("profit", "commission", "swap")), D(0))


async def _cards(f: Four, robots: Collection[Any] = autopsy_facts.ROBOTS) -> dict[str, a.Card]:
    async with f.db.connect() as conn:
        trades, older = await autopsy_facts.closed(conn, robots, limit=20)
    assert not older
    return {t.robot[-1]: a.judge(t) for t in reversed(trades)}  # each robot's newest


async def _alarm(f: Four, key: str, title: str, start: datetime, end: datetime | None) -> None:
    async with f.db.transaction() as conn:
        await raise_incident(
            conn,
            dedup_key=key,
            category=Category.DATA,
            alert=Alert(
                title=title,
                severity="WARNING",
                what_happened="A test's alarm.",
                verified="-",
                uncertain="-",
                risk_now="-",
                action_taken="-",
                owner_action="-",
            ),
            now=start,
            telegram=False,
        )
        if end is not None:
            await resolve_by_key(conn, dedup_key=key, now=end, resolution="over")


def _tests(card: a.Card) -> dict[str, a.Check]:
    return {c.name: c for c in card.checks}


def rows(page: str) -> dict[str, list[str]]:
    """Each row of a page's tables, by its first cell: its other cells' words."""
    found = re.findall(r'<tr><th scope="row">(.*?)</th>(.*?)</tr>', unescape(page), re.S)
    return {
        name: [
            " ".join(re.sub(r"<[^>]+>", " ", cell).split())
            for cell in re.findall(r"<td>(.*?)</td>", rest, re.S)
        ]
        for name, rest in found
    }


async def _the_week(f: Four, facts: dict[str, a.Facts]) -> None:
    """The week by cause: each trade once, by its main label, in the week it closed in."""
    monday = race.monday(f.h.env.clock.now())
    robots = {r.name[-1]: r for r in autopsy_facts.ROBOTS}
    statements = [0]

    async with f.db.connect() as conn:
        read = await autopsy_week.read(conn, monday, monday + autopsy_week.LONG)
        weeks = {w.robot[-1]: w for w in read}
        assert {k: dict(w.causes) for k, w in weeks.items()} == {
            "A": {a.DATA: 1},
            "B": {},
            "C": {a.OWNER_ACTION: 1},
            "D": {a.RISK: 1},  # never its other cause, EXECUTION
        }
        for key, t in facts.items():
            assert weeks[key].all == autopsy_week.Sum(1, t.net, t.result_r)
            assert weeks[key].own == (autopsy_week.Sum() if key == "C" else weeks[key].all)
        assert weeks["B"].empty
        # dated by the last fill that closed it: to the moment, and its parts before do not count
        c = facts["C"]
        by_you, rest = c.exits
        moment = timedelta(microseconds=1)
        for since, until, seen in (
            (c.closed, c.closed + moment, [c]),
            (by_you.at + moment, c.closed + moment, [c]),
            (c.closed + moment, monday + autopsy_week.LONG, []),
            (monday, rest.at, []),
        ):
            assert await autopsy_facts.between(conn, [robots["C"]], since, until) == seen
        # as many questions for three trades as for one (their days' own starts: Robots C and D);
        # only its own: the terminals report on other connections all the time
        own = conn.sync_connection

        def count(asking: Any, *_: Any) -> None:
            statements[0] += asking is own

        event.listen(f.db.engine.sync_engine, "before_cursor_execute", count)
        try:
            asked = []
            for some in ("C", "ACD"):
                statements[0] = 0
                every = [robots[k] for k in some]
                found = await autopsy_facts.between(conn, every, monday, c.closed + timedelta(1))
                assert {t.robot[-1] for t in found} == set(some)
                asked.append(statements[0])
            assert asked[0] == asked[1]
        finally:
            event.remove(f.db.engine.sync_engine, "before_cursor_execute", count)


async def test_each_robots_closed_trade_gets_its_card(four: Any, settings: Settings) -> None:
    """One signal, three robots, three ends: Robot A's stop is hit as decided; Robot C's owner
    closes a part of it by hand and its target takes the rest; Robot D's stop fills far below."""
    f = await four("ACD")
    await f.quarter()
    await f.tick("A", "C", "D")
    await f.booked()
    await _wait(f, 5)
    start = f.h.env.clock.now()
    held = {}
    for key in "ACD":
        (held[key],) = f.emus[TERMINAL[key]].positions.values()
    pos = held["A"]
    size = {k: p.volume * 100 for k, p in held.items()}
    entry, stop, target = pos.price_open, pos.sl, pos.tp
    async with f.db.connect() as conn:
        assert await autopsy_facts.closed(conn, limit=20) == ([], False)  # none is over yet

    down, up = ((entry - (entry - stop) / 2).quantize(CENT), (entry + 3).quantize(CENT))
    for bid in (down, up):
        _price(f, bid, *AT)  # Robot B's terminal too: gold's market price comes from there
        await _wait(f, 20)
    f.emus[TERMINAL["C"]].by_hand("SELL", "0.05", position=held["C"].ticket)
    await _wait(f, 20)
    await f.booked()
    far = (stop - D("0.4") * (entry - stop)).quantize(CENT)
    _price(f, target, "C")
    await _wait(f, 20)
    _price(f, stop, "A")
    _price(f, far, "D")
    await _wait(f, 20)
    await _reviewed(f, 3)

    cards = await _cards(f)
    assert {k: (c.label, c.others) for k, c in cards.items()} == {
        "A": (a.NORMAL_LOSS, ()),
        "C": (a.OWNER_ACTION, ()),
        "D": (a.RISK, (a.EXECUTION,)),
    }, {k: c.causes for k, c in cards.items()}
    for key, card in cards.items():
        t, emu = card.facts, f.emus[TERMINAL[key]]
        (intent,) = await f.intents(key)
        assert (t.code, t.account) == (intent.trade_code, f"exness-demo-{TERMINAL[key][-1]}")
        assert (t.side, t.filled_side, t.ounces, t.filled) == ("BUY", "BUY", size[key], size[key])
        assert (t.entry, t.stop, t.target) == (entry, stop, target)
        assert (t.sent_stop, t.sent_target) == (stop, target)  # as its bridge was sent them
        assert t.net == _net(emu, held[key].ticket)
        # 1 R: the loss at its stop from the worst price it allowed, as the checks approved it
        assert t.risk == size[key] * (t.limit - stop) and t.limit > entry
        assert (t.bid, t.ask) == (D("4100.00"), D("4100.30")) and t.entry_worse == 0
        assert t.price_age is not None and abs(t.price_age) < 5  # the terminal's clock is its own
        assert t.gap is not None and t.gap <= 50 and t.gap_limit == 50
        assert t.sent_ms is not None and t.requotes == 0 and not t.stalls
        assert t.trends is not None and t.trends.startswith("4-hour trend UP, 1-hour trend UP, 15")
        assert "4-hour trend UP" in t.why
        assert t.opened <= start < t.closed
        # TM-1: why it was that big, as its robot recorded it with its decision
        lot, oz = (x.normalize() for x in (size[key] / 100, size[key]))
        assert t.sized.startswith(f"{lot:f} lot ({oz:f} oz): "), t.sized
        share = {"C": "a fixed 2 % of its", "D": "a fixed 10 % of its"}
        assert share.get(key, "its edge is not proven yet") in t.sized, (key, t.sized)
        assert "about twice the usual 15-minute move" in t.sized
        # its worst and best moments, from the prices its broker's terminals reported
        assert t.best is not None and t.worst is not None and not t.holes
        if key != "C":
            assert t.best == (up - entry) * size[key]
    a_, c, d = (cards[k].facts for k in "ACD")
    (only,) = a_.exits
    assert (only.how, only.price, only.due, only.ounces) == (a.STOP, stop, stop, size["A"])
    assert a_.worst == (stop - entry) * size["A"] == a_.net + a_.costs  # before costs
    (only,) = d.exits
    assert (only.how, only.price, only.due) == (a.STOP, far, stop)
    assert d.worst == (far - entry) * size["D"] and d.result_r is not None and d.result_r < -1.2
    by_you, rest = c.exits
    assert (by_you.how, by_you.price, by_you.ounces, by_you.due) == (a.BY_HAND, up, D(5), None)
    assert (rest.how, rest.price, rest.ounces) == (a.TARGET, target, size["C"] - 5)
    assert c.best == (up - entry) * 5 + (target - entry) * (size["C"] - 5) == c.net + c.costs
    assert c.worst == (down - entry) * size["C"]  # before the owner closed a part of it
    assert not cards["C"].robots_own and cards["A"].robots_own and cards["D"].robots_own
    # each robot's own day: Robot A's 100 USD, Robot C's 6 % and Robot D's 30 % of 10,000
    assert [t.day for t in (a_, c, d)] == [
        a.Day(a_.net, D(100)),
        a.Day(c.net, D(600)),
        a.Day(d.net, D(3000)),
    ]
    assert [t.risk_limit for t in (c, d)] == [D(200), D(1000)]
    # one robot alone, and one trade by its code
    async with f.db.connect() as conn:
        for robot in autopsy_facts.ROBOTS:
            found, _ = await autopsy_facts.closed(conn, [robot], limit=20)
            assert [t.robot for t in found] == [robot.name] * (robot.name != "Robot B")
        assert await autopsy_facts.one(conn, d.code) == d
        assert await autopsy_facts.one(conn, "T-20260101-NONE") is None
        newest, older = await autopsy_facts.closed(conn, limit=2)
        oldest, end = await autopsy_facts.closed(conn, limit=2, offset=2)
        assert (len(newest), older, len(oldest), end) == (2, True, 1, False)
        assert {t.code for t in newest + oldest} == {t.code for t in (a_, c, d)}

    # Its terminal's prices stopped while it was open: DATA. Another terminal's is not its own, a
    # terminal whose Algo Trading is off still sends prices, and before or after it is no matter.
    connection = uuid7()
    async with f.db.transaction() as conn:
        await conn.execute(
            broker_connections.insert().values(
                id=connection,
                nickname="Robot A",
                broker="EXNESS",
                platform="MT5",
                login=1,
                server="Exness-MT5Trial",
                fingerprint="f" * 16,
                declared_type="DEMO",
                password_kind="MASTER",
                slot=BRIDGE_EXNESS_2,
                status="CONNECTED",
                created_at=start,
                created_by="test",
                updated_at=start,
                updated_by="test",
            )
        )
    ten = timedelta(seconds=10)
    await _alarm(
        f, f"data.bridge_offline:{TERMINAL['A']}", "before", start - 9 * ten, a_.opened - ten
    )
    await _alarm(f, f"data.bridge_offline:{BRIDGE_EXNESS_1}", "another's", start + ten, None)
    await _alarm(f, f"broker.connection:{connection}", "Robot A: DEGRADED", start, start + ten)
    await _alarm(f, f"data.fast_lane_silent:{TERMINAL['A']}", "after", a_.closed + ten, None)
    assert (await _cards(f))["A"] == cards["A"]
    await _alarm(
        f, f"broker.connection:{connection}", "Robot A: DOWN", start + ten, start + 2 * ten
    )
    now = await _cards(f)
    assert (now["A"].label, now["A"].others) == (a.DATA, ())
    assert now["A"].causes[0].found.startswith("its terminal's prices stopped on 14 Oct 14:")
    assert (now["C"], now["D"]) == (cards["C"], cards["D"])
    await _the_week(f, {k: card.facts for k, card in now.items()})

    # The page: the newest first, one card a trade, with its label, its facts and every test.
    async with client_for(create_app(settings, db=f.db, clock=f.h.env.clock)) as page:
        await full_login(page, f.h.env.owner, f.h.env.clock)
        written = (await page.get("/gold/autopsy")).text
        assert audit(written) == []
        text = unescape(written)
        for card in now.values():
            t = card.facts
            (shown,) = [x for x in text.split('<details class="card"') if f'id="{t.code}"' in x]
            assert card.label in shown and t.robot in shown and a.MEANS[card.label][:20] in shown
            for test in card.checks:
                assert test.name in shown and test.limit in shown
            assert f"{abs(t.net):,.2f} USD" in shown
        assert "Also EXECUTION" in text
        assert "never in the robot's own statistics" in text
        one = (await page.get("/gold/autopsy?robot=d")).text
        assert d.code in one and a_.code not in one and c.code not in one
        assert (
            "Robot B has not closed a trade yet" in (await page.get("/gold/autopsy?robot=B")).text
        )
        assert "No older trades" in (await page.get("/gold/autopsy?page=2")).text
        assert (await page.get("/gold/autopsy?page=0")).status_code == 422

        # The week's page: a column for each robot with something in it, a row for each label
        written = (await page.get("/gold/autopsy/week")).text
        assert audit(written) == []
        assert re.findall(r'<th scope="col">(Robot \w)</th>', written) == [
            f"Robot {k}" for k in "ACD"
        ]
        table = rows(written)
        said = {
            k: f"1 · {fmt_signed(t.net)} USD · {fmt_signed(t.result_r)} R"
            for k, t in (("A", a_), ("C", c), ("D", d))
        }
        assert table[a.OWNER_ACTION] == ["–", said["C"], "–"]
        assert table[a.RISK] == ["–", "–", said["D"]]
        assert table[a.DATA] == [said["A"], "–", "–"]
        assert table["All its trades"] == list(said.values())
        own = [f"0 won, 1 lost, {fmt_signed(t.result_r)} R" for t in (a_, d)]
        assert table["The robot's own"] == [own[0], "–", own[1]]
        assert not {a.EXECUTION, a.NORMAL_LOSS, a.NORMAL_WIN} & set(table)
        assert "The week after" not in written and "so far" in written
        monday = race.monday(f.h.env.clock.now())
        assert "from Monday 12 Oct 2026" in written and monday.day == 12
        before = (await page.get("/gold/autopsy/week?of=2026-10-11")).text  # the Sunday before
        assert "from Monday 05 Oct 2026" in before and "/gold/autopsy/week?of=2026-10-12" in before
        assert "No robot had a trade or a signal in this week" in before
        assert "of=2025-12-2" not in (await page.get("/gold/autopsy/week?of=0001-01-01")).text


async def test_an_exit_of_the_robots_own_a_requote_and_a_close_from_the_portal(
    four: Any, settings: Settings
) -> None:
    """Robot A closes its trade after 24 hours by its own rule, at the price it decided on, after
    one requote; Robot B's is closed by the owner from the portal."""
    f = await four("AB")
    clock = f.h.env.clock
    await f.quarter()
    await f.tick("A")
    await f.booked()
    await _wait(f, 24 * 3600)
    await f.quarter()
    await f.tick("A")
    await f.booked()
    await _reviewed(f, 1)
    card = (await _cards(f))["A"]
    t = card.facts
    (left,) = t.exits
    decision = await f.decided("A")
    assert decision.action == "EXIT"
    assert (left.how, left.due) == (a.ROBOT, decision.bid)
    assert left.why.startswith("the robot closed it: ")
    assert "24 hours" in left.why
    assert card.label in (a.NORMAL_LOSS, a.NORMAL_WIN), card.causes
    assert _tests(card)["Own exit price"].broken is False
    assert t.closed - t.opened >= timedelta(hours=24)

    # an order of it that Exness requoted before the one that closed it
    (intent, *_) = [i for i in await f.intents("A") if i.id == t.intent_id]
    async with f.db.transaction() as conn:
        first = (
            await conn.execute(
                select(orders_t).where(
                    orders_t.c.intent_id == intent.id, orders_t.c.purpose == "EXIT"
                )
            )
        ).first()
        assert first is not None
        again = await orders.create(
            conn,
            now=clock.now(),
            detail={},
            values={
                k: getattr(first, k)
                for k in (
                    "intent_id",
                    "approval_id",
                    "purpose",
                    "account_id",
                    "instrument_id",
                    "side",
                    "order_type",
                    "quantity",
                    "limit_price",
                    "stop_price",
                    "time_in_force",
                    "expires_at",
                    "authority",
                    "reduce_only",
                    "is_simulated",
                )
            }
            | {"client_order_id": f"{first.client_order_id}-again"},
        )
        o = await orders.get_order(conn, again, lock=True)
        for to in (
            orders.OrderStatus.VALIDATED,
            orders.OrderStatus.AUTHORIZED,
            orders.OrderStatus.SUBMITTING,
            orders.OrderStatus.SUBMITTED,
        ):
            o = await orders.transition(conn, o, to, source=orders.Source.LOCAL, now=clock.now())
        await orders.transition(
            conn,
            o,
            orders.OrderStatus.REJECTED,
            source=orders.Source.BROKER,
            now=clock.now(),
            detail={"reason": "10004 Requote"},
        )
    requoted = (await _cards(f))["A"]
    assert (requoted.label, requoted.facts.requotes) == (a.EXECUTION, 1)

    # Robot B's, closed from the portal: the owner's own proposal and approval
    m = f.runs["B"]
    await _setup(f.w, 1)
    await _wait(f, 1)
    assert await hfm_demo.decide(f.db, clock.now()) == [f"{m.id}:PROPOSED"]
    await f.booked()
    ((ticket, pos),) = f.emus[BRIDGE_EXNESS_1].positions.items()
    await _wait(f, 20)
    async with f.db.transaction() as conn:
        exit_ = await propose_close(
            conn,
            account=await get_account(conn, account_id=m.account_id),
            inst=await md.instrument_by_key(conn, "CFD:XAU/USD@EXNESS"),
            reason="close it from the portal",
            actor=Actor.user(f.h.env.owner.user_id),
            now=clock.now(),
        )
    assert exit_.status == "PROPOSED", exit_.problems
    await f.h.env.approve(exit_.intent_id)
    await _reviewed(f, 2)
    b = (await _cards(f))["B"]
    t = b.facts
    assert (b.label, b.robots_own) == (a.OWNER_ACTION, False)
    assert _tests(b)["Closed by you"].found == "all of it, from the portal"
    assert t.trends == "15-minute trend UP, 5-minute trend UP"
    assert t.net == _net(f.emus[BRIDGE_EXNESS_1], ticket)
    assert t.entry == pos.price_open and t.risk is not None
    assert t.risk <= D(10) == t.risk_limit  # 10 % of its 100 USD
    assert t.day == a.Day(t.net, D(30))

    # The bot's /lasttrade: its short answer and the card under it say the same (TA-3)
    told = await said(f.db, clock, settings, "lasttrade", "b")
    assert "Why it ended: you closed it from the portal." in told
    assert f"🔎 {a.OWNER_ACTION}: " in told and " R, after costs" not in told
    told = await said(f.db, clock, settings, "lasttrade", "a")
    assert "Why it ended: it was still open after 24 hours, so the robot closed it" in told
    assert f"🔎 {a.EXECUTION}: " in told and "• Requotes: 1 (limit: none)" in told
