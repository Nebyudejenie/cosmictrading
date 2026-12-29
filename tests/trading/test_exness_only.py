"""S139, the owner's "EXNESS ONLY" of 2026-12-06: CosmicTrading uses one broker, Exness.

HFM's code stays, dormant behind one switch (``exness_only.HFM``, off), so its history stays readable
and its tests keep running with it on. With it off, as production ships, nothing the owner sees
says HFM: every page they can reach from the dashboard, every Telegram command's answer, every
message the robots sent and the daily, weekly and monthly reports, the morning report (S140) among
them, with both robots on their Exness demos and the HFM demo disabled, as production has them."""

from __future__ import annotations

import asyncio
import html
import re
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx
import pytest
from sqlalchemy import select

from cosmic.audit.service import Actor
from cosmic.core import exness_only
from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema import audit_events, notifications
from cosmic.db.schema_execution import trading_mandates
from cosmic.db.schema_trading import accounts
from cosmic.gold import hfm_demo, robot_setup, trend_test
from cosmic.market import jobs as market_jobs
from cosmic.notify.alerts import Alert
from cosmic.notify.telegram.handlers import Update
from cosmic.notify.telegram.runner import notification_text
from cosmic.notify.telegram.screens import SCREENS
from cosmic.notify.telegram.screens.facts import LETTERS
from cosmic.ops.incidents import Category, is_open, raise_incident
from cosmic.reporting import daily, morning, periodic
from cosmic.trading import connections
from cosmic.trading import jobs as trading_jobs
from cosmic.trading.brokers.mt5_bridge import (
    ADAPTER_EXNESS,
    ADAPTER_EXNESS_1,
    ADAPTER_EXNESS_2,
    ADAPTER_EXNESS_4,
    ADAPTER_EXNESS_5,
    BRIDGE_EXNESS_1,
    BRIDGE_EXNESS_2,
)
from cosmic.trading.policy import active_policy
from cosmic.web.app import create_app
from cosmic.web.routes import brokers as brokers_routes
from cosmic.web.routes import portal
from tests.helpers import client_for, csrf_from, full_login
from tests.trading.test_gold_m1 import _setup
from tests.trading.test_gold_trend_test import RISING_HOURS, TURN_UP
from tests.trading.test_robots_on_exness import (
    _exness_world,
    _hfm_run_of_robot_b,
    _later,
    _start,
    _terminals,
)
from tests.trading.test_telegram import TG_ID, linked

pytestmark = [pytest.mark.keeps_binance_paused, pytest.mark.exness_market, pytest.mark.hfm_dormant]

HFM = re.compile(r"\bhfm\b", re.IGNORECASE)
MOST_PAGES = 400  # a bound on the crawl, reported when reached (never silently)
COMMANDS = (
    "/start",
    "/help",
    *(f"/{key}" for key in SCREENS),
    *(f"/{key} {x}" for key, s in SCREENS.items() if s.by_robot for x in LETTERS),
    "/approvals",
    "/gold",
)
# Never opened by the crawl: leaving, and what is not a page (files, the bridge's own API)
NOT_PAGES = ("/logout", "/static/", "/api/", "/bridge/", "/healthz", "/ready", "/metrics")
# Pages as they read right after one of the owner's presses: reached by a redirect, not a link
AFTER_A_PRESS = (
    "/?balance=accepted",
    "/?limits=set",
    "/gold/sim?started=hundred",
    "/gold/sim?started=test",
    "/gold/sim?started=robot-b",
)
# History is never rewritten: the audit trail and the alerts already sent keep their words. They
# are counted apart (``history``); every message sent from the switch on is counted itself.
HISTORY_PAGES = ("/audit", "/alerts")
# Reasons typed before the switch, quoted as typed where the last change is shown (this world's
# own: the HFM test world opened its authority and policy with them)
TYPED_BEFORE = ("HFM demo for tests", "allow HFM gold for tests")


def said(text: str) -> list[str]:
    """Each place ``text`` says HFM, with a little of what is around it."""
    return [
        " ".join(text[max(0, m.start() - 50) : m.end() + 50].split()) for m in HFM.finditer(text)
    ]


def readable(page: str) -> str:
    """A page as its reader meets it: its words, its title and the words its controls show or
    say aloud (title, alt, aria-label, placeholder), without markup, scripts or styles."""
    page = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", page)
    shown = re.findall(r'\b(?:title|alt|aria-label|placeholder)="([^"]*)"', page)
    words = re.sub(r"(?s)<[^>]+>", " ", page)
    return html.unescape(" ".join([words, *shown]))


def _links(page: str, at: str) -> Iterable[str]:
    for href in re.findall(r'<a\b[^>]*\bhref="([^"#]+)', page):
        url = urljoin(at, html.unescape(href))
        parts = urlsplit(url)
        if parts.netloc not in ("", "testserver"):
            continue
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        if path.startswith("/") and not path.startswith(NOT_PAGES):
            yield path


async def crawl(c: httpx.AsyncClient, start: Iterable[str]) -> tuple[dict[str, str], list[str]]:
    """Every page reachable from ``start`` by its links, as the signed-in owner: their readable
    words by path, and the paths not opened because ``MOST_PAGES`` was reached. A page that
    fails (5xx) fails the crawl: an error page would hide what the page says."""
    seen: dict[str, str] = {}
    todo = list(dict.fromkeys(start))
    left: list[str] = []
    while todo:
        path = todo.pop(0)
        if path in seen:
            continue
        if len(seen) >= MOST_PAGES:
            left.append(path)
            continue
        r = await c.get(path)
        assert r.status_code < 500, f"{path} failed: {r.status_code}"
        if r.status_code != 200 or "text/html" not in r.headers.get("content-type", ""):
            seen[path] = ""
            continue
        seen[path] = readable(r.text)
        todo += [p for p in _links(r.text, path) if p not in seen]
    return seen, left


async def everything_seen(
    settings: Settings, db: Database, tmp_path: Path
) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """What the owner meets, by place, with each place it says HFM: production's world (Robot B
    moved from its HFM demo, now disabled, to its own Exness demo; Robot A on its own; a signal
    traded), every page, every Telegram answer and message, and the reports; and, apart, the
    history (``HISTORY_PAGES`` and the messages sent before the switch)."""
    h, emus, adapters, w = await _exness_world(settings, db)
    await _hfm_run_of_robot_b(h, tmp_path, settings)  # the HFM past, as production holds it
    found: dict[str, list[str]] = {}
    async with _terminals(h, emus, tmp_path):
        await _start(h, robot_setup.ROBOT_B, adapters[BRIDGE_EXNESS_1], settings)
        await _start(h, robot_setup.ROBOT_A, adapters[BRIDGE_EXNESS_2], settings)
        switched = h.env.clock.now()  # production since its release: both robots on Exness
        h.env.clock.advance(seconds=1)
        # Robot A takes a BUY signal: its messages and its trade on the pages
        await w.candles("1h", RISING_HOURS, 3.0)
        await w.candles("15m", TURN_UP, 3.0)
        await _later(h, emus, 1)
        for _ in range(50):
            if await trend_test.decide(db, h.env.clock.now()):
                break
            await asyncio.sleep(0.05)
        for _ in range(4):
            await h.env.svc.execution.run_cycle()
        await _later(h, emus, 1)
        app = create_app(settings, db=db, clock=h.env.clock)
        async with client_for(app, raise_app_exceptions=False) as c:
            await full_login(c, h.env.owner, h.env.clock)
            # the dashboard, and the states a press leads to (Qodo's S139 review, finding 6)
            pages, left = await crawl(c, ["/", *AFTER_A_PRESS])
        assert not left, f"{len(left)} pages not opened (more than {MOST_PAGES}): {left[:10]}"
        assert len(pages) > 40  # the crawl reached the site, not only its sign-in
        history: dict[str, list[str]] = {}
        for path, words in pages.items():
            if path.startswith(HISTORY_PAGES):
                history[f"page {path}"] = said(words)
                continue
            for typed in TYPED_BEFORE:
                words = words.replace(typed, "")
            found[f"page {path}"] = said(words)
        bot, _ = await linked(h.env)
        for command in COMMANDS:
            replies = await bot.handle(Update(TG_ID, TG_ID, "private", text=command))
            found[f"Telegram {command}"] = said("\n".join(r.text for r in replies))
        now = h.env.clock.now()
        async with db.connect() as conn:
            found["the daily report"] = said(await daily.daily_report(conn, now))
            # S140, the owner's "HFM can never come back in what I read": the morning report
            # built on its own (the daily report would show a note in its place if it failed),
            # read whole; both robots' parts built, none replaced by its "not available" note.
            # (An open trade's line, "its stop and target with Exness (protection check OK)", is
            # read in tests/trading/test_morning_report.py.)
            read = "\n".join(await morning.morning_lines(conn, now))
            found["the morning report"] = said(read)
            assert "🤖 Robot A · Exness demo" in read and "🤖 Robot B · Exness demo" in read, read
            assert "Entries: 1 tried" in read and "not available this time" not in read, read
            for p in (periodic.last_week(now), periodic.last_month(now)):
                found[f"the report {p.label}"] = said(await periodic.period_report(conn, p, now))
            for n in await conn.execute(
                select(notifications.c.kind, notifications.c.payload, notifications.c.created_at)
            ):
                text = notification_text(n.kind, dict(n.payload))
                into = found if n.created_at > switched else history
                into.setdefault(f"message {n.kind}", []).extend(said(text))
    return (
        {where: places for where, places in found.items() if places},
        {where: places for where, places in history.items() if places},
    )


async def test_nothing_the_owner_sees_says_hfm(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    assert not exness_only.hfm()  # as production ships
    found, history = await everything_seen(settings, db, tmp_path)
    kept = sum(len(v) for v in history.values())
    print(f"\nhistory, kept as it was: HFM {kept} times in {len(history)} places")
    total = sum(len(v) for v in found.values())
    print(f"\nHFM said {total} times in {len(found)} places")  # the report's count
    for where, places in sorted(found.items()):
        print(f"{len(places):4}  {where}: {places[0]}")
    assert not found, f"HFM said {total} times in {len(found)} places: {sorted(found)}"


async def test_hfm_alarms_close_while_it_is_dormant_and_terminal_3_s_stay(db: Database) -> None:
    """Production on 2026-12-06 held four open alarms about the HFM demos' silent bridges and
    accounts. The market data's watch closes them while HFM is dormant; an alarm about terminal 3
    (``hfm-real``: the owner's real Exness account, read-only) is never closed by it."""
    now = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
    alarm = Alert("t", "WARNING", "w", "v", "u", "r", "a", "o")
    keys = (
        "data.bridge_offline:hfm-demo",
        "data.fast_lane_silent:hfm-demo",
        "accounting.venue_unreachable:hfm-demo-2",
        "data.source_stale:hfm_mt5_bridge",
        "data.bridge_offline:hfm-real",
        "data.bridge_offline:exness-demo-1",
    )
    async with db.transaction() as conn:
        for key in keys:
            await raise_incident(
                conn, dedup_key=key, category=Category.DATA, alert=alarm, now=now, telegram=False
            )
        assert await market_jobs.rest_dormant_hfm(conn, now) == 4
        still = {k for k in keys if await is_open(conn, k)}
    assert still == {"data.bridge_offline:hfm-real", "data.bridge_offline:exness-demo-1"}


async def test_both_robots_trade_on_exness_with_hfm_dormant_as_the_worker_builds_them(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """Qodo's S139 review, finding 4: the robots' order path with HFM off, as production ships.
    The trading services are built as the worker builds them (``trading.jobs.build_services``):
    no HFM bridge. Robot B takes a 1-minute setup and Robot A a BUY signal, each on its own
    Exness demo; each order carries its stop-loss and take-profit, held by Exness; each robot's
    books then agree with its own demo."""
    h, emus, _, w = await _exness_world(settings, db)
    svc = trading_jobs.build_services(
        db, h.env.clock, settings, wait=timedelta(seconds=10), poll_seconds=0.02, slow_wait=0.2
    )
    assert svc.brokers.hfm is None
    # S151a: terminals 4 and 5's demo adapters too (dormant, used only through an account)
    assert set(svc.brokers.hfms) == {
        ADAPTER_EXNESS,
        ADAPTER_EXNESS_1,
        ADAPTER_EXNESS_2,
        ADAPTER_EXNESS_4,
        ADAPTER_EXNESS_5,
    }
    h.env.svc = svc
    h.ctx.services["trading"] = svc
    t1, t2 = emus[BRIDGE_EXNESS_1], emus[BRIDGE_EXNESS_2]
    async with _terminals(h, emus, tmp_path):
        b = await _start(h, robot_setup.ROBOT_B, svc.brokers.hfms[ADAPTER_EXNESS_1], settings)
        a = await _start(h, robot_setup.ROBOT_A, svc.brokers.hfms[ADAPTER_EXNESS_2], settings)
        await _setup(w)  # Robot B: a 1-minute setup
        await _later(h, emus, 1)
        assert await hfm_demo.decide(db, h.env.clock.now()) == [f"{b.id}:PROPOSED"]
        for _ in range(4):
            await svc.execution.run_cycle()
        (pb,) = t1.positions.values()
        assert pb.sl is not None and pb.tp is not None and not t2.positions
        await w.candles("1h", RISING_HOURS, 3.0)  # Robot A: a BUY signal
        await w.candles("15m", TURN_UP, 3.0)
        await _later(h, emus, 1)
        decided: list[str] = []
        for _ in range(50):
            decided = await trend_test.decide(db, h.env.clock.now())
            if decided:
                break
            await asyncio.sleep(0.05)
        assert decided == [f"{a.id}:PROPOSED"]
        for _ in range(4):
            await svc.execution.run_cycle()
        (pa,) = t2.positions.values()
        assert pa.sl is not None and pa.tp is not None and len(t1.positions) == 1
        await _later(h, emus, 1)
        for spec in (robot_setup.ROBOT_B, robot_setup.ROBOT_A):
            async with db.connect() as conn:
                account_id = await conn.scalar(
                    select(accounts.c.id).where(accounts.c.alias == spec.alias)
                )
            assert (await svc.reconciler.reconcile(account_id, trigger="test")).passed, spec.name


async def test_hfm_is_neither_offered_nor_acted_on_and_its_runs_never_decide(
    settings: Settings, db: Database, tmp_path: Path
) -> None:
    """Qodo's S139 review, findings 1, 2, 3 and 5. With HFM dormant:
    - an HFM run left active neither decides nor self-tests (its account is not served), and
      the robots' OFF still ends it (its last review, S139b);
    - an HFM broker connection is neither watched nor signed in, and its alarm closes;
    - a hidden HFM connection cannot be acted on, nor shown as a robot's account;
    - a proposal on an HFM account, the daily robot and the HFM self-test are refused."""
    h, _, _, _ = await _exness_world(settings, db)
    old = await _hfm_run_of_robot_b(h, tmp_path, settings)  # an HFM run left active
    now = h.env.clock.now()
    async with db.transaction() as conn:
        assert old not in {m.id for m in await hfm_demo.gold_mandates(conn, now)}
        cid = await connections.create(
            conn,
            settings,
            nickname="old HFM demo",
            login="12345678",
            server="HFMarketsGlobal-Demo",
            declared_type="DEMO",
            password="a-password",
            actor=Actor.user(h.env.owner.user_id),
            now=now,
            broker="HFM",
        )
        alarm = Alert("t", "WARNING", "w", "v", "u", "r", "a", "o")
        await raise_incident(
            conn,
            dedup_key=f"broker.connection:{cid}",
            category=Category.DATA,
            alert=alarm,
            now=now,
            telegram=False,
        )
    await connections.check_health(db, now)
    async with db.connect() as conn:
        assert not await is_open(conn, f"broker.connection:{cid}")
        c = await connections.get(conn, cid)
        ghost = connections.RobotAccount(c, None, None, None)
    app = create_app(settings, db=db, clock=h.env.clock)
    async with client_for(app) as client:
        token = await full_login(client, h.env.owner, h.env.clock)
        assert (await client.get(f"/brokers/{cid}")).status_code == 404
        for action in ("execution", "save", "disconnect"):
            r = await client.post(
                f"/brokers/{cid}/{action}",
                data={"csrf_token": token, "execution": "ON"},
            )
            assert r.status_code == 404, action
        for path in ("/gold/daily/start", "/gold/hfm/selftest"):
            r = await client.post(path, data={"csrf_token": token})
            assert r.status_code == 404, path
        page = (await client.get("/proposals/new")).text
        r = await client.post(
            "/proposals",
            data={
                "csrf_token": csrf_from(page),
                "account_alias": "hfm-demo",
                "instrument_key": "CFD:XAU/USD@HFM",
                "quantity": "1",
                "limit_price": "4100",
                "price_band_low": "4090",
                "price_band_high": "4110",
                "max_slippage_bps": "10",
            },
        )
        assert r.status_code in (400, 422) and "Exness only" in r.text
        # OFF still reaches the dormant run (Qodo's last S139 review): it only takes risk away
        async with db.connect() as conn:
            told = set(await conn.scalars(select(notifications.c.id)))
        r = await client.post("/gold/hfm/off", data={"csrf_token": token})
        assert r.status_code == 303
    async with db.connect() as conn:
        ended = await conn.scalar(
            select(trading_mandates.c.status).where(trading_mandates.c.id == old)
        )
        new = list(await conn.execute(select(notifications).where(notifications.c.id.not_in(told))))
        audited = await conn.scalar(
            select(audit_events.c.payload).where(
                audit_events.c.action == "mandate.revoked", audit_events.c.entity_id == str(old)
            )
        )
    assert ended == "REVOKED" and audited is not None  # ended, and audited
    # told to no one (Qodo's review of PR #4): no message names the broker kept out of sight
    assert not [n for n in new if n.kind == "mandate_changed"], new
    # an earlier robot assignment to the hidden connection is not shown either
    real = connections.robot_account

    async def assigned_to_hfm(conn: object, key: str, at: object) -> object:
        return ghost if key == "DEMO_ROBOT" else await real(conn, key, at)  # type: ignore[arg-type]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(connections, "robot_account", assigned_to_hfm)
        async with db.connect() as conn:
            view = await brokers_routes._overview(conn, now)
    demo = next(r for r in view["robots"] if r["key"] == "DEMO_ROBOT")
    assert demo["account"] is None and demo["id"] is None


def test_the_risk_page_keeps_hfm_s_hidden_entries_once_and_lets_a_typed_one_replace_them() -> None:
    """Qodo's S139 review, finding 7: a fee the owner types for HFM replaces the hidden one
    (compared by name), never a second entry; entries they did not see are kept once."""
    current = (
        {"venue": "EXNESS", "bps": D(0)},
        {"venue": "HFM", "bps": D(0)},
    )
    typed = ({"venue": "EXNESS", "bps": "5"}, {"venue": "HFM", "bps": "0"})
    venue = portal._keep_hfm(typed, current, lambda f: f["venue"])
    assert venue == typed  # HFM typed: the typed one, once
    kept = portal._keep_hfm(({"venue": "EXNESS", "bps": "5"},), current, lambda f: f["venue"])
    assert kept == ({"venue": "EXNESS", "bps": "5"}, {"venue": "HFM", "bps": D(0)})
    assert portal._keep_hfm(("CFD:XAU/USD@EXNESS",), ("CFD:XAU/USD@HFM", "X")) == (
        "CFD:XAU/USD@HFM",  # where it stood: first
        "CFD:XAU/USD@EXNESS",
    )
    # Qodo's S139 re-review: hidden entries keep their places, so an unchanged form is the
    # policy unchanged; a list the owner edits keeps them once, where they stood
    current = ("A@HFM", "B@HFM", "C@BINANCE", "D@HFM_CENT", "E@EXNESS")
    visible = ("C@BINANCE", "E@EXNESS")
    assert portal._keep_hfm(visible, current) == current
    assert portal._keep_hfm(("E@EXNESS", "C@BINANCE"), current) == (
        "A@HFM",
        "B@HFM",
        "E@EXNESS",
        "C@BINANCE",
        "D@HFM_CENT",
    )
    assert portal._keep_hfm(("E@EXNESS",), current) == ("A@HFM", "B@HFM", "D@HFM_CENT", "E@EXNESS")


async def test_the_risk_form_sent_back_unchanged_keeps_the_policy_and_its_version(
    settings: Settings, db: Database
) -> None:
    """Qodo's S139 re-review: production's policy lists HFM's entries before Exness's. The risk
    page, sent back as it shows them (HFM's hidden), is the policy unchanged: no new version, so
    an order approved under it is still sent. A real change keeps every hidden entry once, in its
    place."""
    h, _, _, _ = await _exness_world(settings, db)
    async with db.connect() as conn:
        version, before = await active_policy(conn)
    assert before.allowed_instruments.index("CFD:XAU/USD@HFM") < before.allowed_instruments.index(
        "CFD:XAU/USD@EXNESS"
    )
    app = create_app(settings, db=db, clock=h.env.clock)
    async with client_for(app) as c:
        await full_login(c, h.env.owner, h.env.clock)
        page = (await c.get("/settings/risk")).text
        form = page[page.index('<form method="post" action="/settings/risk"') :]
        form = form[: form.index("</form>")]
        shown = {
            k: html.unescape(v)
            for k, v in re.findall(r'<input id="\w+" name="(\w+)" value="([^"]*)"', form)
        }
        assert {"allowed_instruments", "venue_fees", "short_venues"} <= set(shown)
        assert not HFM.search(" ".join(shown.values()))  # the page hides HFM's entries
        sent = {**shown, "csrf_token": csrf_from(page), "reason": "sent back as shown"}
        r = await c.post("/settings/risk", data=sent)
        assert r.status_code == 409  # identical: no new version
        async with db.connect() as conn:
            assert (await active_policy(conn))[0] == version
        r = await c.post("/settings/risk", data={**sent, "max_daily_loss": "101"})
        assert r.status_code == 303
    async with db.connect() as conn:
        now_version, after = await active_policy(conn)
    assert now_version == version + 1 and after.max_daily_loss == 101
    for key in (*portal.ALLOWLISTS, "venue_fees", "short_venues"):
        assert getattr(after, key) == getattr(before, key), key  # HFM's too, in their places
