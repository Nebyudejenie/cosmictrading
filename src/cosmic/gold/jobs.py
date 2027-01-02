"""The gold simulation's worker jobs (S62)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from cosmic.core import exness_only
from cosmic.core.logs import get_logger
from cosmic.gold import (
    daily,
    edge,
    golds_clock_step,
    hfm_demo,
    hfm_selftest,
    learning,
    loss_lock,
    predictions,
    robot_setup,
    sim,
    trend_cd_step,
    trend_sim,
    trend_test,
    warm,
)
from cosmic.market import hfm_candles
from cosmic.trading import mandates
from cosmic.trading.accounts import get_account
from cosmic.trading.brokers.base import BrokerUnavailableError
from cosmic.trading.brokers.mt5_bridge import (
    BRIDGES,
    HISTORY_VERSION,
    RATES_VERSION,
    HfmBridgeAdapter,
    bridge_version,
    market_bridge,
    market_bridges,
    symbols_of,
)
from cosmic.worker.context import WorkerContext
from cosmic.worker.queue import PRIORITY_BACKGROUND, PRIORITY_TRADING
from cosmic.worker.registry import Periodic, Registry

log = get_logger(__name__)
CHECKS = 5  # one a second while the scheduler's next run (5 s) comes
# Between those checks (S87, the owner's rule of 2026-11-12: an order leaves within a second of
# its prediction): how often a newly complete 1-minute candle is looked for. A run keeps looking
# until the next run has started (they are started every 5 s, and picked up within a second),
# so no moment passes unwatched; at most HAND_OVER seconds, when no next run comes.
LOOK_EVERY = 0.1
HAND_OVER = 3.0
NEWEST_RUN = "gold_tick_started"  # in the worker's services: when the newest run started
# Robots C and D after Robot A (S151e, ADR-061; the owner: "A first, C and D 1-4 s later"). In the
# worker's services: when each run's step of A, C or D now under way began, and when a candle Robot
# A has not decided on was first seen. They pass while A may still go first, at most A_FIRST s:
# an A whose step ends without a decision never holds them back.
ROBOT_STEPS = "gold_robot_steps"
CD_SEEN = "gold_cd_seen"
A_FIRST = 3.0
# Gold's Clock (GC-2). In the worker's services: the last moment it is done with, and what it notes
# between its seconds.
CLOCK_DONE = "gold_clock_done"
CLOCK_NOTES = "gold_clock_notes"
# HFM's own candles asked of MT5 each hour: (timeframe, how many)
HISTORY = (("1d", 1000), ("1h", 2000), ("15m", 1000), ("5m", 1000), ("1m", 1500))
# The test lab's history (S73): HFM's older candles, read from MT5 a page at a time (bridge
# version 6), back to DEEP_FROM; read-only, in the background, one page per timeframe a run.
DEEP_FROM = datetime(2022, 11, 1, tzinfo=UTC)
DEEP_PAGE = 2000
HISTORY_AT = "gold.hfm_history.at"  # when all of it was last asked for (this worker's run)
HISTORY_LEFT = "gold.hfm_history.left"  # the timeframes still to read, in the order to ask
HISTORY_EVERY = timedelta(minutes=55)
HISTORY_BEHIND = timedelta(minutes=30)
DEEP = ("1d", "1h", "15m", "5m", "1m")
_deep_done: set[str] = set()  # timeframes MT5 holds nothing older of (this worker's run)


async def deep_history(adapter: HfmBridgeAdapter, ctx: WorkerContext) -> dict[str, int]:
    """One page of older candles per timeframe not yet back to ``DEEP_FROM``: the 2,000
    candles before the oldest stored one. A timeframe MT5 holds nothing older of is done."""
    stored: dict[str, int] = {}
    snap = await adapter.report()
    if bridge_version(snap) < HISTORY_VERSION:
        return stored
    offset = snap.get("server_utc_offset_ms")
    if offset is None or abs(int(offset) - hfm_candles.server_offset_ms(ctx.clock.now())) > 60_000:
        return stored  # not New York + 7 hours: MT5's times would be placed wrongly
    for tf in DEEP:
        if tf in _deep_done:
            continue
        async with ctx.db.connect() as conn:
            first = await hfm_candles.earliest(conn, tf)
        if first is None:
            continue  # the hourly job stores the latest page first
        if first <= DEEP_FROM:
            _deep_done.add(tf)
            continue
        asked = ctx.clock.now()
        rows = await adapter.rates(
            hfm_candles.SYMBOL,
            hfm_candles.MT5_TIMEFRAMES[tf],
            DEEP_PAGE,
            before=hfm_candles.utc_to_server(first) - 1,
        )
        async with ctx.db.transaction() as conn:
            stored[tf] = await hfm_candles.store_rates(conn, tf, rows, asked)
            now_first = await hfm_candles.earliest(conn, tf)
        if not rows or now_first is None or now_first >= first:
            _deep_done.add(tf)  # MT5 holds nothing older
    return stored


async def _newest(ctx: WorkerContext) -> datetime | None:
    async with ctx.db.connect() as conn:
        return await hfm_candles.newest_complete(conn, "1m")


async def test_now(ctx: WorkerContext, now: datetime) -> list[str]:
    """The TEST robot on the second HFM demo (S98), apart from the others: its decision, and
    its order sent in the same step (within a second of the decision, S87), on the robots' own
    database connections (S141g)."""
    with ctx.db.own_lane():
        return await _test_now(ctx, now)


async def _test_now(ctx: WorkerContext, now: datetime) -> list[str]:
    started = time.monotonic()
    try:
        decided = await trend_test.decide(ctx.db, now)
    except Exception as exc:
        log.error("gold_test_failed", error=type(exc).__name__, detail=str(exc)[:200])
        return []
    done = time.monotonic()
    if any(not d.endswith(":WAIT") for d in decided):
        log.info("gold_test", decided=decided)
    trading = ctx.services.get("trading")
    sent = False
    if trading is not None and any(d.endswith((":PROPOSED", ":EXIT")) for d in decided):
        try:
            await trading.execution.execute_approved()
            sent = True
        except Exception as exc:  # the trading cycle takes it at its next run
            log.error("gold_test_send_failed", error=type(exc).__name__, detail=str(exc)[:200])
    if decided:  # once a 15-minute candle (S132): how long the decision took, and the order's step
        log.info(
            "gold_test_step",
            decide_ms=round((done - started) * 1000),
            order_ms=round((time.monotonic() - done) * 1000) if sent else None,
        )
    return decided


async def _a_first(ctx: WorkerContext, run: float, now: datetime) -> list[str]:
    """Robot A's step as ever, marked under way so that C and D of another run wait for it."""
    steps = ctx.services.setdefault(ROBOT_STEPS, {})
    steps[run] = time.monotonic()
    try:
        return await test_now(ctx, now)
    finally:
        steps.pop(run, None)


async def cd_now(ctx: WorkerContext, run: float, seen: datetime | None) -> datetime | None:
    """Robots C and D on a new 15-minute candle, after Robot A: C decides and its order is sent,
    then D, each within a second of its own decision, on the robots' own connections, each apart
    from the other and from Robots A and B. Before each, a 1-minute candle that completed
    meanwhile is Robot B's first (``seen``: the newest one it was asked about), so B never waits
    behind them. Returns the newest 1-minute candle B was asked about; never raises."""
    try:
        with ctx.db.own_lane():
            waiting = await trend_cd_step.due(ctx.db, ctx.clock.now())
    except Exception as exc:
        log.error("gold_cd_failed", error=type(exc).__name__, detail=str(exc)[:200])
        return seen
    steps = ctx.services.setdefault(ROBOT_STEPS, {})
    for d in waiting:
        try:
            if any(k != run and time.monotonic() - at < A_FIRST for k, at in steps.items()):
                return seen  # another run's A, C or D is at it: the next look
            if d.after_a:
                bar, first = ctx.services.get(CD_SEEN, (None, 0.0))
                if bar != d.bar:
                    first = time.monotonic()
                    ctx.services[CD_SEEN] = (d.bar, first)
                if time.monotonic() - first < A_FIRST:
                    return seen
            newest = await _newest(ctx)
            if newest != seen:
                seen = newest
                await hfm_now(ctx, ctx.clock.now(), selftest=False)
        except Exception as exc:
            log.error("gold_cd_failed", error=type(exc).__name__, detail=str(exc)[:200])
            return seen
        steps[run] = time.monotonic()
        try:
            with ctx.db.own_lane():
                await _cd_step(ctx, d)
        finally:
            steps.pop(run, None)
    return seen


async def _cd_step(ctx: WorkerContext, d: trend_cd_step.Due) -> None:
    """One robot's decision, and its own order alone (never ``execute_approved``, which sends
    every robot's). Nothing here cancels a send: its outcome would be unknown."""
    started = time.monotonic()
    try:
        decided = await trend_cd_step.decide(ctx.db, d, ctx.clock.now())
    except Exception as exc:  # the next look tries again; the other robot goes on
        log.error(
            "gold_cd_failed", robot=d.p.label, error=type(exc).__name__, detail=str(exc)[:200]
        )
        return
    if decided is None:
        return
    done = time.monotonic()
    trading = ctx.services.get("trading")
    sent = False
    if trading is not None and decided.sends:
        try:
            await trading.execution.execute_intent(decided.intent_id)
            sent = True
        except Exception as exc:  # the trading cycle takes it, or its second has passed
            log.error(
                "gold_cd_send_failed",
                robot=d.p.label,
                error=type(exc).__name__,
                detail=str(exc)[:200],
            )
    log.info(
        "gold_cd_step",
        robot=d.p.label,
        action=decided.action,
        decide_ms=round((done - started) * 1000),
        order_ms=round((time.monotonic() - done) * 1000) if sent else None,
    )


async def clock_now(ctx: WorkerContext, run: float) -> None:
    """Gold's Clock (GC-2) after Robots A, C and D, apart from them, on the robots' own
    connections: only at its looks (``golds_clock_step.moment``, asked without the database), each
    moment until its step is over. Never raises."""
    at = golds_clock_step.moment(ctx.clock.now())
    if at is None or ctx.services.get(CLOCK_DONE) == at:
        return
    steps = ctx.services.setdefault(ROBOT_STEPS, {})
    if any(k != run and time.monotonic() - t < A_FIRST for k, t in steps.items()):
        return  # another run's step is under way: the next second
    steps[run] = time.monotonic()
    try:
        with ctx.db.own_lane():
            if await _clock_step(ctx, at):
                ctx.services[CLOCK_DONE] = at
    finally:
        steps.pop(run, None)


async def _clock_step(ctx: WorkerContext, at: golds_clock_step.Moment) -> bool:
    """Its step, and its own order alone, within its second. Whether this moment is over."""
    started = time.monotonic()
    notes = ctx.services.setdefault(CLOCK_NOTES, {})
    try:
        s = await golds_clock_step.step(ctx.db, ctx.clock, at, notes)
    except Exception as exc:  # the next second tries again
        log.error("gold_clock_failed", error=type(exc).__name__, detail=str(exc)[:200])
        return False
    done = time.monotonic()
    trading = ctx.services.get("trading")
    sent = False
    if trading is not None and s.sends:
        try:
            await trading.execution.execute_intent(s.intent_id)
            sent = True
        except Exception as exc:  # the trading cycle takes it, or its second has passed
            log.error("gold_clock_send_failed", error=type(exc).__name__, detail=str(exc)[:200])
    if s.action is not None:
        log.info(
            "gold_clock_step",
            action=s.action,
            decide_ms=round((done - started) * 1000),
            order_ms=round((time.monotonic() - done) * 1000) if sent else None,
        )
    if s.closing:
        try:
            async with ctx.db.transaction() as conn:
                await golds_clock_step.alarm_if_late(conn, ctx.clock.now())
        except Exception as exc:  # the next minute's look tries again
            log.error("gold_clock_alarm_failed", error=type(exc).__name__, detail=str(exc)[:200])
    return s.over


async def setup_now(ctx: WorkerContext) -> list[str | None]:
    """Each robot's own demo sets itself up, and START when ready (S111; S125: every robot, each
    on its own Exness demo), apart from each other. The account it opens is checked against its
    broker at once (S112): until its first reconciliation the risk checks refuse every new
    trade on it (R03), and the scheduled one comes only every 5 minutes, so a signal in between
    would be refused."""
    trading = ctx.services.get("trading")
    hfms = getattr(getattr(trading, "brokers", None), "hfms", {}) or {}
    out: list[str | None] = []
    for spec in robot_setup.robots():
        try:
            adapter = hfms.get(spec.adapter)
            done = await robot_setup.tick(
                ctx.db,
                ctx.clock,
                ctx.settings,
                adapter if isinstance(adapter, HfmBridgeAdapter) else None,
                spec,
            )
        except Exception as exc:  # the next minute tries again; the other robot goes on
            log.error(
                "robot_setup_failed",
                robot=spec.key,
                error=type(exc).__name__,
                detail=str(exc)[:200],
            )
            out.append(None)
            continue
        if done and done not in ("waiting", "market closed"):
            log.info("robot_setup", robot=spec.key, done=done)
        if done in ("account opened", "started") and trading is not None:
            try:
                async with ctx.db.connect() as conn:
                    opened = await robot_setup.own_account(conn, spec)
                if opened is not None:
                    await trading.reconciler.reconcile(opened, trigger="opened")
            except Exception as exc:  # the scheduled reconciliation follows within 5 minutes
                log.error("robot_setup_reconcile_failed", robot=spec.key, error=type(exc).__name__)
        out.append(done)
    return out


async def market_adapter(ctx: WorkerContext) -> HfmBridgeAdapter:
    """The adapter of the bridge that feeds gold's market data now (S125: the first Exness demo
    bridge that reports), for its candle history."""
    async with ctx.db.connect() as conn:
        name = await market_bridge(conn, ctx.clock.now())
    return HfmBridgeAdapter(ctx.db, ctx.clock, symbols_of(BRIDGES[name]), bridge=name)


async def history_adapters(ctx: WorkerContext) -> tuple[list[HfmBridgeAdapter], list[str]]:
    """The adapters to read the broker's own candles from (S140a, Qodo's reviews of PR #7): the
    market data's bridges, in their order, whose terminal reports now (its account checked), is
    linked to its broker, keeps the broker's clock and can send candles; with why each other one
    was passed over. One terminal off its broker never holds back the history both robots read.
    Only candles are read through them: no robot's order is ever routed by them."""
    fit: list[HfmBridgeAdapter] = []
    passed: list[str] = []
    for name in market_bridges():
        adapter = HfmBridgeAdapter(ctx.db, ctx.clock, symbols_of(BRIDGES[name]), bridge=name)
        try:
            snap = await adapter.report()
        except BrokerUnavailableError as exc:
            passed.append(f"{name}: {str(exc)[:120]}")
            continue
        if not (snap.get("terminal") or {}).get("connected"):
            # MT5 off its broker: its history may stop where the link did, and the minutes
            # missing from it would read as a closed market (``predictions.confirms``)
            passed.append(f"{name}: MT5 has lost its link to the broker")
            continue
        offset = snap.get("server_utc_offset_ms")
        expected = hfm_candles.server_offset_ms(ctx.clock.now())
        if offset is None or abs(int(offset) - expected) > 60_000:
            # not the broker's clock (HFM: New York + 7 hours; Exness: UTC): MT5's times would
            # be placed wrongly
            passed.append(f"{name}: its clock is {offset} ms from UTC, not {expected}")
            continue
        if bridge_version(snap) < RATES_VERSION:
            passed.append(f"{name}: bridge version {snap.get('version')} sends no candles")
            continue
        fit.append(adapter)
    return fit, passed


async def tell_learning(ctx: WorkerContext, now: datetime) -> int:
    """Learning mode (S124): each robot's newly closed demo trades, told once with its card; and
    once that Robot A's or B's account is locked after losing trades in a row (``loss_lock``: C's
    and D's own step says theirs)."""
    told = 0
    try:
        async with ctx.db.transaction() as conn:
            for m in await mandates.active_mandates(conn, now):
                account = await get_account(conn, account_id=m.account_id)
                if learning.on(account):
                    told += await learning.tell_closed(conn, m, now)
                    if m.strategy_key in (mandates.GOLD_TREND_BUY, mandates.GOLD_M1):
                        name = learning.RECORDS[m.strategy_key].robot
                        told += await loss_lock.tell(conn, m.account_id, name, now)
    except Exception as exc:  # the next minute tries again; a message is never sent twice
        log.error("learning_tell_failed", error=type(exc).__name__, detail=str(exc)[:200])
    return told


async def hfm_now(ctx: WorkerContext, now: datetime, *, selftest: bool = True) -> list[str]:
    """The HFM demo robot at this moment: the owner's self-test (S67), the decision on a new
    candle, and, when that decision opened a trade, its order at once (S87). A trade the
    owner's rules approved in the decision itself does not wait for the trading cycle's next
    run (up to 5 s): the order is created, checked and handed to the bridge here. Never able
    to hold back the simulation's stops (S64). All of it on the robots' own database connections,
    which keep its statements prepared (S141g, ``Database.own_lane``)."""
    with ctx.db.own_lane():
        return await _hfm_now(ctx, now, selftest=selftest)


async def _hfm_now(ctx: WorkerContext, now: datetime, *, selftest: bool) -> list[str]:
    started = time.monotonic()
    try:
        if selftest:
            tested = await hfm_selftest.advance(ctx.db, now)  # the owner's self-test (S67)
            if tested:
                log.info("gold_hfm_selftest", steps=tested)
        hfm = await hfm_demo.decide(ctx.db, now)
    except Exception as exc:
        log.error("gold_hfm_failed", error=type(exc).__name__, detail=str(exc)[:200])
        return []
    decided = time.monotonic()
    if any(not d.endswith(":WAIT") for d in hfm):
        log.info("gold_hfm", decided=hfm)
    trading = ctx.services.get("trading")
    sent = False
    if trading is not None and any(d.endswith(":PROPOSED") for d in hfm):
        try:
            await trading.execution.execute_approved()
            sent = True
        except Exception as exc:  # the trading cycle takes it at its next run
            log.error("gold_hfm_send_failed", error=type(exc).__name__, detail=str(exc)[:200])
    if hfm:  # once a candle: how long the decision took, and the order's step when there was one
        log.info(
            "gold_hfm_step",
            decide_ms=round((decided - started) * 1000),
            order_ms=round((time.monotonic() - decided) * 1000) if sent else None,
        )
    return hfm


async def keep_edge_fresh(ctx: WorkerContext, written: int) -> None:
    """S141f: Robot B's edge measured again by the forward test's own job, after a pass that
    wrote outcomes (the only thing it reads) or when the kept one is ``edge.REMEASURE`` old, and
    not inside a trade's step (82 to 166 ms of an order's second on production, whenever ten
    minutes had passed). Never in the robots' one-second loop. A failure costs nothing but speed:
    a step that finds none kept, or one older than ``edge.FRESH``, measures it itself, as
    before."""
    now = ctx.clock.now()
    if not written and not edge.robot_b_due(now):
        return
    try:
        async with ctx.db.connect() as conn:
            await edge.remeasure_robot_b(conn, now)
    except Exception as exc:
        log.warning("gold_edge_remeasure_failed", error=type(exc).__name__, detail=str(exc)[:200])


async def watch_candles(
    ctx: WorkerContext,
    seen: datetime | None,
    until: float,
    done: Callable[[], bool] | None = None,
) -> datetime | None:
    """Until ``until`` (``time.monotonic()``), or until ``done`` says so: look for a newly
    complete 1-minute candle, and let the HFM robot decide the moment there is one. Returns the
    newest candle seen."""
    said = False
    while time.monotonic() < until and not (done is not None and done()):
        await asyncio.sleep(LOOK_EVERY)
        try:
            newest = await _newest(ctx)
        except Exception as exc:  # the database for a moment: the every-second check goes on
            if not said:  # once a run, not ten times a second
                log.warning("gold_candle_watch_failed", error=type(exc).__name__)
                said = True
            continue
        if newest != seen:
            seen = newest
            await hfm_now(ctx, ctx.clock.now(), selftest=False)
    return seen


def register(registry: Registry, ctx: WorkerContext) -> None:
    # S141g: after the trading services' own start (registered before this), before any job
    ctx.services.setdefault("startup_hooks", []).append(warm.warm_up)

    @registry.handler("gold.sim_tick")
    async def sim_tick(ctx: WorkerContext, payload: dict[str, Any]) -> None:
        """Every second: stops, targets and swap; a decision on each new 1-minute candle. In
        between, the candles are watched ten times a second, and the HFM robot decides the
        moment one completes (S87). A run hands over to the next: it watches until that one
        has started."""
        started = time.monotonic()
        ctx.services[NEWEST_RUN] = started
        seen = await _newest(ctx)
        for i in range(CHECKS):
            now = ctx.clock.now()
            closed = await sim.watch(ctx.db, now)
            decided = await sim.decide(ctx.db, now)
            if closed or any(not d.endswith(":WAIT") for d in decided):
                log.info("gold_sim", closed=closed, decided=decided)
            await hfm_now(ctx, now)
            try:  # the 1-minute rule's forward test: a prediction a candle (its outcomes are
                # scored apart, ``gold.predictions_score``)
                await predictions.tick(ctx.db, now)
            except Exception as exc:
                log.error(
                    "gold_predictions_failed", error=type(exc).__name__, detail=str(exc)[:200]
                )
            try:  # the daily robot on the second HFM demo (S75): HFM's, dormant (S139)
                days = await daily.decide(ctx.db, now) if exness_only.hfm() else []
            except Exception as exc:
                log.error("gold_daily_failed", error=type(exc).__name__, detail=str(exc)[:200])
            else:
                if days:
                    log.info("gold_daily", decided=days)
            # Robot A's second starts when it starts deciding (S132), not when this round
            # began: the steps above (Robot B's decision among them) ran before it.
            await _a_first(ctx, started, ctx.clock.now())
            seen = await cd_now(ctx, started, seen)  # Robots C and D, after it (S151e)
            await clock_now(ctx, started)  # Robot B's Gold's Clock, after them (GC-2)
            try:  # Robot A, the TEST robot, in the simulation (S102), apart from the others
                tested = await trend_sim.decide(ctx.db, now)
            except Exception as exc:
                log.error("gold_test_sim_failed", error=type(exc).__name__, detail=str(exc)[:200])
            else:
                if tested:
                    log.info("gold_test_sim", decided=tested)
            if i < CHECKS - 1:
                seen = await watch_candles(ctx, seen, time.monotonic() + 1)
        await watch_candles(
            ctx,
            seen,
            time.monotonic() + HAND_OVER,
            done=lambda: ctx.services.get(NEWEST_RUN) != started,
        )

    @registry.handler("gold.predictions_score")
    async def predictions_score(ctx: WorkerContext, payload: dict[str, Any]) -> None:
        """The 1-minute rule's forward test: the outcomes now known (``predictions.score_now``),
        apart from the robots' one-second loop and off the candle closes (S140a, Qodo's fourth
        review of PR #6: a long pass there delayed Robot A's check)."""
        written = await predictions.score_now(ctx.db, ctx.clock.now())
        if written:
            log.info("gold_predictions_scored", written=written)
        await keep_edge_fresh(ctx, written)  # S141f: Robot B's edge, off its one-second path

    @registry.handler("gold.candles_backfill")
    async def candles_backfill(ctx: WorkerContext, payload: dict[str, Any]) -> None:
        """HFM's candles rebuilt from its stored prices where none is stored (S61)."""
        async with ctx.db.transaction() as conn:
            added = await hfm_candles.backfill(conn, ctx.clock.now())
        log.info("hfm_candles_backfill", added=added)

    @registry.handler("gold.candle_history")
    @registry.handler("gold.hfm_history")  # its name before S139, for a run already queued
    async def candle_history(ctx: WorkerContext, payload: dict[str, Any]) -> None:
        """The market data's own candles from MT5 (bridge version 4), replacing the rebuilt ones
        (S125: Exness's, from the bridge that feeds them now). Every 10 minutes while the newest
        stored 15-minute candle is over half an hour old (a robot's history right after the
        move to Exness), else once an hour: a page of candles holds the terminal's one MT5
        thread a second or so, which an order also needs.

        A timeframe left unread is asked for again at the next run (10 minutes), by itself and
        however fresh the others are (S141, Qodo's review of 99a15e4): a failed read never
        counts as the hour's, and never reads the others again. One that no terminal answered
        is asked last: while it hangs, it never keeps the others waiting."""
        now = ctx.clock.now()
        async with ctx.db.connect() as conn:
            newest = await hfm_candles.newest_complete(conn, "15m")
        behind = newest is None or now - newest > HISTORY_BEHIND
        last = ctx.services.get(HISTORY_AT)
        unread: list[str] = ctx.services.get(HISTORY_LEFT) or []
        # old 15-minute candles ask for everything, but while they are themselves still to read
        # their age is no news
        whole = last is None or now - last >= HISTORY_EVERY or (behind and "15m" not in unread)
        counts = dict(HISTORY)
        wanted = [tf for tf in counts if whole and tf not in unread] + unread
        if not wanted:
            return
        left = list(wanted)  # each is taken out once stored: the rest is asked for again
        ctx.services[HISTORY_LEFT] = left
        adapters, passed = await history_adapters(ctx)
        if not adapters:  # none fit to read from: store nothing (S140a)
            log.warning("hfm_history_unavailable", passed=passed)
            return
        if len(wanted) == len(counts):  # all of it, by the hour or as all was left unread
            ctx.services[HISTORY_AT] = now
        stored: dict[str, int] = {}
        missing: dict[str, list[str]] = {}
        for tf in wanted:
            if not adapters:  # none answers any more this run
                break
            # last in line until it is stored, whatever stops it: no answer, or an error here
            left.remove(tf)
            left.append(tf)
            # S140a (Qodo's review of 8c721ae): each timeframe from the first terminal that
            # answers it with candles; one that cannot answer is not asked again this run
            for adapter in list(adapters):
                asked = ctx.clock.now()  # a candle still forming then is not complete
                try:
                    rows = await adapter.rates(
                        hfm_candles.SYMBOL, hfm_candles.MT5_TIMEFRAMES[tf], counts[tf]
                    )
                except BrokerUnavailableError as exc:
                    adapters.remove(adapter)
                    missing.setdefault(tf, []).append(f"{adapter.bridge}: {str(exc)[:120]}")
                    continue
                async with ctx.db.transaction() as conn:
                    closed = await hfm_candles.store_rates(conn, tf, rows, asked)
                if not closed:  # none, or only the one still forming: not this timeframe's history
                    missing.setdefault(tf, []).append(f"{adapter.bridge}: no closed candle")
                    continue
                stored[tf] = closed
                left.remove(tf)
                break
        if left:
            log.warning("hfm_history_incomplete", left=left, why=missing)
        log.info("hfm_history", stored=stored)

    @registry.handler("gold.hfm_deep_history")
    async def hfm_deep_history(ctx: WorkerContext, payload: dict[str, Any]) -> None:
        """HFM's older candles for the test lab (S73), a page per timeframe a run. Only while the
        market data is HFM's (S125: Exness's terminals carry the robots' orders; the lab's
        years of HFM's candles are stored)."""
        if len(_deep_done) == len(DEEP) or hfm_candles.FEED.broker != "HFM":
            return
        adapter = await market_adapter(ctx)
        try:
            stored = await deep_history(adapter, ctx)
        except BrokerUnavailableError as exc:
            log.info("hfm_deep_history_unavailable", reason=str(exc)[:200])
            return
        if stored:
            log.info("hfm_deep_history", stored=stored, done=sorted(_deep_done))

    @registry.handler("gold.robot_setup")
    async def robot_setup_step(ctx: WorkerContext, payload: dict[str, Any]) -> None:
        """Robot A's own HFM demo sets itself up, and START when ready (S111); and each
        robot's closed demo trades are told with its learning card (S124), here, never in
        the robots' own one-second step."""
        await setup_now(ctx)
        await tell_learning(ctx, ctx.clock.now())

    registry.every(Periodic("gold.sim_tick", 5, PRIORITY_TRADING))
    registry.every(Periodic("gold.robot_setup", 60, PRIORITY_BACKGROUND))
    # S139 (Exness only): HFM's older candles for the lab, only while HFM's code is on
    registry.every(
        Periodic("gold.hfm_deep_history", 20, PRIORITY_BACKGROUND, {}, lambda _c: exness_only.hfm())
    )
    registry.every(Periodic("gold.candle_history", 600, PRIORITY_BACKGROUND))
    # every 5 minutes, so 30 s past the closes (``worker.main.OFF_THE_CLOSE_S``)
    registry.every(Periodic("gold.predictions_score", 300, PRIORITY_BACKGROUND))
    registry.every(Periodic("gold.candles_backfill", 24 * 3600, PRIORITY_BACKGROUND))
