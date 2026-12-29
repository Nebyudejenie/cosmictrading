"""T6, the owner's answer of 2026-12-25: what the bot takes for a code and deletes, when it takes no
more, which pause /resume may lift, and that nothing in the bot can trade. The acts themselves, over
the robots' own demos, are in ``tests/trading/test_telegram_control.py``."""

from __future__ import annotations

import ast
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cosmic.gold import controls, owner_controls, robot_setup
from cosmic.notify.telegram import codes, runner
from cosmic.notify.telegram.handlers import Reply, Update
from cosmic.notify.telegram.screens import control, facts
from cosmic.notify.telegram.screens.common import DATA_LIMIT

pytestmark = pytest.mark.exness_market

SRC = Path(__file__).resolve().parents[2] / "src" / "cosmic"
BOT = SRC / "notify" / "telegram"
NOW = datetime(2027, 1, 4, 11, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("text", "code", "deleted"),
    [
        ("123456", "123456", True),
        (" 123 456 ", "123456", True),
        ("012345", "012345", True),
        ("/resume A 123456", "", True),  # no code there: it is asked for alone, and deleted
        ("/RESUME a 123 456", "", True),
        ("/resume A", "", False),
        ("12345", "", False),
        ("1234567", "", False),
        ("123-456", "", False),
        ("/stop gold fell to 4123.45", "", False),
        ("/explain spread", "", False),
        ("", "", False),
    ],
)
def test_what_is_a_code_and_what_is_deleted(text: str, code: str, deleted: bool) -> None:
    assert (codes.typed(text), codes.to_delete(text)) == (code, deleted)


def test_what_stands_beside_a_code() -> None:
    for text, rest in (("A 123456", "A"), ("robot b 123 456", "robot b"), ("A", "A"), ("", "")):
        assert codes.without(text) == rest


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
    def __init__(self, log: list[str], refuses: bool = False) -> None:
        self.log, self.refuses = log, refuses

    async def delete_message(
        self, chat_id: int, message_id: int, request_timeout: Any = None
    ) -> None:
        if self.refuses:
            raise TimeoutError("Telegram did not answer")
        self.log.append(f"deleted {message_id}")

    async def send_message(self, chat_id: int, text: str, **_: Any) -> None:
        self.log.append(f"sent {text}")


class _Handlers:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    async def handle(self, u: Update) -> list[Reply]:
        self.log.append(f"handled {u.text}")
        return [Reply(u.chat_id, "answer")]


async def _as_it_is(text: str) -> str:
    return text


async def _answered(text: str, refuses: bool = False) -> list[str]:
    log: list[str] = []
    bot: Any = _Bot(log, refuses)
    handlers: Any = _Handlers(log)
    masker: Any = _as_it_is
    await runner.answer(bot, masker, handlers, Update(1, 1, "private", text=text), 77)
    return log


async def test_a_message_with_a_code_is_deleted_before_anything_else() -> None:
    assert await _answered("123 456") == ["deleted 77", "handled 123 456", "sent answer"]
    assert (await _answered("/resume A 123456"))[0] == "deleted 77"
    assert await _answered("/status") == ["handled /status", "sent answer"]


async def test_one_that_cannot_be_deleted_is_handled_and_the_owner_is_told() -> None:
    assert await _answered("123456", refuses=True) == [
        "handled 123456",
        "sent answer",
        f"sent {runner.CODE_LEFT}",
    ]


# ---- nothing in the bot trades ----------------------------------------------------------------

Function = ast.FunctionDef | ast.AsyncFunctionDef
RAW_WRITE = re.compile(r"\b(INSERT INTO|UPDATE \w+ SET|DELETE FROM|TRUNCATE)\b")
STATEMENTS = {"insert", "update", "delete"}


class _Code:
    """Which functions of the application write to the database, by reading its code: those with
    an INSERT, UPDATE or DELETE of their own, and those that call one of them. A module is read
    when a call leads to it."""

    def __init__(self) -> None:
        self.functions: dict[str, tuple[bool, set[str]]] = {}  # writes itself, what it calls
        self.read: set[str] = set()

    def _module(self, module: str) -> None:
        self.read.add(module)
        path = SRC.parent / Path(*module.split("."))
        path = path / "__init__.py" if path.is_dir() else path.with_suffix(".py")
        if not path.is_file():
            return
        tree, means = ast.parse(path.read_text()), {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                means.update({a.asname or a.name: f"{node.module}.{a.name}" for a in node.names})
        for node in tree.body:
            if isinstance(node, Function):
                self._function(module, means, node, node.name)
            elif isinstance(node, ast.ClassDef):
                for method in node.body:
                    if isinstance(method, Function):
                        self._function(module, means, method, f"{node.name}.{method.name}")

    def _function(self, module: str, means: dict[str, str], node: Function, name: str) -> None:
        writes, calls = False, set()
        for x in ast.walk(node):
            if isinstance(x, ast.Constant):
                writes |= isinstance(x.value, str) and RAW_WRITE.search(x.value) is not None
            elif isinstance(x, ast.Call) and isinstance(x.func, ast.Name):
                known = means.get(x.func.id, f"{module}.{x.func.id}")
                # "insert", also as "pg_insert" from the PostgreSQL dialect
                writes |= known.startswith("sqlalchemy.") and known.split(".")[-1] in STATEMENTS
                calls.add(known)
            elif isinstance(x, ast.Call) and isinstance(x.func, ast.Attribute):
                owner = ast.unparse(x.func.value)
                writes |= x.func.attr in STATEMENTS and not x.args and not x.keywords
                calls.add(f"{means.get(owner, owner)}.{x.func.attr}")
        self.functions[f"{module}.{name}"] = (writes, calls)

    def writes(self, name: str, seen: frozenset[str] = frozenset()) -> bool:
        if not name.startswith("cosmic.") or name in seen:
            return False
        if name.rpartition(".")[0] not in self.read:
            self._module(name.rpartition(".")[0])
        own, calls = self.functions.get(name, (False, set()))
        if not own and any(self.writes(c, seen | {name}) for c in calls):
            self.functions[name] = (True, calls)  # remembered: each function is judged once
        return self.functions.get(name, (False, calls))[0]


# Every function outside the bot that changes something and that the bot calls, and where. The
# screens call none (and PostgreSQL refuses a write in their READ ONLY transactions anyway).
WRITERS = {
    "choices": {"cosmic.audit.service.record"},  # T8: which messages come, and quiet hours
    "codes": {"cosmic.audit.service.record", "cosmic.identity.service.verify_totp_for_user"},
    "control": {"cosmic.gold.owner_controls.pause", "cosmic.gold.owner_controls.resume"},
    "handlers": {
        "cosmic.trading.approvals.decide",  # REJECT, REQUEST CHANGES; APPROVE only if switched on
        "cosmic.trading.approvals.issue_challenge",
        "self.trading.emergency_stop",
    },
    "linking": {"cosmic.audit.service.record"},
    "runner": {"cosmic.ops.heartbeat.beat"},
}


def test_the_bot_calls_nothing_that_trades_or_changes_a_limit() -> None:
    code, found = _Code(), {}
    # the reading of the code finds writers it is known to hold
    for writer in (
        "cosmic.trading.mandates.grant",
        "cosmic.gold.controls.set_status",
        "cosmic.ops.heartbeat.beat",
        "cosmic.trading.policy.change_policy",
    ):
        assert code.writes(writer), writer
    assert not code.writes("cosmic.gold.controls.get")
    for path in sorted(BOT.rglob("*.py")):
        module = ".".join(path.relative_to(SRC.parent).with_suffix("").parts)
        code._module(module)
        calls = {
            c for f, (_, cs) in code.functions.items() if f.startswith(f"{module}.") for c in cs
        }
        outside = {c for c in calls if not c.startswith("cosmic.notify.telegram.")}
        writers = {c for c in outside if code.writes(c) or c.startswith("self.trading.")}
        if writers:
            found[path.stem if path.parent == BOT else f"screens/{path.stem}"] = writers
    assert found == WRITERS


def test_a_trade_is_never_approved_on_telegram_in_production() -> None:
    root = SRC.parents[1]
    files = [*root.glob("*.yaml"), *root.glob("*.yml"), *(root / "deploy").rglob("*")]
    for path in files:
        if path.is_file() and path.suffix not in (".png", ".gz"):
            assert "TELEGRAM_APPROVALS" not in path.read_text(errors="ignore").upper(), path
