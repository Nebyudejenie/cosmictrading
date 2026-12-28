"""S141e, reliability: the outside watchdog's signal ("alive", or "failed" and why; an alarm when it
cannot be reached), and the long-run alarms raised well before a limit runs out."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError

from cosmic.audit.service import Actor
from cosmic.core.clock import FrozenClock
from cosmic.core.config import Settings
from cosmic.core.ids import uuid7
from cosmic.db.engine import Database
from cosmic.db.schema import incidents, notifications, ops_samples, ops_watchdog, users
from cosmic.db.schema_ai import ai_model_approvals, ai_provider_attestations
from cosmic.notify import watchdog as adapter
from cosmic.ops import heartbeat, long_run, watchdog
from cosmic.reporting import system_health
from cosmic.sources.connectors import expiry
from cosmic.worker.context import WorkerContext
from cosmic.worker.jobs import build_registry
from cosmic.worker.queue import PRIORITY_DEFAULT, PRIORITY_SAFETY
from tests.helpers import make_user

ADDRESS = "https://hc-ping.com/0f4d3c4a-8a5e-4a51-9a8e-1b2c3d4e5f60"
GB = D(1_073_741_824)


async def _open(db: Database, key: str) -> Any:
    async with db.connect() as conn:
        return (
            await conn.execute(
                select(incidents.c.severity, incidents.c.status, incidents.c.title).where(
                    incidents.c.dedup_key == key
                )
            )
        ).first()


async def _bot_beats(db: Database, clock: FrozenClock) -> None:
    async with db.transaction() as conn:
        await heartbeat.beat(
            conn, worker_id="bot-1", process="bot", started_at=clock.now(), now=clock.now(), info={}
        )


async def _linked(db: Database, user_id: Any) -> None:
    async with db.transaction() as conn:
        await conn.execute(update(users).where(users.c.id == user_id).values(telegram_user_id=4242))


async def _watched(db: Database, settings: Settings, clock: FrozenClock) -> None:
    owner = await make_user(db, clock)
    await _linked(db, owner.user_id)
    await _bot_beats(db, clock)
    async with db.transaction() as conn:
        await watchdog.set_address(
            conn,
            settings,
            ADDRESS,
            actor=Actor.user(owner.user_id),
            user_id=owner.user_id,
            now=clock.now(),
        )


async def test_the_address_is_sealed_and_the_signal_says_alive_or_why_not(
    settings: Settings, db: Database, clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[tuple[str, str | None]] = []

    async def ping(url: str, *, failure: str | None = None, client: Any = None) -> str | None:
        sent.append((url, failure))
        return None

    monkeypatch.setattr(adapter, "ping", ping)
    await _watched(db, settings, clock)
    async with db.connect() as conn:
        row = (await conn.execute(select(ops_watchdog))).one()
        dog = await watchdog.current(conn)
    assert ADDRESS.encode() not in bytes(row.ciphertext) and row.last4 == ADDRESS[-4:]
    assert dog is not None and not hasattr(dog, "address")
    assert await watchdog.tick(db, settings, clock.now()) == "alive"
    assert sent == [(ADDRESS, None)]
    # Telegram's own sending stopped: a message waits 16 minutes, past its six tries (about
    # 12 minutes, S141e2); the bot still beats.
    async with db.transaction() as conn:
        await conn.execute(
            notifications.insert().values(
                id=uuid7(),
                channel="TELEGRAM",
                kind="incident",
                payload={},
                status="PENDING",
                created_at=clock.now() - timedelta(minutes=16),
            )
        )
    said = await watchdog.tick(db, settings, clock.now())
    assert said == "failed: Telegram messages have waited 16 min to be sent"
    assert sent[-1] == (ADDRESS, "Telegram messages have waited 16 min to be sent")
    async with db.connect() as conn:
        row = (await conn.execute(select(ops_watchdog))).one()
    assert row.last_ping_at is not None and row.last_fail_at == clock.now()
    # The same, told in the portal as a CRITICAL alarm.
    async with db.transaction() as conn:
        await long_run.check(conn, settings, clock.now())
    found = await _open(db, long_run.TELEGRAM)
    assert found is not None and (found.severity, found.status) == ("CRITICAL", "OPEN")


async def test_a_watchdog_out_of_reach_for_ten_minutes_is_an_alarm_here(
    settings: Settings, db: Database, clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    answer: list[str | None] = ["the watchdog could not be reached (ConnectError)"]

    async def ping(url: str, *, failure: str | None = None, client: Any = None) -> str | None:
        return answer[0]

    monkeypatch.setattr(adapter, "ping", ping)
    await _watched(db, settings, clock)
    clock.advance(minutes=9)
    await _bot_beats(db, clock)  # all well here: only the way out to the watchdog is down
    said = await watchdog.tick(db, settings, clock.now())
    assert said is not None and said.startswith("the watchdog could not be reached")
    assert await _open(db, watchdog.UNREACHABLE) is None  # not yet: under 10 minutes
    clock.advance(minutes=1)
    await _bot_beats(db, clock)
    await watchdog.tick(db, settings, clock.now())
    found = await _open(db, watchdog.UNREACHABLE)
    assert found is not None and found.severity == "WARNING" and found.status == "OPEN"
    answer[0] = None
    assert await watchdog.tick(db, settings, clock.now()) == "alive"
    found = await _open(db, watchdog.UNREACHABLE)
    assert found is not None and found.status == "RESOLVED"


async def test_without_an_address_nothing_is_sent(
    settings: Settings, db: Database, clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never(*_: Any, **__: Any) -> str | None:
        raise AssertionError("no address: nothing is sent")

    monkeypatch.setattr(adapter, "ping", never)
    assert await watchdog.tick(db, settings, clock.now()) is None


async def _disk(db: Database, clock: FrozenClock, start_gb: str, per_day_gb: str) -> None:
    async with db.transaction() as conn:
        for day in range(15):
            at = clock.now() - timedelta(days=14 - day)
            used = (D(start_gb) + D(per_day_gb) * day) * GB
            await conn.execute(
                ops_samples.insert().values(what="disk_used_bytes", taken_at=at, value=int(used))
            )
            await conn.execute(
                ops_samples.insert().values(
                    what="disk_total_bytes", taken_at=at, value=int(100 * GB)
                )
            )


@pytest.mark.parametrize(
    ("per_day", "severity"), [("0.7", "WARNING"), ("2.0", "CRITICAL"), ("0", None)]
)
async def test_the_disk_is_told_well_before_it_is_full(
    settings: Settings, db: Database, clock: FrozenClock, per_day: str, severity: str | None
) -> None:
    await _disk(db, clock, "40", per_day)
    async with db.transaction() as conn:
        await long_run.check(conn, settings, clock.now())
    found = await _open(db, long_run.DISK)
    if severity is None:  # not growing: no date to warn of
        assert found is None
    else:
        assert found is not None and found.severity == severity and found.status == "OPEN"


@pytest.mark.parametrize(("days", "severity"), [(100, None), (30, "WARNING"), (10, "CRITICAL")])
async def test_an_expiry_is_told_45_and_14_days_before(
    settings: Settings, db: Database, clock: FrozenClock, days: int, severity: str | None
) -> None:
    async with db.transaction() as conn:
        await conn.execute(
            ops_samples.insert().values(
                what="domain_expires_at",
                taken_at=clock.now(),
                value=int((clock.now() + timedelta(days=days, hours=1)).timestamp()),
            )
        )
        await long_run.check(conn, settings, clock.now())
    found = await _open(db, "ops.expiry:domain_expires_at")
    if severity is None:
        assert found is None
    else:
        assert found is not None and found.severity == severity
        assert "The domain name expires in" in found.title


@pytest.mark.parametrize(
    ("provider", "model", "review", "attested", "severity"),
    [
        ("groq", "llama-3.1-8b-instant", 3, 30, "WARNING"),  # its model's review ends first
        ("groq", "llama-3.1-8b-instant", 30, 3, "WARNING"),  # its free-plan attestation
        ("groq", "llama-3.1-8b-instant", 30, 30, None),
        ("openrouter", "meta-llama/llama-3.3-8b-instruct:free", 3, None, "WARNING"),  # none needed
        ("openrouter", "meta-llama/llama-3.3-8b-instruct:free", 30, None, None),
    ],
)
async def test_the_ai_second_opinions_are_told_a_week_before_they_stop(
    settings: Settings,
    db: Database,
    clock: FrozenClock,
    provider: str,
    model: str,
    review: int,
    attested: int | None,
    severity: str | None,
) -> None:
    """The review: they stop when the last approved model's review ends, or its provider's
    free-plan attestation where one is needed (OpenRouter needs none), whatever the key."""
    owner = await make_user(db, clock)
    async with db.transaction() as conn:
        await conn.execute(
            ai_model_approvals.insert().values(
                id=uuid7(),
                provider_key=provider,
                model_id=model,
                tier="SMALL",
                evidence_url="https://example.org/free",
                approved_by=owner.user_id,
                approved_at=clock.now(),
                review_expires_at=clock.now() + timedelta(days=review),
            )
        )
        if attested is not None:
            await conn.execute(
                ai_provider_attestations.insert().values(
                    id=uuid7(),
                    provider_key=provider,
                    statement="free tier",
                    evidence_url="https://example.org/free",
                    attested_by=owner.user_id,
                    attested_at=clock.now(),
                    expires_at=clock.now() + timedelta(days=attested),
                )
            )
        await long_run.check(conn, settings, clock.now())
    found = await _open(db, "ops.expiry:ai_approval")
    if severity is None:
        assert found is None
    else:
        assert found is not None and found.severity == severity
        assert found.title == "The AI second opinions stop soon"


async def test_without_an_attestation_the_opinions_have_stopped(
    settings: Settings, db: Database, clock: FrozenClock
) -> None:
    owner = await make_user(db, clock)
    async with db.transaction() as conn:
        assert await long_run.ai_approval_ends(conn, settings, clock.now()) is None  # no AI
        await conn.execute(
            ai_model_approvals.insert().values(
                id=uuid7(),
                provider_key="groq",
                model_id="llama-3.1-8b-instant",
                tier="SMALL",
                evidence_url="https://example.org/free",
                approved_by=owner.user_id,
                approved_at=clock.now(),
                review_expires_at=clock.now() + timedelta(days=20),
            )
        )
        assert await long_run.ai_approval_ends(conn, settings, clock.now()) == clock.now()
        await long_run.check(conn, settings, clock.now())
    found = await _open(db, "ops.expiry:ai_approval")
    assert found is not None and found.title == "The AI second opinions have stopped"


async def test_the_samples_are_taken_once_an_hour_and_the_expiries_read_once_a_day(
    settings: Settings, db: Database, clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with db.transaction() as conn:
        assert await long_run.sample(conn, settings, clock.now())
        assert not await long_run.sample(conn, settings, clock.now() + timedelta(minutes=30))
        assert await long_run.sample(conn, settings, clock.now() + timedelta(minutes=56))
        rows = list(await conn.execute(select(ops_samples.c.what, ops_samples.c.value)))
    assert {r.what for r in rows} == {"disk_used_bytes", "disk_total_bytes", "database_bytes"}
    assert all(r.value > 0 for r in rows) and len(rows) == 6
    monkeypatch.setattr(settings, "allowed_hosts", ["127.0.0.1", "site.example.bond"])
    async with db.connect() as conn:
        due = await long_run.expiries_due(conn, settings, clock.now())
    assert [what for what, _ in due] == ["domain_expires_at", "certificate_expires_at"]
    async with db.transaction() as conn:
        await long_run.store_expiries(
            conn,
            {
                "domain_expires_at": clock.now() + timedelta(days=300),
                "certificate_expires_at": None,
            },
            clock.now(),
        )
        again = await long_run.expiries_due(conn, settings, clock.now() + timedelta(hours=1))
        dates = await long_run.expiries(conn)
    assert [what for what, _ in again] == ["certificate_expires_at"]  # none read: no date kept
    assert dates["domain_expires_at"] is not None and dates["certificate_expires_at"] is None


async def test_the_database_keeps_every_address_and_sample(
    settings: Settings, db: Database, clock: FrozenClock
) -> None:
    """One address in use at a time; a replaced one is kept (marked removed), never deleted; a
    sample is never changed; only the measures known are stored."""
    await _watched(db, settings, clock)
    owner = await make_user(db, clock, username="second")
    async with db.transaction() as conn:
        await watchdog.set_address(
            conn,
            settings,
            ADDRESS[:-4] + "aaaa",
            actor=Actor.user(owner.user_id),
            user_id=owner.user_id,
            now=clock.now(),
        )
    async with db.connect() as conn:
        rows = list(await conn.execute(select(ops_watchdog.c.last4, ops_watchdog.c.removed_at)))
    assert sorted((r.last4, r.removed_at is None) for r in rows) == [
        ("5f60", False),
        ("aaaa", True),
    ]
    with pytest.raises(IntegrityError):
        async with db.transaction() as conn:
            await conn.execute(
                ops_watchdog.insert().values(
                    id=uuid7(),
                    nonce=b"n" * 12,
                    ciphertext=b"c",
                    last4="bbbb",
                    set_at=clock.now(),
                    set_by=owner.user_id,
                )
            )
    with pytest.raises(DBAPIError, match="permission denied"):
        async with db.transaction() as conn:
            await conn.execute(delete(ops_watchdog))
    async with db.transaction() as conn:
        await conn.execute(
            ops_samples.insert().values(what="database_bytes", taken_at=clock.now(), value=1)
        )
    with pytest.raises(DBAPIError, match="permission denied"):
        async with db.transaction() as conn:
            await conn.execute(update(ops_samples).values(value=2))
    with pytest.raises(IntegrityError):
        async with db.transaction() as conn:
            await conn.execute(
                ops_samples.insert().values(what="free_bytes", taken_at=clock.now(), value=1)
            )


async def test_the_worker_signals_every_minute_and_checks_the_long_run_every_five(
    settings: Settings, db: Database, clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The two jobs as the worker runs them: the signal at safety priority, every minute; the
    long-run check every five minutes after trading, its dates read by their readers (the
    network, replaced here) and their alarm raised."""
    sent: list[str | None] = []

    async def ping(url: str, *, failure: str | None = None, client: Any = None) -> str | None:
        sent.append(failure)
        return None

    async def domain(_domain: str, client: Any = None) -> Any:
        return clock.now() + timedelta(days=10, hours=1)

    async def certificate(_host: str, port: int = 443) -> Any:
        return None  # not read: never a guessed date

    monkeypatch.setattr(adapter, "ping", ping)
    monkeypatch.setattr(expiry, "domain_expiry", domain)
    monkeypatch.setattr(expiry, "certificate_expiry", certificate)
    public = settings.model_copy(update={"allowed_hosts": ["127.0.0.1", "site.example.bond"]})
    ctx = WorkerContext(settings=public, db=db, clock=clock, worker_id="t")
    registry = build_registry(ctx)
    every = {p.kind: (p.interval_seconds, p.priority) for p in registry.periodic}
    assert every["ops.watchdog_ping"] == (60, PRIORITY_SAFETY)
    assert every["ops.long_run_health"] == (300, PRIORITY_DEFAULT)
    await _watched(db, settings, clock)
    await registry.handlers["ops.watchdog_ping"](ctx, {})
    assert sent == [None]
    await registry.handlers["ops.long_run_health"](ctx, {})
    async with db.connect() as conn:
        kinds = {r.what for r in await conn.execute(select(ops_samples.c.what))}
    assert kinds == {"disk_used_bytes", "disk_total_bytes", "database_bytes", "domain_expires_at"}
    found = await _open(db, "ops.expiry:domain_expires_at")
    assert found is not None and found.severity == "CRITICAL"


async def test_where_no_owner_is_linked_telegram_is_not_judged(
    settings: Settings, db: Database, clock: FrozenClock
) -> None:
    """Staging never runs the bot and no one there is linked: no Telegram alarm, ever. Once the
    owner is linked, a silent bot is one."""
    owner = await make_user(db, clock)
    async with db.transaction() as conn:
        assert await watchdog.not_well(conn, clock.now()) == []
        await long_run.check(conn, settings, clock.now())
    assert await _open(db, long_run.TELEGRAM) is None
    await _linked(db, owner.user_id)
    async with db.transaction() as conn:
        assert await watchdog.not_well(conn, clock.now()) == [
            "the Telegram sender (the bot) is silent"
        ]


async def test_a_failed_signal_the_watchdog_took_counts_as_reaching_it(
    settings: Settings, db: Database, clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review: while Telegram is down, every "failed" reaches the watchdog. One try that
    then times out is no "cannot be reached" alarm; ten minutes of them are."""
    answer: list[str | None] = [None]

    async def ping(url: str, *, failure: str | None = None, client: Any = None) -> str | None:
        return answer[0]

    monkeypatch.setattr(adapter, "ping", ping)
    await _watched(db, settings, clock)
    async with db.transaction() as conn:  # two Telegram messages failed: "failed" for an hour
        for _ in range(2):  # (one alone is no alarm since S141e2)
            await conn.execute(
                notifications.insert().values(
                    id=uuid7(),
                    channel="TELEGRAM",
                    kind="incident",
                    payload={},
                    status="FAILED",
                    created_at=clock.now(),
                )
            )
    for _ in range(15):  # each minute a "failed" the watchdog takes
        clock.advance(minutes=1)
        said = await watchdog.tick(db, settings, clock.now())
        assert said is not None and said.startswith("failed: ")
    answer[0] = "the watchdog could not be reached (ReadTimeout)"
    clock.advance(minutes=1)
    await watchdog.tick(db, settings, clock.now())
    assert await _open(db, watchdog.UNREACHABLE) is None  # it took a signal a minute ago
    clock.advance(minutes=10)
    await watchdog.tick(db, settings, clock.now())
    found = await _open(db, watchdog.UNREACHABLE)
    assert found is not None and found.status == "OPEN"
    # Stopping the signal ends the alarm: nothing is sent any more.
    owner = await make_user(db, clock, username="second")
    async with db.transaction() as conn:
        assert await watchdog.remove(
            conn, actor=Actor.user(owner.user_id), user_id=owner.user_id, now=clock.now()
        )
    found = await _open(db, watchdog.UNREACHABLE)
    assert found is not None and found.status == "RESOLVED"


async def test_the_owners_token_date_is_kept_however_old(
    settings: Settings, db: Database, clock: FrozenClock
) -> None:
    """The review: the hourly clean-up drops old samples and dates read daily, never the access
    token's date the owner typed once."""
    year_ago = clock.now() - timedelta(days=400)
    async with db.transaction() as conn:
        for what in ("access_token_expires_at", "domain_expires_at", "disk_used_bytes"):
            await conn.execute(ops_samples.insert().values(what=what, taken_at=year_ago, value=1))
        assert await long_run.sample(conn, settings, clock.now())
        kept = {
            r.what
            for r in await conn.execute(
                select(ops_samples.c.what).where(ops_samples.c.taken_at == year_ago)
            )
        }
    assert kept == {"access_token_expires_at"}


async def test_the_morning_report_is_green_only_once_it_was_sent(
    settings: Settings, db: Database, clock: FrozenClock
) -> None:
    """The review: a report whose Telegram message failed is not a report the owner got."""
    owner = await make_user(db, clock)
    await _linked(db, owner.user_id)

    async def morning() -> tuple[bool, str]:
        async with db.connect() as conn:
            found = {p.name: p for p in await system_health.parts(conn, settings, clock.now())}
        return found["Morning report"].ok, found["Morning report"].detail

    async with db.transaction() as conn:
        for channel, status in (("PORTAL", "SENT"), ("TELEGRAM", "FAILED")):
            await conn.execute(
                notifications.insert().values(
                    id=uuid7(),
                    user_id=owner.user_id,
                    channel=channel,
                    kind="daily_report",
                    payload={},
                    status=status,
                    created_at=clock.now() - timedelta(hours=1),
                )
            )
    ok, detail = await morning()
    assert not ok and detail == "none sent yet"
    async with db.transaction() as conn:
        await conn.execute(
            notifications.insert().values(
                id=uuid7(),
                user_id=owner.user_id,
                channel="TELEGRAM",
                kind="daily_report",
                payload={},
                status="SENT",
                created_at=clock.now() - timedelta(minutes=30),
                sent_at=clock.now() - timedelta(minutes=30),
            )
        )
    assert await morning() == (True, "last one sent 30 min ago")


async def test_the_morning_report_is_not_green_when_only_its_second_message_was_sent(
    settings: Settings, db: Database, clock: FrozenClock
) -> None:
    """S151d: the report is two messages; the robots' one is the morning report."""
    owner = await make_user(db, clock)

    async def write(channel: str, part: int, status: str) -> None:
        at = clock.now() - timedelta(minutes=30)
        async with db.transaction() as conn:
            await conn.execute(
                notifications.insert().values(
                    id=uuid7(),
                    user_id=owner.user_id,
                    channel=channel,
                    kind="daily_report",
                    payload={"text": "x", "part": part},
                    status=status,
                    created_at=at,
                    sent_at=at if status == "SENT" else None,
                )
            )

    async def green() -> bool:
        async with db.connect() as conn:
            found = {p.name: p for p in await system_health.parts(conn, settings, clock.now())}
        return found["Morning report"].ok

    await write("PORTAL", 2, "PENDING")
    assert not await green()
    await write("PORTAL", 1, "PENDING")
    assert await green()  # no Telegram here: written to the portal
    await _linked(db, owner.user_id)
    await write("TELEGRAM", 1, "FAILED")
    await write("TELEGRAM", 2, "SENT")
    assert not await green()
    await write("TELEGRAM", 1, "SENT")
    assert await green()


async def test_one_part_that_cannot_be_read_turns_only_itself_red(
    settings: Settings, db: Database, clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review: one failing read (an unreadable risk policy) failed the whole page. Now it
    turns its own group red, and the parts read after it still show (its savepoint is undone)."""

    async def broken(conn: Any, now: Any) -> list[system_health.Part]:
        await conn.execute(text("SELECT 1/0"))
        return []

    monkeypatch.setattr(system_health, "_terminals", broken)
    async with db.connect() as conn:
        found = {p.name: p for p in await system_health.parts(conn, settings, clock.now())}
    assert not found["Terminals"].ok
    assert found["Terminals"].detail.startswith("could not be read (")
    assert {"Website", "Exness gold prices", "Disk space"} <= set(found)


async def test_a_reader_that_fails_never_stops_the_long_run_alarms(
    settings: Settings, db: Database, clock: FrozenClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The review: one expiry reader raising (an answer of an unexpected shape) stopped the job
    before its alarms were judged, every five minutes. Now the other dates are still stored and
    the alarms judged."""

    async def domain(_domain: str, client: Any = None) -> Any:
        raise AttributeError("'list' object has no attribute 'get'")

    async def certificate(_host: str, port: int = 443) -> Any:
        return clock.now() + timedelta(days=10, hours=1)

    monkeypatch.setattr(expiry, "domain_expiry", domain)
    monkeypatch.setattr(expiry, "certificate_expiry", certificate)
    public = settings.model_copy(update={"allowed_hosts": ["127.0.0.1", "site.example.bond"]})
    ctx = WorkerContext(settings=public, db=db, clock=clock, worker_id="t")
    await build_registry(ctx).handlers["ops.long_run_health"](ctx, {})
    async with db.connect() as conn:
        kinds = {r.what for r in await conn.execute(select(ops_samples.c.what))}
    assert "certificate_expires_at" in kinds and "domain_expires_at" not in kinds
    found = await _open(db, "ops.expiry:certificate_expires_at")
    assert found is not None and found.status == "OPEN"
    assert found.title == "The site's certificate expires in 10 days"
