"""T7 (the owner's request of 2026-12-25): /explain and /lesson: every word and lesson complete, in
size, its numbers right and its words facts, never advice; and what each button answers."""

from __future__ import annotations

import ast
import operator
import re
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from cosmic.gold import edge
from cosmic.notify.telegram import glossary, lessons, menu, screens
from cosmic.notify.telegram.lessons import LESSONS
from cosmic.notify.telegram.screens import learn
from cosmic.notify.telegram.screens.common import DATA_LIMIT, Ask, Shown

NOW = datetime(2026, 12, 30, 15, 0, tzinfo=UTC)
# Never on any screen or in any fixed text: advice, or a promise about the price.
ADVICE = re.compile(
    r"you should|you must|you ought|we suggest|we advise|recommend|buy now|sell now|buy gold|"
    r"sell gold|will (?:go up|go down|rise|fall)|going to (?:rise|fall)|guarantee|sure win|"
    r"can(?:no|')t lose|easy money|risk[- ]free",
    re.IGNORECASE,
)


def _told(text: str) -> set[D]:
    """Every number written in a text: 4,000 and 0.25 and 62; never a part of a time or of 1:200."""
    numbers = re.findall(r"(?<!\d)(?<!\d:)\d[\d,]*(?:\.\d+)?(?!\d|:\d)", text)
    return {D(x.replace(",", "")) for x in numbers}


OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.BitXor: operator.pow,  # written "0.95 ^ 20"
}


def _worked(node: ast.expr, source: str) -> D:
    """A sum worked out in Decimal, from the digits as written."""
    if isinstance(node, ast.BinOp):
        return OPS[type(node.op)](_worked(node.left, source), _worked(node.right, source))  # type: ignore[no-any-return,index]
    assert isinstance(node, ast.Constant), source
    return D(ast.get_source_segment(source, node) or "")


def _checked(sums: tuple[str, ...], text: str, name: str) -> None:
    told = _told(text)
    for line in sums:
        exact = " = " in line
        sum_, _, result = line.partition(" = " if exact else " ~ ")
        found, said = _worked(ast.parse(sum_, mode="eval").body, sum_), D(result)
        assert found == said if exact else found.quantize(said) == said, (name, line, found)
        assert said == 0 or said in told, (name, line, sorted(told))


@pytest.mark.parametrize("word", glossary.WORDS, ids=lambda w: w.key)
def test_each_word_is_short_plain_and_its_example_right(word: glossary.Word) -> None:
    whole = f"{word.name}\n{word.text}\nExample: {word.example}"
    assert len(whole) <= 700 and word.text.endswith(".") and word.example.endswith(".")
    assert 1 <= len(re.findall(r"[.:;](?=\s|$)", word.text)) <= 7
    assert not ADVICE.search(whole) and "HFM" not in whole and "Binance" not in whole
    _checked(word.sums, word.example + " " + word.text, word.key)
    assert len(word.also) == 2 and word.key not in word.also
    assert all(k in glossary.BY_KEY for k in word.also)
    for said in (word.key, word.name, word.name.upper(), *word.others):
        assert glossary.find(said) is word, said


def test_no_spelling_means_two_words() -> None:
    every = [glossary._plain(s) for w in glossary.WORDS for s in {w.key, *w.others}]
    twice = [s for s, n in Counter(every).items() if n > 1]
    assert not twice and len(glossary.BY_KEY) == len(glossary.WORDS) == 30


@pytest.mark.parametrize("n", range(1, len(LESSONS) + 1))
def test_each_lesson_has_one_right_answer_feedback_for_each_and_right_numbers(n: int) -> None:
    x = LESSONS[n - 1]
    says = " ".join(a.says for a in x.answers)
    whole = " ".join((x.title, x.text, x.example, x.question, *(a.text for a in x.answers), says))
    assert not ADVICE.search(whole) and "HFM" not in whole, whole
    assert [a.right for a in x.answers].count(True) == 1
    assert len({a.text for a in x.answers}) == len({a.says for a in x.answers}) == 3
    assert "100" in x.example + x.question and x.topic in (
        lessons.RISK,
        lessons.DISCIPLINE,
        lessons.TESTING,
    )
    _checked(x.sums, whole, x.title)


def test_the_lessons_cover_the_three_topics_and_no_place_is_the_right_one_too_often() -> None:
    assert Counter(x.topic for x in LESSONS) == {
        lessons.RISK: 12,
        lessons.DISCIPLINE: 9,
        lessons.TESTING: 9,
    }
    assert len({x.title for x in LESSONS}) == 30
    places = Counter([a.right for a in x.answers].index(True) for x in LESSONS)
    assert places == {0: 10, 1: 10, 2: 10}
    assert edge.ROBOT_A_MIN_TRADES == 100  # "the robots here must show 100 of their own"


def test_a_day_has_one_lesson_and_all_come_before_any_comes_again() -> None:
    first = date(2027, 1, 1)
    month = [lessons.number_on(first + timedelta(days=k)) for k in range(30)]
    assert sorted(month) == list(range(1, 31))
    assert lessons.number_on(first + timedelta(days=30)) == month[0]
    assert (month[1] - month[0]) % 30 == 1


async def _shown(screen: screens.Screen, args: str = "", now: datetime = NOW) -> Shown:
    return await screen.build(Ask(None, now, settings=None, args=args))  # type: ignore[arg-type]


async def test_explain_shows_a_word_the_list_or_what_is_near() -> None:
    every = await _shown(learn.EXPLAIN)
    assert every.text == learn.CHOOSE
    pressed = [ref for row in every.buttons for _, ref in row]
    assert pressed == [f"m:explain:{w.key}" for w in glossary.WORDS]
    for ref in pressed:
        said = await _shown(learn.EXPLAIN, ref.removeprefix("m:explain:"))
        assert said.text.startswith("📖 ") and "\n\nExample: " in said.text
        assert said.buttons[-1] == [("📖 All words", "m:explain")] and len(said.buttons[0]) == 2
    typed = await _shown(learn.EXPLAIN, " Stop Loss? ")
    assert typed.text.startswith("📖 Stop-loss\n")
    near = await _shown(learn.EXPLAIN, "leverige")
    assert near.text.startswith("📖 I do not explain “leverige”. Did you mean one of these?")
    assert near.buttons[0][0] == ("Leverage", "m:explain:leverage")
    none = await _shown(learn.EXPLAIN, "zzz " * 40)
    assert "Press “All words”" in none.text and len(none.text) < 140
    assert none.buttons == [[("📖 All words", "m:explain")]]


async def test_a_lesson_asks_and_answers_and_yesterday_s_stays_its_own() -> None:
    n = lessons.number_on(date(2026, 12, 30))
    asked = await _shown(learn.LESSON)
    assert asked.text.startswith(f"🎓 Lesson {n} of 30 · ") and asked.text.endswith("2 or 3.")
    assert asked.buttons == [[(str(i), f"m:lesson:{n}:{i}") for i in (1, 2, 3)]]
    # 21:00 UTC is midnight for the owner: the next lesson
    late = await _shown(learn.LESSON, now=NOW.replace(hour=20, minute=59))
    assert late.text == asked.text
    after = await _shown(learn.LESSON, now=NOW.replace(hour=21))
    assert after.text.startswith(f"🎓 Lesson {n % 30 + 1} of 30 · ")

    for k, x in enumerate(LESSONS, start=1):
        at = [a.right for a in x.answers].index(True) + 1
        for i, a in enumerate(x.answers, start=1):
            told = await _shown(learn.LESSON, f"{k}:{i}")
            assert told.text.startswith(f"🎓 Lesson {k} of 30 · {x.topic}: {x.title}\n")
            assert len(told.text) <= 1200 and a.says in told.text
            assert told.buttons[0][i - 1] == (f"· {i} ·", f"m:lesson:{k}:{i}")
            if i == at:
                assert f"✅ Right ({i})." in told.text and "❌" not in told.text
            else:
                assert f"❌ Not this one ({i})." in told.text
                assert f"The right answer is {at}: " in told.text
    for wrong in ("0:1", "31:1", "12:4", "12", "x:1", "²:1", "12:1:1", "-1:2"):  # not ours
        assert (await _shown(learn.LESSON, wrong)).text == asked.text


def test_their_buttons_fit_and_a_fixed_text_has_no_refresh() -> None:
    assert menu.under("explain", "spread") == menu.under("lesson") == [[("☰ Menu", "m:menu")]]
    longest = max((f"m:explain:{w.key}" for w in glossary.WORDS), key=len)
    assert len(longest.encode()) <= DATA_LIMIT
    for key in ("explain", "lesson"):
        screen = screens.SCREENS[key]
        assert not screen.reads_db and screen.takes_words and screen.group == "Learn"
