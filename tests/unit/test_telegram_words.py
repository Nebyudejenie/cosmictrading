"""T2: a robot's recorded reasons in plain words, for the owner's phone: what each one the code can
write is said as, with no tag, rule version, internal order code or UTC time left in it."""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from cosmic.gold import controls, hfm_demo, trend_cd, trend_cd_step, trend_test
from cosmic.notify.telegram.robots import CHECKS, MORE_CHECKS
from cosmic.notify.telegram.screens import words
from cosmic.notify.telegram.screens.words import WIDTH, cleaned, plain, refused
from cosmic.trading import news

AT = datetime(2026, 12, 28, 14, 30, tzinfo=UTC)  # a Monday, 17:30 of the owner's time
TAGS = ("WAIT", "NO TRADE", "REJECTED", "ASK", "SIZE", "SHADOW", "NOTE")
TOO_SLOW = "the line to its terminal was too slow: an order must leave within 1 second"

# What the robots write, as recorded (production's own lines among them) -> what the bot says
SAID = {
    # Robots A, C and D: what they wait for
    "WAIT — the 4-hour trend is DOWN: BUY only when it is UP": (
        "the 4-hour trend is down: it buys only when that is up and sells only when it is down"
    ),
    "WAIT — the 4-hour trend is UP and the 1-hour FLAT: BUY only when both are UP": (
        "the 4-hour trend is up and the 1-hour flat: it traded only when both were up or both down"
    ),
    "WAIT — the 15-minute momentum has not just turned up (RSI through 50)": (
        "the big trend is up: it waits for the 15-minute price to turn up with it"
    ),
    "WAIT — the 15-minute close is not below its 21-candle average": (
        "the big trend is down and the 15-minute price turned with it, but it is not below its "
        "average yet"
    ),
    "WAIT — no new 15-minute candle lately (the market may be closed)": (
        "no new candle: gold is closed, or its prices have stopped"
    ),
    "WAIT — too few 1-hour or 4-hour candles for a trend yet": (
        "too few candles yet to judge the trend"
    ),
    "WAIT — Robot C holds one trade at a time, and one is open": (
        "it has a trade open, and it holds one at a time"
    ),
    "WAIT — this candle closed before its START: it decides from the next one": (
        "it had just started: it decides from the next candle"
    ),
    "WAIT — The broker's spread (0.35) is more than 5 % of the stop distance (5.60): the cost "
    "would eat the trade": "the broker's price gap (spread) was too wide: the cost would eat the "
    "trade",
    # Robot B
    "WAIT — no 1-minute setup on this candle: the 5- and 15-minute trends must agree and the "
    "1-minute momentum turn with them": (
        "no setup: its 15- and 5-minute trends and the 1-minute turn do not agree"
    ),
    "WAIT — 3 trade(s) open: the most at once is 3": "it has 3 trades open, the most it may hold",
    "WAIT — a SELL is open: it holds one direction at a time": (
        "a SELL is open, and it holds one direction at a time"
    ),
    "NO TRADE — no reliable estimate: no new 1-minute candle lately (the market may be closed)": (
        "no new price: gold is closed, or its prices have stopped"
    ),
    "NO TRADE — no reliable estimate: 12 of 120 1-minute candles stored so far": (
        "too few candles yet to judge the trend"
    ),
    "NO TRADE — no reliable estimate: the 1-minute candles do not move: no volatility to "
    "measure": "the price does not move, so there is nothing to judge",
    "NO TRADE — an order could not leave for the broker within one second of its prediction now: "
    "terminal 1 answered 1.4 s ago": TOO_SLOW,
    # What stops any of them
    "WAIT — stopped for today: today's net realized result -101.20 reached the daily loss limit "
    "of 100.00; it starts again by itself at 00:00 UTC": (
        "stopped for today: it lost 101.20 USD (its daily limit is 100.00); it starts again by "
        "itself at 03:00"
    ),
    "WAIT — stopped for today: today's loss 612.40 reached its daily limit of 600.00 (6 % of its "
    "balance at 00:00 UTC); it starts again by itself at 00:00 UTC": (
        "stopped for today: it lost 612.40 USD (its daily limit is 600.00); it starts again by "
        "itself at 03:00"
    ),
    "WAIT — a full loss on this trade (199.80) would take today past its daily limit of 600.00 "
    "(6 % of its balance at 00:00 UTC; lost so far 405.10)": (
        "one more full loss (199.80 USD) would pass today's limit: it waits until 03:00"
    ),
    "WAIT — the account is locked: 10 losing trades in a row (your limit is 10); it opens nothing "
    "more on this demo": "locked after 10 losses in a row: it opens nothing more on this demo",
    "WAIT — paused: paused by the owner": "paused by you",
    "WAIT — paused: Exness does not hold its stop; it trades again only when you resume it": (
        "paused: Exness does not hold its stop"
    ),
    "WAIT — its balance is not known now (a price or a booking is missing)": (
        "its money is not known this moment (a price or a booking is missing)"
    ),
}


@pytest.mark.parametrize(("reason", "said"), SAID.items(), ids=range(len(SAID)))
def test_a_reason_is_said_in_one_plain_sentence(reason: str, said: str) -> None:
    assert plain(reason, AT) == said
    if "paused: " in reason:  # its first words, whatever comes before them in another reason
        return
    for before in ("LEARNING ", "PRACTICE ", "Robot C (trend-cd-2pct-1): "):
        assert plain(before + reason.split(" — ", 1)[1], AT) == said, before


def test_a_news_window_names_the_release_and_ends_on_the_owner_s_clock() -> None:
    release = news.RELEASES[0]
    at = release.start.astimezone(UTC)
    told = plain(f"WAIT — news window: {release.words}", at)
    ends = f"{release.end.astimezone(words.OWNER_ZONE):%H:%M}"
    assert told == f"news window ({release.what}): no new trade until {ends}"
    # recorded a moment past its end: no wrong time
    assert plain(f"WAIT — news window: {release.words}", release.end) == (
        "news window: no new trade in it"
    )


def _written(module: object) -> Iterator[tuple[int, str]]:
    """Every tagged reason in a module's code, its numbers filled in, with its line."""
    tree = ast.parse(Path(str(module.__file__)).read_text())  # type: ignore[attr-defined]
    inner = {
        id(part)
        for node in ast.walk(tree)
        if isinstance(node, ast.JoinedStr)
        for part in ast.walk(node)
        if part is not node
    }
    for node in ast.walk(tree):
        if id(node) in inner:
            continue
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
        elif isinstance(node, ast.JoinedStr):
            text = "".join(
                str(p.value) if isinstance(p, ast.Constant) else "7" for p in node.values
            )
        else:
            continue
        if text.startswith(tuple(f"{t} — " for t in TAGS)) and len(text) > max(map(len, TAGS)) + 3:
            yield node.lineno, text


def test_every_reason_in_the_robots_code_is_said_without_a_tag_a_version_or_utc() -> None:
    found = 0
    for module in (trend_test, trend_cd_step, trend_cd, hfm_demo, controls, news):
        for line, reason in _written(module):
            found += 1
            told = plain(reason, AT)
            where = f"{module.__name__}:{line}: {reason!r} -> {told!r}"
            assert told and len(told) <= WIDTH and "UTC" not in told, where
            assert not told.startswith(TAGS) and not re.search(r"-\d+\)|\bR\d\d\b|ct-", told), where
    assert found > 40  # the code was read, not passed over


def test_a_reason_not_known_here_is_shown_as_recorded_never_hidden() -> None:
    recorded = (
        "WAIT — something new (rule trend-buy-2) at 14:05 UTC with ct-T-20261228-AB12-E here."
    )
    assert words.known(recorded, AT) is None
    assert plain(recorded, AT) == "something new (rule trend-buy-2) at 17:05 with here"
    assert cleaned("SIZE — 3 oz (gold-m1-7)", AT) == "3 oz"
    assert cleaned("Robot A (trend-buy-2 and governor-3): LEARNING SELL", AT) == "LEARNING SELL"
    assert len(cleaned("WAIT — " + "word " * 100, AT)) <= WIDTH


@pytest.mark.parametrize(
    ("text", "at", "said"),
    [
        ("since 15:37 UTC", AT, "since 18:37"),
        ("since 23 Dec 15:37 UTC", AT, "since 23 Dec 18:37"),
        ("at 21:30:15 UTC", AT, "at 00:30"),
        ("since 23 Dec 22:10 UTC", AT, "since 24 Dec 01:10"),  # the owner's next day
        ("since 31 Dec 23:00 UTC", datetime(2027, 1, 2, tzinfo=UTC), "since 01 Jan 02:00"),
        ("since 40 Xyz 23:00 UTC", AT, "since 40 Xyz 23:00 UTC"),  # no date: as it was
        ("nothing to change", AT, "nothing to change"),
        (
            "London + New York (12–16 UTC); RSI 51",
            AT,
            "London + New York (15–19 your time); RSI 51",
        ),
        ("Late (21–24 UTC)", AT, "Late (00–03 your time)"),
    ],
)
def test_utc_times_are_said_on_the_owner_s_clock(text: str, at: datetime, said: str) -> None:
    assert words.in_owner_time(text, at) == said


def test_why_an_entry_was_refused_or_not_filled() -> None:
    for reason, said in {
        "refused: R08: daily loss 101.20 reached limit 100.00": (
            "today's loss 101.20 USD reached the limit of 100.00"
        ),
        "Blocked: R08: 10 consecutive losing trades (limit 10)": (
            "locked after 10 losses in a row: it opens nothing more on this demo"
        ),
        "refused: R08: drawdown 31.0% reached limit 30%": "its money was 31.0 % below its best",
        "refused: R10: venues differ by 59.8 bps (limit 50)": (
            "the two prices it compares differed too much"
        ),
        "refused: R03: reconciliation is stale": "its books were being checked against the broker",
        "refused: R07: needs 4120.50 incl. estimated fees; settled cash is 64.03": (
            "it needed 4120.50 USD free"
        ),
    }.items():
        assert refused(reason, AT) == said, reason
    # a check whose finding is not known here is said by its own name, never by its number
    for n in range(1, 21):
        name = CHECKS.get(f"R{n:02d}") or MORE_CHECKS.get(f"R{n:02d}")
        told = refused(f"refused: R{n:02d}: some finding", AT)
        assert told == f"stopped by {name or 'a risk check'}" and not re.search(r"R\d\d", told)
    assert "requote" in refused("venue rejected: 10004 Requote", AT)


def test_the_decision_s_own_line_is_the_last_its_robot_wrote() -> None:
    assert words.first_cause(["NOTE — a note", "WAIT — the cause"]) == "WAIT — the cause"
    assert words.first_cause([]) == "" and words.first_cause(None) == ""
