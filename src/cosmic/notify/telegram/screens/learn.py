"""/explain <word> and /lesson (T7, the owner's request of 2026-12-25): a trading word in simple
English, and one short lesson a day with a question. Fixed texts (``glossary``, ``lessons``): no
database, no AI, and an answer is told and forgotten, never stored."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from cosmic.notify.telegram import glossary, lessons
from cosmic.notify.telegram.robots import short
from cosmic.notify.telegram.screens.common import OWNER_ZONE, Ask, Button, Screen, Shown

A_ROW = 3
CHOOSE = (
    "📖 Which word? Press it, or type it: /explain spread.\n"
    "Each one in simple English, with an example on a 100 USD account."
)


def _word_button(w: glossary.Word) -> Button:
    return (w.name.split(" (")[0], f"m:explain:{w.key}")


def _rows(words: list[glossary.Word]) -> list[list[Button]]:
    buttons = [_word_button(w) for w in words]
    return [buttons[i : i + A_ROW] for i in range(0, len(buttons), A_ROW)]


async def _explain(ask: Ask) -> Shown:
    if not ask.args:
        return Shown(CHOOSE, _rows(list(glossary.WORDS)))
    every: list[Button] = [("📖 All words", "m:explain")]
    w = glossary.find(ask.args)
    if w is None:
        near = glossary.near(ask.args)
        found = "Did you mean one of these?" if near else "Press “All words” to see those I know."
        return Shown(f"📖 I do not explain “{short(ask.args, 40)}”. {found}", [*_rows(near), every])
    also = [glossary.BY_KEY[key] for key in w.also]
    return Shown(f"📖 {w.name}\n{w.text}\n\nExample: {w.example}", [*_rows(also), every])


def _chosen(args: str) -> tuple[int, int] | None:
    """A lesson and the answer pressed ("12:2"); None for anything else."""
    lesson, _, answer = args.partition(":")
    if not (lesson.isascii() and lesson.isdigit() and answer in ("1", "2", "3")):
        return None
    n = int(lesson)
    return (n, int(answer)) if 1 <= n <= len(lessons.LESSONS) else None


def lesson(n: int, answer: int = 0) -> Shown:
    """One lesson with its three buttons; with what the answer is worth once one was pressed. The
    daily message (T8) is the same, so its buttons answer in that message."""
    lesson = lessons.LESSONS[n - 1]
    lines = [lessons.told(n), ""]
    if answer == 0:
        lines.append("Press 1, 2 or 3.")
    else:
        given = lesson.answers[answer - 1]
        lines.append(f"{'✅ Right' if given.right else '❌ Not this one'} ({answer}). {given.says}")
        if not given.right:
            (at,) = [i for i, a in enumerate(lesson.answers, start=1) if a.right]
            lines.append(f"The right answer is {at}: {lesson.answers[at - 1].says}")
    choices = [(f"· {i} ·" if i == answer else str(i), f"m:lesson:{n}:{i}") for i in (1, 2, 3)]
    return Shown("\n".join(lines), [choices])


def _stored(payload: Mapping[str, Any]) -> int | None:
    """The lesson a daily message is about, when there is such a lesson."""
    n = payload.get("lesson")
    return n if isinstance(n, int) and 1 <= n <= len(lessons.LESSONS) else None


def daily(payload: Mapping[str, Any]) -> str:
    """The daily message's words; its stored text when its lesson is not in the list any more."""
    n = _stored(payload)
    return str(payload.get("text") or "") if n is None else lesson(n).text


def buttons_of(payload: Mapping[str, Any]) -> list[list[Button]]:
    """Its three answers: a press shows what that answer is worth, in the same message."""
    n = _stored(payload)
    return [] if n is None else lesson(n).buttons


async def _lesson(ask: Ask) -> Shown:
    """Today's lesson; or, when an answer was pressed, that lesson (yesterday's message still
    answers yesterday's lesson)."""
    pressed = _chosen(ask.args)
    if pressed is not None:
        return lesson(*pressed)
    return lesson(lessons.number_on(ask.now.astimezone(OWNER_ZONE).date()))


LESSON = Screen(
    "lesson",
    "🎓 Lesson of the day",
    "Learn",
    _lesson,
    reads_db=False,
    takes_words=True,
    refresh=False,
)
EXPLAIN = Screen(
    "explain",
    "📖 Explain a word",
    "Learn",
    _explain,
    reads_db=False,
    takes_words=True,
    refresh=False,
)
