"""Assembles every job handler and periodic schedule from the domain packages."""

from __future__ import annotations

import asyncio
from functools import partial
from typing import Any

from cosmic.audit.service import verify_chain
from cosmic.core.logs import get_logger
from cosmic.notify.alerts import Alert, Severity
from cosmic.notify.outbox import notify_owners
from cosmic.notify.telegram import lessons
from cosmic.notify.telegram.screens.common import clock
from cosmic.ops import long_run, offsite, watchdog
from cosmic.ops.backup_check import KEYS as BACKUP_KEYS
from cosmic.ops.backup_check import backup_alerts
from cosmic.ops.backups import read_backups
from cosmic.ops.heartbeat import prune_stale
from cosmic.ops.incidents import Category, raise_incident, resolve_by_key
from cosmic.ops.job_health import JobBook
from cosmic.ops.resources import Pressure, disk_status, memory_status
from cosmic.reporting import daily as report
from cosmic.reporting import monitor, periodic, race, replay_watch, rule_watch, trade_watch
from cosmic.reporting.hfm_home import ADDIS
from cosmic.worker.context import WorkerContext
from cosmic.worker.queue import (
    PRIORITY_BACKGROUND,
    PRIORITY_DEFAULT,
    PRIORITY_SAFETY,
    prune_finished,
)
from cosmic.worker.registry import Periodic, Registry

log = get_logger(__name__)


def build_registry(ctx: WorkerContext) -> Registry:
    from cosmic.ai import jobs as ai_jobs
    from cosmic.gold import jobs as gold_jobs
    from cosmic.manual import jobs as manual_jobs
    from cosmic.market import jobs as market_jobs
    from cosmic.research.library import jobs as library_jobs
    from cosmic.trading import jobs as trading_jobs
    from cosmic.workforce import jobs as workforce_jobs

    registry = Registry()
    _register_ops(registry)
    _register_reports(registry)
    market_jobs.register(registry, ctx)
    trading_jobs.register(registry, ctx)
    ai_jobs.register(registry, ctx)
    workforce_jobs.register(registry, ctx)
    library_jobs.register(registry, ctx)
    gold_jobs.register(registry, ctx)
    manual_jobs.register(registry, ctx)  # S117: the owner's setups to their Telegram
    return registry


def _register_reports(registry: Registry) -> None:
    @registry.handler("notify.daily_report")
    async def daily_report(ctx: WorkerContext, _payload: dict[str, Any]) -> None:
        now = ctx.clock.now()
        if now.hour < ctx.settings.daily_report_hour_utc:
            return
        async with ctx.db.connect() as conn:
            if await report.sent_today(conn, now):
                return
            texts = await report.daily_reports(conn, now)
        async with ctx.db.transaction() as conn:  # both messages or none
            for part, text in enumerate(texts, start=1):
                await notify_owners(
                    conn,
                    kind=report.KIND,
                    payload=report.report_payload(text, part),
                    now=now,
                    dedup_key=report.dedup_key(now, part),
                )

    @registry.handler("notify.robot_race")
    async def robot_race(ctx: WorkerContext, _payload: dict[str, Any]) -> None:
        """S151f: the robots side by side, once a day, after the day's report was written; from
        the day Robot C or D first started. With the week's first one (Monday's), its picture."""
        now = ctx.clock.now()
        if now.hour < ctx.settings.daily_report_hour_utc:
            return
        told: dict[str, dict[str, Any]] = {}
        async with ctx.db.connect() as conn:
            if not await report.sent_today(conn, now) or await race.sent_since(
                conn, race.KIND, race.today(now)
            ):
                return
            rows = await race.racers(conn, now)
            if not rows:
                return
            told[race.KIND] = race.message(rows, now)
            week = race.monday(now)
            if min(r.since for r in rows) < week and not await race.sent_since(
                conn, race.CHART_KIND, week
            ):
                picture = await race.chart(conn, rows, now)
                if picture is not None:
                    told[race.CHART_KIND] = picture
        async with ctx.db.transaction() as conn:
            for kind, payload in told.items():
                await notify_owners(
                    conn,
                    kind=kind,
                    payload=payload,
                    now=now,
                    dedup_key=race.dedup_key(kind, now),
                )

    @registry.handler("notify.trade_watch")
    async def watch_trades(ctx: WorkerContext, _payload: dict[str, Any]) -> None:
        """TM-1: the robots' open trades, read once a minute between two candle closes; the owner
        is told once when one reaches +1 R, comes near its stop, or a news window starts."""
        now = ctx.clock.now()
        owners = partial(clock, now=now)  # moments in the owner's time
        async with ctx.db.connect() as conn:
            found, _ = await monitor.read(conn, now, money=False, clock=owners)
        told = trade_watch.due(found, now, owners)
        if not told:
            return
        async with ctx.db.transaction() as conn:
            for key, text in told:
                await notify_owners(
                    conn, kind=trade_watch.KIND, payload={"text": text}, now=now, dedup_key=key
                )

    @registry.handler("notify.daily_lesson")
    async def daily_lesson(ctx: WorkerContext, _payload: dict[str, Any]) -> None:
        """T8: the lesson of the day, once, at 18:00 the owner's time. A fixed text, no AI."""
        now = ctx.clock.now()
        if not lessons.AT <= now.hour < lessons.AT + lessons.LATE:
            return
        async with ctx.db.connect() as conn:
            if await race.sent_since(conn, lessons.KIND, race.today(now)):
                return
        async with ctx.db.transaction() as conn:
            await notify_owners(
                conn,
                kind=lessons.KIND,
                payload=lessons.message(lessons.number_on(now.astimezone(ADDIS).date())),
                now=now,
                dedup_key=race.dedup_key(lessons.KIND, now),
            )

    @registry.handler("notify.period_reports")
    async def period_reports(ctx: WorkerContext, _payload: dict[str, Any]) -> None:
        now = ctx.clock.now()
        for p in periodic.due_periods(now, ctx.settings.daily_report_hour_utc):
            async with ctx.db.connect() as conn:
                if await periodic.already_sent(conn, p):
                    continue
                text = await periodic.period_report(conn, p, now)
            async with ctx.db.transaction() as conn:
                await notify_owners(
                    conn,
                    kind=p.kind,
                    payload=report.report_payload(text),
                    now=now,
                    dedup_key=p.key,
                )

    @registry.handler("rehearsal.replay_watch")
    async def watch_replays(ctx: WorkerContext, _payload: dict[str, Any]) -> None:
        await replay_watch.watch(ctx.db, ctx.clock)

    @registry.handler("rehearsal.rule_watch")
    async def watch_rules(ctx: WorkerContext, _payload: dict[str, Any]) -> None:
        await rule_watch.watch(ctx.db, ctx.clock)

    registry.every(Periodic("notify.daily_report", 900, PRIORITY_DEFAULT))
    registry.every(Periodic("notify.robot_race", 300, PRIORITY_DEFAULT))
    registry.every(Periodic("notify.daily_lesson", 300, PRIORITY_BACKGROUND))
    # between two closes: Robot B decides at each minute's, Robots A, C and D at each 15th's
    registry.every(Periodic("notify.trade_watch", 60, PRIORITY_BACKGROUND, offset_seconds=30))
    registry.every(Periodic("notify.period_reports", 900, PRIORITY_DEFAULT))
    # Daily bars change once a day; every six hours tells a parting within the owner's day.
    registry.every(Periodic("rehearsal.replay_watch", 6 * 3600, PRIORITY_BACKGROUND))
    # A daily rule's record changes at most once a day.
    registry.every(Periodic("rehearsal.rule_watch", 24 * 3600, PRIORITY_BACKGROUND))


def _register_ops(registry: Registry) -> None:
    @registry.handler("ops.audit_verify")
    async def audit_verify(ctx: WorkerContext, _payload: dict[str, Any]) -> None:
        async with ctx.db.connect() as conn:
            result = await verify_chain(conn)
        now = ctx.clock.now()
        async with ctx.db.transaction() as conn:
            if result.ok:
                await resolve_by_key(
                    conn,
                    dedup_key="audit.chain_broken",
                    now=now,
                    resolution=f"chain verified ({result.checked} events)",
                )
            else:
                await raise_incident(
                    conn,
                    dedup_key="audit.chain_broken",
                    category=Category.SECURITY,
                    alert=Alert(
                        title="Audit hash chain verification failed",
                        severity="CRITICAL",
                        what_happened=f"The hourly audit check failed at event "
                        f"{result.first_bad_seq}: {result.reason}.",
                        verified="The stored audit history no longer matches its hash chain.",
                        uncertain="Whether rows were altered, deleted or written out of order, "
                        "and by whom.",
                        risk_now="The record of decisions and orders cannot be trusted until this "
                        "is explained. New trades are refused on every account while this alarm is "
                        "open; open trades keep their stop-losses.",
                        action_taken="Incident opened; nothing was modified or repaired.",
                        owner_action="Treat as a security incident: take a backup now, do not edit "
                        "rows, consider the emergency stop, follow docs/15 'Audit chain broken'.",
                    ),
                    now=now,
                    detail={"first_bad_seq": result.first_bad_seq, "reason": result.reason},
                )

    @registry.handler("ops.disk_check")
    async def disk_check(ctx: WorkerContext, _payload: dict[str, Any]) -> None:
        s = ctx.settings
        status = disk_status(s.data_path, s.disk_warning_free_pct, s.disk_critical_free_pct)
        now = ctx.clock.now()
        async with ctx.db.transaction() as conn:
            if status.pressure is Pressure.NORMAL:
                await resolve_by_key(
                    conn,
                    dedup_key="ops.disk_pressure",
                    now=now,
                    resolution=f"free {status.free_pct}%",
                )
            else:
                await raise_incident(
                    conn,
                    dedup_key="ops.disk_pressure",
                    category=Category.OPS,
                    alert=Alert(
                        title=f"Disk space low ({status.free_pct}% free)",
                        severity="CRITICAL" if status.pressure is Pressure.CRITICAL else "WARNING",
                        what_happened=f"Free space on {status.path} fell to {status.free_pct}%.",
                        verified="Measured by the worker just now.",
                        uncertain="How fast space is being used.",
                        risk_now="Below 10% the database and backups can fail; a full disk can "
                        "stop order recording.",
                        action_taken="Background research and backtests are paused; safety, "
                        "trading and data jobs continue.",
                        owner_action="Prune old backups per retention, check log sizes, or "
                        "extend the disk (docs/15 'Disk critical').",
                    ),
                    now=now,
                    detail={"path": status.path, "free_pct": str(status.free_pct)},
                )

    @registry.handler("ops.memory_check")
    async def memory_check(ctx: WorkerContext, _payload: dict[str, Any]) -> None:
        """Memory in use against this container's limit (S115): an incident before the limit
        is reached, resolved once it falls back."""
        status = memory_status()
        if status is None:
            return  # nothing readable: never guessed
        now = ctx.clock.now()
        async with ctx.db.transaction() as conn:
            if status.pressure is Pressure.NORMAL:
                await resolve_by_key(
                    conn,
                    dedup_key="ops.memory_pressure",
                    now=now,
                    resolution=f"{status.used_pct}% in use",
                )
                return
            await raise_incident(
                conn,
                dedup_key="ops.memory_pressure",
                category=Category.OPS,
                alert=Alert(
                    title=f"Memory short ({status.used_pct}% of the {status.scope}'s limit in use)",
                    severity="CRITICAL" if status.pressure is Pressure.CRITICAL else "WARNING",
                    what_happened=f"The worker's {status.scope} uses {status.used_pct}% of its "
                    f"memory limit ({status.used_bytes // 1_048_576} of "
                    f"{status.limit_bytes // 1_048_576} MiB).",
                    verified="Measured by the worker just now (cgroup v2, page cache excluded).",
                    uncertain="Whether it is a leak or a passing peak.",
                    risk_now="At the limit the container is killed and restarted: work in hand "
                    "is retried, and a restart reconciles before trading resumes.",
                    action_taken="Background research and backtests are paused; safety, "
                    "trading and data jobs continue.",
                    owner_action="Nothing now; if it repeats, the memory limit or the job that "
                    "grows is reviewed (docs/15 'Memory short').",
                ),
                now=now,
                detail={"scope": status.scope, "used_pct": str(status.used_pct)},
            )

    @registry.handler("ops.backup_check")
    async def backup_check(ctx: WorkerContext, _payload: dict[str, Any]) -> None:
        directory = ctx.settings.backup_check_dir
        if directory is None:
            return
        now = ctx.clock.now()
        report = await asyncio.to_thread(read_backups, directory, now)
        found = backup_alerts(report, now)
        async with ctx.db.transaction() as conn:
            for key in BACKUP_KEYS:
                alert = found.get(key)
                if alert is None:
                    await resolve_by_key(conn, dedup_key=key, now=now, resolution="checked: ok")
                else:
                    await raise_incident(
                        conn,
                        dedup_key=key,
                        category=Category.OPS,
                        alert=alert,
                        now=now,
                        detail=report.as_info(),
                    )

    @registry.handler("ops.job_watch")
    async def job_watch(ctx: WorkerContext, _payload: dict[str, Any]) -> None:
        book: JobBook | None = ctx.services.get("job_book")
        schedules: dict[str, int] | None = ctx.services.get("job_schedules")
        if book is None or schedules is None:
            return  # not inside a running worker
        now = ctx.clock.now()
        late, failing = book.overdue(schedules, now), book.failing()
        async with ctx.db.transaction() as conn:
            for kind, every in sorted(schedules.items()):
                severity: Severity = "CRITICAL" if kind.startswith("trading.") else "WARNING"
                key = f"ops.job_overdue:{kind}"
                if kind in late:
                    last = book.kinds[kind].last_success_at if kind in book.kinds else None
                    await raise_incident(
                        conn,
                        dedup_key=key,
                        category=Category.OPS,
                        alert=Alert(
                            title=f"Scheduled job {kind} has not completed for "
                            f"{int(late[kind].total_seconds() // 60)} min",
                            severity=severity,
                            what_happened=f"{kind} is scheduled every {every} s; its last "
                            f"success: {last or 'none since the worker started'}.",
                            verified="Recorded by the worker that runs it.",
                            uncertain="Whether it is stuck, failing before it starts, or shed "
                            "while disk space is low.",
                            risk_now="What this job keeps current (prices, orders, "
                            "reconciliation, reports or backups) may be out of date.",
                            action_taken="Incident opened; the job stays scheduled.",
                            owner_action="Check Operations → Scheduled jobs and the worker log; "
                            "restart the worker if the job stays stuck.",
                        ),
                        now=now,
                        detail={"kind": kind, "every_s": every, "last_success_at": last},
                    )
                else:
                    await resolve_by_key(conn, dedup_key=key, now=now, resolution="completed")
                key = f"ops.job_failing:{kind}"
                if kind in failing:
                    s = failing[kind]
                    await raise_incident(
                        conn,
                        dedup_key=key,
                        category=Category.OPS,
                        alert=Alert(
                            title=f"Job {kind} failed {s.failures_in_a_row} times in a row",
                            severity=severity,
                            what_happened=f"Last error: {s.last_error}.",
                            verified="Recorded by the worker that runs it.",
                            uncertain="Whether the cause is our code, the network or a source.",
                            risk_now="What this job keeps current may be out of date.",
                            action_taken="Retried with backoff; the job stays scheduled.",
                            owner_action="Check the worker log for this job; it resolves after "
                            "the next success.",
                        ),
                        now=now,
                        detail={"kind": kind, "failures_in_a_row": s.failures_in_a_row},
                    )
                else:
                    await resolve_by_key(conn, dedup_key=key, now=now, resolution="succeeded")

    @registry.handler("ops.prune_heartbeats")
    async def prune_heartbeats(ctx: WorkerContext, _payload: dict[str, Any]) -> None:
        async with ctx.db.transaction() as conn:
            await prune_stale(conn, ctx.clock.now())

    registry.every(Periodic("ops.audit_verify", 3600, PRIORITY_SAFETY))

    @registry.handler("ops.prune_jobs")
    async def prune_jobs(ctx: WorkerContext, _payload: dict[str, Any]) -> None:
        async with ctx.db.transaction() as conn:
            await prune_finished(conn, now=ctx.clock.now())

    registry.every(Periodic("ops.prune_heartbeats", 900, PRIORITY_DEFAULT))
    registry.every(Periodic("ops.prune_jobs", 3600, PRIORITY_DEFAULT))
    registry.every(Periodic("ops.job_watch", 300, PRIORITY_SAFETY))
    registry.every(Periodic("ops.disk_check", 300, PRIORITY_SAFETY))
    registry.every(Periodic("ops.memory_check", 300, PRIORITY_SAFETY))
    registry.every(Periodic("ops.backup_check", 1800, PRIORITY_SAFETY))

    @registry.handler("ops.offsite_copy")
    async def offsite_copy(ctx: WorkerContext, _payload: dict[str, Any]) -> None:
        """S141e2: the newest backup set to the owner's B2 bucket, only while gold is closed (the
        upload runs in a thread and shares the home line with the trading computer)."""
        directory = ctx.settings.backup_check_dir
        if directory is None:
            return
        said = await offsite.run(ctx.db, ctx.settings, directory, ctx.clock.now())
        if said not in ("no B2 key", "nothing to do") and not said.startswith("waits"):
            log.info("offsite_copy_done", said=said[:300])

    registry.every(Periodic("ops.offsite_copy", 300, PRIORITY_BACKGROUND))

    @registry.handler("ops.watchdog_ping")
    async def watchdog_ping(ctx: WorkerContext, _payload: dict[str, Any]) -> None:
        """S141e: the outside watchdog's signal, every minute ("alive", or "failed" and why)."""
        said = await watchdog.tick(ctx.db, ctx.settings, ctx.clock.now())
        if said is not None and said != "alive":
            log.info("watchdog_signal", said=said[:200])

    @registry.handler("ops.long_run_health")
    async def long_run_health(ctx: WorkerContext, _payload: dict[str, Any]) -> None:
        """S141e: the disk's trend, the database's size, the expiry dates and Telegram's own
        sending; the expiry dates are read outside any transaction (network calls)."""
        now = ctx.clock.now()
        async with ctx.db.transaction() as conn:
            await long_run.sample(conn, ctx.settings, now)
            due = await long_run.expiries_due(conn, ctx.settings, now)
        found: dict[str, Any] = {}
        for what, reader in due:  # one reader that fails never stops the alarms (the review)
            try:
                found[what] = await reader()
            except Exception as exc:
                log.warning("long_run_reader_failed", what=what, error=type(exc).__name__)
                found[what] = None
        async with ctx.db.transaction() as conn:
            await long_run.store_expiries(conn, found, now)
            await long_run.check(conn, ctx.settings, now)

    registry.every(Periodic("ops.watchdog_ping", watchdog.EVERY, PRIORITY_SAFETY))
    # After trading: its daily expiry reads may take a slot for up to 30 s (never shed).
    registry.every(Periodic("ops.long_run_health", 300, PRIORITY_DEFAULT))
