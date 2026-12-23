"""The off-site backup copy (S141e2, the owner's decisions of 2026-12-22): each day the newest
backup set goes to the owner's Backblaze B2 bucket, outside the house; a second copy goes to the
owner's workstation (``scripts/copy-backups-home.sh``). The sets are encrypted before they
leave (``deploy/backup``); the private key that opens them never lives on the server.

- The key: typed by the owner in the portal with their code, checked with B2 before it is kept
  (``check_key``: a key for one bucket, allowed to write, list and read; a small test upload),
  then sealed (``core.sealing``, bound to its row) and opened only by the worker, for a copy.
- When: only while gold is closed (its daily break and the weekend, ``gold_closed``) and for at
  least ``CLOSED_AHEAD`` more. Production and the trading computer share the home internet line,
  and a copy of hundreds of megabytes must never slow an order. A copy that would run on into
  trading stops (``b2.GOLD_REOPENS``) and starts again at the next break.
- What: the newest complete set, once, under ``backups/<stem>/`` (B2's lifecycle rule and the
  bucket's 14-day lock cover only that folder). Each try is one line in ``ops_offsite_copies``.
- Proof: once a month the copy is read back and each file's SHA256 compared with the set here.
- Alarms (``alarms``): two tries in a row that failed (one is tried again in five minutes, as
  Telegram's messages are), no copy of a set made within ``STALE``, and the bucket near B2's
  free 10 GB (``FULL_AT``)."""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import desc, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.audit.service import Actor, record
from cosmic.core.config import Settings
from cosmic.core.errors import ValidationFailedError
from cosmic.core.ids import uuid7
from cosmic.core.logs import get_logger
from cosmic.core.sealing import Sealer
from cosmic.db.schema import ops_offsite_copies, ops_offsite_keys
from cosmic.notify.alerts import Alert
from cosmic.ops import b2
from cosmic.ops.backups import WRITING_GRACE, parse_stem, read_backups, set_paths
from cosmic.ops.incidents import Category, raise_incident, resolve_by_key

log = get_logger(__name__)

PURPOSE = b"cosmic offsite b2 key v1"
PREFIX = "backups/"
REQUIRED = ("writeFiles", "listFiles", "readFiles")
RISKY = {  # more than a copy needs: said to the owner at save, never refused (the console's
    # "Read and Write" key may carry them; the bucket's lock is in Compliance mode)
    "writeBucketRetentions": "change the bucket's lock settings",
    "writeFileRetentions": "change a file's lock",
    "bypassGovernance": "unlock files kept in Governance mode",
    "writeKeys": "make new keys",
    "deleteKeys": "delete keys",
    "writeBuckets": "change buckets",
    "deleteBuckets": "delete buckets",
}
NEW_YORK = ZoneInfo("America/New_York")
CLOSED_AHEAD = timedelta(minutes=20)  # gold stays closed at least this long: a copy may start
STOP_BEFORE = timedelta(minutes=3)  # a copy still running this close to gold's reopening stops
STALE = timedelta(hours=48)  # a day's set waits up to ~44 h for the next break (Monday 02:30)
FULL_AT = 8_000_000_000  # B2's free 10 GB; past it without a card is not documented
VERIFY_EVERY = timedelta(days=30)
IN_A_ROW = 2  # failed tries in a row before an alarm
# After two failed tries in a row the next waits (the review): an upload two hours, a read-back
# a day, so a lasting fault never sends or reads 0.3 GB every five minutes all weekend.
WAIT_AFTER = {"UPLOAD": timedelta(hours=2), "VERIFY": timedelta(days=1)}
# One copy at a time (the review): a new job every five minutes, two background slots, and an
# upload that may outlast the job's own hour. The thread holds it until it ends.
# Production runs one worker process.
_BUSY = threading.Lock()
STILL_RUNNING = "a copy is still running"
FAILED, UNREADABLE, OLD, FULL = (
    "ops.offsite:failed",
    "ops.offsite:verify",
    "ops.offsite:stale",
    "ops.offsite:full",
)
KEYS = (FAILED, UNREADABLE, OLD, FULL)
_KEY_ID = re.compile(r"^[A-Za-z0-9]{10,64}$")
_KEY = re.compile(r"^[A-Za-z0-9+/=_-]{20,100}$")


@dataclass(frozen=True)
class OffsiteKey:
    """The key in use, without the key."""

    id: uuid.UUID
    last4: str
    bucket_name: str
    capabilities: tuple[str, ...]
    set_at: datetime


@dataclass(frozen=True)
class KeyCheck:
    bucket_id: str
    bucket_name: str
    capabilities: tuple[str, ...]
    warnings: tuple[str, ...]
    tested: b2.Stored


@dataclass(frozen=True)
class Copy:
    kind: str  # TEST, UPLOAD, VERIFY
    stem: str | None
    ok: bool
    bytes: int | None = None
    stored_bytes: int | None = None
    retain_until: datetime | None = None
    seconds: float | None = None
    error: str | None = None


def _bound(row_id: uuid.UUID) -> str:
    return f"ops_offsite_keys:{row_id}"


# ---- gold's closed hours (the copy's window) ------------------------------------------------


def _closed(t: datetime) -> bool:
    """Gold is closed from Friday 17:00 to Sunday 18:00 New York, and daily 17:00-18:00."""
    ny = t.astimezone(NEW_YORK)
    day = ny.weekday()  # Monday 0
    return day == 5 or (day == 4 and ny.hour >= 17) or (day == 6 and ny.hour < 18) or ny.hour == 17


def closed_until(now: datetime) -> datetime | None:
    """When gold reopens, if it is closed now (to the minute)."""
    if not _closed(now):
        return None
    t = now.replace(second=0, microsecond=0)
    for _ in range(3 * 24 * 60):
        t += timedelta(minutes=1)
        if not _closed(t):
            return t
    return t


def gold_closed(now: datetime) -> bool:
    """A copy may start: gold is closed now and for at least ``CLOSED_AHEAD`` more."""
    until = closed_until(now)
    return until is not None and until - now >= CLOSED_AHEAD


# ---- the key --------------------------------------------------------------------------------


def _words(exc: BaseException) -> str:
    """A failed try in words without a secret: B2's own words, else the kind of failure only."""
    if isinstance(exc, b2.B2Error):
        return str(exc)[:300]
    if isinstance(exc, OSError):
        return f"a backup file could not be read ({type(exc).__name__})"
    return f"the copy broke off ({type(exc).__name__})"


def check_key(key_id: str, key: str, now: datetime) -> KeyCheck:
    """Sign in with the owner's key, check what it may do, and make a small test upload under
    ``backups/``. Blocking (network): run it in a thread. Refuses in plain words."""
    key_id, key = key_id.strip(), key.strip()
    if not _KEY_ID.match(key_id):
        raise ValidationFailedError("that is not a B2 key ID (letters and digits, from 'keyID')")
    if not _KEY.match(key):
        raise ValidationFailedError("that is not a B2 application key (from 'applicationKey')")
    try:
        with b2.new_client() as client:
            session = b2.authorize(key_id, key, client)
            missing = [c for c in REQUIRED if c not in session.capabilities]
            if missing:
                raise ValidationFailedError(
                    f"the key may not {', '.join(missing)}: make it with 'Read and Write' access"
                )
            if session.name_prefix and not PREFIX.startswith(session.name_prefix):
                raise ValidationFailedError(
                    "the key is limited to a folder; make it without 'File name prefix'"
                )
            with tempfile.TemporaryDirectory() as tmp:
                test = Path(tmp) / "key-test.txt"
                test.write_text(
                    f"CosmicTrading off-site copy: the key test of {now:%d %b %Y %H:%M} UTC\n"
                )
                tested = b2.upload(
                    session, test, f"{PREFIX}key-test-{now:%Y%m%dT%H%M%SZ}.txt", client
                )
    except b2.B2Error as exc:
        raise ValidationFailedError(str(exc)) from None
    warnings = tuple(
        f"it may also {words}" for cap, words in RISKY.items() if cap in session.capabilities
    )
    return KeyCheck(session.bucket_id, session.bucket_name, session.capabilities, warnings, tested)


async def current(conn: AsyncConnection) -> OffsiteKey | None:
    row = (
        await conn.execute(select(ops_offsite_keys).where(ops_offsite_keys.c.removed_at.is_(None)))
    ).first()
    if row is None:
        return None
    return OffsiteKey(row.id, row.last4, row.bucket_name, tuple(row.capabilities), row.set_at)


async def _remove(conn: AsyncConnection, *, user_id: Any, now: datetime) -> uuid.UUID | None:
    gone: uuid.UUID | None = await conn.scalar(
        update(ops_offsite_keys)
        .where(ops_offsite_keys.c.removed_at.is_(None))
        .values(removed_at=now, removed_by=user_id)
        .returning(ops_offsite_keys.c.id)
    )
    return gone


async def set_key(
    conn: AsyncConnection,
    settings: Settings,
    key_id: str,
    key: str,
    check: KeyCheck,
    *,
    actor: Actor,
    user_id: Any,
    now: datetime,
) -> OffsiteKey:
    """Keep the checked key, sealed, in place of the one in use (kept, marked removed)."""
    key_id, key = key_id.strip(), key.strip()
    await _remove(conn, user_id=user_id, now=now)
    row_id = uuid7()
    nonce, ciphertext = Sealer(settings, PURPOSE).seal(
        json.dumps({"key_id": key_id, "key": key}), _bound(row_id)
    )
    await conn.execute(
        ops_offsite_keys.insert().values(
            id=row_id,
            nonce=nonce,
            ciphertext=ciphertext,
            last4=key_id[-4:],
            bucket_id=check.bucket_id,
            bucket_name=check.bucket_name,
            capabilities=list(check.capabilities),
            set_at=now,
            set_by=user_id,
        )
    )
    await _write(
        conn,
        row_id,
        Copy("TEST", None, True, check.tested.bytes, None, check.tested.retain_until),
        now,
    )
    await resolve_by_key(conn, dedup_key=FAILED, now=now, resolution="a new B2 key was set")
    await record(
        conn,
        action="ops.offsite_key_set",
        actor=actor,
        occurred_at=now,
        entity_type="ops_offsite_keys",
        entity_id=row_id,
        payload={
            "key_id_ends_with": key_id[-4:],
            "bucket": check.bucket_name,
            "capabilities": list(check.capabilities),
            "warnings": list(check.warnings),
        },
    )
    found = await current(conn)
    assert found is not None
    return found


async def remove(conn: AsyncConnection, *, actor: Actor, user_id: Any, now: datetime) -> bool:
    gone = await _remove(conn, user_id=user_id, now=now)
    if gone is not None:
        for key in KEYS:  # no copy is made any more: none can fail or be late
            await resolve_by_key(conn, dedup_key=key, now=now, resolution="the B2 key was removed")
        await record(
            conn,
            action="ops.offsite_key_removed",
            actor=actor,
            occurred_at=now,
            entity_type="ops_offsite_keys",
            entity_id=gone,
            payload={},
        )
    return gone is not None


async def _opened(conn: AsyncConnection, settings: Settings) -> tuple[uuid.UUID, str, str] | None:
    row = (
        await conn.execute(
            select(
                ops_offsite_keys.c.id, ops_offsite_keys.c.nonce, ops_offsite_keys.c.ciphertext
            ).where(ops_offsite_keys.c.removed_at.is_(None))
        )
    ).first()
    if row is None:
        return None
    plain = Sealer(settings, PURPOSE).open(row.nonce, row.ciphertext, _bound(row.id))
    if plain is None:
        return None
    opened = json.loads(plain)
    return row.id, str(opened["key_id"]), str(opened["key"])


# ---- the copy -------------------------------------------------------------------------------


async def _write(conn: AsyncConnection, key_row: uuid.UUID, copy: Copy, now: datetime) -> None:
    await conn.execute(
        ops_offsite_copies.insert().values(
            id=uuid7(),
            key_id=key_row,
            kind=copy.kind,
            stem=copy.stem,
            at=now,
            ok=copy.ok,
            bytes=copy.bytes,
            stored_bytes=copy.stored_bytes,
            retain_until=copy.retain_until,
            seconds=None if copy.seconds is None else Decimal(f"{copy.seconds:.3f}"),
            error=None if copy.ok else (copy.error or "failed")[:300],
        )
    )


async def recent(
    conn: AsyncConnection, kind: str, *, limit: int = IN_A_ROW, ok: bool | None = None
) -> list[Any]:
    """The newest tries of a kind for the key in use, newest first."""
    q = (
        select(ops_offsite_copies)
        .join(ops_offsite_keys, ops_offsite_keys.c.id == ops_offsite_copies.c.key_id)
        .where(ops_offsite_keys.c.removed_at.is_(None), ops_offsite_copies.c.kind == kind)
    )
    if ok is not None:
        q = q.where(ops_offsite_copies.c.ok.is_(ok))
    return list(await conn.execute(q.order_by(desc(ops_offsite_copies.c.at)).limit(limit)))


def _alone(work: Any, *args: Any) -> Copy | None:
    """Run one copy or read-back in this thread, unless another is still running (None)."""
    if not _BUSY.acquire(blocking=False):
        return None
    try:
        copy: Copy = work(*args)
        return copy
    finally:
        _BUSY.release()


def _waits(tries: list[Any], kind: str, now: datetime) -> bool:
    """Two failed tries in a row (newest first): the next waits ``WAIT_AFTER``."""
    failing = len(tries) >= IN_A_ROW and not any(t.ok for t in tries)
    return failing and now - tries[0].at < WAIT_AFTER[kind]


def _upload_set(key_id: str, key: str, directory: Path, stem: str, stop_at: float) -> Copy:
    started = time.monotonic()
    total, until = 0, None
    try:
        with b2.new_client() as client:
            session = b2.authorize(key_id, key, client)
            there = b2.held(session, f"{PREFIX}{stem}/", client)
            for path in set_paths(directory, stem):
                name = f"{PREFIX}{stem}/{path.name}"
                sha1 = b2.sha1_of(path)
                size = path.stat().st_size
                if there.get(name) == (size, sha1):  # sent by an earlier try: kept, locked
                    total += size
                    continue
                stored = b2.upload(session, path, name, client, sha1=sha1, stop_at=stop_at)
                total += stored.bytes
                until = until or stored.retain_until
            try:
                kept: int | None = b2.stored_bytes(session, PREFIX, client)
            except b2.B2Error as exc:  # the copy is made; only its total is unknown
                log.warning("offsite_total_unread", error=str(exc))
                kept = None
    except Exception as exc:  # recorded as a failed try, never raised out of the job
        return Copy("UPLOAD", stem, False, seconds=time.monotonic() - started, error=_words(exc))
    return Copy("UPLOAD", stem, True, total, kept, until, time.monotonic() - started)


def _verify_set(key_id: str, key: str, directory: Path, stem: str, stop_at: float) -> Copy:
    started = time.monotonic()
    total = 0
    try:
        with b2.new_client() as client:
            session = b2.authorize(key_id, key, client)
            for path in set_paths(directory, stem):
                mine = b2.sha256_of(path)
                theirs, size = b2.download_sha256(
                    session, f"{PREFIX}{stem}/{path.name}", client, stop_at=stop_at
                )
                if theirs != mine:
                    return Copy(
                        "VERIFY",
                        stem,
                        False,
                        seconds=time.monotonic() - started,
                        error=f"{path.name} read back from B2 differs from the set here",
                    )
                total += size
    except Exception as exc:  # recorded as a failed try, never raised out of the job
        return Copy("VERIFY", stem, False, seconds=time.monotonic() - started, error=_words(exc))
    return Copy("VERIFY", stem, True, total, seconds=time.monotonic() - started)


async def run(db: Any, settings: Settings, directory: Path, now: datetime) -> str:
    """One look (the worker, every five minutes): copy the newest complete set if it is not
    outside yet, or read the last copy back once a month; only while gold is closed. Then the
    alarms. The network work runs in a thread, outside any transaction."""
    if _BUSY.locked():
        return STILL_RUNNING
    async with db.connect() as conn:
        opened = await _opened(conn, settings)
        uploaded = await recent(conn, "UPLOAD", limit=1, ok=True)
        verified = await recent(conn, "VERIFY", limit=1, ok=True)
        upload_tries = await recent(conn, "UPLOAD")
        verify_tries = await recent(conn, "VERIFY")
    if opened is None:
        async with db.transaction() as conn:
            await alarms(conn, now)
        return "no B2 key"
    key_row, key_id, key = opened
    report = await asyncio.to_thread(read_backups, directory, now)
    newest = report.newest
    last_stem = uploaded[0].stem if uploaded else None
    copy: Copy | None = None
    said = "nothing to do"
    until = closed_until(now)
    if until is None or until - now < CLOSED_AHEAD:
        said = "waits for gold's break (the home line is the trading computer's)"
    else:
        stop_at = time.monotonic() + (until - STOP_BEFORE - now).total_seconds()
        ready = (
            newest is not None and not newest.problems and now - newest.created_at >= WRITING_GRACE
        )
        due: tuple[Any, str] | None = None
        if ready and newest is not None and (last_stem is None or newest.stem > last_stem):
            due = (_upload_set, newest.stem) if not _waits(upload_tries, "UPLOAD", now) else None
            said = "waits after two failed tries" if due is None else said
        elif (
            last_stem is not None
            and (not verified or now - verified[0].at >= VERIFY_EVERY)
            and all(p.exists() for p in set_paths(directory, last_stem))
            and not _waits(verify_tries, "VERIFY", now)
        ):
            due = (_verify_set, last_stem)
        if due is not None:
            copy = await asyncio.to_thread(_alone, due[0], key_id, key, directory, due[1], stop_at)
            if copy is None:
                return STILL_RUNNING
    async with db.transaction() as conn:
        if copy is not None:
            await _write(conn, key_row, copy, now)
            said = f"{copy.kind.lower()} of {copy.stem}: " + (
                "ok" if copy.ok else f"failed ({copy.error})"
            )
            log.info(
                "offsite_copy",
                kind=copy.kind,
                stem=copy.stem,
                ok=copy.ok,
                bytes=copy.bytes,
                seconds=copy.seconds,
                error=copy.error,
            )
        await alarms(conn, now)
    return said


# ---- the alarms -----------------------------------------------------------------------------


def _gb(n: int) -> str:
    return f"{n / 1_000_000_000:.1f} GB"


async def _alarm(conn: AsyncConnection, key: str, alert: Alert | None, now: datetime) -> None:
    if alert is None:
        await resolve_by_key(conn, dedup_key=key, now=now, resolution="checked: ok")
    else:
        await raise_incident(conn, dedup_key=key, category=Category.OPS, alert=alert, now=now)


def _failed_alert(tries: list[Any], what: str, title: str) -> Alert | None:
    if len(tries) < IN_A_ROW or any(t.ok for t in tries):
        return None
    return Alert(
        title=title,
        severity="WARNING",
        what_happened=f"The {what} failed {len(tries)} times in a row; the last: {tries[0].error}.",
        verified="Tried by the worker while gold was closed; each try is recorded.",
        uncertain="Whether B2, the home internet or the key is at fault.",
        risk_now="The backups here are fine; only the copy outside the house is not "
        "current. If this server's disk and the workstation were lost together, the "
        "newest copy outside would be older.",
        action_taken="It tries again in five minutes while gold is closed, then at its next break.",
        owner_action="Nothing if it ends by itself; if B2 refused the key, make a new one "
        "and type it on the System health page.",
    )


async def alarms(conn: AsyncConnection, now: datetime) -> None:
    """Raise or resolve each off-site alarm from the recorded tries (no key: none)."""
    key = await current(conn)
    if key is None:
        for k in KEYS:
            await resolve_by_key(conn, dedup_key=k, now=now, resolution="no B2 key in use")
        return
    await _alarm(
        conn,
        FAILED,
        _failed_alert(
            await recent(conn, "UPLOAD"), "copy to B2", "The off-site backup copy failed"
        ),
        now,
    )
    await _alarm(
        conn,
        UNREADABLE,
        _failed_alert(
            await recent(conn, "VERIFY"),
            "monthly read-back of the B2 copy",
            "The off-site backup copy could not be read back",
        ),
        now,
    )
    done = await recent(conn, "UPLOAD", limit=1, ok=True)
    made = None if not done else parse_stem(f"{done[0].stem}.")
    since = key.set_at if made is None else made[1]
    old: Alert | None = None
    if now - since > STALE:
        hours = int((now - since).total_seconds() // 3600)
        old = Alert(
            title="No new off-site backup copy for 2 days",
            severity="CRITICAL",
            what_happened="No backup set made in the last "
            f"{hours} h is in your B2 bucket"
            + (f"; the newest there is {done[0].stem}." if done else "; none is there yet."),
            verified="Read from the off-site copy's record.",
            uncertain="Whether the copy failed (its own alarm says so) or the nightly backup "
            "itself stopped (the backup alarm says so).",
            risk_now="If this server's disk and the workstation were lost together, a "
            f"restore would lose up to {hours} h of records.",
            action_taken="The worker tries at each break of gold.",
            owner_action="Tell me.",
        )
    await _alarm(conn, OLD, old, now)
    kept = done[0].stored_bytes if done else None
    full: Alert | None = None
    if kept is not None and kept >= FULL_AT:
        full = Alert(
            title=f"Your B2 bucket holds {_gb(kept)}",
            severity="WARNING",
            what_happened=f"The backup copies in B2 take {_gb(kept)}; B2's free space is "
            "10 GB, and what happens past it without a card is not documented.",
            verified="Read from B2's list of the stored files after the last copy.",
            uncertain="How fast it grows (about 0.3 GB a day; B2 deletes each after 15 days).",
            risk_now="A copy could be refused once the bucket is full.",
            action_taken="None.",
            owner_action="Tell me: fewer days kept, or a card on the B2 account.",
        )
    await _alarm(conn, FULL, full, now)
