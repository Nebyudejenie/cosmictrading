"""T6, the owner's answer of 2026-12-25: /pause by one button and /resume with their code, over the
robots' own Exness demos: the real ``gold.sim_tick`` handler, the real bridge program and emulated
MT5 terminals, the bot's own handlers."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy import func, select, text, update

from cosmic.db.schema import audit_events, users
from cosmic.gold import controls
from cosmic.identity import mfa
from cosmic.notify.telegram import control as acts
from cosmic.notify.telegram.handlers import FAILED, NO_CODE_ASKED, Reply, TelegramHandlers, Update
from cosmic.notify.telegram.screens import control as questions
from cosmic.trading import authority, news
from cosmic.trading.brokers.mt5_bridge import BRIDGE_EXNESS_4
from cosmic.trading.modes import Mode
from tests.trading.test_robots_c_d_step import Four
from tests.trading.test_robots_c_d_step import four as four
from tests.trading.test_robots_on_exness import _later, _reported
from tests.trading.test_telegram import TG_ID, buttons, linked

pytestmark = [
    pytest.mark.keeps_binance_paused,
    pytest.mark.exness_market,
    pytest.mark.hfm_dormant,
]


class Phone:
    """The owner's chat with the bot, linked, with their authenticator app."""

    def __init__(self, f: Four, h: TelegramHandlers, secret: str) -> None:
        self.f, self.h, self.secret = f, h, secret

    async def say(self, text_: str) -> Reply:
        self.h._presses.reset()
        (r,) = await self.h.handle(Update(TG_ID, TG_ID, "private", text=text_, message_id=5))
        return r

    async def press(self, data: str) -> Reply:
        self.h._presses.reset()
        (r,) = await self.h.handle(
            Update(TG_ID, TG_ID, "private", callback_data=data, message_id=9)
        )
        return r

    async def code(self) -> str:
        """The app's next code (one is good once, the next comes half a minute later), and by then
        every terminal that is not silent has reported again."""
        self.f.h.env.clock.advance(seconds=30)
        for e in self.f.emus.values():
            e.now_ms += 30_000
        for name, e in self.f.emus.items():
            if name not in self.f.silent:
                await _reported(e)
        return mfa.code_at(self.secret, self.f.h.env.clock.now())

    async def pause(self, letter: str) -> Reply:
        asked = await self.say(f"/pause {letter}")
        return await self.press(buttons(asked)[f"CONFIRM: pause Robot {letter}"])


async def _phone(f: Four) -> Phone:
    h, secret = await linked(f.h.env)
    return Phone(f, h, secret)


async def _status(f: Four, key: str) -> tuple[str, str]:
    async with f.db.connect() as conn:
        ctl = await controls.get(conn, f.runs[key].id)
    assert ctl is not None
    return ctl.status, ctl.status_reason


async def _audited(f: Four, action: str) -> int:
    async with f.db.connect() as conn:
        n = await conn.scalar(
            select(func.count())
            .select_from(audit_events)
            .where(
                audit_events.c.action == action,
                audit_events.c.actor_type == "TELEGRAM",
                audit_events.c.actor_id == str(f.h.env.owner.user_id),
            )
        )
    return int(n or 0)


RUNNING = (controls.RUNNING, "resumed by the owner")
PAUSED = (controls.PAUSED, controls.BY_THE_OWNER)


async def test_pause_by_one_button_and_resume_with_a_code_while_the_others_trade(
    four: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = await four("AC")
    phone = await _phone(f)
    clock, five = f.h.env.clock, timedelta(minutes=5)

    # the four robots, then one: a question, and nothing is done yet
    listed = await phone.say("/pause")
    assert "🟢 Robot A: running" in listed.text and "⚪ Robot B: not started" in listed.text
    assert {"A", "B", "C", "D"} <= set(buttons(listed)) and "CONFIRM" not in str(listed.buttons)
    asked = await phone.press("m:pause:A")
    assert asked.edit == 9 and asked.text.startswith("⏸ Pause Robot A?\n\nNow: 🟢 running")
    assert "It holds no open trade." in asked.text and (await _status(f, "A"))[0] == "RUNNING"
    confirm = buttons(asked)["CONFIRM: pause Robot A"]
    # Robot C has nothing to do with it, and one that never started has nothing to pause
    assert "There is nothing to pause" in (await phone.say("/pause b")).text

    done = await phone.press(confirm)
    assert done.edit == 9 and done.text.startswith("⏸ Robot A is paused since ")
    assert "/resume A, with your 6-digit code" in done.text
    assert await _status(f, "A") == PAUSED and (await _status(f, "C"))[0] == "RUNNING"
    assert await _audited(f, "robot.paused") == 1
    assert "Robot A (Exness demo 2): PAUSED — paused by the owner" in await f.said()
    again = await phone.press(confirm)  # pressed twice: nothing more is written
    assert again.text == "There was nothing to pause. Robot A: ⏸ paused by you."
    assert await _audited(f, "robot.paused") == 1

    # the next signal: A waits, C trades
    await f.quarter()
    await f.tick("A", "C")
    assert (await f.decided("A")).reasons[-1] == "WAIT — paused: paused by the owner"
    assert (await f.decided("C")).action == "PROPOSED"
    await f.booked()
    await _later(f.h, f.emus, 2)
    t4 = f.emus[BRIDGE_EXNESS_4]
    (held,) = t4.positions.values()

    # an old CONFIRM asks again and does nothing; what is no button of ours does nothing
    old = questions.confirm_button("C", clock.now() - five)[1]
    asked = await phone.press(old)
    assert asked.text.startswith("⏸ Pause Robot C?") and (await _status(f, "C"))[0] == "RUNNING"
    assert "Its open trade stays open:\n✅ Exness holds its stop and its target" in asked.text
    stamp = confirm.rsplit(":", 1)[1]
    for data in (
        f"ct:pause:E:{stamp}",
        f"ct:pause::{stamp}",
        f"ct:pause:robot c:{stamp}",
        f"ct:resume:A:{stamp}",
        f"ct:off:C:{stamp}",
        "ct:",
        "ct:no:A",
    ):
        assert (await phone.press(data)).text == "Unknown action.", data
    assert "is paused since" in (await phone.press(buttons(asked)["CONFIRM: pause Robot C"])).text
    assert await _status(f, "C") == PAUSED and len(t4.positions) == 1  # its trade stays open

    # RESUME A: the question, the code, and it takes the next signal
    asked = await phone.press("m:resume:A")
    assert "✅ terminal 2 reports Robot A's own demo." in asked.text
    assert "✅ It holds no open trade." in asked.text and "Send your 6-digit code" in asked.text
    assert await _status(f, "A") == PAUSED
    done = await phone.say(await phone.code())
    assert done.edit is None and done.text.startswith("▶ Robot A is resumed since ")
    assert "Now: 🟢 running." in done.text
    assert await _status(f, "A") == RUNNING and await _audited(f, "robot.running") == 1

    # RESUME C only while Exness holds the stop of its open trade, by the terminal's own report
    sl, held.sl = held.sl, D(0)
    await _reported(t4)
    asked = await phone.say("/resume c")
    assert asked.text.startswith("▶ Resume Robot C?\n\nNot now: a trade of Robot C is still open")
    assert "its stop and target not confirmed" in asked.text and "It stays paused." in asked.text
    assert "Send your 6-digit code" not in asked.text
    assert (await phone.say(await phone.code())).text == NO_CODE_ASKED
    held.sl = sl
    f.silent.add(BRIDGE_EXNESS_4)
    await _later(f.h, f.emus, 70)
    asked = await phone.say("/resume C")
    assert "Not now: terminal 4 has not reported since" in asked.text
    assert "I cannot check that it is on Robot C's own demo" in asked.text
    f.silent.clear()
    await _reported(t4)
    # asked while it was held, and gone before the code: judged again, nothing done
    assert "✅ Exness holds the stop and target" in (await phone.say("/resume C")).text
    code = await phone.code()
    held.sl = D(0)
    await _reported(t4)
    refused = (await phone.say(code)).text
    assert refused.startswith("Not resumed: a trade of Robot C is still open and")
    assert "Your code is used up: ask again with /resume C." in refused
    assert await _status(f, "C") == PAUSED and await _audited(f, "robot.running") == 1
    held.sl = sl
    await _reported(t4)
    await phone.say("/resume C")
    assert (await phone.say(await phone.code())).text.startswith("▶ Robot C is resumed since ")
    assert await _status(f, "C") == RUNNING

    # a RESUME lifts no other stop: gold falls far through C's stop, past its daily limit
    t4.move("XAUUSD", "4040.00", "4040.30")
    t4.now_ms -= 1000
    await _later(f.h, f.emus, 2)
    await f.booked()
    assert not t4.positions and t4.balance < D(9_400)
    t4.move("XAUUSD", "4100.10", "4100.40")
    t4.now_ms -= 1000
    await phone.pause("C")
    await phone.say("/resume C")
    done = await phone.say(await phone.code())
    assert "is resumed since" in done.text and "Now: 🟠 stopped for today: it lost " in done.text
    await f.quarter()
    await f.tick("C")
    row = await f.decided("C")
    assert row.action == "WAIT" and "daily limit" in row.reasons[-1], row.reasons
    # nor the news guard
    with monkeypatch.context() as patch:
        patch.setattr(news, "window_at", lambda _now: news.RELEASES[0])
        await phone.pause("A")
        await phone.say("/resume A")
        assert "no new trade until" in (await phone.say(await phone.code())).text
        await f.quarter()
        await f.tick("A")
        assert (await f.decided("A")).reasons[-1].startswith("WAIT — news window")


async def test_a_code_is_good_once_for_three_minutes_and_ten_wrong_ones_close_the_step(
    four: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = await four("C")
    phone = await _phone(f)
    clock, t4 = f.h.env.clock, f.emus[BRIDGE_EXNESS_4]

    async def asked() -> str:
        await _reported(t4)
        return (await phone.say("/resume C")).text

    assert "Not now: Robot C is not paused." in await asked()  # it runs
    await phone.pause("C")
    # wrong, then right: one try more, not one question more
    assert "Send your 6-digit code" in await asked()
    good = await phone.code()
    bad = f"{(int(good) + 1) % 1_000_000:06d}"
    assert (await phone.say(bad)).text == (
        "That code was wrong or already used. Nothing was changed."
    )
    assert await _status(f, "C") == PAUSED and await _audited(f, "telegram.code_failed") == 1
    spaced = f"{good[:3]} {good[3:]}"  # as the app shows it
    assert "is resumed since" in (await phone.say(spaced)).text
    assert await _audited(f, "telegram.code_ok") == 1
    # the same code again: nothing asks for one; and for the next question it is used up. One
    # typed behind the command is not used: the question for that robot asks for it alone
    assert (await phone.say(good)).text == NO_CODE_ASKED
    await phone.pause("C")
    assert "Send your 6-digit code" in (await phone.say(f"/resume c {good}")).text
    assert "wrong or already used" in (await phone.say(good)).text
    assert await _status(f, "C") == PAUSED
    # over three minutes later, called off, or after another question: not asked any more
    await _later(f.h, f.emus, 181)
    assert "ask again, /resume C" in (await phone.say(await phone.code())).text
    await asked()
    assert (await phone.press("ct:no")).text == "Nothing was changed."
    assert (await phone.say(await phone.code())).text == NO_CODE_ASKED
    await asked()
    await phone.say("/pause")
    assert (await phone.say(await phone.code())).text == NO_CODE_ASKED
    assert await _status(f, "C") == PAUSED and await _audited(f, "telegram.code_ok") == 1

    # ten wrong ones: no code is taken for five minutes, a restart of the bot forgives none
    await _later(f.h, f.emus, 600)
    await asked()
    for i in range(10):
        assert "wrong or already used" in (await phone.say(f"{100_000 + i}")).text
    phone.h = TelegramHandlers(f.db, clock, f.h.env.settings, f.h.env.svc)
    await asked()
    failed = await _audited(f, "telegram.code_failed")
    closed = (await phone.say(await phone.code())).text
    assert closed.startswith("Too many codes tried") and "Nothing was changed." in closed
    assert await _status(f, "C") == PAUSED and await _audited(f, "telegram.code_failed") == failed
    await _later(f.h, f.emus, 300)
    await asked()
    assert "is resumed since" in (await phone.say(await phone.code())).text

    # what the robot or its rule stopped is not the owner's pause: refused, and no code is asked
    for status, why, said in (
        (
            controls.PAUSED,
            "The broker does not hold the stop-loss of G-1",
            "Robot C paused itself (The broker does not hold the stop-loss of G-1): look at it in "
            "the portal first",
        ),
        (controls.LOSS_LIMIT, "50 % below its best", "Robot C stopped by its own rule (50 % below"),
        (controls.TARGET_REACHED, "its goal", "Robot C stopped by its own rule (its goal)"),
    ):
        await f.set("C", status, why)
        assert said in await asked()
        assert (await phone.say(await phone.code())).text == NO_CODE_ASKED
        question = (await phone.say("/pause C")).text
        assert "There is nothing to pause" in question
        late = questions.confirm_button("C", clock.now())[1]  # asked just before it stopped
        assert "There was nothing to pause" in (await phone.press(late)).text
        assert await _status(f, "C") == (status, why)

    # a robot that is deciding is waited for, never cut in on; whatever fails is said
    await f.set("C", controls.RUNNING, "running")
    monkeypatch.setattr(acts, "LOCK_WAIT", text("SELECT set_config('lock_timeout', '200ms', true)"))
    confirm = buttons(await phone.say("/pause C"))["CONFIRM: pause Robot C"]
    async with f.db.transaction() as deciding:
        await controls.decision_locks(deciding, f.runs["C"].id)
        busy = (await phone.press(confirm)).text
    assert busy == (
        "Not done: the robots decide at this moment. Nothing was changed: press CONFIRM again"
    )
    assert await _status(f, "C") == (controls.RUNNING, "running")
    with monkeypatch.context() as patch:

        async def broken(*_: Any, **__: Any) -> None:
            raise RuntimeError("a secret detail")

        patch.setattr(acts.owner_controls, "pause", broken)
        assert (await phone.press(confirm)).text == FAILED
    assert "is paused since" in (await phone.press(confirm)).text

    # the emergency stop's own CONFIRM still works, whatever was asked after it; and after a
    # RESUME it stays on
    stop = buttons(await phone.say("/stop the news frightens me"))["CONFIRM EMERGENCY STOP"]
    await asked()
    assert (await phone.press(stop)).text.startswith("EMERGENCY STOP active.")
    assert "The emergency stop stays on" in await asked()
    assert "is resumed since" in (await phone.say(await phone.code())).text
    async with f.db.connect() as conn:
        assert (await authority.get_state(conn)).mode == Mode.EMERGENCY_STOP

    # an authenticator not set up yet is none (its secret is stored before the first code)
    async def owner(**values: Any) -> None:
        async with f.db.transaction() as conn:
            await conn.execute(
                update(users).where(users.c.id == f.h.env.owner.user_id).values(**values)
            )

    await phone.pause("C")
    await owner(mfa_enabled=False)
    await asked()
    assert "Not resumed: enrol multi-factor" in (await phone.say(await phone.code())).text
    assert await _status(f, "C") == PAUSED
    await owner(mfa_enabled=True)

    # anyone but the owner, whatever else they may do in the portal
    await owner(roles=["ANALYST", "VIEWER"])
    for answer in (
        await phone.say("/pause C"),
        await phone.press(questions.confirm_button("C", clock.now())[1]),
        await phone.say(await phone.code()),
    ):
        assert answer.text == "This bot serves the owner only."
    assert await _status(f, "C") == PAUSED
    async with f.db.connect() as conn:  # what is kept of a code: what it was for, never the code
        rows = await conn.execute(
            select(audit_events.c.payload).where(audit_events.c.action.like("telegram.code%"))
        )
        assert {str(r.payload) for r in rows} == {"{'for': 'resume C'}"}
