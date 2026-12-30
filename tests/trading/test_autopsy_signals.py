"""TA-2 (the owner's request of 2026-12-25, ADR-063): the robots' signals that became no trade get
their cards, from what the robots, the checks and the emulated terminals recorded; what the price
did after each; the ones that are only counted; and the portal's page."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal as D
from html import unescape
from typing import Any

import pytest
from sqlalchemy import select, text

from cosmic.core.config import Settings
from cosmic.core.ids import uuid7
from cosmic.db.schema_execution import trade_intents
from cosmic.gold import controls, hfm_demo, predictions, probability, trend_buy, trend_test
from cosmic.gold.home import EXNESS_GOLD
from cosmic.market import data as md
from cosmic.market import hfm_candles
from cosmic.reporting import autopsy_signals as s
from cosmic.reporting import autopsy_signals_facts as facts
from cosmic.reporting.autopsy_facts import ROBOTS
from cosmic.trading import approvals, context_builder, news
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_1
from cosmic.web.app import create_app
from tests.e2e.test_accessibility import audit
from tests.helpers import client_for, full_login
from tests.trading.test_autopsy import rows
from tests.trading.test_gold_m1 import _setup
from tests.trading.test_hfm import paxg
from tests.trading.test_robots_c_d_step import (
    FALLING_HOURS,
    TERMINAL,
    TURN_DOWN,
    Four,
)
from tests.trading.test_robots_c_d_step import four as four
from tests.trading.test_robots_on_exness import _later, _reported

pytestmark = [
    pytest.mark.keeps_binance_paused,
    pytest.mark.exness_market,
    pytest.mark.hfm_dormant,
]
MINUTE = timedelta(minutes=1)
SPREAD = D("0.30")
FLAT = D(4100)
PRICE = ("4100.10", "4100.40")


async def _minutes(f: Four, start: datetime, until: datetime, **at: tuple[D, D]) -> None:
    """Gold's 1-minute candles (the bid's) from ``start`` to ``until``: flat, but for the lows and
    highs of ``at`` (``m3``: the fourth minute's)."""
    rows, t, n = [], start.replace(second=0, microsecond=0), 0
    while t < until:
        low, high = at.get(f"m{n}", (FLAT, FLAT))
        rows.append({"t": t, "l": min(low, FLAT), "h": max(high, FLAT), "c": FLAT})
        t, n = t + MINUTE, n + 1
    async with f.db.transaction() as conn:
        ids = (
            await conn.execute(
                text(
                    "SELECT (SELECT id FROM instruments WHERE canonical_key = :i) AS inst, "
                    "(SELECT id FROM sources WHERE key = :s) AS src"
                ),
                {"i": hfm_candles.FEED.instrument, "s": hfm_candles.FEED.source},
            )
        ).one()
        await conn.execute(text("DELETE FROM bars WHERE timeframe = '1m'"))
        run = uuid7()
        await conn.execute(
            text(
                "INSERT INTO fetch_runs (id, source_id, kind, started_at, finished_at, status) "
                "VALUES (:r, :s, 't', :n, :n, 'SUCCESS')"
            ),
            {"r": run, "s": ids.src, "n": until},
        )
        await conn.execute(
            text(
                "INSERT INTO bars (instrument_id, source_id, timeframe, open_time, open, high, "
                "low, close, volume, is_complete, fetch_run_id, ingested_at, updated_at) VALUES "
                "(:i, :s, '1m', :t, :c, :h, :l, :c, 1, true, :r, :t, :t)"
            ),
            [r | {"i": ids.inst, "s": ids.src, "r": run} for r in rows],
        )


async def _cards(f: Four, now: datetime | None = None, **of: Any) -> list[s.Signal]:
    async with f.db.connect() as conn:
        found, older = await facts.cards(
            conn, now=now or f.h.env.clock.now(), limit=of.pop("limit", 50), **of
        )
    assert not older
    return found


async def _week(f: Four) -> dict[str, facts.Tally]:
    f.h.env.clock.advance(seconds=1)  # the last decision was at this moment
    now = f.h.env.clock.now()
    async with f.db.connect() as conn:
        found = await facts.tally(conn, ROBOTS, now - timedelta(days=7), now)
    return {name[-1]: of for name, of in found.items()}


def _of(refused: list[str], missed: list[str], others: list[str]) -> facts.Tally:
    return facts.Tally(Counter(refused), Counter(missed), Counter(others))


async def test_each_signal_that_became_no_trade_has_its_card(
    four: Any, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = await four("ACD")
    clock = f.h.env.clock
    of = {m.account_id: key for key, m in f.runs.items()}
    real = f.h.env.svc.execution.execute_intent

    async def each(intent_id: Any) -> Any:
        async with f.db.connect() as conn:
            key = of[
                await conn.scalar(
                    select(trade_intents.c.account_id).where(trade_intents.c.id == intent_id)
                )
            ]
        if key == "C":
            clock.advance(seconds=1.2)
            for e in f.emus.values():
                e.now_ms += 1200
        with monkeypatch.context() as patch:
            if key == "D":
                patch.setattr(news, "window_at", lambda _now: news.RELEASES[0])
            done = await real(intent_id)
        if key == "A":  # requoted; the price is back before the others decide
            terminal = f.emus[TERMINAL["A"]]
            terminal.moved = D(0)
            terminal.move("XAUUSD", "4100.00", "4100.30")
            await _reported(terminal)
        return done

    # 1. One BUY for all three: Exness requotes Robot A's order, Robot C's is too late to leave,
    # and a news window opens before Robot D's leaves.
    first = await f.quarter()
    f.emus[TERMINAL["A"]].moved = D(5)
    with monkeypatch.context() as patch:
        patch.setattr(f.h.env.svc.execution, "execute_intent", each)
        await f.tick("A", "C", "D")
    await _later(f.h, f.emus, 1)
    await f.booked()
    waiting = await _cards(f)  # Robot D's proposal is not over yet: its time still runs
    assert [(c.robot[-1], c.stop.what) for c in waiting] == [("C", s.SLOW), ("A", s.REQUOTE)]
    await _later(f.h, f.emus, 301)
    async with f.db.transaction() as conn:
        await approvals.expire_sweep(conn, now=clock.now())

    # 2. A SELL inside a news window: the robots refuse it themselves.
    with monkeypatch.context() as patch:
        patch.setattr(news, "window_at", lambda _now: news.RELEASES[0])
        await f.quarter(FALLING_HOURS, TURN_DOWN)
        await f.tick("A", "C", "D")

    # 3. A BUY: Robot A has stopped for good, Robot C is paused, Robot D trades it.
    await f.set("A", controls.LOSS_LIMIT, "its own stop for good")
    await f.set("C", controls.PAUSED, controls.BY_THE_OWNER)
    await f.quarter()
    await f.tick("A", "C", "D")
    await f.booked()
    await _later(f.h, f.emus, 2)
    await f.booked()
    assert f.emus[TERMINAL["D"]].positions
    assert [i.status for i in await f.intents("D")] == ["EXPIRED", "EXECUTED"]

    # 4. Another: Robot A's second after its stop, Robot C's account is locked, Robot D holds one.
    await f.set("C", controls.RUNNING, "resumed")
    history = context_builder.loss_history

    async def ten(conn: Any, account_id: Any, *more: Any, **named: Any) -> Any:
        found = await history(conn, account_id, *more, **named)
        return (found[0], 10) if of[account_id] == "C" else found

    with monkeypatch.context() as patch:
        patch.setattr(context_builder, "loss_history", ten)
        await f.quarter()
        await f.tick("A", "C", "D")

    now = clock.now()
    await _minutes(f, first, now)
    cards = await _cards(f)
    assert [(c.robot[-1], c.side, c.stop.kind, c.stop.what) for c in cards] == [
        ("C", "BUY", s.REFUSED, s.LOCK),
        ("A", "BUY", s.REFUSED, s.FOR_GOOD),
        ("D", "SELL", s.REFUSED, s.NEWS),
        ("C", "SELL", s.REFUSED, s.NEWS),
        ("A", "SELL", s.REFUSED, s.NEWS),
        ("D", "BUY", s.REFUSED, "a news window (R13)"),
        ("C", "BUY", s.MISSED, s.SLOW),
        ("A", "BUY", s.MISSED, s.REQUOTE),
    ], [c.stop for c in cards]
    assert await _week(f) == {
        "A": _of([s.NEWS, s.FOR_GOOD], [s.REQUOTE], [s.AFTER_STOP]),
        "C": _of([s.NEWS, s.LOCK], [s.SLOW], [s.PAUSED]),
        "D": _of([s.NEWS, "a news window (R13)"], [], [s.HELD]),
    }
    requoted, late, blocked = cards[7], cards[6], cards[5]
    for key, card in zip("ACD", (requoted, late, blocked), strict=True):
        (intent, *_) = await f.intents(key)
        assert (card.code, card.intent_id) == (intent.trade_code, intent.id)
        assert card.account == f"exness-demo-{TERMINAL[key][-1]}"
        assert (card.bid, card.ask, card.ounces) == (D(4100), D("4100.30"), intent.quantity)
        assert "4-hour trend UP" in card.why
        plan = card.plan
        assert plan is not None and plan.own and plan.limit == intent.limit_price
        assert plan.stop < D(4100) < plan.limit < plan.target
    assert "10004" in requoted.stop.why and requoted.sent_ms is not None
    assert late.sent_ms is None and "too late" in late.stop.why
    # stopped before it set its prices: worked out from the candles, as its own rule reads them
    async with f.db.connect() as conn:
        reading = await trend_test.reading_now(conn, now, sell=True)
        tick = (await md.instrument_by_key(conn, EXNESS_GOLD)).tick_size
    assert reading.atr is not None and tick is not None
    own = trend_buy.levels(
        reading.atr, FLAT, FLAT + SPREAD, tick, trend_test.SLIPPAGE, trend_buy.BUY
    )
    assert isinstance(own, trend_buy.Levels)
    assert cards[0].plan == s.Plan(own.limit, own.stop, own.take_profit, False)
    assert all(c.plan is not None and not c.plan.own and c.ounces is None for c in cards[:5])
    stopped = cards[1]
    assert stopped.plan is not None and requoted.plan is not None

    # What the price did after, from the minute it was decided in
    assert {c.after.how for c in cards if c.after} == {s.OPEN}
    plan = requoted.plan
    sell = cards[4].plan
    assert sell is not None and sell.target < sell.limit < sell.stop
    at_sell = int((cards[4].at.replace(second=0) - first.replace(second=0)) / MINUTE)
    at_stopped = int((stopped.at.replace(second=0) - first.replace(second=0)) / MINUTE)
    moves = {
        "m3": (FLAT, plan.target),  # the first BUY's target, exactly
        f"m{at_sell + 2}": (FLAT, sell.stop - SPREAD),  # a SELL closes at the ask
        f"m{at_stopped + 4}": (stopped.plan.stop, stopped.plan.target),  # both: the stop
    }
    await _minutes(f, first, now, **moves)
    cards = await _cards(f)
    minute = first.replace(second=0, microsecond=0)
    for card in cards[5:]:
        assert card.after == s.After(s.TARGET, minute + 4 * MINUTE, plan.target)
        assert card.result_r == (plan.target - D("4100.30")) / (plan.limit - plan.stop)
    for card in cards[2:5]:
        assert card.after == s.After(s.STOPPED, minute + (at_sell + 3) * MINUTE, sell.stop)
        assert card.result_r is not None and -1 < card.result_r < D("-0.9")
    assert cards[1].after == s.After(
        s.STOPPED, minute + (at_stopped + 5) * MINUTE, stopped.plan.stop
    )
    assert cards[0].after == s.After(s.OPEN)
    # a minute before it is missing: which came first is not known
    async with f.db.transaction() as conn:
        await conn.execute(text("DELETE FROM bars WHERE open_time = :t"), {"t": minute + MINUTE})
    assert (await _cards(f))[7].after == s.After(s.NO_DATA)
    # nothing touched for 24 hours: closed at their end, a SELL at the ask
    later = first + timedelta(hours=26)
    await _minutes(f, first, later, **{f"m{at_sell + 30}": (FLAT - 1, FLAT + 1)})
    held = {c.at: c for c in await _cards(f, later)}
    assert {c.after.how for c in held.values() if c.after} == {s.TIME}
    for c in held.values():
        assert c.after == s.After(s.TIME, c.at + s.HOLD, FLAT if c.side == "BUY" else FLAT + SPREAD)

    # The page: the newest first, by robot and by kind, with this week's numbers
    await _minutes(f, first, now, **moves)
    async with client_for(create_app(settings, db=f.db, clock=clock)) as page:
        await full_login(page, f.h.env.owner, clock)

        async def shown(query: str = "") -> list[str]:
            got = await page.get(f"/gold/autopsy/signals{query}")
            assert got.status_code == 200
            return unescape(got.text).split('<details class="card"')[1:]

        everything = await shown()
        assert len(everything) == len(cards)
        for card, found in zip(cards, everything, strict=True):
            assert f'id="s-{card.id}"' in found and card.stop.what in found
            for name, said in s.told(card):
                assert name in found and said in found
            assert ("its full record" in found) is (card.intent_id is not None)
        assert len(await shown("?robot=d")) == 2 and len(await shown("?robot=B")) == 0
        assert len(await shown("?kind=missed")) == 2 and len(await shown("?kind=refused")) == 6
        assert len(await shown("?kind=nonsense&robot=C")) == 3
        assert await shown("?page=2") == []
        written = (await page.get("/gold/autopsy/signals")).text
        assert audit(written) == []
        whole = unescape(written)
        assert "1 × it had stopped for good" in whole and "1 × a trade was already open" in whole
        assert (await page.get("/gold/autopsy/signals?page=0")).status_code == 422
        # the week's page: what stopped them, by robot; Robot D's own trade is still open
        written = (await page.get("/gold/autopsy/week")).text
        assert audit(written) == []
        assert "No robot closed a trade in this week." in written
        table = rows(written)
        assert table["Robot A"] == [
            f"2 1 × {s.NEWS} 1 × {s.FOR_GOOD}",
            f"1 1 × {s.REQUOTE}",
            f"1 1 × {s.AFTER_STOP}",
        ]
        assert table["Robot D"][1] == "none" and table["Robot D"][2].endswith(s.HELD)
        assert "Robot B" not in table


async def test_robot_bs_side_is_its_forecasts_when_it_had_not_read_its_rule(
    four: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = await four("B")
    m, clock, emu = f.runs["B"], f.h.env.clock, f.emus[BRIDGE_EXNESS_1]

    async def minute(sign: int = 1) -> list[str]:
        await _later(f.h, f.emus, 59)
        await _setup(f.w, sign)
        for e in f.emus.values():
            e.move("XAUUSD", *PRICE)
        await _later(f.h, f.emus, 1)
        await paxg(f.db, clock, *PRICE)
        async with f.db.transaction() as conn:  # stored each minute, whether it runs or not
            await predictions.ensure(conn, clock.now(), probability.MODEL)
        return await hfm_demo.decide(f.db, clock.now())

    # paused by the owner: only counted, on its forecast's side
    await f.set("B", controls.PAUSED, controls.BY_THE_OWNER)
    assert await minute() == [f"{m.id}:WAIT"]
    # stopped for the day: refused, with the prices its rule would have set
    await f.set("B", controls.RUNNING, "resumed")
    words = (
        "WAIT — stopped for today: today's net realized result -30.10 reached the daily loss "
        f"limit of 30.00; {controls.AGAIN_ROBOT}"
    )
    with monkeypatch.context() as patch:
        patch.setattr(controls, "day_stop", lambda *_: words)
        assert await minute(-1) == [f"{m.id}:WAIT"]
    refused_at = clock.now()
    # a minute it writes no decision on, then an order the price leaves behind
    await _later(f.h, f.emus, 60)
    assert await minute() == [f"{m.id}:PROPOSED"]
    emu.move("XAUUSD", "4100.50", "4100.80")
    await _reported(emu)
    await f.booked()

    gone, refused = await _cards(f)
    assert (gone.robot, gone.side, gone.stop.kind, gone.stop.what) == (
        "Robot B",
        "BUY",
        s.MISSED,
        s.GONE,
    ), gone.stop
    assert gone.plan is not None and gone.plan.own
    assert (refused.side, refused.stop) == (
        "SELL",
        s.Stop(s.REFUSED, s.DAY, words.removeprefix("WAIT — ")),
    )
    assert refused.at <= refused_at and refused.intent_id is None
    lv = probability.levels(probability.MODEL, "SELL", *map(D, PRICE), D("0.01"))
    assert isinstance(lv, probability.Levels)
    assert refused.plan == s.Plan(lv.limit, lv.stop, lv.take_profit, False)
    assert "1-minute momentum" in refused.why
    assert (await _week(f))["B"] == _of([s.DAY], [s.GONE], [s.PAUSED, s.SILENT])
