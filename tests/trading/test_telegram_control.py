"""T6, the owner's answer of 2026-12-25: /pause by one button and /resume with their code, over the
robots' own Exness demos: the real ``gold.sim_tick`` handler, the real bridge program and emulated
MT5 terminals, the bot's own handlers."""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy import func, select, text, update

from cosmic.db.schema import audit_events, users
from cosmic.db.schema_execution import trade_intents
from cosmic.db.schema_trading import bridge_state
from cosmic.gold import controls, trend_cd
from cosmic.identity import mfa
from cosmic.notify.alerts import Alert
from cosmic.notify.telegram import codes
from cosmic.notify.telegram import control as acts
from cosmic.notify.telegram.handlers import FAILED, NO_CODE_ASKED, Reply, TelegramHandlers, Update
from cosmic.notify.telegram.screens import control as questions
from cosmic.notify.telegram.screens import facts
from cosmic.ops.incidents import Category, raise_incident, resolve_by_key
from cosmic.trading import authority, context_builder, mandates, news
from cosmic.trading.accounts import get_account
from cosmic.trading.brokers.mt5_bridge import (
    BRIDGE_EXNESS_1,
    BRIDGE_EXNESS_4,
    BRIDGE_EXNESS_5,
    OTHER_ACCOUNT,
)
from cosmic.trading.modes import Mode
from tests.helpers import principal_for
from tests.trading.test_gold_m1 import _setup
from tests.trading.test_robots_c_d_step import Four
from tests.trading.test_robots_c_d_step import four as four
from tests.trading.test_robots_on_exness import _reported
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

    async def _handle(self, **u: Any) -> Reply:
        self.h._presses.reset()  # they count real time: other tests' concern
        self.h._acts.reset()
        (r,) = await self.h.handle(Update(TG_ID, TG_ID, "private", **u))
        return r

    async def say(self, text_: str) -> Reply:
        return await self._handle(text=text_, message_id=5)

    async def press(self, data: str) -> Reply:
        return await self._handle(callback_data=data, message_id=9)

    async def later(self, seconds: int) -> None:
        """Time passes, and every terminal that is not silent has reported again."""
        self.f.h.env.clock.advance(seconds=seconds)
        for e in self.f.emus.values():
            e.now_ms += seconds * 1000
        for name, e in self.f.emus.items():
            if name not in self.f.silent:
                await _reported(e)

    async def code(self) -> str:
        """The app's next code: one is good once, the next comes half a minute later."""
        await self.later(30)
        return mfa.code_at(self.secret, self.f.h.env.clock.now())

    async def pause(self, letter: str) -> Reply:
        asked = await self.say(f"/pause {letter}")
        return await self.press(buttons(asked)[f"CONFIRM: pause Robot {letter}"])

    async def resume(self, letter: str) -> Reply:
        asked = await self.say(f"/resume {letter}")
        assert "Send your 6-digit code" in asked.text, asked.text
        return await self.say(await self.code())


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


async def _tried(f: Four, for_: str) -> Counter[str]:
    """The codes tried for this: what became of them."""
    e = audit_events.c
    async with f.db.connect() as conn:
        rows = await conn.execute(
            select(e.action, e.payload).where(e.action.like("telegram.code%"))
        )
        return Counter(r.action for r in rows if r.payload["for"] == for_)


# Somebody waits for a robot's own lock, in this test's database.
WAITED_FOR = """SELECT count(*) FROM pg_locks l JOIN pg_database d ON d.oid = l.database
    WHERE d.datname = current_database() AND l.locktype = 'advisory' AND NOT l.granted"""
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

    assert "🟢 running" in (await phone.press("m:robot:A")).text
    done = await phone.press(confirm)
    assert done.edit == 9 and done.text.startswith("⏸ Robot A is paused since ")
    assert "paused by you" in (await phone.press("m:robot:A")).text  # its card, read again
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
    await phone.later(2)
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
    ):
        assert (await phone.press(data)).text == "Unknown action.", data
    done = await phone.press(buttons(asked)["CONFIRM: pause Robot C"])
    assert "Robot C is paused since" in done.text and "Its open trade stays open;" in done.text
    assert "was sent just before" not in done.text and "withdrawn" not in done.text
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
    await phone.later(70)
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
    assert (await phone.resume("C")).text.startswith("▶ Robot C is resumed since ")
    assert await _status(f, "C") == RUNNING

    # a RESUME lifts no other stop: gold falls far through C's stop, past its daily limit
    t4.move("XAUUSD", "4040.00", "4040.30")
    t4.now_ms -= 1000
    await phone.later(2)
    await f.booked()
    assert not t4.positions and t4.balance < D(9_400)
    t4.move("XAUUSD", "4100.10", "4100.40")
    t4.now_ms -= 1000
    await phone.pause("C")
    done = await phone.resume("C")
    assert "is resumed since" in done.text and "Now: 🟠 stopped for today: it lost " in done.text
    await phone.pause("A")  # its turn comes below
    await f.quarter()
    await f.tick("C")
    row = await f.decided("C")
    assert row.action == "WAIT" and "daily limit" in row.reasons[-1], row.reasons
    # nor the news guard
    with monkeypatch.context() as patch:
        patch.setattr(news, "window_at", lambda _now: news.RELEASES[0])
        assert "no new trade until" in (await phone.resume("A")).text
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
    assert await _status(f, "C") == PAUSED and await _tried(f, "resume C") == {codes.FAILED: 1}
    spaced = f"{good[:3]} {good[3:]}"  # as the app shows it
    assert "is resumed since" in (await phone.say(spaced)).text
    assert await _tried(f, "resume C") == {codes.FAILED: 1, codes.OK: 1}
    # the same code again: nothing asks for one; and for the next question it is used up. One
    # typed behind the command is used up too: the question for that robot asks for it alone
    assert (await phone.say(good)).text == NO_CODE_ASKED
    await phone.pause("C")
    behind = await phone.code()
    said = (await phone.say(f"/resume c {behind}")).text
    assert "Send your 6-digit code" in said and "it is used up: wait for the app's next" in said
    assert "wrong or already used" in (await phone.say(behind)).text
    assert await _status(f, "C") == PAUSED
    # over three minutes later, called off, or after another question: not asked any more
    await phone.later(181)
    assert "ask again, /resume C" in (await phone.say(await phone.code())).text
    await asked()
    assert (await phone.press("ct:no:C")).text == "Nothing was changed."
    assert (await phone.say(await phone.code())).text == NO_CODE_ASKED
    old = await phone.press("ct:no:C")  # that Cancel again: nothing waits for it
    assert old.text == (
        "That question was over already, so Cancel changed nothing. Robot C now: ⏸ paused by you."
    )
    assert buttons(old)["▶ Resume Robot C"] == "m:resume:C"
    await asked()
    await phone.say("/pause")
    assert (await phone.say(await phone.code())).text == NO_CODE_ASKED
    assert await _status(f, "C") == PAUSED
    assert await _tried(f, "resume C") == {codes.FAILED: 2, codes.OK: 1}

    # ten wrong ones: no code is taken for five minutes, a restart of the bot forgives none
    await phone.later(600)
    await asked()
    for i in range(10):
        assert "wrong or already used" in (await phone.say(f"{100_000 + i}")).text
    phone.h = TelegramHandlers(f.db, clock, f.h.env.settings, f.h.env.svc)
    await asked()
    closed = (await phone.say(await phone.code())).text
    assert closed.startswith("Too many codes tried") and "Nothing was changed." in closed
    assert await _status(f, "C") == PAUSED
    assert await _tried(f, "resume C") == {codes.FAILED: 12, codes.OK: 1, codes.REFUSED: 1}
    await phone.later(300)
    assert "is resumed since" in (await phone.resume("C")).text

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
    # RESUME it stays on, which the answer says
    stop = buttons(await phone.say("/stop the news frightens me"))["CONFIRM EMERGENCY STOP"]
    await asked()
    assert (await phone.press(stop)).text.startswith("EMERGENCY STOP active.")
    stays = "⚠️ The emergency stop stays on: no robot trades until you end it in the portal."
    assert stays in await asked()
    done = await phone.say(await phone.code())
    assert "is resumed since" in done.text and stays in done.text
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
    assert (await phone.say(await phone.code())).text == f"{codes.NOT_SET_UP} Nothing was changed."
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
        assert {str(r.payload) for r in rows} == {
            "{'for': 'resume C'}",
            f"{{'for': '{codes.NOT_ASKED}'}}",
        }


async def test_robot_b_and_robot_d_and_what_stands_against_a_resume(
    four: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = await four("BD")
    phone = await _phone(f)
    clock, t1, t5 = f.h.env.clock, f.emus[BRIDGE_EXNESS_1], f.emus[BRIDGE_EXNESS_5]

    async def refused(letter: str) -> str:
        """Why /resume does not even ask for a code now."""
        said = (await phone.say(f"/resume {letter}")).text
        assert said.startswith(f"▶ Resume Robot {letter}?\n\nNot now: "), said
        assert "It stays paused." in said and "6-digit code" not in said
        return said

    # Robot B holds a trade; both are paused, each by its own button
    await f.quarter()
    await _setup(f.w)
    for _ in range(60):
        await f.handler(f.h.ctx, {})
        if await f.intents("B"):
            break
    await f.booked()
    await phone.later(2)
    ((ticket, _),) = t1.positions.items()
    for letter in "BD":
        assert f"Robot {letter} is paused since" in (await phone.pause(letter)).text
        assert await _status(f, letter) == PAUSED

    # B's own safety pause, that the owner's hides: written only while it runs. Found also when
    # the alarm ended with its trade; over once they have looked and resumed it in the portal
    (trade,) = await f.intents("B")
    key = f"trading.protection_degraded:{trade.id}"
    alert = Alert("test: the stop is not held", "CRITICAL", *["-"] * 6)
    async with f.db.transaction() as conn:
        await raise_incident(
            conn, dedup_key=key, category=Category.TRADING, alert=alert, now=clock.now()
        )
    hidden = f"the broker did not hold the stop or the target of Robot B's trade {trade.trade_code}"
    assert hidden in await refused("B")
    t1.move("XAUUSD", "4000.00", "4000.30")
    t1.now_ms -= 1000
    await phone.later(2)
    await f.booked()
    assert ticket not in t1.positions
    t1.move("XAUUSD", "4100.00", "4100.30")  # gold's market price comes from terminal 1
    t1.now_ms -= 1000
    async with f.db.transaction() as conn:
        await resolve_by_key(conn, dedup_key=key, now=clock.now(), resolution="its trade closed")
    assert hidden in await refused("B")
    await phone.later(2)
    async with f.db.transaction() as conn:
        await controls.set_status(
            conn,
            f.runs["B"].id,
            controls.RUNNING,
            "resumed by the owner",
            now=clock.now(),
            actor=principal_for(f.h.env.owner, clock).actor,
            only_from=controls.PAUSED,
        )
    await phone.pause("B")
    assert "Robot B is resumed since" in (await phone.resume("B")).text
    assert await _status(f, "B") == RUNNING and await _status(f, "D") == PAUSED

    # D again, by the code. An entry that is not sent yet is taken back by a pause ...
    assert "Robot D is resumed since" in (await phone.resume("D")).text
    with monkeypatch.context() as patch:

        async def dies(_intent: Any) -> None:
            raise RuntimeError("the worker stopped here")

        patch.setattr(f.h.env.svc.execution, "execute_intent", dies)
        await f.quarter()
        await f.tick("D")
    done = await phone.pause("D")
    assert "An order it had not sent yet was withdrawn." in done.text
    assert (await f.intents("D"))[-1].status == "BLOCKED"
    # ... and one that was sent is said, and waited for
    assert "Robot D is resumed since" in (await phone.resume("D")).text
    await f.quarter()
    await f.tick("D")
    await f.booked()
    await phone.later(2)
    sent = (await f.intents("D"))[-1]
    assert sent.status == "EXECUTED", (sent.status_reason, sent.details.get("problems"))
    assert len(t5.positions) == 1

    async def intent_is(status: str) -> None:
        """As it is before its broker's answer is booked, and after."""
        async with f.db.transaction() as conn:
            await conn.execute(
                update(trade_intents).where(trade_intents.c.id == sent.id).values(status=status)
            )

    await intent_is("EXECUTING")
    done = await phone.pause("D")
    assert "One order was sent just before and may still fill: Exness then holds" in done.text
    assert "an order of Robot D is on its way: ask again in a minute" in await refused("D")
    await intent_is("EXECUTED")

    # a position of the system's that the books do not hold: its stop would go unchecked. One the
    # owner opened by hand there is theirs, and stands in no robot's way
    (held,) = t5.positions.values()
    t5.positions[77] = replace(held, ticket=77, magic=held.magic + 1)
    await _reported(t5)
    assert "Exness holds a trade of Robot D that is not in our books yet" in await refused("D")
    t5.positions[77] = replace(held, ticket=77, magic=0)
    await _reported(t5)
    assert "✅ Exness holds the stop and target" in (await phone.say("/resume D")).text
    del t5.positions[77]

    # its terminal reports another account: nothing it says is D's
    f.silent.add(BRIDGE_EXNESS_5)
    mine, whose = bridge_state.c.bridge == BRIDGE_EXNESS_5, ""
    while whose != "another":  # a report that was under way may still come after it
        async with f.db.transaction() as conn:
            snap = await conn.scalar(select(bridge_state.c.snapshot).where(mine))
            other = {**snap, "account": {**snap["account"], "fingerprint": "another"}}
            await conn.execute(update(bridge_state).where(mine).values(snapshot=other))
        await asyncio.sleep(0.5)
        async with f.db.connect() as conn:
            snap = await conn.scalar(select(bridge_state.c.snapshot).where(mine))
        whose = snap["account"]["fingerprint"]
    said = await refused("D")
    assert f"terminal 5 does not report its own demo ({OTHER_ACCOUNT}), so I cannot check" in said
    f.silent.clear()
    await _reported(t5)

    # a robot that decides at this moment is waited for, not for long; the code is used up
    with monkeypatch.context() as patch:
        patch.setattr(acts, "LOCK_WAIT", text("SELECT set_config('lock_timeout', '200ms', true)"))
        await phone.say("/resume D")
        code = await phone.code()
        async with f.db.transaction() as deciding:
            await controls.decision_locks(deciding, f.runs["D"].id)
            busy = (await phone.say(code)).text
        assert busy == f"Not resumed: {acts.BUSY}. Your code is used up: ask again with /resume D."
        patch.setattr(acts, "ACT_SECONDS", -1.0)  # nor is it done when its checks took too long
        assert (await phone.resume("D")).text == busy
    assert await _status(f, "D") == PAUSED
    assert "Robot D is resumed since" in (await phone.resume("D")).text

    # a robot that cannot be read is paused all the same, and what it does now is not made up
    with monkeypatch.context() as patch:

        async def unread(*_: Any) -> None:
            raise RuntimeError("a secret detail")

        patch.setattr(facts, "brief", unread)  # what every reading of a robot begins with
        asked = await phone.say("/pause D")
        assert "Now: it could not be read; CONFIRM pauses it if it runs." in asked.text
        done = await phone.press(buttons(asked)["CONFIRM: pause Robot D"])
        assert "Robot D is paused since" in done.text
        again = await phone.press(buttons(asked)["CONFIRM: pause Robot D"])
        assert again.text == "There was nothing to pause. Robot D: see /status."
    assert await _status(f, "D") == PAUSED
    assert "Robot D is resumed since" in (await phone.resume("D")).text

    # its START at the same moment as the press: the new run is the one that is paused
    patience = text("SELECT set_config('lock_timeout', '60000ms', true)")
    monkeypatch.setattr(acts, "LOCK_WAIT", patience)
    monkeypatch.setattr(acts, "AT_MOST", patience)
    old, owner = f.runs["D"], principal_for(f.h.env.owner, clock)
    confirm = buttons(await phone.say("/pause D"))["CONFIRM: pause Robot D"]
    async with f.db.transaction() as conn:
        await controls.decision_locks(conn, old.id)
        pressing = asyncio.create_task(phone.press(confirm))
        for _ in range(600):
            if await conn.scalar(text(WAITED_FOR)):
                break
            await asyncio.sleep(0.05)
        await mandates.end(
            conn,
            mandate_id=old.id,
            status="REVOKED",
            by=controls.ACTOR,
            reason="switched off",
            now=clock.now(),
        )
        account = await get_account(conn, account_id=old.account_id)
        state = await context_builder.account_state(conn, account, clock.now())
        assert state.equity is not None
        granted = await trend_cd.start(
            conn,
            p=trend_cd.ROBOT_D,
            account=account,
            principal=owner,
            money=state.equity,
            now=clock.now(),
            settings=f.h.env.settings,
        )
        assert not pressing.done()
    assert "Robot D is paused since" in (await pressing).text
    async with f.db.connect() as conn:
        f.runs["D"] = await mandates.get_mandate(conn, granted)
    assert await _status(f, "D") == PAUSED and f.runs["D"].id != old.id

    # and one that started just after the press looked is said, never called paused
    with monkeypatch.context() as patch:

        async def saw_none(*_: Any, **__: Any) -> None:
            return None

        patch.setattr(acts.owner_controls, "pause", saw_none)
        await f.set("D", controls.RUNNING, "started")
        said = (await phone.press(questions.confirm_button("D", clock.now())[1])).text
        assert said == "Robot D started at this very moment, so it was not paused: press again."
