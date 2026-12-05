"""The cross-venue check compares a price with independent markets first (audit 2026-11-03):
Binance's gold (PAXG/USDT) with HFM's gold, and with PAXG/USD where Coinbase and Bitstamp are
still polled (production retired them, ADR-027). The Binance test network's book copies
Binance's prices, so it is only the last resort, when no independent market is fresh (HFM's
weekend), as before the audit. An order on the test network is still compared with the market."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from cosmic.core.config import Settings
from cosmic.core.ids import uuid7
from cosmic.core.labels import DataLabel
from cosmic.db.engine import Database
from cosmic.db.schema_market import fetch_runs, instruments, quotes, sources
from cosmic.market import data as md
from cosmic.market import usual_gap
from tests.trading_env import Env, build_env

D = Decimal
PAXG = ("SPOT:PAXG/USDT@BINANCE", "binance_public")
TESTNET = ("SPOT:PAXG/USDT@BINANCE_TESTNET", "binance_testnet_public")
COINBASE = ("SPOT:PAXG/USD@COINBASE", "coinbase_exchange_public")
BITSTAMP = ("SPOT:PAXG/USD@BITSTAMP", "bitstamp_public")
HFM = ("CFD:XAU/USD@HFM", "hfm_mt5_bridge")


@pytest.fixture
async def env(settings: Settings, db: Database) -> Env:
    return await build_env(settings, db)


async def _quote(env: Env, market: tuple[str, str], mid: str, *, age: int = 0) -> None:
    at = env.clock.now() - timedelta(seconds=age)
    key, source = market
    async with env.db.transaction() as conn:
        inst = await conn.scalar(select(instruments.c.id).where(instruments.c.canonical_key == key))
        src = await conn.scalar(select(sources.c.id).where(sources.c.key == source))
        run = uuid7()
        await conn.execute(
            fetch_runs.insert().values(
                id=run, source_id=src, kind="t", started_at=at, finished_at=at, status="SUCCESS"
            )
        )
        await conn.execute(
            pg_insert(quotes)
            .values(
                id=uuid7(),
                instrument_id=inst,
                source_id=src,
                bid=D(mid) - D("0.25"),
                ask=D(mid) + D("0.25"),
                last=D(mid),
                source_ts=at,
                ingested_at=at,
                fetch_run_id=run,
            )
            .on_conflict_do_nothing()
        )


async def _deviation(env: Env, pair: str, venue: str | None = None) -> md.Deviation:
    async with env.db.connect() as conn:
        return await md.cross_source_deviation(conn, pair, env.clock.now(), venue_key=venue)


async def test_binance_gold_is_checked_against_hfm_before_the_test_network(env: Env) -> None:
    await _quote(env, PAXG, "4000.00")
    await _quote(env, TESTNET, "4032.00")  # the test network's book, 80 bps away
    await _quote(env, HFM, "4001.00")
    dev = await _deviation(env, "PAXG/USDT", "BINANCE")
    assert dev.label is DataLabel.DELAYED and dev.bps is not None and dev.bps < D(5)
    assert TESTNET[0] not in {v.canonical_key for v in dev.quotes}


async def test_binance_gold_far_from_hfm_is_caught_though_the_test_network_agrees(env: Env) -> None:
    await _quote(env, PAXG, "4000.00")
    await _quote(env, TESTNET, "4000.00")  # a copy of the same (wrong) price
    await _quote(env, HFM, "4032.00")
    dev = await _deviation(env, "PAXG/USDT", "BINANCE")
    assert dev.label is DataLabel.DELAYED and dev.bps == D(80)


async def test_coinbase_and_bitstamp_count_where_they_are_still_polled(env: Env) -> None:
    await _quote(env, PAXG, "4000.00")
    await _quote(env, TESTNET, "4032.00")
    await _quote(env, COINBASE, "3993.00")  # PAXG/USD about 18 bps below, as on 2026-11-03
    await _quote(env, BITSTAMP, "3993.50")
    dev = await _deviation(env, "PAXG/USDT", "BINANCE")
    assert dev.label is DataLabel.DELAYED and dev.bps is not None and D(15) < dev.bps < D(20)
    assert TESTNET[0] not in {v.canonical_key for v in dev.quotes}


async def test_without_an_independent_market_the_test_network_is_the_last_resort(
    env: Env,
) -> None:
    """HFM's weekend on a server where Coinbase and Bitstamp are retired: as before the audit."""
    await _quote(env, PAXG, "4000.00")
    await _quote(env, HFM, "4001.00", age=3600)
    await _quote(env, TESTNET, "4000.50")
    dev = await _deviation(env, "PAXG/USDT", "BINANCE")
    assert dev.label is DataLabel.DELAYED and dev.bps is not None and dev.bps < D(2)
    assert TESTNET[0] in {v.canonical_key for v in dev.quotes}
    env.clock.advance(hours=1)  # the test network silent too
    await _quote(env, PAXG, "4000.00")
    dev = await _deviation(env, "PAXG/USDT", "BINANCE")
    assert dev.label is DataLabel.STALE and dev.bps is None


async def test_an_order_on_the_test_network_is_still_compared_with_the_market(env: Env) -> None:
    await _quote(env, PAXG, "4000.00")
    await _quote(env, TESTNET, "4032.00")
    dev = await _deviation(env, "PAXG/USDT", "BINANCE_TESTNET")
    assert dev.label is DataLabel.DELAYED and dev.bps == D(80)


async def test_hfm_gold_is_not_compared_with_the_test_network(env: Env) -> None:
    await _quote(env, HFM, "4001.00")
    await _quote(env, PAXG, "4000.00")
    await _quote(env, TESTNET, "4032.00")
    dev = await _deviation(env, "XAU/USD", "HFM")
    assert dev.label is DataLabel.DELAYED and dev.bps is not None and dev.bps < D(5)


# ---- S135: a reference market compared after its usual gap (the owner's choice of 2026-12-05) ----


async def _history(env: Env, minutes: int, own: str, ref: str) -> None:
    """``minutes`` shared minutes before now: HFM's gold at ``own`` and Binance's PAXG at ``ref``,
    one quote a minute each, as the bridge and the ingestion store them."""
    now = env.clock.now()
    async with env.db.transaction() as conn:
        for (key, source), mid in ((HFM, own), (PAXG, ref)):
            inst = await conn.scalar(
                select(instruments.c.id).where(instruments.c.canonical_key == key)
            )
            src = await conn.scalar(select(sources.c.id).where(sources.c.key == source))
            run = uuid7()
            await conn.execute(
                fetch_runs.insert().values(
                    id=run,
                    source_id=src,
                    kind="t",
                    started_at=now,
                    finished_at=now,
                    status="SUCCESS",
                )
            )
            await conn.execute(
                quotes.insert(),
                [
                    {
                        "id": uuid7(),
                        "instrument_id": inst,
                        "source_id": src,
                        "bid": D(mid) - D("0.25"),
                        "ask": D(mid) + D("0.25"),
                        "last": D(mid),
                        "source_ts": now - timedelta(minutes=k),
                        "ingested_at": now - timedelta(minutes=k),
                        "fetch_run_id": run,
                    }
                    for k in range(1, minutes + 1)
                ],
            )


async def test_a_reference_markets_usual_gap_is_taken_off_before_comparing(env: Env) -> None:
    """2026-12-04: Binance's PAXG sat 0.45 to 0.6 % below Exness's gold for hours, and R10 (at
    most 0.5 %) refused every setup. Its usual gap (here 0.6 % below, three hours of it) is taken
    off: the same gap now passes; a sudden jump beyond it is still caught."""
    usual_gap.forget()
    await _history(env, 180, "4000.00", "3976.00")  # the coin 60 bps below gold, all along
    await _quote(env, HFM, "4000.00")
    await _quote(env, PAXG, "3976.00")
    dev = await _deviation(env, "XAU/USD", "HFM")
    assert dev.usual_gap_bps == D("-60.00")
    assert dev.label is DataLabel.DELAYED and dev.bps is not None and dev.bps < D("0.1")
    raw = await _deviation(env, "XAU/USD")  # a page without the venue: as it is, 60 bps
    assert raw.usual_gap_bps is None and raw.bps is not None and D(60) < raw.bps < D(61)
    env.clock.advance(seconds=30)
    await _quote(env, PAXG, "3950.00")  # 125 bps below now: 65 beyond its usual gap
    await _quote(env, HFM, "4000.00")
    dev = await _deviation(env, "XAU/USD", "HFM")
    assert dev.bps is not None and D(65) < dev.bps < D(67)


async def test_too_few_shared_minutes_are_compared_as_before(env: Env) -> None:
    usual_gap.forget()
    # one minute short of the least: the quotes of the minute now are shared too
    await _history(env, usual_gap.MIN_MINUTES - 2, "4000.00", "3976.00")
    await _quote(env, HFM, "4000.00")
    await _quote(env, PAXG, "3976.00")
    dev = await _deviation(env, "XAU/USD", "HFM")
    assert dev.usual_gap_bps is None and dev.bps is not None and D(60) < dev.bps < D(61)


async def test_a_reference_too_far_from_its_market_is_never_taken_as_usual(env: Env) -> None:
    usual_gap.forget()
    await _history(env, 180, "4000.00", "3880.00")  # 300 bps below: not a usual gap
    await _quote(env, HFM, "4000.00")
    await _quote(env, PAXG, "3880.00")
    dev = await _deviation(env, "XAU/USD", "HFM")
    assert dev.usual_gap_bps == -usual_gap.MAX_GAP_BPS
    assert dev.bps is not None and dev.bps > D(150)  # still refused by R10's 50


async def test_the_worker_keeps_the_usual_gaps_so_the_checks_never_measure_them(env: Env) -> None:
    usual_gap.forget()
    await _history(env, 180, "4000.00", "3976.00")
    async with env.db.connect() as conn:
        assert await usual_gap.refresh(conn, env.clock.now()) >= 1
        hfm = await conn.scalar(
            select(instruments.c.id).where(instruments.c.canonical_key == HFM[0])
        )
        paxg = await conn.scalar(
            select(instruments.c.id).where(instruments.c.canonical_key == PAXG[0])
        )
    async with env.db.connect() as conn:
        kept = await usual_gap.usual(conn, hfm, paxg, env.clock.now())
        env.clock.advance(minutes=29)
        assert await usual_gap.usual(conn, hfm, paxg, env.clock.now()) is kept  # not measured
        env.clock.advance(minutes=2)
        again = await usual_gap.usual(conn, hfm, paxg, env.clock.now())  # older than 30 min
    assert kept is not None and kept.bps == D("-60.00") and kept.minutes == 180
    assert again is not None and again is not kept
