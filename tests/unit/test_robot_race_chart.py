"""S151f: the race's weekly picture: a sound PNG drawn with the standard library, its lines where the
numbers say, its names apart; and how the bot sends it."""

from __future__ import annotations

import struct
import threading
import zlib
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any

import pytest

from cosmic.notify.telegram import race_chart, runner
from cosmic.notify.telegram.handlers import Reply
from cosmic.notify.telegram.mask import mask
from cosmic.reporting import race

BEGAN = datetime(2026, 12, 30, 8, 10, tzinfo=UTC)
NOW = datetime(2027, 1, 4, 5, 1, tzinfo=UTC)
WHOLE = int((NOW - BEGAN).total_seconds() // 60)
LINES = {
    "A": [(0, "0"), (WHOLE, "0.12")],
    "B": [(0, "0"), (3000, "2.1"), (WHOLE, "-4.04")],
    "C": [(0, "0"), (WHOLE, "1.21")],
    "D": [(300, "0"), (2000, "9.8"), (4000, "4.5"), (WHOLE, "6.42")],
}


def chart(lines: dict[str, Any], began: datetime = BEGAN, now: datetime = NOW) -> dict[str, Any]:
    return {
        "began": began.isoformat(),
        "now": now.isoformat(),
        "series": [{"robot": r, "points": [list(p) for p in ps]} for r, ps in lines.items()],
    }


def pixels(png: bytes) -> list[bytes]:
    """Its rows, after every part of the file was checked as a reader checks it."""
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    at, parts = 8, []
    while at < len(png):
        (size,) = struct.unpack(">I", png[at : at + 4])
        kind, body = png[at + 4 : at + 8], png[at + 8 : at + 8 + size]
        assert struct.unpack(">I", png[at + 8 + size : at + 12 + size]) == (
            zlib.crc32(kind + body),
        )
        parts.append((kind, body))
        at += 12 + size
    assert [k for k, _ in parts] == [b"IHDR", b"IDAT", b"IEND"]
    wide, high, *how = struct.unpack(">IIBBBBB", parts[0][1])
    assert (wide, high, how) == (race_chart.WIDTH, race_chart.HEIGHT, [8, 2, 0, 0, 0])
    raw = zlib.decompress(parts[1][1])
    row = wide * 3 + 1
    assert len(raw) == row * high and {raw[i] for i in range(0, len(raw), row)} == {0}
    return [raw[i + 1 : i + row] for i in range(0, len(raw), row)]


def where(rows: list[bytes], colour: tuple[int, int, int], x: int) -> list[int]:
    """The heights in column ``x`` that have exactly this colour."""
    return [y for y, r in enumerate(rows) if tuple(r[x * 3 : x * 3 + 3]) == colour]


def test_each_line_ends_where_its_number_says_in_its_own_colour() -> None:
    rows = pixels(race_chart.png(chart(LINES)))
    # -4.04 % to +9.8 %: marks every 5 %, from -5 to +10
    step, places = race_chart.steps(-4.04, 9.8, 6)
    assert (step, places) == (5.0, 0)
    span = race_chart.BOTTOM - race_chart.TOP
    names = ("A +0.1%", "B -4.0%", "C +1.2%", "D +6.4%")
    left, right = map(round, race_chart.sides(("-5%", "+10%"), names))
    for robot, points in LINES.items():
        at = race_chart.BOTTOM - span * (float(points[-1][1]) + 5) / 15
        seen = where(rows, race_chart.COLOURS[robot], right)
        assert seen and min(abs(y - at) for y in seen) <= 1, robot
    # A's start and C's are the same point: the later drawn shows; nothing is drawn left of it
    zero = race_chart.BOTTOM - span * 5 // 15
    assert where(rows, race_chart.COLOURS["C"], left) and not where(
        rows, race_chart.COLOURS["C"], left - 8
    )
    assert abs(where(rows, race_chart.COLOURS["C"], left)[0] - zero) <= 3
    # D joined later: no line of it before
    assert not where(rows, race_chart.COLOURS["D"], left + 10)


@pytest.mark.parametrize(
    "ends",
    [
        [0.0, 0.0, 0.0, 0.0],
        [630.0, 629.0, 628.0, 40.0],
        [40.0, 41.0, 42.0, 43.0],
        [300.0, 100.0, 310.0, 305.0],
    ],
)
def test_the_names_stand_apart_in_their_lines_order(ends: list[float]) -> None:
    at = race_chart.spread(ends, race_chart.TOP, race_chart.BOTTOM)
    order = sorted(range(4), key=lambda i: ends[i])
    gaps = [at[b] - at[a] for a, b in pairwise(order)]
    assert min(gaps) >= race_chart.APART - 1e-9
    assert min(at) >= race_chart.TOP - 1e-9 and max(at) <= race_chart.BOTTOM + 1e-9
    far = [300.0, 100.0, 500.0, 200.0]
    assert race_chart.spread(far, race_chart.TOP, race_chart.BOTTOM) == far


def test_the_marks_are_round_numbers_and_the_days_as_the_message_counts_them() -> None:
    for low, high, step in ((-0.5, 0.0, 0.1), (0, 3, 0.5), (-31, 12, 10), (-80, 4000, 1000)):
        assert race_chart.steps(low, high, 6)[0] == step
    marks = list(race_chart._day_marks(BEGAN, NOW))
    assert marks[0] == (1, BEGAN) and marks[-1] == (6, NOW.replace(hour=0, minute=0))
    long = [n for n, _ in race_chart._day_marks(BEGAN, BEGAN + timedelta(days=90))]
    assert long == [1, 21, 41, 61, 81]


def test_any_race_can_be_drawn_and_nothing_of_it_is_cut_off() -> None:
    white = b"\xff" * 3
    for lines in (
        LINES,
        {"A": [(0, "0")], "C": [(5, "0")]},  # just begun
        {"A": [(0, "0"), (WHOLE, "0")], "C": [(0, "0"), (WHOLE, "0")]},  # nothing moved
        {"C": [(0, "0"), (WHOLE, "-50.01")], "D": [(0, "0"), (WHOLE, "12345.67")]},
        {"C": [(0, "0"), (WHOLE, "-10.0")], "D": [(0, "0"), (WHOLE, "-63.0")]},
        {"C": [(0, "0"), (WHOLE, "-0.04")], "D": [(0, "0"), (WHOLE, "0.03")]},
    ):
        rows = pixels(race_chart.png(chart(lines)))
        for r in rows:  # an empty strip along each side
            assert r[:30] == white * 10 and r[-30:] == white * 10
        assert all(r == white * race_chart.WIDTH for r in (*rows[:10], *rows[-10:]))
    words = {c for d in "0123456789" for c in f"day {d}+-.%"} | set(race_chart.COLOURS)
    assert words <= set(race_chart.GLYPHS)


class _Bot:
    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def send_photo(self, chat_id: int, photo: Any, **kw: Any) -> None:
        self.sent.append(("photo", {"chat_id": chat_id, "photo": photo, **kw}))

    async def send_message(self, chat_id: int, text: str, **kw: Any) -> None:
        self.sent.append(("message", {"chat_id": chat_id, "text": text, **kw}))


async def _as_it_is(text: str) -> str:
    return text


async def test_the_bot_sends_it_as_a_photo_and_its_words_alone_when_it_cannot_be_drawn() -> None:
    bot: Any = _Bot()
    masker: Any = _as_it_is
    payload = {"text": "the week", "chart": chart(LINES)}
    photo = await runner.drawn(race.CHART_KIND, payload)
    assert photo is not None and photo == race_chart.png(payload["chart"])
    words = runner.notification_text(race.CHART_KIND, payload)
    await runner.send(bot, masker, Reply(7, words, photo=photo), request_timeout=5)
    broken = await runner.drawn(race.CHART_KIND, {"text": "the week", "chart": {"began": "x"}})
    await runner.send(bot, masker, Reply(7, words, photo=broken), request_timeout=5)
    table = race.message([race.Racer("C", BEGAN, None, None)], NOW)
    await runner.send(bot, masker, Reply(7, table["text"], table=runner.table_of(table)))
    (first, a), (second, b), (third, c) = bot.sent
    assert (first, second, third) == ("photo", "message", "message")
    assert a["caption"] == "the week" and a["photo"].data == photo and a["request_timeout"] == 5
    assert b["text"] == "the week" and "parse_mode" not in b
    assert c["parse_mode"] == "HTML" and "<pre>" in c["text"]
    assert await runner.drawn("daily_report", payload) is None


async def test_the_picture_is_drawn_beside_the_bots_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drawing takes about a second: on the loop itself, /stop and /pause would wait for it."""
    where: list[bool] = []

    def drawn_here(_numbers: object) -> bytes:
        where.append(threading.current_thread() is threading.main_thread())
        return b"png"

    monkeypatch.setattr(race_chart, "png", drawn_here)
    assert await runner.drawn(race.CHART_KIND, {"text": "x", "chart": {}}) == b"png"
    assert where == [False]


async def test_the_picture_s_words_and_the_table_are_masked_like_every_message() -> None:
    """The owner's rule: never a full account number, whichever way a message goes out."""
    bot: Any = _Bot()

    async def masker(text: str) -> str:
        return mask(text, frozenset({"518273"}))

    said = "Robot B on 518273 & 87654321\nthe end"
    await runner.send(bot, masker, Reply(7, said, photo=b"png"))  # type: ignore[arg-type]
    await runner.send(bot, masker, Reply(7, said, table=(0, 0)))  # type: ignore[arg-type]
    (_, photo), (_, table) = bot.sent
    assert photo["caption"] == "Robot B on …8273 & …4321\nthe end"
    assert table["text"] == "<pre>Robot B on …8273 &amp; …4321</pre>\nthe end"
