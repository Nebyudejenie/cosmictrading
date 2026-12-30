"""T1, the bot's first step (the owner's plan of 2026-12-25): the menu's screens open in place of
the pressed message and only read; every message is masked before Telegram; the bot and its link
code serve the owner only; the menu's emergency stop is one CONFIRM button."""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import Any

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText
from sqlalchemy import func, select, text, update

from cosmic.core.config import Settings
from cosmic.core.redaction import contains_secret
from cosmic.db.engine import Database
from cosmic.db.schema import audit_events, notifications, users
from cosmic.db.schema_trading import broker_connections
from cosmic.notify.telegram import menu, runner, screens
from cosmic.notify.telegram.handlers import (
    MENU_STOP_REASON,
    PRESSES,
    Reply,
    TelegramHandlers,
    Update,
)
from cosmic.notify.telegram.screens import facts
from cosmic.notify.telegram.screens.common import NOT_DONE, TEXT_LIMIT, Ask, Screen, Shown
from cosmic.trading import authority
from cosmic.trading.modes import Mode
from tests.helpers import client_for, csrf_from, full_login, make_user
from tests.trading.test_telegram import TG_ID, buttons, linked
from tests.trading_env import Env, build_env

LOGIN = 518_273  # six digits: masked only because the portal stores it, not as a long number


@pytest.fixture
async def env(settings: Settings, db: Database) -> Env:
    return await build_env(settings, db)


class Bot:
    """Telegram as the runner sees it: what it sent, what it edited, and how an edit fails."""

    def __init__(self, edit_fails: str | None = None) -> None:
        self.edit_fails = edit_fails
        self.sent: list[tuple[int, str]] = []
        self.edited: list[tuple[int, int, str]] = []
        self.modes: list[str | None] = []  # how each was written: HTML only for a table

    async def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup: Any = None,
        request_timeout: Any = None,
        parse_mode: str | None = None,
    ) -> None:
        self.sent.append((chat_id, text))
        self.modes.append(parse_mode)

    async def edit_message_text(
        self,
        text: str,
        *,
        chat_id: int,
        message_id: int,
        reply_markup: Any = None,
        parse_mode: str | None = None,
    ) -> None:
        if self.edit_fails is not None:
            method = EditMessageText(text=text, chat_id=chat_id, message_id=message_id)
            raise TelegramBadRequest(method=method, message=f"Bad Request: {self.edit_fails}")
        self.edited.append((chat_id, message_id, text))
        self.modes.append(parse_mode)


async def _store_login(env: Env, login: int, nickname: str) -> None:
    now = env.clock.now()
    async with env.db.transaction() as conn:
        await conn.execute(
            broker_connections.insert().values(
                id=uuid.uuid4(),
                nickname=nickname,
                broker="EXNESS",
                platform="MT5",
                login=login,
                server="Exness-MT5Trial",
                fingerprint=uuid.uuid4().hex[:16],
                declared_type="DEMO",
                password_kind="MASTER",
                slot="exness-demo",
                status="CONNECTED",
                verified_type="DEMO",
                verified_at=now,
                created_at=now,
                created_by="test",
                updated_at=now,
                updated_by="test",
            )
        )


async def test_a_pressed_screen_opens_in_place_and_an_unchanged_one_sends_nothing(
    env: Env,
) -> None:
    masker = runner.Masker(env.db)
    pressed = Reply(TG_ID, "Robots now", menu.under("robots"), edit=41)
    bot = Bot()
    assert await runner.show(bot, masker, pressed) is None  # type: ignore[arg-type]
    assert bot.edited == [(TG_ID, 41, "Robots now")] and bot.sent == []
    same = Bot("message is not modified: specified new message content and reply markup are")
    assert await runner.show(same, masker, pressed) == "Up to date"  # type: ignore[arg-type]
    assert same.edited == [] and same.sent == []  # Refresh pressed twice never floods the chat
    old = Bot("message can't be edited")  # too old, or deleted: a new message says it
    assert await runner.show(old, masker, pressed) is None  # type: ignore[arg-type]
    assert old.sent == [(TG_ID, "Robots now")]
    # T9: a table stands in one width in the pressed message, in a new one and in its place
    race = replace(pressed, text="Race\nA <1>\nB & 2\nend", table=(1, 2))
    one_width = "Race\n<pre>A &lt;1&gt;\nB &amp; 2</pre>\nend"
    for shown in (Bot(), Bot("message can't be edited")):
        assert await runner.show(shown, masker, race) is None  # type: ignore[arg-type]
        assert [t for *_, t in (*shown.edited, *shown.sent)] == [one_width]
        assert shown.modes == ["HTML"]
    assert bot.modes == old.modes == [None]
    typed = Bot()  # a reply to a typed command is always a new message
    assert await runner.show(typed, masker, replace(pressed, edit=None)) is None  # type: ignore[arg-type]
    assert typed.sent == [(TG_ID, "Robots now")] and typed.edited == []


async def test_every_message_is_masked_before_telegram_answers_and_alerts_alike(
    env: Env,
) -> None:
    """The owner's rule: never a full account number. A login the portal stores is masked even
    when short; any other long number too; a trade code's date and a price stay whole."""
    await _store_login(env, LOGIN, f"Demo {LOGIN}")
    masker = runner.Masker(env.db)
    said = f"Account {LOGIN} and 87654321; code T-20261225-7F3K; price 4,512.34; 0.{LOGIN}"
    bot = Bot()
    await runner.send(bot, masker, Reply(TG_ID, said))  # type: ignore[arg-type]
    edited = Bot()
    await runner.show(edited, masker, Reply(TG_ID, said, edit=3))  # type: ignore[arg-type]
    expected = "Account …8273 and …4321; code T-20261225-7F3K; price 4,512.34; 0.518273"
    assert bot.sent == [(TG_ID, expected)] and edited.edited == [(TG_ID, 3, expected)]
    async with env.db.transaction() as conn:  # an alert in the outbox, as the robots send
        await conn.execute(
            update(users).where(users.c.id == env.owner.user_id).values(telegram_user_id=TG_ID)
        )
        await conn.execute(
            notifications.insert().values(
                id=uuid.uuid4(),
                user_id=env.owner.user_id,
                channel="TELEGRAM",
                kind="daily_report",
                payload={"text": f"Robot B on {LOGIN}: balance 98.11"},
                status="PENDING",
                created_at=env.clock.now(),
            )
        )
    out = Bot()
    handlers = TelegramHandlers(env.db, env.clock, env.settings, env.svc)
    assert await runner.deliver_outbox(out, env.db, handlers, env.clock.now()) == 1  # type: ignore[arg-type]
    assert out.sent == [(TG_ID, "Robot B on …8273: balance 98.11")]


async def test_a_screen_only_reads_and_its_trouble_is_told_in_fixed_words(env: Env) -> None:
    async def writes(ask: Ask) -> Shown:
        assert ask.conn is not None
        await ask.conn.execute(
            update(users).where(users.c.id == env.owner.user_id).values(display_name="Changed")
        )
        return Shown("written")

    async def limits(ask: Ask) -> Shown:
        assert ask.conn is not None
        timeout = (await ask.conn.execute(text("SHOW statement_timeout"))).scalar_one()
        only = (await ask.conn.execute(text("SHOW transaction_read_only"))).scalar_one()
        return Shown(f"{timeout} {only} " + "x" * (TEXT_LIMIT * 2))

    async def breaks(ask: Ask) -> Shown:
        raise RuntimeError("password=hunter2 in an error")

    def run(build: Any) -> Any:
        return screens.show(
            Screen("t", "Test", "See", build), db=env.db, clock=env.clock, settings=env.settings
        )

    assert await run(writes) == Shown(NOT_DONE)  # PostgreSQL refused the write
    async with env.db.connect() as conn:
        name = (
            await conn.execute(select(users.c.display_name).where(users.c.id == env.owner.user_id))
        ).scalar_one()
    assert name != "Changed"
    told = await run(limits)
    assert told.text.startswith("3s on ") and len(told.text) <= TEXT_LIMIT
    assert told.text.endswith("… more in the portal.")
    assert await run(breaks) == Shown(NOT_DONE)  # its error is logged, never shown


async def test_a_cached_screen_is_read_once_within_its_seconds(env: Env) -> None:
    reads: list[int] = []

    async def counted(ask: Ask) -> Shown:
        reads.append(1)
        return Shown(f"read {len(reads)}")

    cache = screens.Cache()
    screen = Screen("t", "Test", "See", counted, reads_db=False, cache_seconds=60)
    kw: dict[str, Any] = {"db": env.db, "clock": env.clock, "settings": env.settings}
    first = await screens.show(screen, cache=cache, **kw)
    again = await screens.show(screen, cache=cache, **kw)
    assert first == again == Shown("read 1") and len(reads) == 1
    assert (await screens.show(screen, cache=screens.Cache(), **kw)).text == "read 2"


@pytest.mark.exness_market  # all four robots, as the product ships
@pytest.mark.hfm_dormant
async def test_every_screen_answers_the_owner_without_a_secret_or_an_account_number(
    env: Env,
) -> None:
    await _store_login(env, LOGIN, "Robot B's demo")
    h, _ = await linked(env)
    masker = runner.Masker(env.db)
    every = [
        (key, screen, letter)
        for key, screen in screens.SCREENS.items()
        for letter in ("", *(facts.LETTERS if screen.by_robot else ""))  # T2: each robot's own
    ]
    assert {key for key, _, letter in every if letter} >= {"robot", "why", "lasttrade"}
    for key, screen, letter in every:
        h._presses.reset()  # the limit a minute is another test's
        (typed,) = await h.handle(Update(TG_ID, TG_ID, "private", text=f"/{key} {letter.lower()}"))
        (pressed,) = await h.handle(
            Update(TG_ID, TG_ID, "private", callback_data=menu.data(key, letter), message_id=5)
        )
        for r in (typed, pressed):
            assert r.text and r.text != NOT_DONE, (key, letter)
            assert len(r.text) <= TEXT_LIMIT and menu.fits(r.buttons), (key, letter)
            assert not contains_secret(r.text) and str(env.account_id) not in r.text, key
            assert str(LOGIN) not in await masker(r.text), key
        assert pressed.edit == 5 and typed.edit is None, key
        assert screen.group in menu.menu_text().split("\n")[-1].split(" · "), key
        if screen.in_menu:
            assert (screen.label, menu.data(key)) in [b for row in menu.menu_buttons() for b in row]
    (start,) = await h.handle(Update(TG_ID, TG_ID, "private", text="/start"))
    assert start.text == menu.menu_text() and start.buttons == menu.menu_buttons()
    (back,) = await h.handle(Update(TG_ID, TG_ID, "private", callback_data=menu.MENU, message_id=9))
    assert (back.text, back.edit) == (menu.menu_text(), 9)


async def test_the_menu_s_emergency_stop_is_one_confirm_button(env: Env) -> None:
    """The owner's choice of 2026-12-25: a button, no code, so an emergency is fast; it still
    asks once, and the confirmation ends after 3 minutes."""
    h, _ = await linked(env)
    (ask,) = await h.handle(Update(TG_ID, TG_ID, "private", callback_data=menu.STOP, message_id=2))
    assert ask.edit is None  # a new message: the menu stays
    assert "Existing positions are NOT closed" in ask.text and MENU_STOP_REASON in ask.text
    assert buttons(ask) == {"CONFIRM EMERGENCY STOP": "k"}
    async with env.db.connect() as conn:
        assert (await authority.get_state(conn)).mode is Mode.PAPER_TRADING  # asked, not done
    env.clock.advance(minutes=4)
    (late,) = await h.handle(Update(TG_ID, TG_ID, "private", callback_data="k"))
    assert late.text.startswith("No pending emergency stop")
    await h.handle(Update(TG_ID, TG_ID, "private", callback_data=menu.STOP))
    (done,) = await h.handle(Update(TG_ID, TG_ID, "private", callback_data="k"))
    assert done.text.startswith("EMERGENCY STOP active")
    async with env.db.connect() as conn:
        state = await authority.get_state(conn)
    assert state.mode is Mode.EMERGENCY_STOP and state.reason == f"telegram: {MENU_STOP_REASON}"


async def test_a_stuck_button_cannot_flood_the_database(env: Env) -> None:
    h, _ = await linked(env)
    for _ in range(PRESSES):
        (r,) = await h.handle(Update(TG_ID, TG_ID, "private", callback_data=menu.data("news")))
        assert not r.text.startswith("Too many presses")
    (r,) = await h.handle(Update(TG_ID, TG_ID, "private", callback_data=menu.data("news")))
    assert r.text.startswith("Too many presses")


async def test_the_portal_gives_a_link_code_to_the_owner_only(
    settings: Settings, db: Database, env: Env
) -> None:
    from cosmic.identity.capabilities import Role
    from cosmic.web.app import create_app

    viewer = await make_user(db, env.clock, username="viewer", roles=[Role.VIEWER])
    app = create_app(env.settings, db=db, clock=env.clock)
    async with client_for(app, raise_app_exceptions=False) as c:
        await full_login(c, viewer, env.clock)
        page = await c.get("/settings/telegram")
        assert "Create link code" not in page.text and "serves the owner only" in page.text
        refused = await c.post("/settings/telegram/code", data={"csrf_token": csrf_from(page.text)})
        assert refused.status_code == 403
    async with db.connect() as conn:
        made = (
            await conn.execute(
                select(func.count())
                .select_from(audit_events)
                .where(audit_events.c.action == "telegram.link_code_created")
            )
        ).scalar_one()
    assert made == 0
