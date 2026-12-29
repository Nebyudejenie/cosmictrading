"""/explain <word> and /lesson (T7, the owner's request of 2026-12-25): a trading word in simple
English, and one short lesson a day with a question. Fixed texts (``glossary``, ``lessons``): no
database, no AI, and an answer is told and forgotten, never stored."""

from __future__ import annotations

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


async def _lesson(ask: Ask) -> Shown:
    """Today's lesson; or, when an answer was pressed, that lesson with what the answer is worth
    (yesterday's message still answers yesterday's lesson)."""
    pressed = _chosen(ask.args)
    today = lessons.number_on(ask.now.astimezone(OWNER_ZONE).date())
    n, answer = pressed if pressed is not None else (today, 0)
    lesson = lessons.LESSONS[n - 1]
    lines = [
        f"🎓 Lesson {n} of {len(lessons.LESSONS)} · {lesson.topic}: {lesson.title}",
        lesson.text,
        "",
        f"Example (100 USD account): {lesson.example}",
        "",
        f"Question: {lesson.question}",
        *(f"{i}) {a.text}" for i, a in enumerate(lesson.answers, start=1)),
        "",
    ]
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
