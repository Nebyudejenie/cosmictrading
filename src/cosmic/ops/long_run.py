"""Long-run health (S141e, the owner's request of 2026-12-11): an alarm well before a limit runs
out, not when it has.

- **The disk:** sampled every hour (``ops_samples``), its growth over ``TREND_OVER`` drawn as a
  line, and the days until it is ``FULL_AT`` used (the release refuses from there): a WARNING when
  fewer than ``DISK_WARN_DAYS``, CRITICAL under ``DISK_CRIT_DAYS``. The old programs of every
  release fill it most (``deploy.sh`` now removes all but the last three).
- **The database's size:** sampled every hour beside it (it lives on the same disk).
- **Expiry dates:** the domain's (its registry's RDAP record) and the public site's certificate's
  (a handshake), read once a day; the Cloudflare access token's, entered by the owner (it cannot be
  read without its secret). A WARNING and then a CRITICAL at ``EXPIRY_DAYS`` before each.
- **The AI second opinions' approvals** (30 days at most): a WARNING ``AI_WARN`` before the last
  one lapses, since the opinions then stop without a word.
- **Telegram's own sending** stopped (``watchdog.not_well``): a CRITICAL here, for the portal; the
  outside watchdog tells the owner by email at the same time."""

from __future__ import annotations

import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.ai.registry import load_registry
from cosmic.core.config import Settings
from cosmic.db.schema import ops_samples
from cosmic.db.schema_ai import ai_model_approvals, ai_provider_attestations
from cosmic.notify.alerts import Alert
from cosmic.ops import watchdog
from cosmic.ops.incidents import Category, raise_incident, resolve_by_key
from cosmic.sources.connectors import expiry

SAMPLE_EVERY = timedelta(minutes=55)
EXPIRY_EVERY = timedelta(hours=23)
KEEP = timedelta(days=366)
TREND_OVER = timedelta(days=14)
# A release is refused from 85 % used as ``df`` counts it (deploy/vm/verify.sh): used over used
# and available, root's reserve left out (``sample`` stores that size), rounded up, so it says
# 85 % from just above 84 %.
FULL_AT = Decimal("0.84")
FULL_WORDS = "85 % (where a release is refused)"
SAMPLED = ("disk_used_bytes", "disk_total_bytes", "database_bytes")
READ_DAILY = ("domain_expires_at", "certificate_expires_at")  # the owner's typed date is kept
DISK_WARN_DAYS = 60
DISK_CRIT_DAYS = 21
EXPIRY_DAYS = {  # (WARNING, CRITICAL) days before
    "domain_expires_at": (45, 14),
    "certificate_expires_at": (14, 5),
    "access_token_expires_at": (45, 14),
}
WORDS = {
    "domain_expires_at": "the domain name",
    "certificate_expires_at": "the site's certificate",
    "access_token_expires_at": "the Cloudflare access token (the bridge's internet way and "
    "releases use it)",
}
AI_WARN = timedelta(days=7)
TELEGRAM = "notify.telegram_failing"
DISK = "ops.disk_trend"


@dataclass(frozen=True)
class DiskForecast:
    used: int
    total: int
    per_day: Decimal | None  # bytes a day over ``TREND_OVER``; None until a day of samples
    days_left: int | None  # until ``FULL_AT`` used; None when not growing or not known yet

    @property
    def used_pct(self) -> Decimal:
        return (Decimal(self.used) / Decimal(self.total) * 100).quantize(Decimal("0.1"))


def growth(points: list[tuple[datetime, Decimal]]) -> Decimal | None:
    """The least-squares growth a day of ``points`` (time, value), or None without a day's span."""
    if len(points) < 2 or points[-1][0] - points[0][0] < timedelta(days=1):
        return None
    t0 = points[0][0]
    xs = [Decimal(str((t - t0).total_seconds() / 86_400)) for t, _ in points]
    ys = [v for _, v in points]
    n = Decimal(len(points))
    mx, my = sum(xs) / n, sum(ys) / n
    var = sum((x - mx) ** 2 for x in xs)
    if var == 0:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / var


def days_until_full(used: int, total: int, per_day: Decimal | None) -> int | None:
    if per_day is None or per_day <= 0 or total <= 0:
        return None
    room = FULL_AT * total - used
    return max(0, int(room / per_day)) if room > 0 else 0


async def _latest(conn: AsyncConnection, what: str) -> tuple[datetime, Decimal] | None:
    row = (
        await conn.execute(
            select(ops_samples.c.taken_at, ops_samples.c.value)
            .where(ops_samples.c.what == what)
            .order_by(ops_samples.c.taken_at.desc())
            .limit(1)
        )
    ).first()
    return None if row is None else (row.taken_at, Decimal(row.value))


async def sample(conn: AsyncConnection, settings: Settings, now: datetime) -> bool:
    """The disk and the database now, once an hour; the samples and the dates read daily older
    than ``KEEP`` dropped, never the access token's date the owner typed (the review). The disk's
    size is the one ``df`` counts: used and available, root's reserve left out."""
    last = await _latest(conn, "disk_used_bytes")
    if last is not None and now - last[0] < SAMPLE_EVERY:
        return False
    usage = shutil.disk_usage(settings.data_path)
    size = await conn.scalar(text("SELECT pg_database_size(current_database())"))
    for what, value in (
        ("disk_used_bytes", usage.used),
        ("disk_total_bytes", usage.used + usage.free),
        ("database_bytes", int(size or 0)),
    ):
        await conn.execute(ops_samples.insert().values(what=what, taken_at=now, value=value))
    await conn.execute(
        delete(ops_samples).where(
            ops_samples.c.what.in_(SAMPLED + READ_DAILY), ops_samples.c.taken_at < now - KEEP
        )
    )
    return True


async def disk_forecast(conn: AsyncConnection, now: datetime) -> DiskForecast | None:
    used = await _latest(conn, "disk_used_bytes")
    total = await _latest(conn, "disk_total_bytes")
    if used is None or total is None:
        return None
    rows = await conn.execute(
        select(ops_samples.c.taken_at, ops_samples.c.value)
        .where(
            ops_samples.c.what == "disk_used_bytes",
            ops_samples.c.taken_at >= now - TREND_OVER,
        )
        .order_by(ops_samples.c.taken_at)
    )
    per_day = growth([(r.taken_at, Decimal(r.value)) for r in rows])
    return DiskForecast(
        int(used[1]), int(total[1]), per_day, days_until_full(int(used[1]), int(total[1]), per_day)
    )


async def expiries_due(
    conn: AsyncConnection, settings: Settings, now: datetime
) -> list[tuple[str, Callable[[], Awaitable[datetime | None]]]]:
    """The expiry dates to read again now (once a day): what, and how. Read outside any
    transaction (they are network calls), then stored with ``store_expiries``."""
    host = expiry.public_host(list(settings.allowed_hosts))
    if host is None:
        return []
    readers: dict[str, Callable[[], Awaitable[datetime | None]]] = {
        "domain_expires_at": lambda: expiry.domain_expiry(expiry.registered_domain(host)),
        "certificate_expires_at": lambda: expiry.certificate_expiry(host),
    }
    due = []
    for what, reader in readers.items():
        last = await _latest(conn, what)
        if last is None or now - last[0] >= EXPIRY_EVERY:
            due.append((what, reader))
    return due


async def store_expiries(
    conn: AsyncConnection, found: dict[str, datetime | None], now: datetime
) -> None:
    for what, when in found.items():
        if when is not None:  # not read: never a guessed date
            await conn.execute(
                ops_samples.insert().values(what=what, taken_at=now, value=int(when.timestamp()))
            )


async def set_access_token_expiry(conn: AsyncConnection, day: datetime, now: datetime) -> None:
    """The Cloudflare access token's expiry, as the owner read it in Cloudflare."""
    await conn.execute(
        ops_samples.insert().values(
            what="access_token_expires_at", taken_at=now, value=int(day.timestamp())
        )
    )


async def expiries(conn: AsyncConnection) -> dict[str, datetime | None]:
    out: dict[str, datetime | None] = {}
    for what in EXPIRY_DAYS:
        last = await _latest(conn, what)
        out[what] = None if last is None else datetime.fromtimestamp(float(last[1]), UTC)
    return out


async def ai_approval_ends(
    conn: AsyncConnection, settings: Settings, now: datetime
) -> datetime | None:
    """When the AI second opinions stop if nothing is renewed (the review): the latest end of an
    approved model's route, each ending at its model approval's review date and, for a provider
    that needs one, at its owner's free-plan attestation. ``now`` when models are approved but no
    route can work any more; None when no model is approved (no AI in use)."""
    providers = load_registry(settings)
    rows = list(
        await conn.execute(
            select(
                ai_model_approvals.c.provider_key,
                ai_model_approvals.c.model_id,
                ai_model_approvals.c.review_expires_at,
            ).where(ai_model_approvals.c.revoked_at.is_(None))
        )
    )
    if not rows:
        return None
    attested: dict[str, datetime | None] = {}
    ends: datetime | None = None
    for r in rows:
        p = providers.get(r.provider_key)
        if p is None or not p.enabled or not p.model_allowed_by_pattern(r.model_id):
            continue
        end: datetime = r.review_expires_at
        if p.requires_attestation:
            if p.key not in attested:
                attested[p.key] = await conn.scalar(
                    select(func.max(ai_provider_attestations.c.expires_at)).where(
                        ai_provider_attestations.c.provider_key == p.key,
                        ai_provider_attestations.c.revoked_at.is_(None),
                    )
                )
            free_until = attested[p.key]
            if free_until is None:
                continue  # no attestation ever: this route cannot work
            end = min(end, free_until)
        ends = end if ends is None else max(ends, end)
    return ends if ends is not None and ends > now else now


async def _alarm(
    conn: AsyncConnection, key: str, alert: Alert | None, now: datetime, **detail: Any
) -> None:
    if alert is None:
        await resolve_by_key(conn, dedup_key=key, now=now, resolution="checked: in good time")
    else:
        await raise_incident(
            conn, dedup_key=key, category=Category.OPS, alert=alert, now=now, detail=detail
        )


async def check(conn: AsyncConnection, settings: Settings, now: datetime) -> None:
    """Every alarm of this module, raised or resolved from what is known now."""
    disk = await disk_forecast(conn, now)
    alert = None
    if disk is not None and disk.days_left is not None and disk.days_left < DISK_WARN_DAYS:
        per_gb = (disk.per_day or Decimal(0)) / Decimal(1_073_741_824)
        alert = Alert(
            title=f"The disk will be {FULL_WORDS} full in about {disk.days_left} days",
            severity="CRITICAL" if disk.days_left < DISK_CRIT_DAYS else "WARNING",
            what_happened=f"The server's disk is {disk.used_pct} % used and grows about "
            f"{per_gb:.2f} GB a day (the last 14 days).",
            verified="Measured by the worker every hour.",
            uncertain="Whether the growth goes on at this pace.",
            risk_now="At 85 % a release is refused; a full disk can stop the database and the "
            "backups.",
            action_taken="Each release now removes the old programs but the last three.",
            owner_action="Tell me: old files are cleared in minutes, or the disk is grown.",
        )
    await _alarm(conn, DISK, alert, now)
    for what, when in (await expiries(conn)).items():
        warn, crit = EXPIRY_DAYS[what]
        left = None if when is None else (when - now).days
        alert = None
        if left is not None and left < warn:
            alert = Alert(
                title=f"{WORDS[what][0].upper()}{WORDS[what][1:]} expires in {max(left, 0)} days",
                severity="CRITICAL" if left < crit else "WARNING",
                what_happened=f"{WORDS[what][0].upper()}{WORDS[what][1:]} expires on "
                f"{when:%d %b %Y}.",
                verified="Read from its own record.",
                uncertain="Whether it renews by itself before then.",
                risk_now="When it runs out, the site, the bridge's internet way or releases "
                "stop working.",
                action_taken="Nothing can renew it from here.",
                owner_action="Renew it (or tell me, and I say how).",
            )
        await _alarm(conn, f"ops.expiry:{what}", alert, now, expires=str(when))
    ends = await ai_approval_ends(conn, settings, now)
    alert = None
    if ends is not None and ends - now < AI_WARN:
        ended = ends <= now
        alert = Alert(
            title="The AI second opinions have stopped"
            if ended
            else "The AI second opinions stop soon",
            severity="WARNING",
            what_happened="No approved AI model can be asked any more: its approval's review "
            "or its provider's free-plan attestation has ended."
            if ended
            else f"The last approved AI model's review or its provider's free-plan attestation "
            f"ends on {ends:%d %b %H:%M} UTC.",
            verified="Read from the AI approvals.",
            uncertain="Nothing.",
            risk_now="The free AI second opinions then stop without a word; the robots go on "
            "without them.",
            action_taken="None.",
            owner_action="Renew the model's review or the free-plan attestation on the AI page "
            "with your code (30 days).",
        )
    await _alarm(conn, "ops.expiry:ai_approval", alert, now, ends=str(ends))
    stopped = await watchdog.not_well(conn, now)
    alert = None
    if stopped:
        alert = Alert(
            title="Telegram messages are not being sent",
            severity="CRITICAL",
            what_happened="; ".join(stopped) + ".",
            verified="Read from the messages waiting to be sent.",
            uncertain="Whether Telegram or the bot's token is at fault.",
            risk_now="You hear no alarm on Telegram meanwhile.",
            action_taken="The outside watchdog is told, and it tells you by email.",
            owner_action="Tell me; if Telegram says your bot was blocked or its token "
            "changed, say so.",
        )
    await _alarm(conn, TELEGRAM, alert, now)
