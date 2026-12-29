"""S141e2, Telegram's patient retries (the owner's decision of 2026-12-23): a message that cannot
be sent is tried six times over about 12 minutes before it fails, so a short internet drop
delays it instead of losing it; and only repeated failures (two messages failed, none sent since)
raise the CRITICAL alarm and tell the outside watchdog "failed". One sent message ends it.

On 2026-12-23 at 06:29 UTC a home internet drop of a few minutes made two messages fail after
25 seconds of tries; the CRITICAL alarm and the watchdog's "failed" then stayed for an hour
while 25 later messages went out."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any, cast

import pytest
from sqlalchemy import select, update

from cosmic.audit.service import Actor
from cosmic.core.clock import FrozenClock
from cosmic.core.config import Settings
from cosmic.core.ids import uuid7
from cosmic.db.engine import Database
from cosmic.db.schema import incidents, notifications, users
from cosmic.notify import watchdog as adapter
from cosmic.notify.outbox import notify_owners
from cosmic.notify.telegram import race_chart, runner
from cosmic.notify.telegram.handlers import TelegramHandlers
from cosmic.ops import heartbeat, long_run, watchdog
from cosmic.reporting import daily, race
from tests.helpers import make_user

ADDRESS = "https://hc-ping.com/0f4d3c4a-8a5e-4a51-9a8e-1b2c3d4e5f60"


class Bot:
    """Telegram, as the outbox sees it: up or down."""

    def __init__(self) -> None:
        self.down = False
        self.takes_pictures = True
        self.sent: list[str] = []
        self.photos: list[tuple[bytes, str]] = []
        self.timeouts: list[int | None] = []

    async def send_message(
        self,
        chat_id: int,
        text: str,
        reply_markup: Any = None,
        request_timeout: int | None = None,
        parse_mode: str | None = None,
    ) -> None:
        self._try(request_timeout)
        self.sent.append(text if parse_mode is None else f"{parse_mode}: {text}")

    async def send_photo(
        self,
        chat_id: int,
        photo: Any,
        caption: str,
        reply_markup: Any = None,
        request_timeout: int | None = None,
    ) -> None:
        self._try(request_timeout)
        if not self.takes_pictures:
            raise TimeoutError("the upload took too long")
        self.photos.append((photo.data, caption))

    def _try(self, request_timeout: int | None) -> None:
        self.timeouts.append(request_timeout)
        if self.down:
            raise OSError("Cannot connect to host api.telegram.org:443")


@pytest.fixture
async def owner(db: Database, clock: FrozenClock) -> Any:
    found = await make_user(db, clock)
    async with db.transaction() as conn:
        await conn.execute(
            update(users).where(users.c.id == found.user_id).values(telegram_user_id=4242)
        )
    return found


async def _message(db: Database, clock: FrozenClock, user_id: Any, code: str) -> uuid.UUID:
    row_id = uuid7()
    async with db.transaction() as conn:
        await conn.execute(
            notifications.insert().values(
                id=row_id,
                user_id=user_id,
                channel="TELEGRAM",
                kind="proposal_expired",
                payload={"trade_code": code},
                status="PENDING",
                created_at=clock.now(),
            )
        )
    return row_id


async def _state(db: Database, row_id: uuid.UUID) -> tuple[str, int]:
    async with db.connect() as conn:
        row = (
            await conn.execute(
                select(notifications.c.status, notifications.c.attempts).where(
                    notifications.c.id == row_id
                )
            )
        ).one()
    return row.status, row.attempts


async def _deliver(bot: Bot, db: Database, clock: FrozenClock) -> int:
    return await runner.deliver_outbox(
        cast(Any, bot), db, cast(TelegramHandlers, None), now=clock.now()
    )


async def _bot_beats(db: Database, clock: FrozenClock) -> None:
    async with db.transaction() as conn:
        await heartbeat.beat(
            conn, worker_id="bot-1", process="bot", started_at=clock.now(), now=clock.now(), info={}
        )


async def _alarm(db: Database) -> Any:
    async with db.connect() as conn:
        return (
            await conn.execute(
                select(incidents.c.severity, incidents.c.status).where(
                    incidents.c.dedup_key == long_run.TELEGRAM
                )
            )
        ).first()


def test_the_tries_are_spread_over_about_twelve_minutes() -> None:
    gaps = [g.total_seconds() for g in runner.RETRY_GAPS]
    assert gaps == [30, 60, 120, 240, 300] and runner.TRIES == 6
    assert sum(gaps) == 750 and timedelta(seconds=750) < watchdog.STUCK


async def test_a_message_that_fails_once_is_sent_on_its_next_try_and_no_alarm(
    settings: Settings, db: Database, clock: FrozenClock, owner: Any
) -> None:
    bot = Bot()
    row = await _message(db, clock, owner.user_id, "T-1")
    bot.down = True
    assert await _deliver(bot, db, clock) == 0
    assert await _state(db, row) == ("PENDING", 1)
    bot.down = False
    clock.advance(seconds=29)
    assert await _deliver(bot, db, clock) == 0  # not yet: its next try is 30 s later
    clock.advance(seconds=1)
    assert await _deliver(bot, db, clock) == 1
    assert await _state(db, row) == ("SENT", 2)
    assert bot.sent == ["Proposal T-1 expired without a decision."]
    await _bot_beats(db, clock)
    async with db.transaction() as conn:
        assert await watchdog.not_well(conn, clock.now()) == []
        await long_run.check(conn, settings, clock.now())
    assert await _alarm(db) is None


async def test_the_robots_race_goes_out_as_a_table_and_its_picture_with_the_same_tries(
    db: Database, clock: FrozenClock, owner: Any
) -> None:
    """S151f: the picture is drawn at each try; one that cannot be drawn sends its words alone."""
    bot, now = Bot(), clock.now()
    began = now - timedelta(days=6)
    said = race.message([race.Racer("C", began, None, None)], now)
    numbers = {
        "began": began.isoformat(),
        "now": now.isoformat(),
        "series": [{"robot": "C", "points": [[0, "0"], [8640, "1.21"]]}],
    }
    messages = (
        (race.KIND, said),
        (race.CHART_KIND, {"text": "the week", "chart": numbers}),
        (race.CHART_KIND, {"text": "another week", "chart": {}}),
    )
    async with db.transaction() as conn:
        for i, (kind, payload) in enumerate(messages):
            at = now + timedelta(milliseconds=i)
            await notify_owners(conn, kind=kind, payload=payload, now=at, dedup_key=f"race-{i}")
    clock.advance(seconds=1)
    bot.down = True
    assert await _deliver(bot, db, clock) == 0 and len(bot.timeouts) == 3
    bot.down = False
    clock.advance(seconds=30)
    assert await _deliver(bot, db, clock) == 3
    table, alone = bot.sent
    assert table.startswith("HTML: ") and "<pre>" in table and alone == "another week"
    assert bot.photos == [(race_chart.png(numbers), "the week")]
    assert set(bot.timeouts) == {runner.SEND_TIMEOUT}


async def test_a_picture_telegram_does_not_take_never_costs_its_words(
    db: Database, clock: FrozenClock, owner: Any
) -> None:
    bot, now = Bot(), clock.now()
    bot.takes_pictures = False
    numbers = {
        "began": (now - timedelta(days=6)).isoformat(),
        "now": now.isoformat(),
        "series": [{"robot": "C", "points": [[0, "0"], [8640, "1.21"]]}],
    }
    async with db.transaction() as conn:
        payload = {"text": "the week", "chart": numbers}
        await notify_owners(conn, kind=race.CHART_KIND, payload=payload, now=now, dedup_key="race")
    assert await _deliver(bot, db, clock) == 0
    for gap in runner.RETRY_GAPS:
        assert bot.sent == []  # the picture is tried first, each time
        clock.advance(seconds=gap.total_seconds())
        await _deliver(bot, db, clock)
    assert bot.sent == ["the week"] and bot.photos == [] and len(bot.timeouts) == runner.TRIES


async def test_six_tries_over_twelve_minutes_before_a_message_fails(
    db: Database, clock: FrozenClock, owner: Any
) -> None:
    bot = Bot()
    bot.down = True
    row = await _message(db, clock, owner.user_id, "T-2")
    await _deliver(bot, db, clock)  # the first try
    for tries, gap in enumerate(runner.RETRY_GAPS, start=1):
        clock.advance(seconds=gap.total_seconds() - 1)
        await _deliver(bot, db, clock)
        assert await _state(db, row) == ("PENDING", tries)  # waits for its gap
        clock.advance(seconds=1)
        await _deliver(bot, db, clock)
    assert await _state(db, row) == ("FAILED", 6)


async def _two_fail(bot: Bot, db: Database, clock: FrozenClock, user_id: Any) -> None:
    bot.down = True
    await _message(db, clock, user_id, "T-3")
    await _message(db, clock, user_id, "T-4")
    await _deliver(bot, db, clock)
    for gap in runner.RETRY_GAPS:
        clock.advance(seconds=gap.total_seconds())
        await _deliver(bot, db, clock)


async def test_repeated_failures_alarm_and_one_sent_message_ends_it(
    settings: Settings,
    db: Database,
    clock: FrozenClock,
    owner: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pinged: list[str | None] = []

    async def ping(url: str, *, failure: str | None = None, client: Any = None) -> str | None:
        pinged.append(failure)
        return None

    monkeypatch.setattr(adapter, "ping", ping)
    async with db.transaction() as conn:
        await watchdog.set_address(
            conn,
            settings,
            ADDRESS,
            actor=Actor.user(owner.user_id),
            user_id=owner.user_id,
            now=clock.now(),
        )
    bot = Bot()
    await _two_fail(bot, db, clock, owner.user_id)
    await _bot_beats(db, clock)
    reason = "2 Telegram messages failed after all their tries, none sent since"
    async with db.transaction() as conn:
        assert await watchdog.not_well(conn, clock.now()) == [reason]
        await long_run.check(conn, settings, clock.now())
    assert tuple(await _alarm(db)) == ("CRITICAL", "OPEN")
    assert await watchdog.tick(db, settings, clock.now()) == f"failed: {reason}"
    # Telegram is back: the next message goes out, and the alarm ends.
    bot.down = False
    clock.advance(minutes=1)
    await _message(db, clock, owner.user_id, "T-5")
    assert await _deliver(bot, db, clock) >= 1
    await _bot_beats(db, clock)
    async with db.transaction() as conn:
        assert await watchdog.not_well(conn, clock.now()) == []
        await long_run.check(conn, settings, clock.now())
    assert tuple(await _alarm(db)) == ("CRITICAL", "RESOLVED")
    assert await watchdog.tick(db, settings, clock.now()) == "alive"
    assert pinged == [reason, None]


async def test_one_failed_message_alone_is_no_alarm(
    settings: Settings, db: Database, clock: FrozenClock, owner: Any
) -> None:
    bot = Bot()
    bot.down = True
    row = await _message(db, clock, owner.user_id, "T-6")
    await _deliver(bot, db, clock)
    for gap in runner.RETRY_GAPS:
        clock.advance(seconds=gap.total_seconds())
        await _deliver(bot, db, clock)
    assert await _state(db, row) == ("FAILED", 6)
    await _bot_beats(db, clock)
    async with db.transaction() as conn:
        assert await watchdog.not_well(conn, clock.now()) == []
        await long_run.check(conn, settings, clock.now())
    assert await _alarm(db) is None


async def test_a_failure_before_the_last_sent_message_is_not_counted(
    db: Database, clock: FrozenClock, owner: Any
) -> None:
    """Two failures, then one message sent, then one more failure: Telegram works; no alarm."""
    bot = Bot()
    await _two_fail(bot, db, clock, owner.user_id)
    bot.down = False
    clock.advance(minutes=1)
    await _message(db, clock, owner.user_id, "T-7")
    await _deliver(bot, db, clock)
    clock.advance(minutes=1)
    bot.down = True
    row = await _message(db, clock, owner.user_id, "T-8")
    await _deliver(bot, db, clock)
    for gap in runner.RETRY_GAPS:
        clock.advance(seconds=gap.total_seconds())
        await _deliver(bot, db, clock)
    assert await _state(db, row) == ("FAILED", 6)
    await _bot_beats(db, clock)
    async with db.transaction() as conn:
        assert await watchdog.not_well(conn, clock.now()) == []


async def test_the_alarm_stays_while_no_message_gets_through_however_long(
    db: Database, clock: FrozenClock, owner: Any
) -> None:
    """The review: an hour's limit cleared the alarm while Telegram was still down (and the
    watchdog said "alive"), then raised it again with the next failures."""
    bot = Bot()
    await _two_fail(bot, db, clock, owner.user_id)
    clock.advance(hours=3)
    await _bot_beats(db, clock)
    async with db.transaction() as conn:
        assert await watchdog.not_well(conn, clock.now()) == [
            "2 Telegram messages failed after all their tries, none sent since"
        ]
    assert set(bot.timeouts) == {runner.SEND_TIMEOUT}  # each send waits 15 s at most


async def test_a_batch_that_runs_long_leaves_the_rest_untried(
    db: Database, clock: FrozenClock, owner: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slow Telegram never keeps the bot from its heartbeat: the batch stops, untried."""
    monkeypatch.setattr(runner, "BATCH_SECONDS", -1.0)
    row = await _message(db, clock, owner.user_id, "T-9")
    assert await _deliver(Bot(), db, clock) == 0
    assert await _state(db, row) == ("PENDING", 0)


async def _report(db: Database, clock: FrozenClock) -> list[uuid.UUID]:
    """The day's report as its job writes it: two messages, one transaction."""
    now = clock.now()
    async with db.transaction() as conn:
        for part in (1, 2):
            await notify_owners(
                conn,
                kind=daily.KIND,
                payload=daily.report_payload(f"part {part}", part),
                now=now,
                dedup_key=daily.dedup_key(now, part),
            )
    async with db.connect() as conn:
        return list(
            await conn.scalars(
                select(notifications.c.id)
                .where(
                    notifications.c.kind == daily.KIND,
                    notifications.c.channel == "TELEGRAM",
                    notifications.c.created_at == now,
                )
                .order_by(notifications.c.id)
            )
        )


async def test_a_reports_second_message_is_never_tried_before_its_first(
    db: Database, clock: FrozenClock, owner: Any
) -> None:
    bot = Bot()
    first, second = await _report(db, clock)
    assert await _deliver(bot, db, clock) == 1
    assert await _state(db, second) == ("PENDING", 0) and bot.sent == ["part 1"]
    clock.advance(seconds=5)
    assert await _deliver(bot, db, clock) == 1
    assert bot.sent == ["part 1", "part 2"]
    assert await _state(db, first) == ("SENT", 1) and await _state(db, second) == ("SENT", 1)


async def test_one_report_that_cannot_be_sent_is_one_failure_and_no_alarm(
    settings: Settings, db: Database, clock: FrozenClock, owner: Any
) -> None:
    """Its two messages are retried in step: none waits past the watchdog's 15 minutes, and both
    lost are one lost report (the owner's decision of 2026-12-23: one alone is no alarm). A
    second lost message is one. Other messages are never held by the report."""
    bot = Bot()
    bot.down = True
    parts = await _report(db, clock)
    for _ in range(14 * 12):  # every 5 s for 14 minutes, as the bot does
        await _deliver(bot, db, clock)
        clock.advance(seconds=5)
        async with db.connect() as conn:
            waited = [x for x in await watchdog.not_well(conn, clock.now()) if "silent" not in x]
        assert waited == []
    assert [await _state(db, p) for p in parts] == [("FAILED", 6), ("FAILED", 6)]
    clock.advance(minutes=10)
    await _bot_beats(db, clock)
    async with db.transaction() as conn:
        assert await watchdog.not_well(conn, clock.now()) == []
        await long_run.check(conn, settings, clock.now())
    assert await _alarm(db) is None
    other = await _message(db, clock, owner.user_id, "T-10")
    for gap in (timedelta(0), *runner.RETRY_GAPS):
        clock.advance(seconds=gap.total_seconds())
        await _deliver(bot, db, clock)
    assert await _state(db, other) == ("FAILED", 6)
    await _bot_beats(db, clock)
    async with db.connect() as conn:
        assert await watchdog.not_well(conn, clock.now()) == [
            "2 Telegram messages failed after all their tries, none sent since"
        ]


async def test_an_untried_report_never_holds_another_message(
    db: Database, clock: FrozenClock, owner: Any
) -> None:
    await _report(db, clock)
    await _message(db, clock, owner.user_id, "T-11")
    bot = Bot()
    assert await _deliver(bot, db, clock) == 2
    assert bot.sent == ["part 1", "Proposal T-11 expired without a decision."]
