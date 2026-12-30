"""T6, the owner's answer of 2026-12-25: what the bot takes for a code and deletes, when it takes no
more, which question a code answers, which pause /resume may lift, and that nothing in the bot can
trade. The codes over a real database are in ``tests/trading/test_telegram_codes.py``, the acts
themselves, over the robots' own demos, in ``tests/trading/test_telegram_control.py``."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cosmic.core.clock import FrozenClock
from cosmic.core.errors import StepUpRequiredError
from cosmic.gold import controls, owner_controls, robot_setup
from cosmic.identity.capabilities import Capability, Role
from cosmic.identity.service import Principal, require
from cosmic.notify.telegram import codes, handlers, runner, screens
from cosmic.notify.telegram.handlers import NO_CODE_ASKED, Reply, TelegramHandlers, Update
from cosmic.notify.telegram.screens import control, facts
from cosmic.notify.telegram.screens.common import DATA_LIMIT, Shown
from tests.writers import Code

pytestmark = pytest.mark.exness_market

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "cosmic"
NOW = datetime(2027, 1, 4, 11, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("text", "code", "alone"),
    [
        # as the app shows it or a thumb types it: the message is the code
        ("123456", "123456", True),
        (" 123 456 ", "123456", True),
        ("123  456", "123456", True),
        ("123\u00a0456", "123456", True),
        ("123-456", "123456", True),
        ("123.456", "123456", True),
        ("123456.", "123456", True),
        ("012345", "012345", True),
        # among other words: deleted and used up, but it does nothing
        ("/resume A 123456", "123456", False),
        ("/RESUME a 123 456", "123456", False),
        ("resume A 123-456", "123456", False),
        ("A 123456", "123456", False),
        ("123456 A", "123456", False),
        ("code 123456", "123456", False),
        ("/pause A 123456", "123456", False),
        ("/stop 123456", "123456", False),
        # none
        ("/resume A", "", False),
        ("12345", "", False),
        ("1234567", "", False),
        ("/stop gold fell to 4123.45", "", False),
        ("/stop it lost 1,123,456 USD", "", False),
        ("123456.78", "", False),
        ("/link 123456", "", False),  # the portal's own link code
        ("/explain spread", "", False),
        ("", "", False),
    ],
)
def test_what_is_a_code_and_what_is_deleted(text: str, code: str, alone: bool) -> None:
    assert (codes.held(text), codes.typed(text)) == (code, code if alone else "")


def test_what_stands_beside_a_code() -> None:
    assert codes.without("/resume A 123456") == "/resume A"
    assert codes.without("/pause C") == "/pause C"
    assert codes.without("/stop 123 456, gold falls", codes.A_NUMBER) == (
        "/stop (a number), gold falls"
    )


def test_ten_wrong_codes_within_five_minutes_close_the_step_for_five_minutes() -> None:
    def tried(*seconds: int) -> list[datetime]:
        return [NOW - timedelta(seconds=s) for s in sorted(seconds)]

    ten = tuple(range(0, 300, 30))  # the oldest 270 s ago
    assert codes.closed(tried(*ten), NOW)
    assert not codes.closed(tried(*ten[:9]), NOW)  # nine
    assert codes.closed(tried(*[s + 299 for s in ten]), NOW)  # until five minutes after the tenth
    assert not codes.closed(tried(*[s + 300 for s in ten]), NOW)
    assert not codes.closed(tried(0, 40, 80, 120, 160, 200, 240, 280, 301, 310), NOW)  # slower


def test_a_question_is_valid_for_three_minutes_and_its_button_fits() -> None:
    for spec in robot_setup.robots():
        letter = spec.name[-1]
        label, data = control.confirm_button(letter, NOW)
        assert label == f"CONFIRM: pause {spec.name}" and len(data.encode()) <= DATA_LIMIT
        assert data.startswith(f"ct:pause:{letter}:")
        stamp = data.rsplit(":", 1)[1]
        assert control.asked_at(stamp, NOW) and control.asked_at(stamp, NOW + timedelta(minutes=3))
        assert not control.asked_at(stamp, NOW + timedelta(seconds=182))
        assert not control.asked_at(stamp, NOW - timedelta(seconds=5))  # not of the future
    for wrong in ("", "zz", "-1", "0", "ffffffffffff", "1e999"):
        assert not control.asked_at(wrong, NOW), wrong


def _ctl(status: str, why: str) -> Any:
    return SimpleNamespace(status=status, status_reason=why, status_at=NOW)


def test_resume_lifts_the_owner_s_own_pause_and_nothing_else() -> None:
    def why(status: str, reason: str) -> str | None:
        return owner_controls.not_resumed("Robot B", _ctl(status, reason))

    assert why(controls.PAUSED, controls.BY_THE_OWNER) is None
    unheld = "The broker does not hold the stop-loss of G-20261210-AB12"
    assert why(controls.PAUSED, unheld) == (
        f"Robot B paused itself ({unheld}): look at it in the portal first, and resume it there"
    )
    for stopped in controls.SHUT:
        assert "stopped by its own rule (it lost too much)" in str(why(stopped, "it lost too much"))
        assert why(stopped, controls.BY_THE_OWNER) is not None  # whatever its reason says
    assert why(controls.RUNNING, "started") == "Robot B is not paused"
    assert owner_controls.not_resumed("Robot C", None) == (
        "Robot C is not running: only its START in the portal starts it"
    )


def test_only_the_owner_s_own_acts_write_the_reason_that_resume_lifts() -> None:
    """A robot that wrote it would let /resume lift its own safety pause."""
    names, texts = set(), set()
    for path in SRC.rglob("*.py"):
        source = path.read_text()
        if "BY_THE_OWNER" in source:
            names.add(str(path.relative_to(SRC)))
        if f'"{controls.BY_THE_OWNER}' in source:
            texts.add(str(path.relative_to(SRC)))
    assert names == {
        "gold/controls.py",  # its definition
        "gold/owner_controls.py",  # Telegram's PAUSE and RESUME
        "gold/trend_cd_start.py",  # the portal's PAUSE of Robots C and D
        "web/routes/gold_sim.py",  # the portal's PAUSE of Robots A and B
    }
    assert texts == {"gold/controls.py", "notify/telegram/screens/words.py"}  # read there


def test_a_letter_is_one_of_the_four_demo_robots_and_nothing_else() -> None:
    """Never the real account, and never the owner's own demo on terminal 3 (exness_mt5_demo)."""
    adapters = {s.name: s.adapter for s in robot_setup.robots()}
    assert adapters == {
        "Robot A": "exness_mt5_demo_2",
        "Robot B": "exness_mt5_demo_1",
        "Robot C": "exness_mt5_demo_4",
        "Robot D": "exness_mt5_demo_5",
    }
    assert all(f"robot {name[-1].lower()}" == name.lower() for name in adapters)
    for said in ("E", "", "AB", "exness", "real", "*", "A;B", "1", "robot", "all"):
        assert facts.spec_of(said) is None, said


# ---- the message that holds a code ------------------------------------------------------------


class _Bot:
    """Telegram as the runner sees it: it refuses the first ``refuses`` deletions, saying ``why``,
    and holds each up until ``slow`` is set."""

    def __init__(self, log: list[str], refuses: int, why: str, slow: asyncio.Event | None) -> None:
        self.log, self.refuses, self.why, self.slow = log, refuses, why, slow

    async def delete_message(
        self, chat_id: int, message_id: int, request_timeout: Any = None
    ) -> None:
        assert request_timeout == runner.DELETE_TIMEOUT == 5
        if self.slow is not None:
            await self.slow.wait()
        if self.refuses:
            self.refuses -= 1
            raise TimeoutError(self.why)
        self.log.append(f"deleted {message_id}")

    async def send_message(self, chat_id: int, text: str, **_: Any) -> None:
        self.log.append(f"sent {text}")


class _Handlers:
    def __init__(self, log: list[str], fails: bool) -> None:
        self.log, self.fails = log, fails

    async def handle(self, u: Update) -> list[Reply]:
        self.log.append(f"handled {u.text}")
        if self.fails:
            raise RuntimeError("the answer failed")
        return [Reply(u.chat_id, "answer")]


async def _as_it_is(text: str) -> str:
    return text


async def _answered(
    text: str,
    refuses: int = 0,
    *,
    why: str = "Telegram did not answer",
    slow: asyncio.Event | None = None,
    fails: bool = False,
    log: list[str] | None = None,
) -> list[str]:
    log = [] if log is None else log
    bot: Any = _Bot(log, refuses, why, slow)
    handler: Any = _Handlers(log, fails)
    masker: Any = _as_it_is
    await runner.answer(bot, masker, handler, Update(1, 1, "private", text=text), 77)
    return log


async def _begun(task: asyncio.Task[Any]) -> None:
    """It has gone as far as it can, and waits."""
    for _ in range(20):
        await asyncio.sleep(0)
    assert not task.done()


async def test_a_message_with_a_code_is_deleted_at_once() -> None:
    assert await _answered("123 456") == ["deleted 77", "handled 123 456", "sent answer"]
    assert (await _answered("/stop 123456"))[0] == "deleted 77"
    assert await _answered("/status") == ["handled /status", "sent answer"]


async def test_a_deletion_that_failed_is_tried_again_and_else_the_owner_is_told() -> None:
    done = ["handled 123456", "sent answer"]
    assert await _answered("123456", refuses=1) == [*done, "deleted 77"]
    assert await _answered("123456", refuses=2) == [*done, f"sent {runner.CODE_LEFT}"]
    gone = "Bad Request: message to delete not found"  # the try that seemed to fail did it
    assert await _answered("123456", refuses=2, why=gone) == done


async def test_a_slow_telegram_holds_no_answer_up_and_a_failed_answer_no_deletion() -> None:
    log: list[str] = []
    slow = asyncio.Event()
    answering = asyncio.create_task(_answered("123456", slow=slow, log=log))
    await _begun(answering)
    assert log == ["handled 123456", "sent answer"]
    slow.set()
    await answering
    assert log[-1] == "deleted 77"
    log.clear()
    with pytest.raises(RuntimeError, match="the answer failed"):
        await _answered("123456", refuses=2, fails=True, log=log)
    assert log == ["handled 123456", f"sent {runner.CODE_LEFT}"]


# ---- which question a code answers -------------------------------------------------------------

OWNER = Principal(
    uuid.uuid4(),
    "owner",
    "Owner",
    (Role.OWNER,),
    frozenset(Capability),
    session_id=None,
    csrf_token=None,
    mfa_enabled=True,
    mfa_verified_at=None,
    telegram_user_id=1,
    channel="TELEGRAM",
)


class _Db:
    @asynccontextmanager
    async def connect(self) -> AsyncIterator[None]:
        yield None


class _Chat:
    """The bot's own handlers. The screens, the check of a code and the act are stand-ins, and
    ``held`` names what waits until the test lets it go."""

    def __init__(self, patch: pytest.MonkeyPatch) -> None:
        self.held: dict[str, asyncio.Event] = {}
        self.checked: list[str] = []  # what each code was for
        self.resumed: list[str] = []
        nothing: Any = SimpleNamespace()
        db: Any = _Db()
        self.h = TelegramHandlers(db, FrozenClock(NOW), nothing, nothing)

        async def principal(*_: Any) -> Principal:
            return OWNER

        async def show(screen: Any, *, args: str, **_: Any) -> Shown:
            await self._wait(f"/{screen.key} {args}")
            asks = f"resume:{args}" if screen.key == "resume" and args else ""
            return Shown(f"{screen.key} {args}?", asks_code=asks)

        async def check(_db: Any, _s: Any, p: Principal, code: str, _now: Any, what: str) -> Any:
            self.checked.append(what)
            await self._wait(code)
            return p if code == "111111" else codes.WRONG  # the one right code

        async def resume(_db: Any, _at: Any, _s: Any, _p: Principal, letter: str) -> Shown:
            self.resumed.append(letter)
            return Shown(f"{letter} is resumed")

        async def over(_db: Any, _at: Any, letter: str) -> Shown:
            return Shown(f"over: {letter}")

        patch.setattr(handlers, "principal_for_telegram", principal)
        patch.setattr(handlers.screens, "show", show)
        patch.setattr(handlers.codes, "check", check)
        patch.setattr(handlers.control, "resume", resume)
        patch.setattr(handlers.control, "over", over)

    async def _wait(self, what: str) -> None:
        if what in self.held:
            await self.held[what].wait()

    def hold(self, what: str) -> asyncio.Event:
        self.held[what] = asyncio.Event()
        return self.held[what]

    async def say(self, text: str = "", press: str | None = None) -> str:
        (r,) = await self.h.handle(Update(1, 1, "private", text=text, callback_data=press))
        return r.text


async def test_a_code_is_for_the_newest_question_and_never_for_the_one_before_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bot answers messages at the same time, so they can overtake each other."""
    chat = _Chat(monkeypatch)
    # the code comes while the next question is still being read: it answers neither
    await chat.say("/resume A")
    slow = chat.hold("/resume B")
    asking = asyncio.create_task(chat.say("/resume B"))
    await _begun(asking)
    assert await chat.say("111111") == NO_CODE_ASKED and chat.resumed == []
    slow.set()
    assert await asking == "resume B?"
    assert await chat.say("111111") == "B is resumed" and chat.resumed == ["B"]
    # the next question comes while a code is being checked: a wrong one does not bring the old
    # question back in its place
    await chat.say("/resume C")
    slow = chat.hold("222222")
    trying = asyncio.create_task(chat.say("222222"))
    await _begun(trying)
    await chat.say("/resume D")
    slow.set()
    assert await trying == f"{codes.WRONG} Nothing was changed."
    assert await chat.say("111111") == "D is resumed" and chat.resumed == ["B", "D"]
    # without a newer one, a wrong code leaves the question open
    await chat.say("/resume C")
    await chat.say("222222")
    assert await chat.say("111111") == "C is resumed"
    # two right codes at once resume once
    await chat.say("/resume A")
    said = await asyncio.gather(chat.say("111111"), chat.say("111111"))
    assert sorted(said) == sorted(["A is resumed", NO_CODE_ASKED])
    assert chat.resumed == ["B", "D", "C", "A"]


async def test_cancel_ends_only_its_own_question(monkeypatch: pytest.MonkeyPatch) -> None:
    chat = _Chat(monkeypatch)
    await chat.say("/resume A")
    await chat.say("/resume B")
    assert await chat.say(press="ct:no:A") == "over: A"  # an old message's button
    assert await chat.say("111111") == "B is resumed"
    await chat.say("/resume B")
    assert await chat.say(press="ct:no:B") == "Nothing was changed."
    assert await chat.say("111111") == NO_CODE_ASKED
    assert await chat.say(press="ct:no:B") == "over: B"  # pressed twice
    for data in ("ct:no", "ct:no:", "ct:no:E", "ct:no:b", "ct:yes:B", "ct"):
        assert await chat.say(press=data) == "Unknown action.", data
    assert chat.resumed == ["B"]


async def test_a_code_beside_other_words_is_used_up_and_does_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = _Chat(monkeypatch)
    await chat.say("/resume A")
    for text, said in (
        ("111111 A", handlers.ALONE),
        ("/resume A 111111", f"resume A?\n\n{handlers.USED_UP}"),
        ("/pause B 111 111", f"pause B?\n\n{handlers.USED_UP}"),
        ("111111", NO_CODE_ASKED),  # /pause was the newest question
    ):
        assert await chat.say(text) == said, text
    assert chat.checked == [codes.NOT_ASKED] * 4 and chat.resumed == []
    # an emergency waits for nothing, a code beside it neither: it is not repeated
    slow = chat.hold("111111")
    said = await asyncio.wait_for(chat.say("/stop 111111 gold falls"), 5)
    slow.set()
    assert "Reason: (a number) gold falls" in said and "111" not in said
    # nor does it act on a message changed later
    (r,) = await chat.h.handle(Update(1, 1, "private", text="111111", edited=True))
    assert r.text == handlers.EDITED and chat.resumed == []


def test_a_reading_from_before_an_act_is_not_kept_after_it() -> None:
    cache, key, old = screens.Cache(), ("robot", "A"), Shown("running")
    turn = cache.turn  # the card is being read ...
    cache.clear()  # ... when the pause is done
    cache.put(key, old, turn)
    assert cache.get(key, 15) is None
    cache.put(key, old, cache.turn)
    assert cache.get(key, 15) is old


def test_a_telegram_principal_needs_a_fresh_code_like_any_other() -> None:
    settings: Any = SimpleNamespace(step_up_minutes=5)
    for channel in ("TELEGRAM", "PORTAL"):
        who = replace(OWNER, channel=channel)
        for wrong in (who, replace(who, mfa_verified_at=NOW - timedelta(minutes=6))):
            with pytest.raises(StepUpRequiredError):
                require(wrong, Capability.APPROVE_TRADE, now=NOW, settings=settings)
        fresh = replace(who, mfa_verified_at=NOW)
        require(fresh, Capability.APPROVE_TRADE, now=NOW, settings=settings)
        with pytest.raises(StepUpRequiredError):
            require(
                replace(fresh, mfa_enabled=False),
                Capability.APPROVE_TRADE,
                now=NOW,
                settings=settings,
            )


# ---- nothing in the bot trades ----------------------------------------------------------------

BOT = "cosmic.notify.telegram"
# Everything the bot names that changes something, and where: another module's function, its own
# that writes, and a method of an object as ".name". The screens name none (and PostgreSQL refuses
# a write in their READ ONLY transactions anyway).
CHANGES = {
    "choices": {  # T8: which messages come, and quiet hours
        "cosmic.audit.service.record",
        f"{BOT}.choices.change",
        f"{BOT}.choices.while_quiet",
    },
    "codes": {
        "cosmic.audit.service.record",
        "cosmic.identity.service.verify_totp_for_user",
        "cosmic.notify.alerts.notify_alert",
    },
    "control": {"cosmic.gold.owner_controls.pause", "cosmic.gold.owner_controls.resume"},
    "handlers": {
        ".emergency_stop",
        "cosmic.trading.approvals.decide",  # REJECT, REQUEST CHANGES; APPROVE only if switched on
        "cosmic.trading.approvals.issue_challenge",
        f"{BOT}.choices.change",
        f"{BOT}.codes.check",
        f"{BOT}.control.pause",
        f"{BOT}.control.resume",
        f"{BOT}.linking.link",
    },
    "linking": {
        "cosmic.audit.service.record",
        f"{BOT}.linking.create_link_code_for",
        f"{BOT}.linking.link",
        f"{BOT}.linking.unlink",
    },
    "runner": {
        ".handle",
        "cosmic.ops.heartbeat.beat",
        f"{BOT}.choices.while_quiet",
        f"{BOT}.runner.deliver_outbox",
    },
}
# There ".start" is when a news window, a day or a line of a picture begins: read, never called.
TIMES = {"race_chart", "screens.common", "screens.news", "screens.robot_card", "screens.status"}
# Ways to trade or to raise a limit that a later change could bring into the bot, each found.
SLIPS = {
    "a call": (
        "from cosmic.trading import mandates\nasync def f(c): await mandates.grant(c)",
        "cosmic.trading.mandates.grant",
    ),
    "a name of its own": (
        "import cosmic.trading.mandates as m\nasync def f(c): await m.grant(c)",
        "cosmic.trading.mandates.grant",
    ),
    "handed on": (
        "from cosmic.trading import mandates\nasync def f(act, c): await act(mandates.grant, c)",
        "cosmic.trading.mandates.grant",
    ),
    "in a table of acts": (
        "from cosmic.gold import controls\nACTS = {'on': controls.set_status}",
        "cosmic.gold.controls.set_status",
    ),
    "at the top of a module": (
        "from cosmic.trading import mandates\nGRANT = lambda c: mandates.grant(c)",
        "cosmic.trading.mandates.grant",
    ),
    "passed on by another module": (
        "from cosmic.gold import robot_setup\nasync def f(c): await robot_setup.record(c)",
        "cosmic.audit.service.record",
    ),
    "an UPDATE": (
        "from sqlalchemy import update as u\nasync def f(c, t): await c.execute(u(t).values(a=1))",
        f"{BOT}.slip.f",
    ),
    "an INSERT": ("async def f(c, t): await c.execute(t.insert().values(a=1))", f"{BOT}.slip.f"),
    "SQL": (
        "class A:\n    async def f(self, c): await c.execute('update robot_controls set a = 1')",
        f"{BOT}.slip.A.f",
    ),
    "a START through the robot's own Spec": (
        "from cosmic.notify.telegram.screens import facts\n"
        "async def f(c): await facts.spec_of('A').start(c)",
        ".start",
    ),
    "the trading services by another name": (
        "class A:\n    async def f(self, i):\n        t = self.trading\n"
        "        await t.execution.execute_intent(i)",
        ".execute_intent",
    ),
    "a method of its base": (
        "from cosmic.trading.services import TradingServices\n"
        "class A(TradingServices):\n    async def f(self): await self.emergency_stop()",
        ".emergency_stop",
    ),
    "a method by its name": ("async def f(x): await getattr(x, 'submit_order')()", ".submit_order"),
}


def test_the_bot_names_nothing_that_trades_or_changes_a_limit() -> None:
    code = Code(ROOT / "src", BOT)
    # what the reading must find, and what it must not
    for changes in ("trading.mandates.grant", "gold.controls.set_status", "ops.heartbeat.beat"):
        assert f"cosmic.{changes}" in code.writers, changes
    assert "cosmic.gold.controls.get" not in code.writers
    found = {m.removeprefix(f"{BOT}."): code.changing(m) for m in code.package}
    for module in TIMES:
        assert found[module] == {".start"}, module
        assert ".start" not in code.called[f"{BOT}.{module}"], module
    named = {module: names for module, names in found.items() if names and module not in TIMES}
    assert named == CHANGES
    # the only way to the trading services: the confirmed emergency stop, once
    source = (SRC / "notify" / "telegram" / "handlers.py").read_text()
    assert source.count("self.trading") == 2 and source.count("self.trading.emergency_stop(") == 1
    for way, (slip, name) in SLIPS.items():
        code.read(f"{BOT}.slip", slip)
        assert code.changing(f"{BOT}.slip") == {name}, way
        code.forget(f"{BOT}.slip")


def test_a_trade_is_never_approved_on_telegram_in_production() -> None:
    root = SRC.parents[1]
    files = [*root.glob("*.yaml"), *root.glob("*.yml"), *(root / "deploy").rglob("*")]
    for path in files:
        if path.is_file() and path.suffix not in (".png", ".gz"):
            assert "TELEGRAM_APPROVALS" not in path.read_text(errors="ignore").upper(), path
