"""T8, the owner's choice of messages (their request of 2026-12-25), with the database: what is
switched off or comes in quiet hours is recorded SKIPPED and stays on the portal; every safety
message is sent all the same; one line counts what quiet hours held back; and no alarm takes any
of it for a stopped Telegram."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from sqlalchemy import select, text, update

from cosmic.core.clock import FrozenClock
from cosmic.core.config import Settings
from cosmic.db.engine import Database
from cosmic.db.schema import audit_events, notifications, telegram_alert_prefs, users
from cosmic.notify import categories
from cosmic.notify.alerts import Alert, notify_alert
from cosmic.notify.outbox import notify_owners
from cosmic.notify.telegram import choices, lessons, runner
from cosmic.notify.telegram.choices import Change
from cosmic.notify.telegram.handlers import TOO_MANY, Reply, TelegramHandlers, Update
from cosmic.ops import heartbeat, watchdog
from cosmic.reporting import system_health
from cosmic.worker import jobs as worker_jobs
from cosmic.worker.context import WorkerContext
from cosmic.worker.registry import Registry
from tests.helpers import TestUser, make_user, principal_for

ME = 4242
ALARM = Alert("Disk full", "CRITICAL", "a", "b", "c", "d", "e", "f")


class Phone:
    """The owner's Telegram: what arrived, with its buttons."""

    def __init__(self) -> None:
        self.got: list[str] = []
        self.buttons: list[list[str]] = []

    async def send_message(
        self, chat_id: int, text: str, reply_markup: Any = None, **_: Any
    ) -> None:
        assert chat_id == ME
        self.got.append(text)
        rows = reply_markup.inline_keyboard if reply_markup is not None else []
        self.buttons.append([b.callback_data for row in rows for b in row])


class World:
    def __init__(self, db: Database, clock: FrozenClock, owner: TestUser) -> None:
        self.db, self.clock, self.owner = db, clock, owner
        self.phone, self.quiet = Phone(), runner.Quiet()

    async def choose(self, *refs: str) -> None:
        for ref in refs:
            to = choices.asked(ref)
            assert to is not None, ref
            async with self.db.transaction() as conn:
                await choices.change(
                    conn, principal_for(self.owner, self.clock), to, self.clock.now()
                )

    async def tell(self, kind: str, words: str, **more: Any) -> None:
        async with self.db.transaction() as conn:
            await notify_owners(
                conn, kind=kind, payload={"text": words, **more}, now=self.clock.now()
            )

    async def deliver(self) -> list[str]:
        """One turn of the bot's loop; what reached the phone in it."""
        before = len(self.phone.got)
        await runner.deliver_outbox(
            cast(Any, self.phone),
            self.db,
            cast(TelegramHandlers, None),
            now=self.clock.now(),
            quiet=self.quiet,
        )
        return self.phone.got[before:]

    async def rows(self, channel: str) -> list[tuple[str, str, str | None]]:
        n = notifications.c
        async with self.db.connect() as conn:
            return [
                (r.kind, r.status, r.last_error)
                for r in await conn.execute(
                    select(n.kind, n.status, n.last_error)
                    .where(n.channel == channel)
                    .order_by(n.created_at, n.id)
                )
            ]

    def at(self, day: int, hour: int, minute: int = 0) -> None:
        """A moment of the owner's own day, December 2026 (UTC+3)."""
        self.clock.set(datetime(2026, 12, day, hour, minute, tzinfo=UTC) - timedelta(hours=3))


@pytest.fixture
async def world(db: Database, clock: FrozenClock) -> World:
    clock.set(datetime(2026, 12, 29, 9, tzinfo=UTC))
    owner = await make_user(db, clock)
    async with db.transaction() as conn:
        await conn.execute(
            update(users).where(users.c.id == owner.user_id).values(telegram_user_id=ME)
        )
    return World(db, clock, owner)


async def test_what_is_switched_off_stays_on_the_portal_and_alarms_are_sent(world: World) -> None:
    w = world
    await w.tell("robot_race", "race 1")
    assert await w.deliver() == ["race 1"]  # until the owner chooses: everything
    await w.choose("off:race", "off:trades")
    await w.tell("robot_race", "race 2")
    await w.tell("gold_sim", "won", category="trades")
    await w.tell("gold_sim", "Robot A: PAUSED")
    async with w.db.transaction() as conn:  # an alarm, of a kind that may be switched off
        await notify_alert(conn, kind="order_fill", alert=ALARM, now=w.clock.now())
    got = await w.deliver()
    assert got[0] == "Robot A: PAUSED" and got[1].startswith("CRITICAL: Disk full")
    assert len(got) == 2 and await w.deliver() == []
    assert await w.rows("TELEGRAM") == [
        ("robot_race", "SENT", None),
        ("robot_race", "SKIPPED", categories.MUTED),
        ("gold_sim", "SKIPPED", categories.MUTED),
        ("gold_sim", "SENT", None),
        ("order_fill", "SENT", None),
    ]
    assert [r[0] for r in await w.rows("PORTAL")] == [r[0] for r in await w.rows("TELEGRAM")]
    await w.choose("on:race")
    await w.tell("robot_race", "race 3")
    assert await w.deliver() == ["race 3"]


async def test_quiet_hours_hold_back_news_only_and_one_line_counts_it(world: World) -> None:
    w = world
    await w.choose("quiet:22-07")
    w.at(29, 21, 59)
    await w.tell("order_not_filled", "")
    assert len(await w.deliver()) == 1
    w.at(29, 22)
    for kind in ("trade_closed", "auto_trade", "robot_race"):
        await w.tell(kind, "x")
    for kind in sorted(categories.ALWAYS - {"approval_requested", choices.SUMMARY}):
        await w.tell(kind, f"safety {kind}")
    assert len(await w.deliver()) == len(categories.ALWAYS) - 2  # each safety message at once
    w.at(30, 3)
    await w.tell("daily_report", "part one", part=1)
    await w.tell("lesson", "a lesson", lesson=1)
    assert await w.deliver() == []
    async with w.db.connect() as conn:  # nothing waits, nothing failed: no alarm
        assert (
            await conn.scalar(
                select(notifications.c.id).where(
                    notifications.c.channel == "TELEGRAM",
                    notifications.c.status.in_(("PENDING", "FAILED")),
                )
            )
            is None
        )
    w.at(30, 6, 59)
    w.quiet = runner.Quiet()  # the bot restarted in the night
    assert await w.deliver() == []
    w.at(30, 7)
    assert await w.deliver() == []  # written now, sent on the next turn
    counted = (
        "🌙 While quiet: 5 messages (2 about trades, 1 report, 1 about the race, 1 lesson). They "
        "are on the portal, under Alerts."
    )
    assert await w.deliver() == [counted]
    w.clock.advance(minutes=5)
    w.quiet = runner.Quiet()  # and after another restart it is not said again
    assert await w.deliver() == [] and await w.deliver() == []
    w.at(30, 23)
    await w.tell("trade_closed", "y")
    assert await w.deliver() == []
    await w.choose("quiet:off")  # ended by the owner in the middle: counted at once
    assert await w.deliver() == []
    assert (await w.deliver())[0].startswith("🌙 While quiet: 1 message (1 about a trade). It is")
    assert not w.quiet.waiting  # and nothing is asked again until quiet hours hold back more
    assert choices.SUMMARY not in {r[0] for r in await w.rows("PORTAL")}


async def test_a_message_said_by_another_one_is_not_counted_as_held_back(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    await w.choose("quiet:22-07")
    w.at(29, 23)
    monkeypatch.setattr(runner, "notification_text", lambda kind, payload: "")
    await w.tell("order_fill", "")
    assert await w.deliver() == []
    assert (await w.rows("TELEGRAM"))[-1] == ("order_fill", "SKIPPED", "said by the close message")


async def test_choices_that_cannot_be_read_hold_nothing_back(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    await w.choose("off:trades")

    async def broken(conn: Any) -> Any:
        await conn.execute(text("SELECT 1/0"))

    monkeypatch.setattr(choices, "read", broken)
    await w.tell("trade_closed", "x")
    await w.tell("incident", "alarm")
    assert len(await w.deliver()) == 2


async def test_a_change_is_the_state_it_names_and_is_audited_once(world: World) -> None:
    w = world
    await w.choose("off:trades", "off:trades", "quiet:23-07", "on:race")
    me = principal_for(w.owner, w.clock)

    async def press(to: Change) -> None:
        async with w.db.transaction() as conn:
            await choices.change(conn, me, to, w.clock.now())

    await asyncio.gather(press(Change("race", on=False)), press(Change("lessons", on=False)))
    async with w.db.connect() as conn:
        mine = await choices.of(conn, w.owner.user_id)
        told = [
            r.payload
            for r in await conn.execute(
                select(audit_events.c.payload)
                .where(audit_events.c.action == "telegram.alerts_changed")
                .order_by(audit_events.c.seq)
            )
        ]
    assert mine == choices.Choices(frozenset({"trades", "race", "lessons"}), (23 * 60, 7 * 60))
    assert told[:2] == [
        {"switched_off": ["trades"], "quiet_hours": "off"},
        {"switched_off": ["trades"], "quiet_hours": "23:00 to 07:00"},
    ]
    assert len(told) == 4 and told[-1]["switched_off"] == ["trades", "race", "lessons"]


async def test_only_the_owner_changes_it_with_a_press_and_sees_it_at_once(
    world: World, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = world
    h = TelegramHandlers(w.db, w.clock, settings, cast(Any, None))

    async def press(data: str, who: int = ME) -> Reply:
        (r,) = await h.handle(Update(who, who, "private", callback_data=data, message_id=7))
        return r

    (first,) = await h.handle(Update(ME, ME, "private", text="/alerts"))
    assert "✅ Trades" in first.text and "Quiet hours: none." in first.text and first.edit is None
    r = await press("al:off:trades")
    assert "🔕 Trades (off)" in r.text and r.edit == 7  # in the same message
    assert "Quiet hours: 00:00 to 08:00, your time." in (await press("al:quiet:00-08")).text
    for odd in ("al:off:incident", "al:off:", "al:", "al:quiet:25-07"):
        assert (await press(odd)).text == "Unknown action."
    assert "OWNER" not in (await press("al:on:trades", who=99)).text
    async with w.db.connect() as conn:
        rows = list(await conn.execute(select(telegram_alert_prefs)))
    assert [(r.user_id, r.muted, r.quiet_from, r.quiet_to) for r in rows] == [
        (w.owner.user_id, ["trades"], 0, 480)
    ]
    # too many presses change nothing, and say so
    monkeypatch.setattr(h._presses, "allow", lambda key: False)
    assert (await press("al:on:trades")).text == TOO_MANY
    async with w.db.connect() as conn:
        assert (await choices.of(conn, w.owner.user_id)).muted == {"trades"}
    monkeypatch.undo()
    async with w.db.transaction() as conn:
        await conn.execute(update(users).values(roles=["VIEWER"]))
    assert (await press("al:on:trades")).text == "This bot serves the owner only."


Run = Callable[[], Awaitable[None]]


@pytest.fixture
def lesson_job(world: World, settings: Settings) -> Run:
    registry = Registry()
    worker_jobs._register_reports(registry)
    assert ("notify.daily_lesson", 300) in {(p.kind, p.interval_seconds) for p in registry.periodic}
    ctx = WorkerContext(settings, world.db, world.clock, "test")

    async def run() -> None:
        await registry.handlers["notify.daily_lesson"](ctx, {})

    return run


async def test_the_lesson_comes_once_a_day_at_18_with_its_buttons(
    world: World, lesson_job: Run
) -> None:
    w = world
    w.at(29, 17, 59)
    await lesson_job()
    assert await w.deliver() == []
    w.at(29, 18)
    await lesson_job()
    await lesson_job()
    (told,) = await w.deliver()
    n = lessons.number_on(w.clock.now().date())
    assert told.startswith(f"🎓 Lesson {n} of 30") and told.endswith("Press 1, 2 or 3.")
    assert w.phone.buttons[-1] == [f"m:lesson:{n}:{i}" for i in (1, 2, 3)]
    w.at(29, 20, 59)
    await lesson_job()
    assert await w.deliver() == []
    w.at(30, 21)  # the worker stood still over the hour: not in the late evening
    await lesson_job()
    assert await w.deliver() == []
    w.at(31, 18, 5)
    await w.choose("off:lessons")
    await lesson_job()
    assert await w.deliver() == []
    assert [r[1] for r in await w.rows("TELEGRAM")] == ["SENT", "SKIPPED"]
    assert [r[0] for r in await w.rows("PORTAL")] == ["lesson", "lesson"]


async def test_a_report_the_owner_switched_off_turns_no_light_red(
    world: World, settings: Settings
) -> None:
    w = world
    async with w.db.transaction() as conn:
        await heartbeat.beat(
            conn,
            worker_id="b",
            process="bot",
            started_at=w.clock.now(),
            now=w.clock.now(),
            info={},
        )

    async def lights() -> dict[str, tuple[bool, str]]:
        async with w.db.connect() as conn:
            assert await watchdog.not_well(conn, w.clock.now()) == []
            found = await system_health.parts(conn, settings, w.clock.now())
        return {p.name: (p.ok, p.detail) for p in found}

    await w.choose("off:daily_report")
    await w.tell("daily_report", "the robots", part=1)
    await w.deliver()
    w.clock.advance(minutes=20)
    async with w.db.transaction() as conn:
        await heartbeat.beat(
            conn,
            worker_id="b",
            process="bot",
            started_at=w.clock.now(),
            now=w.clock.now(),
            info={},
        )
    now = await lights()
    assert now["Morning report"] == (
        True,
        "last one written 20 min ago, on the portal only: your choice in /alerts",
    )
    assert now["Telegram messages"][0]
    await w.choose("on:daily_report")
    await w.tell("daily_report", "the robots", part=1)
    await w.deliver()
    assert (await lights())["Morning report"] == (True, "last one sent 0 s ago")
