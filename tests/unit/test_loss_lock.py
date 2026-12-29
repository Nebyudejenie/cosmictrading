"""S151f: when an account's lock after losing trades in a row began, and its own name, so that the
owner reads the right time and is told once for each lock (``gold/loss_lock.began``)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from cosmic.gold.loss_lock import Locked, began

START = datetime(2026, 12, 20, tzinfo=UTC)
RUN = [(uuid.UUID(int=n), START + timedelta(hours=n)) for n in range(1, 61)]  # one lost an hour


def at(hours: float) -> datetime:
    return START + timedelta(hours=hours)


# the policies are given as (version, its hour, its limit), the newest first
Limits = list[tuple[int, float, int | None]]


@pytest.mark.parametrize(
    ("lost", "limits", "expected"),
    [
        # the limit left alone: with the trade that reached it, however many are lost after it
        (10, [(1, 0, 10)], (10, 10)),
        (12, [(1, 0, 10)], (10, 10)),
        (51, [(1, 0, 50)], (50, 50)),
        # a new policy with the same limit (Robot C's START), or two, while it is locked
        (10, [(2, 11, 10), (1, 0, 10)], (10, 10)),
        (10, [(3, 14, 10), (2, 11, 10), (1, 0, 10)], (10, 10)),
        # ... and one before it: the trade that reached the limit came under the newest
        (10, [(2, 9.5, 10), (1, 0, 10)], (10, 10)),
        # nine lost under 10, then the limit lowered to 8: from that policy on
        (9, [(2, 9.5, 8), (1, 0, 10)], (9.5, "policy 2")),
        # locked at the 10th; raised to 20, two more lost, back to 10: another lock
        (12, [(3, 12.5, 10), (2, 10.5, 20), (1, 0, 10)], (12.5, "policy 3")),
        # locked at the 12th under 12; lowered to 10 while it is locked: the same lock
        (12, [(3, 12.5, 10), (2, 10.5, 12), (1, 0, 10)], (12, 12)),
        # sixty lost under 100, then 10
        (60, [(2, 60.5, 10), (1, 0, 100)], (60.5, "policy 2")),
        # the policy before knew no such limit
        (10, [(2, 10.5, 10), (1, 0, None)], (10.5, "policy 2")),
    ],
)
def test_when_a_lock_began(lost: int, limits: Limits, expected: tuple[float, int | str]) -> None:
    found = began(RUN[:lost], [(version, at(hour), limit) for version, hour, limit in limits])
    hour, name = expected
    assert found == (at(hour), str(uuid.UUID(int=name)) if isinstance(name, int) else name)


def test_no_lock_is_dated_without_the_trades_that_made_it() -> None:
    assert began(RUN[:9], [(1, at(0), 10)]) is None and began([], [(1, at(0), 1)]) is None


def test_its_words_say_it_may_still_end_while_a_trade_is_open() -> None:
    lock = Locked(10, 10, datetime(2026, 12, 23, 15, 37, tzinfo=UTC), "x")
    said = (
        "its account is locked since 23 Dec 15:37 UTC: 10 losing trades in a row (your limit is "
        "10); it opens nothing more on this demo"
    )
    assert lock.words == said and lock.state == "locked after 10 losses in a row"
    assert Locked(10, 10, lock.since, "x", holding=True).words == (
        said + " unless its open trade wins"
    )
