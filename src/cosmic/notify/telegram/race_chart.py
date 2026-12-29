"""The robots' race as a picture (S151f, ADR-061): one line a robot, its money's change since its
start in %, the days along the bottom.

Drawn with the standard library alone (production holds no image library, and four lines need
none), by the bot when it sends the message: the worker, where the robots decide, stores only the
numbers (``reporting.race.chart``). The words are the photo's caption; the picture itself holds
numbers, "day" and the robots' letters, each beside its own line's end and colour."""

from __future__ import annotations

import math
import struct
import zlib
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Any

Point = tuple[float, float]
Colour = tuple[int, int, int]

WIDTH, HEIGHT = 1080, 720
TOP, BOTTOM = 40, 630  # of the plot; its sides leave room for the words beside it (``sides``)
MARGIN = 20.0  # no word closer to the picture's edge than this
INK: Colour = (25, 25, 25)
SOFT: Colour = (102, 102, 102)
GRID: Colour = (228, 228, 228)
ZERO: Colour = (160, 160, 160)
WHITE: Colour = (255, 255, 255)
# a robot keeps its colour whichever is ahead; the order is told apart by the colour-blind too
COLOURS: dict[str, Colour] = {
    "A": (0x25, 0x7D, 0xE0),
    "B": (0xF4, 0x72, 0x30),
    "C": (0x00, 0xB8, 0x94),
    "D": (0xF2, 0xA6, 0x00),
}
LABEL, TICK = 28.0, 23.0  # the height of a digit, in pixels
APART = 44.0  # two names never closer than this

# The few characters it writes, each as its strokes on a grid 4 wide and 6 high (0,0: top left).
GLYPHS: dict[str, tuple[str, ...]] = {
    "0": ("10 30 41 45 36 16 05 01 10",),
    "1": ("11 20 26", "16 36"),
    "2": ("01 10 30 41 42 06 46",),
    "3": ("01 10 30 41 42 33 13", "33 44 45 36 16 05"),
    "4": ("30 04 44", "32 36"),
    "5": ("40 00 03 12 32 43 45 36 16 05",),
    "6": ("41 30 10 01 05 16 36 45 43 32 12 03",),
    "7": ("00 40 16",),
    "8": ("10 30 41 42 33 13 02 01 10", "13 04 05 16 36 45 44 33"),
    "9": ("05 16 36 45 41 30 10 01 03 14 34 43",),
    "+": ("03 43", "21 25"),
    "-": ("03 43",),
    ".": ("16 16",),
    "%": ("40 06", "10 21 12 01 10", "34 45 36 25 34"),
    "A": ("06 20 46", "14 34"),
    "B": ("06 00 30 41 42 33 03", "33 44 45 36 06"),
    "C": ("41 30 10 01 05 16 36 45",),
    "D": ("00 20 42 44 26 06 00",),
    "a": ("12 32 43 46", "44 14 05 16 36 45"),
    "d": ("40 46", "43 32 12 03 05 16 36 45"),
    "y": ("02 25", "42 18"),
    " ": (),
}


class Canvas:
    """A white picture to draw smooth lines on."""

    def __init__(self) -> None:
        self.px = bytearray(b"\xff" * (WIDTH * HEIGHT * 3))

    def line(self, points: Sequence[Point], width: float, colour: Colour) -> None:
        """A line through these points with round ends, its edges smoothed (one point twice: a
        dot). In short pieces, so only the pixels near it are looked at; where pieces meet, a
        pixel is coloured once."""
        covers: dict[int, float] = {}
        for (x0, y0), (x1, y1) in pairwise(points):
            pieces = max(1, math.ceil(math.hypot(x1 - x0, y1 - y0) / 24))
            stops = [
                (x0 + (x1 - x0) * i / pieces, y0 + (y1 - y0) * i / pieces)
                for i in range(pieces + 1)
            ]
            for start, end in pairwise(stops):
                self._piece(start, end, width / 2, covers)
        for at, cover in covers.items():
            self._mix(at * 3, cover, colour)

    def _piece(self, start: Point, end: Point, half: float, covers: dict[int, float]) -> None:
        """How much of each pixel near this piece it covers, 0 to 1."""
        (x0, y0), (x1, y1) = start, end
        dx, dy = x1 - x0, y1 - y0
        square = dx * dx + dy * dy
        reach = half + 1
        columns = range(
            max(0, math.floor(min(x0, x1) - reach)), min(WIDTH, math.ceil(max(x0, x1) + reach) + 1)
        )
        for y in range(
            max(0, math.floor(min(y0, y1) - reach)), min(HEIGHT, math.ceil(max(y0, y1) + reach) + 1)
        ):
            for x in columns:
                along = ((x - x0) * dx + (y - y0) * dy) / square if square else 0.0
                along = min(1.0, max(0.0, along))
                cover = half + 0.5 - math.hypot(x - x0 - along * dx, y - y0 - along * dy)
                if cover > covers.get(y * WIDTH + x, 0.0):
                    covers[y * WIDTH + x] = min(1.0, cover)

    def _mix(self, at: int, cover: float, colour: Colour) -> None:
        for i, new in enumerate(colour):
            old = self.px[at + i]
            self.px[at + i] = round(old + (new - old) * cover)

    def dot(self, at: Point, radius: float, colour: Colour) -> None:
        self.line([at, at], radius * 2, colour)

    def text(self, words: str, x: float, y: float, height: float, colour: Colour) -> None:
        """Written from ``x`` on, its middle at ``y``."""
        unit = height / 6
        for c in words:
            for stroke in GLYPHS[c]:
                self.line(
                    [(x + int(p[0]) * unit, y + (int(p[1]) - 3) * unit) for p in stroke.split(" ")],
                    height / 8,
                    colour,
                )
            x += _advance(c) * unit

    def png(self) -> bytes:
        """As a PNG file: 8-bit RGB, no filter."""
        row = WIDTH * 3
        raw = b"".join(b"\0" + self.px[i : i + row] for i in range(0, len(self.px), row))
        head = struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 2, 0, 0, 0)
        return b"\x89PNG\r\n\x1a\n" + b"".join(
            struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
            for kind, body in ((b"IHDR", head), (b"IDAT", zlib.compress(raw, 6)), (b"IEND", b""))
        )


def _advance(c: str) -> float:
    return 3.0 if c in ". " else 5.6


def wide(words: str, height: float) -> float:
    return sum(map(_advance, words)) * height / 6


def steps(low: float, high: float, most: int) -> tuple[float, int]:
    """The distance between two marks (1, 2 or 5, times a power of ten) so that at most ``most``
    fit between these two, and how many decimals it needs."""
    span = high - low
    for power in range(-2, 9):
        for first in (1, 2, 5):
            step = first * 10.0**power
            if span <= step * most:
                return step, max(0, -power)
    return span, 0


def spread(wanted: list[float], top: float, bottom: float) -> list[float]:
    """Where the names stand: each at its line's end, moved only as far as keeps them apart, in
    the same order from the top."""
    order = sorted(range(len(wanted)), key=lambda i: wanted[i])
    out = [0.0] * len(wanted)
    last = top - APART
    for i in order:
        last = out[i] = max(wanted[i], last + APART)
    last = bottom + APART
    for i in reversed(order):
        last = out[i] = min(out[i], last - APART)
    return out


def sides(marks: Iterable[str], names: Iterable[str]) -> tuple[float, float]:
    """Where the plot begins and ends: its marks' words fit left of it, the names right of it."""
    return (
        MARGIN + max(wide(m, TICK) for m in marks) + 16,
        WIDTH - MARGIN - max(wide(n, LABEL) for n in names) - 42,
    )


def _day_marks(began: datetime, now: datetime) -> Iterable[tuple[int, datetime]]:
    """Day 1 where the race began, then each day at 00:00 UTC, as the daily message counts."""
    first = began.replace(hour=0, minute=0, second=0, microsecond=0)
    days = (now.date() - began.date()).days
    step = next(n for n in (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000) if days <= n * 7 or n == 1000)
    for n in range(0, days + 1, step):
        yield n + 1, max(began, first + timedelta(days=n))


def png(chart: dict[str, Any]) -> bytes:
    """The picture of what ``reporting.race.chart`` stored."""
    began, now = (datetime.fromisoformat(chart[k]) for k in ("began", "now"))
    whole = max((now - began).total_seconds() / 60, 1.0)
    lines = {
        str(s["robot"]): [(float(at), float(pct)) for at, pct in s["points"]]
        for s in chart["series"]
    }
    values = [pct for points in lines.values() for _, pct in points] + [0.0]
    low, high = min(values), max(values)
    low, high = min(low, high - 0.5), max(high, low + 0.5)  # a quiet start is not blown up
    step, places = steps(low, high, 6)
    low, high = math.floor(low / step) * step, math.ceil(high / step) * step
    marks = [low + i * step for i in range(round((high - low) / step) + 1)]
    said = ["0%" if abs(m) < step / 2 else f"{m:+.{places}f}%" for m in marks]
    names = {robot: f"{robot} {points[-1][1]:+.1f}%" for robot, points in lines.items()}
    left, right = sides(said, names.values())

    def across(minute: float) -> float:
        return left + (right - left) * min(max(minute / whole, 0.0), 1.0)

    def down(pct: float) -> float:
        return BOTTOM - (BOTTOM - TOP) * (pct - low) / (high - low)

    c = Canvas()
    for mark, words in zip(marks, said, strict=True):
        y = down(mark)
        c.line([(left, y), (right, y)], 2, ZERO if words == "0%" else GRID)
        c.text(words, left - 16 - wide(words, TICK), y, TICK, SOFT)
    free = 0.0
    for n, day in _day_marks(began, now):
        x = across((day - began).total_seconds() / 60)
        words = f"day {n}" if n == 1 else str(n)
        c.line([(x, BOTTOM), (x, BOTTOM + 10)], 2, ZERO)
        if x >= free:  # day 2 may begin just after the start
            c.text(words, x if n == 1 else x - wide(words, TICK) / 2, BOTTOM + 38, TICK, SOFT)
            free = x + wide(words, TICK) + 30
    for robot, points in lines.items():
        shown = [(across(at), down(pct)) for at, pct in points]
        c.line(shown if len(shown) > 1 else shown * 2, 5, COLOURS[robot])
    ends = {robot: (across(points[-1][0]), down(points[-1][1])) for robot, points in lines.items()}
    stands = spread([y for _, y in ends.values()], TOP, BOTTOM)
    for (robot, (x, y)), at in zip(ends.items(), stands, strict=True):
        c.line([(x, y), (right + 22, at)], 2, COLOURS[robot])
        c.dot((x, y), 11, WHITE)
        c.dot((x, y), 8, COLOURS[robot])
        c.dot((right + 22, at), 8, COLOURS[robot])
        c.text(names[robot], right + 42, at, LABEL, INK)
    return c.png()
