"""T8 (the owner's request of 2026-12-25): four kinds of Telegram message may be switched off or
held back in quiet hours, "safety alarms always on". The tests read the code itself: a message
nobody decided about fails here, and until then it is always sent."""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import pytest

from cosmic.manual import jobs as manual_jobs
from cosmic.notify import categories
from cosmic.notify.alerts import Alert
from cosmic.notify.telegram import choices, codes, lessons
from cosmic.reporting import daily, periodic, race, trade_watch

SRC = Path(__file__).parents[2] / "src" / "cosmic"
# What sends a message to the owner, and the argument that names its kind.
SENDS = {"notify_owners": "kind", "notify_alert": "kind", "raise_incident": "notify_kind"}
# Kinds that are not written where the message is sent, and what they are.
ELSEWHERE: dict[tuple[str, str], set[str]] = {
    ("manual/jobs.py", "KIND"): {manual_jobs.KIND},
    ("notify/alerts.py", "kind"): set(),  # its caller's
    ("notify/outbox.py", "kind"): set(),  # its caller's
    ("notify/telegram/choices.py", "SUMMARY"): {choices.SUMMARY},
    ("notify/telegram/codes.py", "KIND"): {codes.KIND},
    ("ops/incidents.py", "kind"): {"incident"},  # its caller's, or this
    ("trading/execution/entry.py", "f'order_{code.lower()}'"): {
        "order_acknowledged",
        "order_rejected",
    },
    ("worker/jobs.py", "kind"): {race.KIND, race.CHART_KIND},
    ("worker/jobs.py", "lessons.KIND"): {lessons.KIND},
    ("worker/jobs.py", "p.kind"): {periodic.WEEKLY, periodic.MONTHLY},
    ("worker/jobs.py", "report.KIND"): {daily.KIND},
    ("worker/jobs.py", "trade_watch.KIND"): {trade_watch.KIND},
}


def _calls(path: Path, *marks: str) -> list[tuple[str, ast.Call]]:
    """Every call in a file with the name of what is called; none when it holds no such text."""
    code, found = path.read_text(), []
    if not any(mark in code for mark in marks):
        return []
    for node in ast.walk(ast.parse(code)):
        if isinstance(node, ast.Call):
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")
            found.append((name, node))
    return found


def _argument(call: ast.Call, name: str) -> ast.expr | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


def _kinds() -> set[str]:
    kinds: set[str] = set()
    used: set[tuple[str, str]] = set()
    for path in sorted(SRC.rglob("*.py")):
        file = str(path.relative_to(SRC))
        for name, call in _calls(path, *SENDS, "insert(notifications)", "notifications.insert("):
            named = {k.arg for k in call.keywords}
            stored = name == "values" and {"channel", "kind", "payload"} <= named
            if name not in SENDS and not stored:
                continue
            value = _argument(call, "kind" if stored else SENDS[name])
            if value is None:
                assert name == "raise_incident", (file, call.lineno)  # "incident" by itself
                continue
            if isinstance(value, ast.Constant):
                kinds.add(str(value.value))
                continue
            where = (file, ast.unparse(value))
            assert where in ELSEWHERE, f"{where}: say in this test which kinds these are"
            used.add(where)
            kinds |= ELSEWHERE[where]
    assert used == set(ELSEWHERE)
    return kinds


def test_somebody_decided_about_every_message_the_code_sends() -> None:
    sent = _kinds()
    assert {"incident", "gold_sim", "order_fill", "emergency_stop"} <= sent and len(sent) > 25
    decided = set(categories.KINDS) | categories.ALWAYS
    assert sent == decided, sent ^ decided
    assert not set(categories.KINDS) & categories.ALWAYS
    assert set(categories.KINDS.values()) == set(categories.SWITCHES)


def test_a_kind_nobody_knows_and_every_alarm_are_always_sent() -> None:
    alarm = Alert("t", "CRITICAL", "a", "b", "c", "d", "e", "f").payload()
    for kind in (*categories.ALWAYS, "a_new_kind", ""):
        assert categories.of(kind, {}) is None, kind
    for kind in (*categories.KINDS, *categories.ALWAYS, "a_new_kind"):  # whatever its kind
        assert categories.of(kind, {"alert": alarm, "category": "trades"}) is None, kind
    assert categories.of("trade_closed", {"realized_pnl": "-3"}) == categories.TRADES
    assert categories.of("trade_closed", {"by_owner": True}) is None  # the owner's own close


@pytest.mark.parametrize(
    ("payload", "switch"),
    [
        (categories.about_a_trade("won"), "trades"),
        ({"text": "Robot A: PAUSED"}, None),
        ({"text": "x", "category": "race"}, None),  # only a trade's is ever a switch here
        ({"text": "x", "category": "something"}, None),
        ({}, None),
    ],
)
def test_a_robot_s_own_message_is_sent_unless_its_sender_marked_it(
    payload: dict[str, Any], switch: str | None
) -> None:
    assert categories.of("gold_sim", payload) == switch


def test_only_these_messages_of_the_robots_are_marked_as_a_trade_s() -> None:
    """Opened, closed, or a setup its own rule left: by the message's own key. A refusal, a pause,
    a lock, a setup of the robot itself or a question to the owner is never among them."""
    marked = []
    for path in sorted((SRC / "gold").glob("*.py")):
        for name, call in _calls(path, "_tell", "about_a_trade"):
            flag = next((k for k in call.keywords if k.arg in ("trade", "setup")), None)
            if name == "_tell" and flag is not None:
                assert isinstance(flag.value, ast.Constant) and flag.value.value is True
                key = ast.unparse(call.args[1])
                marked.append(f"{path.stem} {key.split(':')[0][2:]} {key.split(':')[-1][:-1]}")
            if name == "about_a_trade":
                marked.append(f"{path.stem} {ast.unparse(call.args[0]).split('(')[0]}")
    assert sorted(marked) == [
        "learning closed_message",
        "sim gold-sim closed",
        "sim gold-sim opened",
        "sim gold-sim opened",
        "sim text_",  # what those three hand on
        "trend_sim gold-sim opened",
        "trend_test gold-test {stamp}",  # rejected, below the owner's 30 % (not in learning mode)
        "trend_test gold-test {stamp}",  # not taken: no money made in such markets (the same)
        "trend_test message",
    ]


def test_the_names_are_those_the_senders_use() -> None:
    for kind in (daily.KIND, periodic.WEEKLY, periodic.MONTHLY):
        assert categories.KINDS[kind] == categories.REPORTS == "daily_report"
    assert {categories.KINDS[k] for k in (race.KIND, race.CHART_KIND)} == {"race"}
    assert categories.KINDS[lessons.KIND] == categories.LESSONS == "lessons"
    assert categories.KINDS[manual_jobs.KIND] == categories.TRADES == "trades"
    assert choices.SUMMARY in categories.ALWAYS
