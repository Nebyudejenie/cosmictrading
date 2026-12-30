"""T6, the owner's 6-digit code in the bot, over a real database: codes that arrive together are
counted one after another, every code seen in the chat is used up, none is kept anywhere, and
nothing asked or pressed before holds up a pause or the emergency stop. What /resume does with a
code, over the robots' own demos, is in ``test_telegram_control.py``."""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from typing import Any

import pytest
from sqlalchemy import Text, cast, select, update

from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema import audit_events, notifications, users
from cosmic.identity import mfa
from cosmic.identity.service import verify_totp_for_user
from cosmic.notify.telegram import codes, handlers
from cosmic.notify.telegram.handlers import (
    ALONE,
    EDITED,
    FAILED,
    NO_CODE_ASKED,
    PRESSES,
    TOO_MANY,
    TelegramHandlers,
    Update,
)
from cosmic.notify.telegram.linking import principal_for_telegram
from cosmic.trading import authority
from cosmic.trading.modes import Mode
from tests.trading.test_telegram import TG_ID, buttons, linked
from tests.trading_env import Env, build_env


@pytest.fixture
async def env(settings: Settings, db: Database) -> Env:
    return await build_env(settings, db)


async def _said(h: TelegramHandlers, text: str, **more: Any) -> str:
    (r,) = await h.handle(Update(TG_ID, TG_ID, "private", text=text, **more))
    return r.text


async def _tries(env: Env) -> Counter[tuple[str, str]]:
    """Every code that was tried: what became of it, and what it was for."""
    e = audit_events.c
    async with env.db.connect() as conn:
        rows = await conn.execute(
            select(e.action, e.payload).where(e.action.like("telegram.code%"))
        )
        return Counter((r.action, r.payload["for"]) for r in rows)


def _wrong(env: Env, secret: str, n: int) -> list[str]:
    """Codes that are not the app's now, half a minute ago or in half a minute."""
    now = env.clock.now().timestamp()
    right = {mfa.code_at(secret, env.clock.now().fromtimestamp(now + s)) for s in (-30, 0, 30)}
    return [c for c in (f"{i:06d}" for i in range(n + 3)) if c not in right][:n]


async def test_codes_that_arrive_together_are_counted_one_after_another(env: Env) -> None:
    """The bot answers messages at the same time: of 25 wrong codes at once, ten are tried."""
    _, secret = await linked(env)
    async with env.db.connect() as conn:
        p = await principal_for_telegram(conn, TG_ID)
    assert p is not None and p.mfa_verified_at is None

    async def tried(code: str) -> object:
        return await codes.check(env.db, env.settings, p, code, env.clock.now(), "resume A")

    said = await asyncio.gather(*(tried(c) for c in _wrong(env, secret, 25)))
    assert Counter(said) == {codes.WRONG: 10, codes.CLOSED: 15}
    # closed: the right code is not taken either, and it is used up all the same
    right = mfa.code_at(secret, env.clock.now())
    assert await tried(right) == codes.CLOSED
    async with env.db.transaction() as conn:
        assert not await verify_totp_for_user(
            conn, user_id=p.user_id, code=right, settings=env.settings, now=env.clock.now()
        )
    assert await _tries(env) == {(codes.FAILED, "resume A"): 10, (codes.REFUSED, "resume A"): 16}
    # the owner is told once, on the portal and on Telegram
    n = notifications.c
    async with env.db.connect() as conn:
        rows = list(await conn.execute(select(n.channel, n.payload).where(n.kind == codes.KIND)))
    assert sorted(r.channel for r in rows) == ["PORTAL", "TELEGRAM"]
    assert rows[0].payload["alert"]["title"] == "Ten wrong codes were sent to your Telegram bot"
    # it opens again by itself, and gives the principal back fresh by its code
    env.clock.advance(minutes=5)
    fresh = await tried(mfa.code_at(secret, env.clock.now()))
    assert not isinstance(fresh, str) and fresh.mfa_verified_at == env.clock.now()  # type: ignore[attr-defined]


async def test_every_code_seen_in_the_chat_is_used_up_and_none_is_kept(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    h, secret = await linked(env)
    seen: list[str] = []

    def app() -> str:
        """The app's next code."""
        env.clock.advance(seconds=30)
        seen.append(mfa.code_at(secret, env.clock.now()))
        return seen[-1]

    async def good_in_the_portal(code: str) -> bool:
        async with env.db.connect() as conn:
            good = await verify_totp_for_user(
                conn,
                user_id=env.owner.user_id,
                code=code,
                settings=env.settings,
                now=env.clock.now(),
            )
            await conn.rollback()
        return good

    code = app()
    assert await good_in_the_portal(code)
    assert await _said(h, code) == NO_CODE_ASKED
    assert not await good_in_the_portal(code)
    code = app()
    assert await _said(h, f"resume A {code[:3]}-{code[3:]}") == ALONE
    assert not await good_in_the_portal(code)
    code = app()
    asked = await _said(h, f"/pause A {code}")
    assert asked.endswith(handlers.USED_UP) and not await good_in_the_portal(code)
    code = app()
    assert await _said(h, code, edited=True) == EDITED and not await good_in_the_portal(code)
    # no robot here to resume: refused before any code is asked for
    assert "Not now: Robot A is not running" in await _said(h, "/resume A")
    assert await _said(h, app()) == NO_CODE_ASKED
    assert await _tries(env) == {(codes.OK, codes.NOT_ASKED): 5}

    # beside /stop it is only taken out of the reason: an emergency waits for nothing
    code = app()
    (r,) = await h.handle(Update(TG_ID, TG_ID, "private", text=f"/stop {code} gold falls"))
    assert "Reason: (a number) gold falls" in r.text
    await h.handle(
        Update(TG_ID, TG_ID, "private", callback_data=buttons(r)["CONFIRM EMERGENCY STOP"])
    )
    async with env.db.connect() as conn:
        assert (await authority.get_state(conn)).mode == Mode.EMERGENCY_STOP
        kept = [
            *await conn.scalars(select(cast(notifications.c.payload, Text))),
            *await conn.scalars(select(cast(audit_events.c.payload, Text))),
        ]
    assert any("(a number) gold falls" in x for x in kept)  # the stop's own record and alert
    everywhere = "\n".join([*kept, capsys.readouterr().out])
    assert len(seen) == 6
    for code in seen:
        assert not re.search(rf"(?<![\w.-]){code[:3]}[ -]?{code[3:]}(?![\w.-])", everywhere), code


async def test_an_emergency_stop_that_failed_is_done_by_the_same_button(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    h, _ = await linked(env)
    (r,) = await h.handle(Update(TG_ID, TG_ID, "private", text="/stop gold falls"))
    press = Update(TG_ID, TG_ID, "private", callback_data=buttons(r)["CONFIRM EMERGENCY STOP"])
    with monkeypatch.context() as patch:

        async def broken(**_: Any) -> None:
            raise ConnectionError("the database did not answer")

        patch.setattr(env.svc, "emergency_stop", broken)
        assert (await h.handle(press))[0].text == FAILED
    async with env.db.connect() as conn:
        assert (await authority.get_state(conn)).mode != Mode.EMERGENCY_STOP
    assert (await h.handle(press))[0].text.startswith("EMERGENCY STOP active.")
    async with env.db.connect() as conn:
        assert (await authority.get_state(conn)).mode == Mode.EMERGENCY_STOP
    assert "No pending emergency stop" in (await h.handle(press))[0].text


async def test_no_other_press_uses_up_a_pause_or_the_emergency_stop(env: Env) -> None:
    h, _ = await linked(env)
    for _ in range(PRESSES):
        assert await _said(h, "/explain spread") != TOO_MANY
    assert await _said(h, "/explain spread") == TOO_MANY
    assert "Pause Robot A?" in await _said(h, "/pause A")  # counted apart
    for _ in range(PRESSES - 1):
        await _said(h, "/pause")
    assert await _said(h, "/pause A") == TOO_MANY
    assert "CONFIRM EMERGENCY STOP" in buttons(
        (await h.handle(Update(TG_ID, TG_ID, "private", callback_data="m:stop")))[0]
    )


async def test_an_owner_switched_off_in_the_portal_is_served_nothing(env: Env) -> None:
    h, secret = await linked(env)
    confirm = handlers.questions.confirm_button("A", env.clock.now())[1]
    async with env.db.transaction() as conn:
        await conn.execute(
            update(users).where(users.c.id == env.owner.user_id).values(is_active=False)
        )
    for u in (
        Update(TG_ID, TG_ID, "private", text="/pause A"),
        Update(TG_ID, TG_ID, "private", callback_data=confirm),
        Update(TG_ID, TG_ID, "private", callback_data="k"),
        Update(TG_ID, TG_ID, "private", text=mfa.code_at(secret, env.clock.now())),
    ):
        (r,) = await h.handle(u)
        assert r.text.startswith("This bot only serves its linked operator.")
    assert await _tries(env) == {}


async def test_an_authenticator_not_confirmed_yet_is_none(env: Env) -> None:
    """Its secret is stored before its first code: until then nobody has shown they hold it."""
    _, secret = await linked(env)
    async with env.db.transaction() as conn:
        await conn.execute(
            update(users).where(users.c.id == env.owner.user_id).values(mfa_enabled=False)
        )
        p = await principal_for_telegram(conn, TG_ID)
        code, now = mfa.code_at(secret, env.clock.now()), env.clock.now()
        assert not await verify_totp_for_user(
            conn, user_id=env.owner.user_id, code=code, settings=env.settings, now=now
        )
    assert p is not None
    said = await codes.check(env.db, env.settings, p, code, now, "resume A")
    assert said == codes.NOT_SET_UP and await _tries(env) == {}
