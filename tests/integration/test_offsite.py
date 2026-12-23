"""S141e2, the off-site backup copy (the owner's decisions of 2026-12-22): the owner's B2 key is
checked with B2 and sealed; the newest backup set is copied once, only while gold is closed, and
read back once a month; failures repeated, a copy two days old and a full bucket are alarms.
B2 itself is the in-process fake of ``tests/b2fake.py``."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update

from cosmic.audit.service import Actor
from cosmic.core.clock import FrozenClock
from cosmic.core.config import Settings
from cosmic.core.errors import ValidationFailedError
from cosmic.db.engine import Database
from cosmic.db.schema import (
    audit_events,
    incidents,
    ops_offsite_copies,
    ops_offsite_keys,
    worker_heartbeats,
)
from cosmic.ops import b2, heartbeat, offsite
from cosmic.ops.backups import read_backups
from cosmic.reporting import system_health
from tests.b2fake import ACCOUNT_TOKEN, BUCKET, KEY, KEY_ID, SECRET_MESSAGE, UPLOAD_TOKEN, FakeB2
from tests.backup_files import write_set
from tests.helpers import make_user

STEM = "cosmic-20261010T023000Z"  # 9.5 h before the tests' Saturday noon (gold closed)
WEDNESDAY_NOON = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)  # gold open
WEDNESDAY_BREAK = datetime(2026, 10, 14, 21, 10, tzinfo=UTC)  # 17:10 New York (EDT)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeB2:
    found = FakeB2()
    monkeypatch.setattr(b2, "new_client", lambda: found.client())
    monkeypatch.setattr(b2, "PAUSE", 0.0)
    return found


async def _keyed(db: Database, settings: Settings, clock: FrozenClock) -> Any:
    owner = await make_user(db, clock)
    check = await asyncio.to_thread(offsite.check_key, KEY_ID, KEY, clock.now())
    async with db.transaction() as conn:
        await offsite.set_key(
            conn,
            settings,
            KEY_ID,
            KEY,
            check,
            actor=Actor.user(owner.user_id),
            user_id=owner.user_id,
            now=clock.now(),
        )
    return owner


async def _open(db: Database, key: str) -> Any:
    async with db.connect() as conn:
        return (
            await conn.execute(
                select(incidents.c.severity, incidents.c.status, incidents.c.title).where(
                    incidents.c.dedup_key == key
                )
            )
        ).first()


async def _copies(db: Database) -> list[Any]:
    async with db.connect() as conn:
        return list(
            await conn.execute(select(ops_offsite_copies).order_by(ops_offsite_copies.c.at))
        )


async def test_a_key_is_checked_with_b2_then_sealed_and_never_shown(
    settings: Settings, db: Database, clock: FrozenClock, fake: FakeB2
) -> None:
    check = await asyncio.to_thread(offsite.check_key, KEY_ID, KEY, clock.now())
    assert check.bucket_name == BUCKET
    assert check.warnings == ("it may also change a file's lock",)  # the console's key carries it
    tested = [n for n in fake.files if n.startswith("backups/key-test-")]
    assert len(tested) == 1 and check.tested.retain_until is not None  # locked by B2
    owner = await make_user(db, clock)
    async with db.transaction() as conn:
        key = await offsite.set_key(
            conn,
            settings,
            f" {KEY_ID} ",
            f"{KEY}\n",
            check,
            actor=Actor.user(owner.user_id),
            user_id=owner.user_id,
            now=clock.now(),
        )
    assert (key.last4, key.bucket_name) == (KEY_ID[-4:], BUCKET)
    assert not hasattr(key, "key") and "readFiles" in key.capabilities
    async with db.connect() as conn:
        row = (await conn.execute(select(ops_offsite_keys))).one()
        events = [r.payload for r in await conn.execute(select(audit_events.c.payload))]
        opened = await offsite._opened(conn, settings)
    for secret in (KEY, KEY_ID):
        assert secret.encode() not in bytes(row.ciphertext)
        assert secret not in json.dumps(events)
    assert opened is not None and opened[1:] == (KEY_ID, KEY)  # stripped as typed
    [test] = await _copies(db)
    assert (test.kind, test.ok, test.stem) == ("TEST", True, None)


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"key": "K005SomeoneElsesKey9876543210"}, "B2 refused the key"),
        ({"key_id": "not a key id"}, "not a B2 key ID"),
        (
            {"buckets": [{"id": "a", "name": "one"}, {"id": "b", "name": "two"}]},
            "one bucket only",
        ),
        ({"buckets": [{"id": "a", "name": None}]}, "one bucket only"),
        ({"capabilities": ("listFiles", "readFiles")}, "may not writeFiles"),
        ({"prefix": "photos/"}, "limited to a folder"),
        ({"api_url": "https://api.example.com"}, "not Backblaze's"),
    ],
)
def test_a_key_that_cannot_make_a_copy_is_refused_in_plain_words(
    fake: FakeB2, clock: FrozenClock, change: dict[str, Any], said: str
) -> None:
    key_id, key = change.pop("key_id", KEY_ID), change.pop("key", KEY)
    for name, value in change.items():
        setattr(fake, name, value)
    with pytest.raises(ValidationFailedError) as refused:
        offsite.check_key(key_id, key, clock.now())
    words = str(refused.value)
    assert said in words
    for secret in (KEY, ACCOUNT_TOKEN, UPLOAD_TOKEN, SECRET_MESSAGE):
        assert secret not in words
    assert not fake.files  # nothing was uploaded


async def test_the_newest_set_is_copied_once_only_while_gold_is_closed(
    settings: Settings, db: Database, clock: FrozenClock, fake: FakeB2, tmp_path: Path
) -> None:
    """Production and the trading computer share the home internet line: a copy starts only in
    gold's break, with 20 minutes of it left. Then the monthly read-back; then nothing."""
    await _keyed(db, settings, clock)
    clock.set(WEDNESDAY_NOON)
    write_set(tmp_path, "cosmic-20261014T023000Z", size=300_000)
    size = sum(p.stat().st_size for p in tmp_path.iterdir())
    tested = fake.calls.count("b2_upload_file")  # the key's test upload at save
    said = await offsite.run(db, settings, tmp_path, clock.now())
    assert said.startswith("waits for gold's break")
    assert fake.calls.count("b2_upload_file") == tested
    clock.set(WEDNESDAY_BREAK + timedelta(minutes=35))  # 21:45: 15 minutes left
    assert (await offsite.run(db, settings, tmp_path, clock.now())).startswith("waits")
    clock.set(WEDNESDAY_BREAK)
    said = await offsite.run(db, settings, tmp_path, clock.now())
    assert said == "upload of cosmic-20261014T023000Z: ok"
    stem = "cosmic-20261014T023000Z"
    assert {n for n in fake.files if not n.startswith("backups/key-test-")} == {
        f"backups/{stem}/{stem}.{s}"
        for s in ("dump.age", "config.tar.age", "sha256", "manifest.json")
    }
    for headers in fake.upload_headers:  # whole files with their size, never chunked
        assert "transfer-encoding" not in headers
    copy = (await _copies(db))[-1]
    assert (copy.kind, copy.ok, copy.bytes) == ("UPLOAD", True, size)
    assert copy.stored_bytes == sum(len(v) for v in fake.files.values())
    assert copy.retain_until is not None
    clock.advance(minutes=5)
    assert await offsite.run(db, settings, tmp_path, clock.now()) == f"verify of {stem}: ok"
    clock.advance(minutes=5)
    uploads = fake.calls.count("b2_upload_file")
    assert await offsite.run(db, settings, tmp_path, clock.now()) == "nothing to do"
    assert fake.calls.count("b2_upload_file") == uploads
    assert [c.kind for c in await _copies(db)] == ["TEST", "UPLOAD", "VERIFY"]


async def test_one_failed_try_is_tried_again_and_two_in_a_row_are_an_alarm(
    settings: Settings, db: Database, clock: FrozenClock, fake: FakeB2, tmp_path: Path
) -> None:
    await _keyed(db, settings, clock)
    write_set(tmp_path, STEM)
    fake.fail_uploads = 10**6
    said = await offsite.run(db, settings, tmp_path, clock.now())
    assert said == f"upload of {STEM}: failed (B2 answered 503 (service_unavailable))"
    assert await _open(db, offsite.FAILED) is None  # one failed try: tried again in 5 minutes
    clock.advance(minutes=5)
    await offsite.run(db, settings, tmp_path, clock.now())
    found = await _open(db, offsite.FAILED)
    assert found is not None and (found.severity, found.status) == ("WARNING", "OPEN")
    fake.fail_uploads = 0
    clock.advance(hours=2)  # after two failures in a row the next try waits two hours
    assert await offsite.run(db, settings, tmp_path, clock.now()) == f"upload of {STEM}: ok"
    found = await _open(db, offsite.FAILED)
    assert found is not None and found.status == "RESOLVED"


async def test_a_copy_read_back_that_differs_is_an_alarm(
    settings: Settings, db: Database, clock: FrozenClock, fake: FakeB2, tmp_path: Path
) -> None:
    await _keyed(db, settings, clock)
    write_set(tmp_path, STEM)
    await offsite.run(db, settings, tmp_path, clock.now())
    fake.tampered.add(f"backups/{STEM}/{STEM}.dump.age")
    for _ in range(2):
        clock.advance(minutes=5)
        said = await offsite.run(db, settings, tmp_path, clock.now())
        assert said.endswith(
            f"failed ({STEM}.dump.age read back from B2 differs from the set here)"
        )
    found = await _open(db, offsite.UNREADABLE)
    assert found is not None and (found.severity, found.status) == ("WARNING", "OPEN")


async def test_a_copy_that_would_run_into_trading_stops(
    settings: Settings,
    db: Database,
    clock: FrozenClock,
    fake: FakeB2,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy started with time to spare stops if it is still running near gold's reopening."""
    await _keyed(db, settings, clock)
    write_set(tmp_path, STEM)
    monkeypatch.setattr(offsite, "STOP_BEFORE", timedelta(days=2))  # reopening "is near"
    said = await offsite.run(db, settings, tmp_path, clock.now())
    assert said == f"upload of {STEM}: failed ({b2.GOLD_REOPENS})"
    assert not any(n.startswith("backups/cosmic-") for n in fake.files)


async def test_no_new_copy_for_two_days_is_critical_and_a_full_bucket_a_warning(
    settings: Settings, db: Database, clock: FrozenClock, fake: FakeB2, tmp_path: Path
) -> None:
    await _keyed(db, settings, clock)
    clock.advance(hours=49)  # Monday 13:00 UTC, gold open: no copy since the key was set
    await offsite.run(db, settings, tmp_path, clock.now())
    found = await _open(db, offsite.OLD)
    assert found is not None and (found.severity, found.status) == ("CRITICAL", "OPEN")
    write_set(tmp_path, "cosmic-20261012T023000Z")
    clock.set(datetime(2026, 10, 12, 21, 5, tzinfo=UTC))  # Monday's break
    fake.extra_stored = 8_000_000_000
    assert (await offsite.run(db, settings, tmp_path, clock.now())).endswith(": ok")
    found = await _open(db, offsite.OLD)
    assert found is not None and found.status == "RESOLVED"
    found = await _open(db, offsite.FULL)
    assert found is not None and found.severity == "WARNING" and "8.0 GB" in found.title


async def test_removing_the_key_stops_the_copies_and_ends_the_alarms(
    settings: Settings, db: Database, clock: FrozenClock, fake: FakeB2, tmp_path: Path
) -> None:
    owner = await _keyed(db, settings, clock)
    write_set(tmp_path, STEM)
    fake.fail_uploads = 10**6
    for _ in range(2):
        await offsite.run(db, settings, tmp_path, clock.now())
        clock.advance(minutes=5)
    assert await _open(db, offsite.FAILED) is not None
    async with db.transaction() as conn:
        assert await offsite.remove(
            conn, actor=Actor.user(owner.user_id), user_id=owner.user_id, now=clock.now()
        )
        assert await offsite.current(conn) is None
    found = await _open(db, offsite.FAILED)
    assert found is not None and found.status == "RESOLVED"
    calls = len(fake.calls)
    assert await offsite.run(db, settings, tmp_path, clock.now()) == "no B2 key"
    assert len(fake.calls) == calls


async def test_system_health_shows_both_copies_outside_the_server(
    settings: Settings, db: Database, clock: FrozenClock, fake: FakeB2, tmp_path: Path
) -> None:
    async def lines() -> dict[str, system_health.Part]:
        async with db.connect() as conn:
            found = await system_health.parts(conn, settings, clock.now())
        return {p.name: p for p in found}

    found = await lines()
    assert not found["Off-site copy (Backblaze B2)"].ok
    assert "not set up yet" in found["Off-site copy (Backblaze B2)"].detail
    assert not found["Copy on your computer"].ok
    await _keyed(db, settings, clock)
    write_set(tmp_path, STEM)
    await offsite.run(db, settings, tmp_path, clock.now())
    (tmp_path / "home-copies.jsonl").write_text(
        json.dumps(
            {
                "stem": STEM,
                "copied_at": clock.now().isoformat(),
                "sets": 1,
                "bytes": 5300,
                "where": "workstation",
            }
        )
        + "\n"
    )
    report = read_backups(tmp_path, clock.now())
    async with db.transaction() as conn:
        await heartbeat.beat(
            conn,
            worker_id="w-1",
            process="worker",
            started_at=clock.now(),
            now=clock.now(),
            info={"backups": report.as_info()},
        )
    found = await lines()
    b2_line = found["Off-site copy (Backblaze B2)"]
    assert b2_line.ok and f"newest copy {STEM}" in b2_line.detail and BUCKET in b2_line.detail
    home = found["Copy on your computer"]
    assert home.ok and home.detail.startswith(f"newest {STEM}") and "1 sets kept" in home.detail
    clock.advance(days=4)  # the workstation stopped copying
    async with db.transaction() as conn:
        await conn.execute(update(worker_heartbeats).values(last_beat_at=clock.now()))
    assert not (await lines())["Copy on your computer"].ok


# ---- the independent review of S141e2 -------------------------------------------------------


async def test_one_copy_at_a_time(
    settings: Settings, db: Database, clock: FrozenClock, fake: FakeB2, tmp_path: Path
) -> None:
    """A new job comes every five minutes, and an upload may take longer: never two at once."""
    await _keyed(db, settings, clock)
    write_set(tmp_path, STEM)
    calls = len(fake.calls)
    assert offsite._BUSY.acquire(blocking=False)  # a copy still running in its thread
    try:
        assert await offsite.run(db, settings, tmp_path, clock.now()) == offsite.STILL_RUNNING
        assert len(fake.calls) == calls
    finally:
        offsite._BUSY.release()
    assert await offsite.run(db, settings, tmp_path, clock.now()) == f"upload of {STEM}: ok"


async def test_after_two_failed_tries_the_next_waits(
    settings: Settings, db: Database, clock: FrozenClock, fake: FakeB2, tmp_path: Path
) -> None:
    """A lasting fault never sends 0.3 GB every five minutes all weekend: two hours between
    uploads after two failures in a row, a day between read-backs."""
    await _keyed(db, settings, clock)
    write_set(tmp_path, STEM)
    fake.fail_uploads = 10**6
    for _ in range(2):
        await offsite.run(db, settings, tmp_path, clock.now())
        clock.advance(minutes=5)
    uploads = fake.calls.count("b2_upload_file")
    assert await offsite.run(db, settings, tmp_path, clock.now()) == "waits after two failed tries"
    assert fake.calls.count("b2_upload_file") == uploads
    fake.fail_uploads = 0
    clock.advance(hours=2)
    assert await offsite.run(db, settings, tmp_path, clock.now()) == f"upload of {STEM}: ok"
    fake.tampered.add(f"backups/{STEM}/{STEM}.dump.age")
    for _ in range(2):
        clock.advance(minutes=5)
        assert "read back from B2 differs" in await offsite.run(db, settings, tmp_path, clock.now())
    downloads = fake.calls.count("download")
    clock.advance(minutes=5)
    assert await offsite.run(db, settings, tmp_path, clock.now()) == "nothing to do"
    assert fake.calls.count("download") == downloads
    clock.advance(days=1)
    assert "differs" in await offsite.run(db, settings, tmp_path, clock.now())


async def test_a_try_after_a_failure_never_sends_again_what_b2_holds(
    settings: Settings, db: Database, clock: FrozenClock, fake: FakeB2, tmp_path: Path
) -> None:
    """Each stored file is locked for 14 days: sending the dump twice would keep it twice."""
    await _keyed(db, settings, clock)
    write_set(tmp_path, STEM)
    fake.refused = {f"backups/{STEM}/{STEM}.sha256"}
    said = await offsite.run(db, settings, tmp_path, clock.now())
    assert said.endswith("failed (B2 answered 503 (service_unavailable))")
    assert f"backups/{STEM}/{STEM}.dump.age" in fake.files
    fake.refused = set()
    clock.advance(minutes=5)
    assert await offsite.run(db, settings, tmp_path, clock.now()) == f"upload of {STEM}: ok"
    names = [n for n, _, _ in fake.versions]
    for suffix in ("dump.age", "config.tar.age", "sha256", "manifest.json"):
        assert names.count(f"backups/{STEM}/{STEM}.{suffix}") == 1, suffix
    copy = (await _copies(db))[-1]
    assert copy.ok and copy.bytes == sum(p.stat().st_size for p in tmp_path.glob(f"{STEM}.*"))
