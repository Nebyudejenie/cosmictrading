"""System health (S141e, the owner's request of 2026-12-11): one page, green or red for each part
of the system, with the time of its last good signal. Read-only; every part says why it is red,
and what to do, in a few words."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import and_, desc, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.config import Settings
from cosmic.core.logs import get_logger
from cosmic.db.schema import incidents, notifications, worker_heartbeats
from cosmic.db.schema_execution import reconciliation_runs
from cosmic.db.schema_gold import gold_hfm_decisions
from cosmic.db.schema_trading import accounts, bridge_fast, bridge_state
from cosmic.gold import controls, golds_clock_view, hfm_demo, loss_lock, robot_setup, sim
from cosmic.market import gold_holidays
from cosmic.market.jobs import LANE_SILENT, LANE_VERSION
from cosmic.notify.categories import MUTED, QUIET
from cosmic.ops import long_run, offsite, watchdog
from cosmic.ops.backups import parse_stem
from cosmic.trading.accounts import get_account
from cosmic.trading.brokers import mt5_bridge
from cosmic.trading.brokers.hfm_trade_check import session_closed

log = get_logger(__name__)

WORKER_FRESH = timedelta(seconds=60)
BOT_FRESH = timedelta(seconds=120)
REPORT_FRESH = timedelta(seconds=15)
LANE_FRESH = timedelta(seconds=2)
RECONCILED = timedelta(minutes=10)
MORNING = timedelta(hours=26)
BACKUP_FRESH = timedelta(hours=26)
DRILL_DUE = timedelta(days=35)
WATCHDOG_FRESH = timedelta(minutes=3)
HOME_FRESH = timedelta(days=3)  # the workstation may be off for a day or two
DECIDES = {"Robot A": timedelta(minutes=17), "Robot B": timedelta(minutes=3)}
TERMINALS = (  # the robots' and the owner's own Exness demos
    ("exness-demo-1", "Terminal 1 · Robot B's demo"),
    ("exness-demo-2", "Terminal 2 · Robot A's demo"),
    ("exness-demo", "Terminal 3 · your Exness demo"),
)


@dataclass(frozen=True)
class Part:
    name: str
    ok: bool
    last_good: datetime | None
    detail: str


def _first_up(words: str) -> str:
    return words[:1].upper() + words[1:]


def _ago(now: datetime, at: datetime | None) -> str:
    if at is None:
        return "never"
    seconds = int((now - at).total_seconds())
    if seconds < 120:
        return f"{seconds} s ago"
    if seconds < 7200:
        return f"{seconds // 60} min ago"
    if seconds < 172_800:
        return f"{seconds // 3600} h ago"
    return f"{seconds // 86_400} days ago"


async def _beat(conn: AsyncConnection, process: str) -> tuple[datetime | None, dict[str, Any]]:
    row = (
        await conn.execute(
            select(worker_heartbeats.c.last_beat_at, worker_heartbeats.c.info)
            .where(worker_heartbeats.c.process == process)
            .order_by(desc(worker_heartbeats.c.last_beat_at))
            .limit(1)
        )
    ).first()
    return (None, {}) if row is None else (row.last_beat_at, dict(row.info or {}))


def _iso(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        when = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


async def _processes(conn: AsyncConnection, now: datetime) -> list[Part]:
    worker, info = await _beat(conn, "worker")
    bot, _ = await _beat(conn, "bot")
    out = [
        Part("Website", True, now, "this page answers"),
        Part(
            "Database",
            True,
            now,
            f"answers; {int(await conn.scalar(text('SELECT pg_database_size(current_database())')) or 0) // 1_048_576} MB",  # noqa: E501
        ),
        Part(
            "Worker (decisions, checks, reports)",
            worker is not None and now - worker <= WORKER_FRESH,
            worker,
            f"its heartbeat {_ago(now, worker)}"
            + ("" if worker is not None and now - worker <= WORKER_FRESH else ": it has stopped"),
        ),
    ]
    in_use = await watchdog.telegram_in_use(conn)
    stopped = await watchdog.not_well(conn, now)
    sent = await conn.scalar(
        select(func.max(notifications.c.sent_at)).where(
            notifications.c.channel == "TELEGRAM", notifications.c.status == "SENT"
        )
    )
    out.append(
        Part(
            "Telegram messages",
            in_use and not stopped,
            sent,
            "no owner is linked to Telegram here"
            if not in_use
            else ("; ".join(stopped) if stopped else f"the sender beat {_ago(now, bot)}")
            + f"; last message sent {_ago(now, sent)}",
        )
    )
    # The morning report counts once it reached the owner (the review): sent on Telegram where
    # an owner is linked, else written to the portal. Of its two messages (S151d), the first, the
    # robots', is the morning report.
    robots = or_(
        ~notifications.c.payload.has_key("part"),
        notifications.c.payload["part"].as_integer() == 1,
    )
    by_choice = False  # T8: the owner switched it off in Telegram, or it came in quiet hours
    if in_use:
        n = notifications.c
        at = func.coalesce(n.sent_at, n.tried_at)
        chosen = and_(n.status == "SKIPPED", n.last_error.in_((MUTED, QUIET)))
        last = (
            await conn.execute(
                select(at, n.status)
                .where(
                    n.kind == "daily_report",
                    n.channel == "TELEGRAM",
                    or_(n.status == "SENT", chosen),
                    robots,
                )
                .order_by(desc(at))
                .limit(1)
            )
        ).first()
        report, by_choice = (last[0], last[1] == "SKIPPED") if last is not None else (None, False)
    else:
        report = await conn.scalar(
            select(func.max(notifications.c.created_at)).where(
                notifications.c.kind == "daily_report",
                notifications.c.channel == "PORTAL",
                robots,
            )
        )
    out.append(
        Part(
            "Morning report",
            report is not None and now - report <= MORNING,
            report,
            f"last one {'sent' if in_use and not by_choice else 'written'} {_ago(now, report)}"
            + (", on the portal only: your choice in /alerts" if by_choice else "")
            if report is not None
            else f"none {'sent' if in_use else 'written'} yet",
        )
    )
    backups = info.get("backups") or {}
    newest = _iso((backups.get("newest") or {}).get("created_at"))
    complete = not (backups.get("newest") or {}).get("problems")
    out.append(
        Part(
            "Backups",
            newest is not None and now - newest <= BACKUP_FRESH and complete,
            newest,
            "the worker cannot read them"
            if backups.get("error")
            else f"newest {_ago(now, newest)}" + ("" if complete else ", INCOMPLETE"),
        )
    )
    drill = backups.get("drill") or {}
    drilled = _iso(drill.get("drilled_at"))
    passed = bool(drill.get("passed"))
    out.append(
        Part(
            "Restore drill (monthly)",
            drilled is not None and passed and now - drilled <= DRILL_DUE,
            drilled if passed else None,
            "never recorded"
            if drilled is None
            else f"{'passed' if passed else 'FAILED'} {_ago(now, drilled)}"
            + ('; due: say "run the backup test"' if now - drilled > DRILL_DUE else ""),
        )
    )
    return out


def terminal_part(
    label: str, at: datetime | None, lane: datetime | None, snap: Any, now: datetime
) -> Part:
    """A terminal is green only when MT5 would take an order sent now: its report is fresh, MT5
    is linked to the broker with Algo Trading on, and its fast lane (a bridge that has one) has
    asked within ``LANE_SILENT``, as its alarm judges it. The review: a fresh report alone showed
    green while Algo Trading was off or the lane silent, and no robot could send an order."""
    fresh = at is not None and now - at <= REPORT_FRESH
    snap = snap if isinstance(snap, dict) else {}
    off = mt5_bridge.trading_off(snap) if fresh else None
    version = str(snap.get("version") or "0")
    has_lane = lane is not None and version.isdigit() and int(version) >= LANE_VERSION
    silent = fresh and has_lane and lane is not None and now - lane > LANE_SILENT
    quick = lane is not None and now - lane <= LANE_FRESH
    detail = (
        f"its report {_ago(now, at)}; its fast lane "
        + (f"{_ago(now, lane)}" if lane is not None else "never")
        + ("" if quick or not fresh else " (orders wait for it)")
    )
    if off is not None:
        detail += f"; {off}: MT5 refuses every order"
    elif silent:
        detail += ": silent, no order can leave"
    return Part(label, fresh and off is None and not silent, at, detail)


async def _share_robots(conn: AsyncConnection) -> list[robot_setup.Spec]:
    """Robots C and D whose own demo account is open: before that, their terminal and books are
    not set up yet, which is no fault."""
    listed = {bridge for bridge, _ in TERMINALS}
    return [
        spec
        for spec in robot_setup.robots()
        if spec.bridge not in listed and await robot_setup.own_account(conn, spec) is not None
    ]


async def _terminals(conn: AsyncConnection, now: datetime) -> list[Part]:
    reports = {
        r.bridge: (r.received_at, r.snapshot)
        for r in await conn.execute(
            select(bridge_state.c.bridge, bridge_state.c.received_at, bridge_state.c.snapshot)
        )
    }
    lanes = {
        r.bridge: r.received_at
        for r in await conn.execute(select(bridge_fast.c.bridge, bridge_fast.c.received_at))
    }
    out = []
    own = [
        (s.bridge, f"{s.terminal.capitalize()} · {s.name}'s demo")
        for s in await _share_robots(conn)
    ]
    for bridge, label in (*TERMINALS, *own):
        at, snap = reports.get(bridge, (None, None))
        out.append(terminal_part(label, at, lanes.get(bridge), snap, now))
    return out


def prices_part(price: Any, why: str, now: datetime) -> tuple[Part, bool]:
    """Exness gold prices, and whether the market is closed now. No new price for 5 minutes is
    "closed" only when gold's calendars say so (the weekend, the daily break, a holiday: SH-1); in
    market hours it is a stalled feed (the review). A silent bridge is red too."""
    quiet = why == sim.MARKET_CLOSED
    holiday = gold_holidays.at(now) if quiet else None
    closed = holiday is not None or (quiet and session_closed(now) is not None)
    stalled = quiet and not closed
    if price is not None:
        detail = "fresh"
    elif holiday is not None:
        detail = f"gold is closed for {holiday.name} until {holiday.end:%d %b %H:%M} UTC"
    elif stalled:
        detail = "no new price for 5 minutes while the market should be open: the feed has stalled"
    else:
        detail = sim.FEED_WORDS.get(why, why)
    at = price.at if price is not None else None
    return Part("Exness gold prices", price is not None or closed, at, detail), closed


def books_part(label: str, newest: Any, good: Any, now: datetime) -> Part:
    """A robot's books against Exness: green when the newest check matched within
    ``RECONCILED`` (a later failed check is red at once: the review), with the last match."""
    at = good.started_at if good is not None else None
    matched = (
        newest is not None and newest.status == "PASSED" and now - newest.started_at <= RECONCILED
    )
    failed = newest is not None and newest.status != "PASSED"
    return Part(
        f"{label}'s books against Exness",
        matched,
        at,
        f"last match {_ago(now, at)}"
        + (f"; the newest check {_ago(now, newest.started_at)}: {newest.status}" if failed else ""),
    )


def once_a_day(name: str, since: datetime, last: datetime | None, now: datetime) -> Part:
    """Gold's Clock writes one decision on each day gold trades, its BUY or why there was none
    (GC-3): red while the newest of them is missing. ``since``: its START."""
    coming = f"its next BUY is due {golds_clock_view.next_words(now)}"
    day = golds_clock_view.missed(since, last, now)
    if day is not None:
        why = f"no decision on {day:%a %d %b}: it did not look at 11:00 New York"
        return Part(name, False, last, f"{why}; {coming}")
    said = f"started {_ago(now, since)}" if last is None else f"last decision {_ago(now, last)}"
    return Part(name, True, last, f"{said}; {coming}")


async def _market_and_robots(conn: AsyncConnection, now: datetime) -> list[Part]:
    price, why = await sim.feed(conn, now)
    prices, closed = prices_part(price, why, now)
    out = [prices]
    for spec in robot_setup.robots():
        running = await robot_setup.running(conn, now, spec)
        if not running:
            out.append(Part(spec.name, True, None, "not started"))
            continue
        m = running[0]
        ctl = await controls.get(conn, m.id)
        last = await conn.scalar(
            select(func.max(gold_hfm_decisions.c.at)).where(gold_hfm_decisions.c.mandate_id == m.id)
        )
        if ctl is not None and ctl.status != controls.RUNNING:
            out.append(Part(spec.name, True, last, f"{ctl.status.lower()}: {ctl.status_reason}"))
            continue
        # its account's lock (R08): it decides, and every entry is refused
        locked = await loss_lock.of(conn, m.account_id)
        if locked is not None:
            out.append(Part(spec.name, False, last, locked.words))
            continue
        # its money too small for its smallest trade: it decides, and can open nothing
        still = await hfm_demo.stands_still(
            conn, m, await get_account(conn, account_id=m.account_id), now
        )
        if still is not None:
            out.append(Part(spec.name, False, last, f"stands still: {still}"))
            continue
        if spec.profile is not None and spec.profile.clock:
            out.append(once_a_day(spec.name, m.granted_at, last, now))
            continue
        due = DECIDES.get(spec.name, timedelta(minutes=17))
        if spec.profile is not None and last is None and now - m.granted_at <= due:
            # Robots C and D just started: no fault before their first candle has completed
            words = f"started {_ago(now, m.granted_at)}; it decides at the next 15-minute candle"
            out.append(Part(spec.name, True, None, words))
            continue
        deciding = last is not None and now - last <= due
        out.append(
            Part(
                spec.name,
                deciding or closed,
                last,
                f"last decision {_ago(now, last)}"
                + ("" if deciding or closed else ": it has stopped deciding")
                + (" (the market is closed)" if closed else ""),
            )
        )
    books = [("exness-demo-1", "Robot B"), ("exness-demo-2", "Robot A")]
    books += [(s.alias, s.name) for s in await _share_robots(conn)]
    for alias, label in books:
        runs = (
            select(reconciliation_runs.c.started_at, reconciliation_runs.c.status)
            .join(accounts, accounts.c.id == reconciliation_runs.c.account_id)
            .where(accounts.c.alias == alias)
            .order_by(desc(reconciliation_runs.c.started_at), desc(reconciliation_runs.c.id))
            .limit(1)
        )
        newest = (await conn.execute(runs)).first()
        good = (await conn.execute(runs.where(reconciliation_runs.c.status == "PASSED"))).first()
        out.append(books_part(label, newest, good, now))
    return out


async def _long_run(conn: AsyncConnection, settings: Settings, now: datetime) -> list[Part]:
    out = []
    disk = await long_run.disk_forecast(conn, now)
    if disk is None:
        out.append(Part("Disk space", False, None, "not measured yet (within the hour)"))
    else:
        days = disk.days_left
        gb = (disk.per_day or Decimal(0)) / Decimal(1_073_741_824)
        out.append(
            Part(
                "Disk space",
                disk.used_pct < long_run.FULL_AT * 100
                and (days is None or days >= long_run.DISK_WARN_DAYS),
                now,
                f"{disk.used_pct} % used"
                + (f"; grows {gb:.2f} GB a day" if disk.per_day is not None else "")
                + (f"; 85 % in about {days} days" if days is not None else ""),
            )
        )
    for what, when in (await long_run.expiries(conn)).items():
        warn, _ = long_run.EXPIRY_DAYS[what]
        left = None if when is None else (when - now).days
        out.append(
            Part(
                _first_up(long_run.WORDS[what].split(" (")[0]),  # "The Cloudflare …"
                left is not None and left >= warn,
                now if left is not None and left >= warn else None,
                "not known yet" if when is None else f"expires {when:%d %b %Y} ({left} days)",
            )
        )
    ends = await long_run.ai_approval_ends(conn, settings, now)
    out.append(
        Part(
            "AI second opinions' approval",
            ends is None or ends - now >= long_run.AI_WARN,
            now if ends is None or ends - now >= long_run.AI_WARN else None,
            "no AI model approved"
            if ends is None
            else "stopped: no approved model can be asked"
            if ends <= now
            else f"until {ends:%d %b %Y} (a model's review or a free-plan attestation)",
        )
    )
    dog = await watchdog.current(conn)
    out.append(
        Part(
            "Outside watchdog",
            dog is not None
            and dog.last_ping_at is not None
            and now - dog.last_ping_at <= WATCHDOG_FRESH,
            None if dog is None else dog.last_ping_at,
            "not set up yet: it tells you by email if everything here stops"
            if dog is None
            else f"address …{dog.last4}; last alive signal {_ago(now, dog.last_ping_at)}"
            + (f"; {dog.last_error}" if dog.last_error else ""),
        )
    )
    critical, open_ = 0, 0
    for r in await conn.execute(
        select(incidents.c.severity).where(incidents.c.status != "RESOLVED")
    ):
        open_ += 1
        critical += int(r.severity == "CRITICAL")
    out.append(
        Part(
            "Alarms",
            critical == 0,
            now if critical == 0 else None,
            f"{open_} open, {critical} critical",
        )
    )
    return out


async def _copies(conn: AsyncConnection, now: datetime) -> list[Part]:
    """S141e2: the two copies outside this server: the owner's B2 bucket and their computer."""
    out = []
    key = await offsite.current(conn)
    if key is None:
        out.append(
            Part(
                "Off-site copy (Backblaze B2)",
                False,
                None,
                "not set up yet: type your B2 key below",
            )
        )
    else:
        done = await offsite.recent(conn, "UPLOAD", limit=1, ok=True)
        tries = await offsite.recent(conn, "UPLOAD")
        made = parse_stem(f"{done[0].stem}.") if done else None
        failing = len(tries) >= offsite.IN_A_ROW and not any(t.ok for t in tries)
        fresh = (now - made[1] <= offsite.STALE) if made else now - key.set_at <= offsite.STALE
        kept = done[0].stored_bytes if done else None
        full = kept is not None and kept >= offsite.FULL_AT
        detail = f"bucket {key.bucket_name}, key …{key.last4}; " + (
            f"newest copy {done[0].stem} (copied {_ago(now, done[0].at)})"
            if done
            else "the first copy is made in gold's next break "
            "(daily 17:00-18:00 New York, or the weekend)"
        )
        if kept is not None:
            detail += f"; {kept / 1_000_000_000:.1f} GB in B2"
        if failing:
            detail += f"; the last tries FAILED: {tries[0].error}"
        out.append(
            Part(
                "Off-site copy (Backblaze B2)",
                fresh and not failing and not full,
                done[0].at if done else None,
                detail,
            )
        )
    _, info = await _beat(conn, "worker")
    home = (info.get("backups") or {}).get("home") or {}
    copied = _iso(home.get("copied_at"))
    out.append(
        Part(
            "Copy on your computer",
            copied is not None and now - copied <= HOME_FRESH,
            copied,
            "none recorded yet"
            if copied is None
            else f"newest {home.get('stem')} (copied {_ago(now, copied)})"
            + (f"; {home['sets']} sets kept" if home.get("sets") is not None else ""),
        )
    )
    return out


async def _alone(
    conn: AsyncConnection, name: str, build: Callable[[], Awaitable[list[Part]]]
) -> list[Part]:
    """One group of parts, read inside a savepoint: a read that fails turns only this group red,
    and the page still shows the rest (the review: an unreadable risk policy failed the page)."""
    try:
        async with conn.begin_nested():
            return await build()
    except Exception as exc:  # one unreadable part never hides the others
        log.warning("system_health_part_failed", part=name, error=type(exc).__name__)
        return [Part(name, False, None, f"could not be read ({type(exc).__name__})")]


async def parts(conn: AsyncConnection, settings: Settings, now: datetime) -> list[Part]:
    return [
        *await _alone(
            conn, "Website, database, worker and Telegram", lambda: _processes(conn, now)
        ),
        *await _alone(conn, "Terminals", lambda: _terminals(conn, now)),
        *await _alone(conn, "Prices and robots", lambda: _market_and_robots(conn, now)),
        *await _alone(
            conn, "Watchdog, disk, backups and dates", lambda: _long_run(conn, settings, now)
        ),
        *await _alone(conn, "Copies outside this server", lambda: _copies(conn, now)),
    ]
