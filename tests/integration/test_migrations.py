from __future__ import annotations

import asyncio
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import asyncpg
import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import Connection, text
from sqlalchemy.dialects.postgresql import asyncpg as pg_asyncpg
from sqlalchemy.ext.asyncio import create_async_engine

from cosmic.core.config import Settings
from cosmic.db import bootstrap
from cosmic.db.all_tables import metadata
from cosmic.db.migrate import downgrade, head_revision, upgrade


async def _tables(settings: Settings, dbname: str) -> set[str]:
    assert settings.db_superuser_password
    conn = await asyncpg.connect(
        host=settings.db_host,
        port=settings.db_port,
        user=settings.db_superuser,
        password=settings.db_superuser_password.get_secret_value(),
        database=dbname,
    )
    try:
        rows = await conn.fetch("SELECT tablename FROM pg_tables WHERE schemaname='public'")
        return {r["tablename"] for r in rows}
    finally:
        await conn.close()


async def test_fresh_upgrade_downgrade_upgrade(settings: Settings) -> None:
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        assert {"users", "audit_events", "jobs"} <= await _tables(settings, name)
        await asyncio.to_thread(downgrade, settings, "base", name)
        assert await _tables(settings, name) == {"alembic_version"}
        await asyncio.to_thread(upgrade, settings, "head", name)
        assert "audit_events" in await _tables(settings, name)
    finally:
        await bootstrap.drop_database(settings, name)


async def _superuser(settings: Settings, dbname: str) -> asyncpg.Connection:
    assert settings.db_superuser_password
    return await asyncpg.connect(
        host=settings.db_host,
        port=settings.db_port,
        user=settings.db_superuser,
        password=settings.db_superuser_password.get_secret_value(),
        database=dbname,
    )


SANDBOX_ROW = (
    "INSERT INTO accounts (id, alias, kind, venue_id, broker_adapter, base_currency, status, "
    "reconciliation_status, created_at, updated_at) VALUES ($1, $2, 'SANDBOX', $3, $4, 'USDT', "
    "'ACTIVE', 'UNKNOWN', now(), now())"
)


async def test_sandbox_accounts_are_constrained_and_block_downgrade(settings: Settings) -> None:
    """0009 (ADR-026): a SANDBOX account must use the test-network adapter, only one may be
    active per adapter, and the downgrade refuses while one exists (nothing is deleted)."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            venue = uuid.uuid4()
            await conn.execute(
                "INSERT INTO venues (id, key, name, kind, timezone, session, created_at) "
                "VALUES ($1, 'BINANCE_TESTNET', 'test network', 'SIMULATED', 'UTC', '24x7', now())",
                venue,
            )
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(SANDBOX_ROW, uuid.uuid4(), "sbx-paper", venue, "paper")
            await conn.execute(SANDBOX_ROW, uuid.uuid4(), "sbx-one", venue, "binance_spot_testnet")
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(
                    SANDBOX_ROW, uuid.uuid4(), "sbx-two", venue, "binance_spot_testnet"
                )
        finally:
            await conn.close()
        with pytest.raises(Exception, match="SANDBOX accounts exist"):
            await asyncio.to_thread(downgrade, settings, "0008_strategy_library", name)
        assert "broker_contract_runs" in await _tables(settings, name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_the_total_loss_stop_is_kept_by_the_database_and_blocks_downgrade(
    settings: Settings,
) -> None:
    """0013 (ADR-030 addendum 3): a mandate may carry a total loss limit and end STOPPED; the
    limit is immutable like its other terms, and the downgrade refuses while either is used."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            venue, account, user, mandate = (uuid.uuid4() for _ in range(4))
            await conn.execute(
                "INSERT INTO venues (id, key, name, kind, timezone, session, created_at) "
                "VALUES ($1, 'PAPERV', 'paper', 'SIMULATED', 'UTC', '24x7', now())",
                venue,
            )
            await conn.execute(
                "INSERT INTO accounts (id, alias, kind, venue_id, broker_adapter, base_currency, "
                "status, reconciliation_status, created_at, updated_at) VALUES ($1, 'paper-x', "
                "'PAPER', $2, 'paper', 'USD', 'ACTIVE', 'UNKNOWN', now(), now())",
                account,
                venue,
            )
            await conn.execute(
                "INSERT INTO users (id, username, display_name, password_hash, roles, "
                "password_changed_at, created_at, updated_at) VALUES ($1, 'owner', 'o', 'x', "
                "ARRAY['OWNER'], now(), now(), now())",
                user,
            )
            await conn.execute(
                "INSERT INTO trading_mandates (id, account_id, strategy_key, timeframe, "
                "instruments, max_loss_per_trade, max_trades_per_day, max_open_positions, "
                "daily_loss_limit, status, granted_by, granted_at, expires_at, total_loss_limit) "
                "VALUES ($1, $2, 'turtle_20_10', '1h', ARRAY['X'], 30, 5, 2, 90, 'ACTIVE', $3, "
                "now(), now() + interval '1 day', 300)",
                mandate,
                account,
                user,
            )
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="immutable"):
                await conn.execute(
                    "UPDATE trading_mandates SET total_loss_limit = 3000 WHERE id = $1", mandate
                )
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(
                    "UPDATE trading_mandates SET status = 'GONE', ended_at = now() WHERE id = $1",
                    mandate,
                )
            await conn.execute(
                "UPDATE trading_mandates SET status = 'STOPPED', ended_at = now(), "
                "ended_by = 'system:mandate', end_reason = 'total loss limit' WHERE id = $1",
                mandate,
            )
        finally:
            await conn.close()
        with pytest.raises(Exception, match="use the total loss stop"):
            await asyncio.to_thread(downgrade, settings, "0012_mandate_money", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_daily_mandates_are_allowed_and_block_downgrade(settings: Settings) -> None:
    """0015 (ADR-030 addendum 5): a mandate may run on daily bars ('1d') but on no other
    timeframe, and the downgrade refuses while a daily mandate exists."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            venue, account, user = (uuid.uuid4() for _ in range(3))
            await conn.execute(
                "INSERT INTO venues (id, key, name, kind, timezone, session, created_at) "
                "VALUES ($1, 'PAPERV', 'paper', 'SIMULATED', 'UTC', '24x7', now())",
                venue,
            )
            await conn.execute(
                "INSERT INTO accounts (id, alias, kind, venue_id, broker_adapter, base_currency, "
                "status, reconciliation_status, created_at, updated_at) VALUES ($1, 'paper-x', "
                "'PAPER', $2, 'paper', 'USD', 'ACTIVE', 'UNKNOWN', now(), now())",
                account,
                venue,
            )
            await conn.execute(
                "INSERT INTO users (id, username, display_name, password_hash, roles, "
                "password_changed_at, created_at, updated_at) VALUES ($1, 'owner', 'o', 'x', "
                "ARRAY['OWNER'], now(), now(), now())",
                user,
            )
            insert = (
                "INSERT INTO trading_mandates (id, account_id, strategy_key, timeframe, "
                "instruments, max_loss_per_trade, max_trades_per_day, max_open_positions, "
                "daily_loss_limit, status, granted_by, granted_at, expires_at) "
                "VALUES ($1, $2, 'ema_200_trend', $3, ARRAY['X'], 2, 5, 2, 6, 'ACTIVE', $4, "
                "now(), now() + interval '90 days')"
            )
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(insert, uuid.uuid4(), account, "1w", user)
            await conn.execute(insert, uuid.uuid4(), account, "1d", user)
        finally:
            await conn.close()
        with pytest.raises(Exception, match="daily mandates exist"):
            await asyncio.to_thread(downgrade, settings, "0014_auto_competitions", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_competition_runs_are_append_only_and_block_downgrade(settings: Settings) -> None:
    """0014 (ADR-031): a competition run can be added, never changed or deleted, and the
    downgrade refuses while one exists."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            run = uuid.uuid4()
            await conn.execute(
                "INSERT INTO auto_competitions (id, created_at, code_version, forward_from, "
                "data_until, trials, result, result_hash) VALUES ($1, now(), 'v', now(), now(), "
                "1, '{}'::jsonb, 'h')",
                run,
            )
            for sql in (
                "UPDATE auto_competitions SET trials = 2 WHERE id = $1",
                "DELETE FROM auto_competitions WHERE id = $1",
            ):
                with pytest.raises(asyncpg.InsufficientPrivilegeError, match="append-only"):
                    await conn.execute(sql, run)
        finally:
            await conn.close()
        with pytest.raises(Exception, match="competition runs exist"):
            await asyncio.to_thread(downgrade, settings, "0013_mandate_total_stop", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_live_locks_hold_in_the_database_and_block_downgrade(settings: Settings) -> None:
    """0016 (ADR-034): a LIVE account only with the live Binance adapter, activations only for
    LIVE accounts and immutable, and the downgrade back to 0015 works while unused but refuses
    once a LIVE account exists (tested at 0016 itself, before 0017's own refusal)."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        await asyncio.to_thread(downgrade, settings, "0015_mandate_timeframe", name)
        assert "live_key_checks" not in await _tables(settings, name)
        await asyncio.to_thread(upgrade, settings, "0016_live_locks", name)
        conn = await _superuser(settings, name)
        try:
            venue, user, live, activation = (uuid.uuid4() for _ in range(4))
            await conn.execute(
                "INSERT INTO venues (id, key, name, kind, timezone, session, created_at) "
                "VALUES ($1, 'BINANCE', 'Binance', 'EXCHANGE', 'UTC', '24x7', now())",
                venue,
            )
            await conn.execute(
                "INSERT INTO users (id, username, display_name, password_hash, roles, "
                "password_changed_at, created_at, updated_at) VALUES ($1, 'owner', 'o', 'x', "
                "ARRAY['OWNER'], now(), now(), now())",
                user,
            )
            row = (
                "INSERT INTO accounts (id, alias, kind, venue_id, broker_adapter, base_currency, "
                "status, reconciliation_status, created_at, updated_at) VALUES ($1, $2, 'LIVE', "
                "$3, $4, 'USDT', 'ACTIVE', 'UNKNOWN', now(), now())"
            )
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(row, uuid.uuid4(), "real-x", venue, "some_live")
            await conn.execute(row, live, "real-100", venue, "binance_spot_live")
            await conn.execute(
                "INSERT INTO live_activations (id, activated_by, readiness_snapshot, "
                "activated_at, account_id, cap, expires_at, reason) VALUES ($1, $2, '{}', now(), "
                "$3, 100, now() + interval '30 days', 'start with $100')",
                activation,
                user,
                live,
            )
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="append-only"):
                await conn.execute(
                    "UPDATE live_activations SET cap = 1000 WHERE id = $1", activation
                )
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(
                    "INSERT INTO live_activations (id, activated_by, readiness_snapshot, "
                    "activated_at, account_id, cap, expires_at, reason) VALUES ($1, $2, '{}', "
                    "now(), $3, 100, now() + interval '91 days', 'too long a time')",
                    uuid.uuid4(),
                    user,
                    live,
                )
        finally:
            await conn.close()
        with pytest.raises(Exception, match="live activations, key checks or LIVE accounts exist"):
            await asyncio.to_thread(downgrade, settings, "0015_mandate_timeframe", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_a_live_account_names_its_key_for_good_and_blocks_downgrade(
    settings: Settings,
) -> None:
    """0017 (ADR-034): a LIVE account needs its key's fingerprint (16 hex characters), keeps it
    and stays LIVE; no account becomes LIVE by an update; one active LIVE account at most; the
    downgrade refuses while one exists."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            venue = uuid.uuid4()
            await conn.execute(
                "INSERT INTO venues (id, key, name, kind, timezone, session, created_at) "
                "VALUES ($1, 'BINANCE', 'Binance', 'EXCHANGE', 'UTC', '24x7', now())",
                venue,
            )
            row = (
                "INSERT INTO accounts (id, alias, kind, venue_id, broker_adapter, base_currency, "
                "status, reconciliation_status, created_at, updated_at, key_fingerprint) VALUES "
                "($1, $2, $3, $4, $5, 'USDT', 'ACTIVE', 'UNKNOWN', now(), now(), $6)"
            )
            live = "binance_spot_live"
            for bad in (None, "", "not-a-fingerprint", "0123456789ABCDEF"):
                with pytest.raises(asyncpg.CheckViolationError):
                    await conn.execute(row, uuid.uuid4(), "real-x", "LIVE", venue, live, bad)
            first = uuid.uuid4()
            await conn.execute(row, first, "real-a", "LIVE", venue, live, "0123456789abcdef")
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(row, uuid.uuid4(), "real-b", "LIVE", venue, live, "0" * 16)
            paper = uuid.uuid4()
            await conn.execute(row, paper, "paper-a", "PAPER", venue, "paper", None)
            for sql, account in (
                ("UPDATE accounts SET key_fingerprint = 'ffffffffffffffff' WHERE id = $1", first),
                (
                    "UPDATE accounts SET kind = 'PAPER', broker_adapter = 'paper' WHERE id = $1",
                    first,
                ),
                (
                    "UPDATE accounts SET kind = 'LIVE', broker_adapter = 'binance_spot_live', "
                    "key_fingerprint = '1111111111111111' WHERE id = $1",
                    paper,
                ),
            ):
                with pytest.raises(asyncpg.InsufficientPrivilegeError):
                    await conn.execute(sql, account)
            await conn.execute("UPDATE accounts SET status = 'DISABLED' WHERE id = $1", first)
        finally:
            await conn.close()
        with pytest.raises(Exception, match="the schema before 0017 cannot hold their keys"):
            await asyncio.to_thread(downgrade, settings, "0016_live_locks", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_self_renewing_runs_are_paper_only_and_block_downgrade(settings: Settings) -> None:
    """0019 (S49): only a PAPER account's run may renew itself, a run is continued at most once,
    a stop is append-only, and the downgrade refuses while any of them exists."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            venue, paper, sandbox, user = (uuid.uuid4() for _ in range(4))
            await conn.execute(
                "INSERT INTO venues (id, key, name, kind, timezone, session, created_at) "
                "VALUES ($1, 'PAPERV', 'paper', 'SIMULATED', 'UTC', '24x7', now())",
                venue,
            )
            await conn.execute(
                "INSERT INTO accounts (id, alias, kind, venue_id, broker_adapter, base_currency, "
                "status, reconciliation_status, created_at, updated_at) VALUES ($1, 'paper-x', "
                "'PAPER', $2, 'paper', 'USD', 'ACTIVE', 'UNKNOWN', now(), now())",
                paper,
                venue,
            )
            await conn.execute(SANDBOX_ROW, sandbox, "sandbox-x", venue, "binance_spot_testnet")
            await conn.execute(
                "INSERT INTO users (id, username, display_name, password_hash, roles, "
                "password_changed_at, created_at, updated_at) VALUES ($1, 'owner', 'o', 'x', "
                "ARRAY['OWNER'], now(), now(), now())",
                user,
            )
            insert = (
                "INSERT INTO trading_mandates (id, account_id, strategy_key, timeframe, "
                "instruments, max_loss_per_trade, max_trades_per_day, max_open_positions, "
                "daily_loss_limit, status, granted_by, granted_at, expires_at, capital, "
                "total_loss_limit, auto_renew) VALUES ($1, $2, 'turtle_55_20', '1d', "
                "ARRAY['X'], 2, 5, 2, 6, $3, $4, now(), now() + interval '90 days', 100, 20, true)"
            )
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="simulated"):
                await conn.execute(insert, uuid.uuid4(), sandbox, "ACTIVE", user)
            await conn.execute(insert, uuid.uuid4(), paper, "ACTIVE", user)
        finally:
            await conn.close()
        with pytest.raises(Exception, match="the schema before 0019 cannot hold them"):
            await asyncio.to_thread(downgrade, settings, "0018_fill_book_checks", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_gold_reading_decisions_are_append_only_and_block_downgrade(
    settings: Settings,
) -> None:
    """0021 (S64): the HFM demo's gold-reading decisions are append-only, one per mandate and
    candle, and the downgrade refuses while any exists."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            venue, paper, user, mandate = (uuid.uuid4() for _ in range(4))
            await conn.execute(
                "INSERT INTO venues (id, key, name, kind, timezone, session, created_at) "
                "VALUES ($1, 'PAPERV', 'paper', 'SIMULATED', 'UTC', '24x7', now())",
                venue,
            )
            await conn.execute(
                "INSERT INTO accounts (id, alias, kind, venue_id, broker_adapter, base_currency, "
                "status, reconciliation_status, created_at, updated_at) VALUES ($1, 'paper-x', "
                "'PAPER', $2, 'paper', 'USD', 'ACTIVE', 'UNKNOWN', now(), now())",
                paper,
                venue,
            )
            await conn.execute(
                "INSERT INTO users (id, username, display_name, password_hash, roles, "
                "password_changed_at, created_at, updated_at) VALUES ($1, 'owner', 'o', 'x', "
                "ARRAY['OWNER'], now(), now(), now())",
                user,
            )
            await conn.execute(
                "INSERT INTO trading_mandates (id, account_id, strategy_key, timeframe, "
                "instruments, max_loss_per_trade, max_trades_per_day, max_open_positions, "
                "daily_loss_limit, status, granted_by, granted_at, expires_at) VALUES ($1, $2, "
                "'gold_reading', '1h', ARRAY['X'], 2, 5, 1, 6, 'ACTIVE', $3, now(), "
                "now() + interval '90 days')",
                mandate,
                paper,
                user,
            )
            insert = (
                "INSERT INTO gold_hfm_decisions (id, mandate_id, bar, at, decision, action, "
                "reasons) VALUES ($1, $2, '2026-11-04 12:00+00', now(), 'WAIT', 'WAIT', '[]')"
            )
            await conn.execute(insert, uuid.uuid4(), mandate)
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(insert, uuid.uuid4(), mandate)  # once per candle
            with pytest.raises(asyncpg.PostgresError, match="is append-only"):
                await conn.execute("UPDATE gold_hfm_decisions SET action = 'PROPOSED'")
        finally:
            await conn.close()
        with pytest.raises(Exception, match="the schema before 0021 cannot hold them"):
            await asyncio.to_thread(downgrade, settings, "0020_gold_simulation", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_shorts_only_on_a_cfd_of_a_simulated_account_and_block_downgrade(
    settings: Settings,
) -> None:
    """0022 (S66): a position may be below zero only on a CFD of a PAPER or SANDBOX account;
    spot stays long-only; the downgrade refuses while a short exists."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            venue, paper, base, quote, spot, cfd = (uuid.uuid4() for _ in range(6))
            await conn.execute(
                "INSERT INTO venues (id, key, name, kind, timezone, session, created_at) "
                "VALUES ($1, 'PAPERV', 'paper', 'SIMULATED', 'UTC', '24x7', now())",
                venue,
            )
            await conn.execute(
                "INSERT INTO accounts (id, alias, kind, venue_id, broker_adapter, base_currency, "
                "status, reconciliation_status, created_at, updated_at) VALUES ($1, 'paper-x', "
                "'PAPER', $2, 'paper', 'USD', 'ACTIVE', 'UNKNOWN', now(), now())",
                paper,
                venue,
            )
            for aid, sym, kind in ((base, "XAU", "METAL"), (quote, "USD", "FIAT")):
                await conn.execute(
                    "INSERT INTO assets (id, symbol, name, kind, display_decimals) "
                    "VALUES ($1, $2, $2, $3, 2)",
                    aid,
                    sym,
                    kind,
                )
            for iid, key, cls in (
                (spot, "SPOT:XAU/USD@PAPERV", "CRYPTO_SPOT"),
                (cfd, "CFD:XAU/USD@PAPERV", "CFD"),
            ):
                await conn.execute(
                    "INSERT INTO instruments (id, canonical_key, pair_key, venue_id, "
                    "base_asset_id, quote_asset_id, asset_class, status, tradable, updated_at) "
                    "VALUES ($1, $2, 'XAU/USD', $3, $4, $5, $6, 'ONLINE', true, now())",
                    iid,
                    key,
                    venue,
                    base,
                    quote,
                    cls,
                )
            insert = (
                "INSERT INTO positions (account_id, instrument_id, quantity, updated_at) "
                "VALUES ($1, $2, -1, now())"
            )
            with pytest.raises(asyncpg.CheckViolationError, match="only possible on a CFD"):
                await conn.execute(insert, paper, spot)
            await conn.execute(insert, paper, cfd)  # a short of a CFD on a simulated account
        finally:
            await conn.close()
        with pytest.raises(Exception, match="the schema before 0022 cannot hold them"):
            await asyncio.to_thread(downgrade, settings, "0021_gold_hfm_decisions", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_a_second_hfm_demo_account_is_allowed_and_blocks_downgrade(
    settings: Settings,
) -> None:
    """0026 (S74): a SANDBOX account may use the second HFM demo adapter, one active at a time
    like every adapter; unknown adapters stay refused; the downgrade refuses while one exists."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            venue = uuid.uuid4()
            await conn.execute(
                "INSERT INTO venues (id, key, name, kind, timezone, session, created_at) "
                "VALUES ($1, 'HFM', 'HFM', 'BROKER', 'UTC', 'weekdays', now())",
                venue,
            )
            await conn.execute(SANDBOX_ROW, uuid.uuid4(), "hfm-demo", venue, "hfm_mt5_demo")
            await conn.execute(SANDBOX_ROW, uuid.uuid4(), "hfm-demo-2", venue, "hfm_mt5_demo_2")
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(SANDBOX_ROW, uuid.uuid4(), "hfm-x", venue, "hfm_mt5_demo_2")
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(SANDBOX_ROW, uuid.uuid4(), "hfm-y", venue, "hfm_mt5_demo_3")
        finally:
            await conn.close()
        with pytest.raises(Exception, match="the schema before 0026 cannot hold it"):
            await asyncio.to_thread(downgrade, settings, "0025_selftest_replaced", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_only_the_daily_gold_robot_may_risk_over_5_percent_and_blocks_downgrade(
    settings: Settings,
) -> None:
    """0027 (S75): a mandate's risk per trade stays at most 5 % except the daily gold robot's,
    up to 15 %; the downgrade refuses while a mandate above 5 % exists."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            venue, account = uuid.uuid4(), uuid.uuid4()
            await conn.execute(
                "INSERT INTO venues (id, key, name, kind, timezone, session, created_at) "
                "VALUES ($1, 'HFM', 'HFM', 'BROKER', 'UTC', 'weekdays', now())",
                venue,
            )
            await conn.execute(SANDBOX_ROW, account, "hfm-demo-2", venue, "hfm_mt5_demo_2")
            row = (
                "INSERT INTO trading_mandates (id, account_id, strategy_key, instruments, "
                "max_loss_per_trade, max_trades_per_day, max_open_positions, daily_loss_limit, "
                "status, granted_by, granted_at, expires_at, capital, risk_pct, mode, timeframe) "
                "VALUES ($1, $2, $3, ARRAY['CFD:XAU/USD@HFM'], 240, 1, 1, 240, 'ACTIVE', $4, "
                "now(), now() + interval '1 day', 2000, $5, 'AUTO', '1d')"
            )
            owner = uuid.uuid4()
            await conn.execute(
                "INSERT INTO users (id, username, display_name, password_hash, roles, "
                "password_changed_at, created_at, updated_at) VALUES ($1, 'owner', 'o', 'x', "
                "ARRAY['OWNER'], now(), now(), now())",
                owner,
            )
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(row, uuid.uuid4(), account, "turtle_55_20", owner, 6)
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(row, uuid.uuid4(), account, "gold_daily", owner, 16)
            await conn.execute(row, uuid.uuid4(), account, "gold_daily", owner, 12)
        finally:
            await conn.close()
        with pytest.raises(Exception, match="the schema before 0027 cannot hold it"):
            await asyncio.to_thread(downgrade, settings, "0026_second_hfm_demo", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_robot_controls_are_bounded_and_block_downgrade(settings: Settings) -> None:
    """0028 (S79): a robot's controls keep the owner's rules within bounds and one of four
    statuses; the downgrade refuses while one exists."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            venue, account, owner, mandate = (uuid.uuid4() for _ in range(4))
            await conn.execute(
                "INSERT INTO venues (id, key, name, kind, timezone, session, created_at) "
                "VALUES ($1, 'HFM', 'HFM', 'BROKER', 'UTC', 'weekdays', now())",
                venue,
            )
            await conn.execute(SANDBOX_ROW, account, "hfm-demo", venue, "hfm_mt5_demo")
            await conn.execute(
                "INSERT INTO users (id, username, display_name, password_hash, roles, "
                "password_changed_at, created_at, updated_at) VALUES ($1, 'owner', 'o', 'x', "
                "ARRAY['OWNER'], now(), now(), now())",
                owner,
            )
            await conn.execute(
                "INSERT INTO trading_mandates (id, account_id, strategy_key, timeframe, "
                "instruments, max_loss_per_trade, max_trades_per_day, max_open_positions, "
                "daily_loss_limit, status, granted_by, granted_at, expires_at) VALUES ($1, $2, "
                "'gold_reading', '1h', ARRAY['CFD:XAU/USD@HFM'], 2, 5, 1, 6, 'ACTIVE', $3, now(), "
                "now() + interval '1 day')",
                mandate,
                account,
                owner,
            )
            row = (
                "INSERT INTO robot_controls (mandate_id, pause_after_losses, take_profit_r, "
                "daily_target, measure, session_started_at, status, status_reason, status_at, "
                "updated_at, updated_by) VALUES ($1, $2, $3, $4, $5, now(), $6, 'x', now(), now(), "
                "'test')"
            )
            for bad in (
                (0, 2, None, "REALIZED", "RUNNING"),  # pause after 0 losses
                (3, 20, None, "REALIZED", "RUNNING"),  # take-profit 20 × the risk
                (3, 2, 0, "REALIZED", "RUNNING"),  # a goal of 0
                (3, 2, None, "GROSS", "RUNNING"),
                (3, 2, None, "REALIZED", "DONE"),
            ):
                with pytest.raises(asyncpg.CheckViolationError):
                    await conn.execute(row, mandate, *bad)
            await conn.execute(row, mandate, 3, 2, 4, "REALIZED_AND_FLOATING", "TARGET_REACHED")
        finally:
            await conn.close()
        with pytest.raises(Exception, match="the schema before 0028 cannot hold them"):
            await asyncio.to_thread(downgrade, settings, "0027_gold_daily_risk", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_ai_keys_one_active_per_provider_tests_append_only_and_block_downgrade(
    settings: Settings,
) -> None:
    """0029 (S81): at most one active portal key per provider; test results are append-only;
    the downgrade refuses while either holds a row."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            key = (
                "INSERT INTO ai_provider_keys (id, provider_key, ciphertext, nonce, last4, "
                "added_at, added_by) VALUES ($1, 'groq', '\\x00'::bytea, $2, 'WXYZ', now(), 'x')"
            )
            await conn.execute(key, uuid.uuid4(), b"0" * 12)
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(key, uuid.uuid4(), b"1" * 12)
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(key, uuid.uuid4(), b"short")
            test_id = uuid.uuid4()
            await conn.execute(
                "INSERT INTO ai_provider_tests (id, provider_key, at, key_source, auth_ok, "
                "model_ok, inference_ok, schema_ok, detail) VALUES ($1, 'groq', now(), 'PORTAL', "
                "true, true, true, true, 'ok')",
                test_id,
            )
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="append-only"):
                await conn.execute(
                    "UPDATE ai_provider_tests SET detail = 'x' WHERE id = $1", test_id
                )
        finally:
            await conn.close()
        with pytest.raises(Exception, match="the schema before 0029 cannot hold them"):
            await asyncio.to_thread(downgrade, settings, "0028_robot_controls", name)
    finally:
        await bootstrap.drop_database(settings, name)


def _prepared(statement: Any) -> tuple[str, list[Any]]:
    """A statement as the application sends it: its text with numbered parameters, and their
    values in that order."""
    state = statement.compile(dialect=pg_asyncpg.dialect()).construct_expanded_state()
    return state.statement, list(state.positional_parameters)


def _reads(plan: Any) -> list[tuple[str, str, str | None]]:
    """Every table a plan reads: how (the node), which table, through which index."""
    found: list[tuple[str, str, str | None]] = []

    def walk(node: dict[str, Any]) -> None:
        if "Relation Name" in node:
            found.append((node["Node Type"], node["Relation Name"], node.get("Index Name")))
        for child in node.get("Plans", ()):
            walk(child)

    walk(plan[0]["Plan"])
    return found


async def test_what_is_asked_many_times_a_second_never_reads_a_whole_table(
    settings: Settings,
) -> None:
    """0034 (S92). Production, 2026-11-16: "the latest quote" read all 537,000 quotes at every
    call (0.19 to 0.37 s; four fifths of the database's work), "when was HFM's last quote
    stored" read all of HFM's, and the fast lane's "does an order wait?" read every command
    ever sent, every 20 ms. Here, with tables of that kind and the plans a long-running
    process ends up with (prepared once, for any parameter), each reads one index and no
    table whole."""
    from cosmic.market import data as md
    from cosmic.trading import bridge_fast, bridge_sync

    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            defs = {
                r["indexname"]: r["indexdef"]
                for r in await conn.fetch(
                    "SELECT indexname, indexdef FROM pg_indexes "
                    "WHERE indexname IN ('quotes_latest', 'bridge_commands_pending')"
                )
            }
            assert defs["quotes_latest"].endswith("USING btree (instrument_id, source_ts)")
            assert defs["bridge_commands_pending"].endswith(
                "USING btree (bridge, created_at) WHERE (status = 'PENDING'::text)"
            )
            # Tables of the kind production has: many quotes of a few instruments from two
            # sources each, and thousands of finished commands. Rows only, without the rows
            # they refer to (this throwaway database, as superuser).
            await conn.execute("SET session_replication_role = replica")
            venue, hfm_gold, hfm_btc, other = (uuid.uuid4() for _ in range(4))
            await conn.execute(
                "INSERT INTO venues (id, key, name, kind, timezone, session, created_at) "
                "VALUES ($1, $2, 'HFM', 'EXCHANGE', 'UTC', '24x7', now())",
                venue,
                bridge_sync.VENUE,
            )
            for iid, key, of in ((hfm_gold, "A", venue), (hfm_btc, "B", venue), (other, "C", None)):
                await conn.execute(
                    "INSERT INTO instruments (id, canonical_key, pair_key, venue_id, "
                    "base_asset_id, quote_asset_id, asset_class, status, updated_at) "
                    "VALUES ($1, $2, $2, $3, $1, $1, 'CRYPTO_SPOT', 'ONLINE', now())",
                    iid,
                    key,
                    of if of is not None else uuid.uuid4(),
                )
                await conn.execute(
                    "INSERT INTO quotes (id, instrument_id, source_id, bid, ask, source_ts, "
                    "ingested_at, fetch_run_id) "
                    "SELECT gen_random_uuid(), $1, CASE WHEN n % 2 = 0 THEN $2::uuid ELSE $3 END, "
                    "1, 2, now() - n * interval '15 seconds', now() - n * interval '15 seconds', $2 "
                    "FROM generate_series(1, 20000) AS n",
                    iid,
                    uuid.uuid4(),
                    uuid.uuid4(),
                )
            await conn.execute(
                "INSERT INTO bridge_commands (id, bridge, kind, payload, status, created_at, "
                "expires_at) SELECT gen_random_uuid(), 'hfm-demo', "
                "CASE WHEN n % 3 = 0 THEN 'SUBMIT' ELSE 'RATES' END, '{}', 'DONE', "
                "now() - n * interval '1 minute', now() FROM generate_series(1, 5000) AS n"
            )
            await conn.execute("SET session_replication_role = origin")
            await conn.execute("ANALYZE")
            # The plan for any parameter: what a prepared statement settles on after a few runs.
            await conn.execute("SET plan_cache_mode = force_generic_plan")

            async def reads(statement: Any) -> list[tuple[str, str, str | None]]:
                sql, args = _prepared(statement)
                return _reads(await (await conn.prepare(sql)).explain(*args))

            latest = await reads(md.latest_quote_statement(hfm_gold))
            assert ("Index Scan", "quotes", "quotes_latest") in latest, latest
            stored = await reads(bridge_sync.last_stored_statement())
            assert ("Index Scan", "quotes", "quotes_latest") in stored, stored
            waiting = await reads(bridge_fast.waiting_statement("hfm-demo"))
            assert waiting == [("Index Scan", "bridge_commands", "bridge_commands_pending")]
            # The two tables that grow are never read otherwise (the registry's few rows may be).
            grows = {"quotes": "quotes_latest", "bridge_commands": "bridge_commands_pending"}
            for plan in (latest, stored, waiting):
                for how, table, index in plan:
                    if table in grows:
                        assert how.startswith("Index") and index == grows[table], plan
            # And they answer what they are asked: the newest quote, and when it was stored.
            sql, args = _prepared(md.latest_quote_statement(hfm_gold))
            newest = await conn.fetchval(
                "SELECT max(ingested_at) FROM quotes WHERE instrument_id = ANY($1::uuid[])",
                [hfm_gold, hfm_btc],
            )
            assert await conn.fetch(sql, *args) == []  # joined to rows this database lacks
            sql, args = _prepared(bridge_sync.last_stored_statement())
            assert await conn.fetchval(sql, *args) == newest
            sql, args = _prepared(bridge_fast.waiting_statement("hfm-demo"))
            assert await conn.fetch(sql, *args) == []
            await conn.execute(
                "INSERT INTO bridge_commands (id, bridge, kind, payload, status, created_at, "
                "expires_at) VALUES (gen_random_uuid(), 'hfm-demo', 'SUBMIT', '{}', 'PENDING', "
                "now(), now())"
            )
            assert len(await conn.fetch(sql, *args)) == 1
        finally:
            await conn.close()
        # The downgrade puts the quotes' index back as it was and drops the other.
        await asyncio.to_thread(downgrade, settings, "0033_bars_unfinished", name)
        conn = await _superuser(settings, name)
        try:
            assert (
                await conn.fetchval(
                    "SELECT indexdef FROM pg_indexes WHERE indexname = 'quotes_latest'"
                )
            ).endswith("USING btree (instrument_id, source_id, source_ts)")
            assert await conn.fetchval("SELECT to_regclass('bridge_commands_pending')") is None
        finally:
            await conn.close()
    finally:
        await bootstrap.drop_database(settings, name)


async def test_unfinished_candles_have_their_own_index(settings: Settings) -> None:
    """0033 (S89): closing the candles before a new price searched every candle stored (1.2 s a
    price with four years of HFM's history, production 2026-11-13). The candles that are not
    complete have an index of their own, and the statement that closes them names exactly its
    condition, so it can be found through it."""
    from cosmic.market import hfm_candles

    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            index = await conn.fetchval(
                "SELECT indexdef FROM pg_indexes WHERE indexname = 'bars_unfinished'"
            )
            assert index.endswith(
                "USING btree (instrument_id, source_id, timeframe, open_time) "
                "WHERE (NOT is_complete)"
            )
            closing = " ".join(str(hfm_candles.CLOSE_EARLIER).split())
            assert closing.endswith("open_time < :t AND is_complete = false")
            # With no other way allowed, the planner reads the unfinished candles' index for it.
            for only_this_index in (
                "SET enable_seqscan = off",
                "SET enable_bitmapscan = off",
                "ALTER TABLE bars DROP CONSTRAINT bars_pkey",  # this throwaway database only
            ):
                await conn.execute(only_this_index)
            plan = await conn.fetch(
                "EXPLAIN UPDATE bars SET is_complete = true WHERE instrument_id = $1 AND "
                "source_id = $1 AND timeframe = '1m' AND open_time < now() AND "
                "is_complete = false",
                uuid.uuid4(),
            )
            assert any("bars_unfinished" in r[0] for r in plan), plan
        finally:
            await conn.close()
    finally:
        await bootstrap.drop_database(settings, name)


async def test_the_fast_lanes_prices_have_their_table_and_the_downgrade_drops_it(
    settings: Settings,
) -> None:
    """0032 (S87): one row a bridge of the fast lane's newest prices; not evidence, so the
    downgrade drops it and the upgrade brings it back."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            row = (
                "INSERT INTO bridge_fast (bridge, received_at, ticks, server_utc_offset_ms) "
                "VALUES ('hfm-demo', now(), '{}', 7200000)"
            )
            await conn.execute(row)
            with pytest.raises(asyncpg.UniqueViolationError):  # one row a bridge
                await conn.execute(row)
            assert await conn.fetchval("SELECT info FROM bridge_fast") == "{}"
        finally:
            await conn.close()
        await asyncio.to_thread(downgrade, settings, "0031_gold_predictions", name)
        conn = await _superuser(settings, name)
        try:
            assert await conn.fetchval("SELECT to_regclass('bridge_fast')") is None
        finally:
            await conn.close()
        await asyncio.to_thread(upgrade, settings, "head", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_gold_predictions_are_once_a_candle_append_only_and_block_downgrade(
    settings: Settings,
) -> None:
    """0031 (S85): one prediction per candle and model, with probabilities or a reason, never
    rewritten; outcomes once per direction; the downgrade refuses while a row exists. (The
    approvals in advance, sealed and one waiting per robot: ``tests/trading/test_gold_m1.py``.)"""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            row = (
                "INSERT INTO gold_predictions (id, bar, model, at, p_buy, p_sell, setup, why, "
                "features) VALUES ($1, $2, 'm1-prob-1', now(), $3, $4, $5, $6, '{}')"
            )
            bar = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)
            first = uuid.uuid4()
            await conn.execute(row, first, bar, Decimal("0.2698"), Decimal("0.2660"), "BUY", None)
            with pytest.raises(asyncpg.UniqueViolationError):  # once per candle and model
                await conn.execute(
                    row, uuid.uuid4(), bar, Decimal("0.3"), Decimal("0.3"), "WAIT", None
                )
            later = bar + timedelta(minutes=1)
            for bad in (
                (Decimal("0.27"), None, "WAIT", None),  # both probabilities, or neither
                (None, None, "WAIT", None),  # no estimate needs its reason
                (None, None, "BUY", "market closed"),  # no estimate is never a setup
                (Decimal("1.2"), Decimal("0.2"), "WAIT", None),
            ):
                with pytest.raises(asyncpg.CheckViolationError):
                    await conn.execute(row, uuid.uuid4(), later, *bad)
            await conn.execute(row, uuid.uuid4(), later, None, None, "WAIT", "market closed")
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="append-only"):
                await conn.execute("UPDATE gold_predictions SET p_buy = 0.9 WHERE id = $1", first)
            outcome = (
                "INSERT INTO gold_prediction_outcomes (prediction_id, side, outcome, resolved_at, "
                "minutes) VALUES ($1, $2, $3, now(), 2)"
            )
            await conn.execute(outcome, first, "BUY", "TP")
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(outcome, first, "BUY", "SL")
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(outcome, first, "SELL", "MAYBE")
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="append-only"):
                await conn.execute("DELETE FROM gold_prediction_outcomes")
        finally:
            await conn.close()
        with pytest.raises(Exception, match="the schema before 0031 cannot hold them"):
            await asyncio.to_thread(downgrade, settings, "0030_broker_connections", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_broker_connections_keep_real_read_only_passwords_sealed_and_block_downgrade(
    settings: Settings,
) -> None:
    """0030 (S83): a REAL account is held only with its investor password and never gets an
    execution switch; one live record per MT5 account and per terminal (a disconnected one may
    be added again); a stored password is sealed (only its revocation is recorded, once); the
    history is append-only; sign-in commands are allowed; the downgrade refuses while any row
    exists."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            row = (
                "INSERT INTO broker_connections (id, nickname, broker, platform, login, server, "
                "fingerprint, declared_type, password_kind, slot, status, execution_enabled, "
                "created_at, created_by, updated_at, updated_by) VALUES ($1, 'x', 'HFM', 'MT5', "
                "$2, 'HFMarketsGlobal-Demo', '0123456789abcdef', $3, $4, $5, $6, $7, now(), 'u', "
                "now(), 'u')"
            )
            for bad in (
                (1, "REAL", "MASTER", "hfm-real", "NEW", False),  # REAL: investor password only
                (1, "REAL", "INVESTOR", "hfm-real", "NEW", True),  # REAL: never executable
                (1, "DEMO", "MASTER", "hfm-demo", "NEW", True),  # unverified: never executable
            ):
                with pytest.raises(asyncpg.CheckViolationError):
                    await conn.execute(row, uuid.uuid4(), *bad)
            first = uuid.uuid4()
            await conn.execute(row, first, 1, "DEMO", "MASTER", "hfm-demo", "NEW", False)
            with pytest.raises(asyncpg.UniqueViolationError):  # the same MT5 account twice
                await conn.execute(
                    row, uuid.uuid4(), 1, "DEMO", "MASTER", "hfm-demo-2", "NEW", False
                )
            with pytest.raises(asyncpg.UniqueViolationError):  # two accounts on one terminal
                await conn.execute(row, uuid.uuid4(), 2, "DEMO", "MASTER", "hfm-demo", "NEW", False)
            await conn.execute(
                row, uuid.uuid4(), 1, "DEMO", "MASTER", "hfm-demo", "DISCONNECTED", False
            )  # a disconnected one stays beside it
            cred = uuid.uuid4()
            await conn.execute(
                "INSERT INTO broker_credentials (id, connection_id, kind, ciphertext, nonce, "
                "added_at, added_by) VALUES ($1, $2, 'MASTER', '\\x01'::bytea, $3, now(), 'u')",
                cred,
                first,
                b"0" * 12,
            )
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="sealed"):
                await conn.execute(
                    "UPDATE broker_credentials SET ciphertext = '\\x02'::bytea WHERE id = $1",
                    cred,
                )
            await conn.execute(
                "UPDATE broker_credentials SET revoked_at = now(), revoked_by = 'u' WHERE id = $1",
                cred,
            )
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="sealed"):
                await conn.execute(
                    "UPDATE broker_credentials SET revoked_at = now() + interval '1 s' "
                    "WHERE id = $1",
                    cred,
                )
            event = uuid.uuid4()
            await conn.execute(
                "INSERT INTO broker_connection_events (id, connection_id, at, kind, ok, message, "
                "actor) VALUES ($1, $2, now(), 'TEST', true, 'ok', 'u')",
                event,
                first,
            )
            with pytest.raises(asyncpg.InsufficientPrivilegeError, match="append-only"):
                await conn.execute(
                    "UPDATE broker_connection_events SET message = 'x' WHERE id = $1", event
                )
            await conn.execute(
                "INSERT INTO bridge_commands (id, bridge, kind, payload, status, created_at, "
                "expires_at) VALUES ($1, 'hfm-demo-2', 'LOGIN', '{}', 'PENDING', now(), now())",
                uuid.uuid4(),
            )
        finally:
            await conn.close()
        with pytest.raises(Exception, match="the schema before 0030 cannot hold them"):
            await asyncio.to_thread(downgrade, settings, "0029_ai_provider_keys", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_a_replaced_self_test_has_its_own_outcome_and_blocks_downgrade(
    settings: Settings,
) -> None:
    """0025 (S72): a self-test run replaced by the owner's newer START ends REPLACED, not
    FAILED; other outcomes stay refused; the downgrade refuses while a replaced run exists."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            venue, paper, user, mandate = (uuid.uuid4() for _ in range(4))
            await conn.execute(
                "INSERT INTO venues (id, key, name, kind, timezone, session, created_at) "
                "VALUES ($1, 'PAPERV', 'paper', 'SIMULATED', 'UTC', '24x7', now())",
                venue,
            )
            await conn.execute(
                "INSERT INTO accounts (id, alias, kind, venue_id, broker_adapter, base_currency, "
                "status, reconciliation_status, created_at, updated_at) VALUES ($1, 'paper-x', "
                "'PAPER', $2, 'paper', 'USD', 'ACTIVE', 'UNKNOWN', now(), now())",
                paper,
                venue,
            )
            await conn.execute(
                "INSERT INTO users (id, username, display_name, password_hash, roles, "
                "password_changed_at, created_at, updated_at) VALUES ($1, 'owner', 'o', 'x', "
                "ARRAY['OWNER'], now(), now(), now())",
                user,
            )
            await conn.execute(
                "INSERT INTO trading_mandates (id, account_id, strategy_key, timeframe, "
                "instruments, max_loss_per_trade, max_trades_per_day, max_open_positions, "
                "daily_loss_limit, status, granted_by, granted_at, expires_at) VALUES ($1, $2, "
                "'gold_reading', '1h', ARRAY['X'], 2, 5, 1, 6, 'ACTIVE', $3, now(), "
                "now() + interval '90 days')",
                mandate,
                paper,
                user,
            )
            insert = (
                "INSERT INTO gold_hfm_selftests (id, mandate_id, requested_by, requested_at, "
                "phase, outcome, updated_at, finished_at) VALUES ($1, $2, $3, now(), 'DONE', $4, "
                "now(), now())"
            )
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(insert, uuid.uuid4(), mandate, user, "SKIPPED")
            await conn.execute(insert, uuid.uuid4(), mandate, user, "REPLACED")
        finally:
            await conn.close()
        with pytest.raises(Exception, match="the schema before 0025 cannot hold them"):
            await asyncio.to_thread(downgrade, settings, "0024_ai_gold_opinions", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_a_simulated_account_trades_one_rule_for_good_and_blocks_downgrade(
    settings: Settings,
) -> None:
    """0035 (S102): a simulated gold account trades the gold reading or the TEST rule, set when
    it starts and never changed; a decision may carry its evaluation; the downgrade refuses
    while an account trades the TEST rule."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            user, old, robot = (uuid.uuid4() for _ in range(3))
            await conn.execute(
                "INSERT INTO users (id, username, display_name, password_hash, roles, "
                "password_changed_at, created_at, updated_at) VALUES ($1, 'owner', 'o', 'x', "
                "ARRAY['OWNER'], now(), now(), now())",
                user,
            )
            insert = (
                "INSERT INTO gold_sim_accounts (id, name, starting_balance, currency, created_by, "
                "created_at, status, status_changed_at, status_reason{rule}) VALUES ($1, $2, 100, "
                "'USD', $3, now(), 'RUNNING', now(), 'started'{value})"
            )
            await conn.execute(insert.format(rule="", value=""), old, "before", user)
            assert await conn.fetchval("SELECT rule FROM gold_sim_accounts WHERE id = $1", old) == (
                "gold_sim"
            )
            await conn.execute(
                insert.format(rule=", rule", value=", 'gold_trend_buy'"), robot, "robot a", user
            )
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(
                    insert.format(rule=", rule", value=", 'other'"), uuid.uuid4(), "x", user
                )
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute(
                    "UPDATE gold_sim_accounts SET rule = 'gold_sim' WHERE id = $1", robot
                )
            await conn.execute(
                "INSERT INTO gold_sim_decisions (id, account_id, bar, at, decision, action, "
                "reasons, evaluation) VALUES ($1, $2, now(), now(), 'BUY', 'ASKED', '[]', "
                '\'{"p_win": "0.366"}\')',
                uuid.uuid4(),
                robot,
            )
        finally:
            await conn.close()
        with pytest.raises(Exception, match="the schema before 0035 cannot hold it"):
            await asyncio.to_thread(downgrade, settings, "0034_hot_lookups", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_robot_as_demo_may_risk_up_to_30_percent_and_blocks_downgrade(
    settings: Settings,
) -> None:
    """0036 (S110): the TEST rule (Robot A) may risk up to 30 % a trade, on its own HFM demo;
    every other rule keeps its ceiling; the downgrade refuses while such a mandate exists."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            venue, account, owner = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
            await conn.execute(
                "INSERT INTO venues (id, key, name, kind, timezone, session, created_at) "
                "VALUES ($1, 'HFM', 'HFM', 'BROKER', 'UTC', 'weekdays', now())",
                venue,
            )
            await conn.execute(SANDBOX_ROW, account, "hfm-demo-2", venue, "hfm_mt5_demo_2")
            await conn.execute(
                "INSERT INTO users (id, username, display_name, password_hash, roles, "
                "password_changed_at, created_at, updated_at) VALUES ($1, 'owner', 'o', 'x', "
                "ARRAY['OWNER'], now(), now(), now())",
                owner,
            )
            row = (
                "INSERT INTO trading_mandates (id, account_id, strategy_key, instruments, "
                "max_loss_per_trade, max_trades_per_day, max_open_positions, daily_loss_limit, "
                "status, granted_by, granted_at, expires_at, capital, risk_pct, mode, timeframe) "
                "VALUES ($1, $2, $3, ARRAY['CFD:XAU/USD@HFM'], 30, 10, 1, 30, 'ACTIVE', $4, "
                "now(), now() + interval '1 day', 100, $5, 'AUTO', '1h')"
            )
            for rule, pct in (("gold_trend_buy", 31), ("gold_daily", 16), ("gold_m1", 11)):
                with pytest.raises(asyncpg.CheckViolationError, match="risk_pct"):
                    await conn.execute(row, uuid.uuid4(), account, rule, owner, pct)
            await conn.execute(row, uuid.uuid4(), account, "gold_trend_buy", owner, 30)
        finally:
            await conn.close()
        with pytest.raises(Exception, match="the schema before 0036 cannot hold it"):
            await asyncio.to_thread(downgrade, settings, "0035_sim_rule", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_a_start_approved_in_advance_is_sealed_one_waiting_and_blocks_downgrade(
    settings: Settings,
) -> None:
    """0037 (S111): the owner's START when ready keeps its terms sealed; only its ending is
    written, once; one waits at a time; it cannot be deleted; the downgrade refuses while one
    exists."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            owner = uuid.uuid4()
            await conn.execute(
                "INSERT INTO users (id, username, display_name, password_hash, roles, "
                "password_changed_at, created_at, updated_at) VALUES ($1, 'owner', 'o', 'x', "
                "ARRAY['OWNER'], now(), now(), now())",
                owner,
            )
            row = (
                "INSERT INTO robot_starts (id, robot, owner_id, armed_at, armed_by, expires_at, "
                "terms) VALUES ($1, 'ROBOT_A', $2, now(), 'user:o', now() + interval '3 days', "
                '\'{"max_loss_per_trade": "30"}\')'
            )
            first = uuid.uuid4()
            await conn.execute(row, first, owner)
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(row, uuid.uuid4(), owner)
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute("UPDATE robot_starts SET terms = '{}' WHERE id = $1", first)
            with pytest.raises(asyncpg.CheckViolationError):  # STARTED needs its mandate
                await conn.execute(
                    "UPDATE robot_starts SET ended = 'STARTED', ended_at = now() WHERE id = $1",
                    first,
                )
            await conn.execute(
                "UPDATE robot_starts SET ended = 'CANCELLED', ended_at = now() WHERE id = $1",
                first,
            )
            with pytest.raises(asyncpg.InsufficientPrivilegeError):  # ended: never again
                await conn.execute(
                    "UPDATE robot_starts SET ended = 'EXPIRED', ended_at = now() WHERE id = $1",
                    first,
                )
            await conn.execute(row, uuid.uuid4(), owner)  # the next may wait now
        finally:
            await conn.close()
        with pytest.raises(Exception, match="the schema before 0037 cannot hold them"):
            await asyncio.to_thread(downgrade, settings, "0036_trend_demo_risk", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_manual_trading_records_are_append_only_bounded_and_block_downgrade(
    settings: Settings,
) -> None:
    """0038 (S113): the owner's risk rules never above 10 % a trade nor a default above the
    maximum; the journal refuses the same request twice; neither is ever edited or deleted;
    the downgrade refuses while either holds a row."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            owner = uuid.uuid4()
            await conn.execute(
                "INSERT INTO users (id, username, display_name, password_hash, roles, "
                "password_changed_at, created_at, updated_at) VALUES ($1, 'owner', 'o', 'x', "
                "ARRAY['OWNER'], now(), now(), now())",
                owner,
            )
            rules = (
                "INSERT INTO manual_risk_settings (version, params, reason, created_by, "
                "created_at) VALUES ($1, $2::jsonb, 'r', 'user:o', now())"
            )
            for bad in (
                '{"risk_pct_default": "1", "risk_pct_max": "11"}',
                '{"risk_pct_default": "3", "risk_pct_max": "2"}',
            ):
                with pytest.raises(asyncpg.CheckViolationError):
                    await conn.execute(rules, 1, bad)
            await conn.execute(rules, 1, '{"risk_pct_default": "1", "risk_pct_max": "2"}')
            entry = (
                "INSERT INTO manual_journal (id, owner_id, created_at, kind, symbol, side, "
                "request_key) VALUES ($1, $2, now(), 'PLACED', 'XAUUSD', 'BUY', 'key-0001')"
            )
            await conn.execute(entry, uuid.uuid4(), owner)
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(entry, uuid.uuid4(), owner)
            for sql in (
                "UPDATE manual_journal SET note = 'x'",
                "DELETE FROM manual_journal",
                "UPDATE manual_risk_settings SET reason = 'x'",
                "DELETE FROM manual_risk_settings",
            ):
                with pytest.raises(asyncpg.RaiseError, match="append-only"):
                    await conn.execute(sql)
        finally:
            await conn.close()
        with pytest.raises(Exception, match="manual trading records exist"):
            await asyncio.to_thread(downgrade, settings, "0037_robot_starts", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_metadata_matches_migrated_schema(settings: Settings, _database: str) -> None:
    engine = create_async_engine(settings.owner_dsn(_database))

    def diff(sync_conn: Connection) -> list[object]:
        ctx = MigrationContext.configure(sync_conn, opts={"compare_type": True})
        return [d for d in compare_metadata(ctx, metadata) if not _ignorable(d)]

    try:
        async with engine.connect() as conn:
            differences = await conn.run_sync(diff)
    finally:
        await engine.dispose()
    assert differences == [], differences


# Expression (full-text) indexes from migration 0007: Alembic cannot compare expression
# indexes reliably, so they are checked by name below and by query plan in test_search.py.
# S141e (0043): one outside watchdog address in use, an index on the expression (true).
# S141e2 (0044): one B2 key in use, the same kind of index.
EXPRESSION_INDEXES = frozenset(
    {
        "claims_fts",
        "artifacts_report_fts",
        "trade_intents_fts",
        "ops_watchdog_one_in_use",
        "ops_offsite_keys_one_in_use",
    }
)


def _ignorable(diff: object) -> bool:
    if not isinstance(diff, tuple):
        return False
    # alembic_version is managed by Alembic itself.
    if diff[0] == "remove_table" and getattr(diff[1], "name", "") == "alembic_version":
        return True
    return diff[0] == "remove_index" and getattr(diff[1], "name", "") in EXPRESSION_INDEXES


async def test_expression_indexes_exist(settings: Settings, _database: str) -> None:
    engine = create_async_engine(settings.owner_dsn(_database))
    try:
        async with engine.connect() as conn:
            found = {
                r[0]
                for r in await conn.execute(
                    text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")
                )
            }
    finally:
        await engine.dispose()
    assert found >= EXPRESSION_INDEXES


def test_head_revision_known() -> None:
    assert head_revision()


async def test_an_exness_account_is_only_ever_the_real_one_read_only_and_blocks_downgrade(
    settings: Settings,
) -> None:
    """0039 (S115): Exness is allowed for the owner's real account only, with its investor
    password and never an execution switch; another broker is refused; the downgrade refuses
    while an Exness account is saved. (0040 adds the owner's Exness demo: tested below.)"""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "0039_exness_read_only", name)
        conn = await _superuser(settings, name)
        try:
            add = (
                "INSERT INTO broker_connections (id, nickname, broker, platform, login, server, "
                "fingerprint, declared_type, password_kind, status, created_at, created_by, "
                "updated_at, updated_by) VALUES ($1, 'n', $2, 'MT5', $3, 'Exness-MT5Real', "
                "'0123456789abcdef', $4, $5, 'NEW', now(), 'u', now(), 'u')"
            )
            for broker, login, declared, kind in (
                ("EXNESS", 1, "DEMO", "MASTER"),  # a demo at Exness: never
                ("OTHER", 2, "REAL", "INVESTOR"),  # an unknown broker
            ):
                with pytest.raises(asyncpg.CheckViolationError):
                    await conn.execute(add, uuid.uuid4(), broker, login, declared, kind)
            await conn.execute(add, uuid.uuid4(), "EXNESS", 3, "REAL", "INVESTOR")
        finally:
            await conn.close()
        with pytest.raises(Exception, match="an Exness account is saved"):
            await asyncio.to_thread(downgrade, settings, "0038_manual_trading", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_the_owners_exness_demo_may_trade_its_real_account_never_and_blocks_downgrade(
    settings: Settings,
) -> None:
    """0040 (S119, ADR-042): an Exness connection may now also be the owner's demo, with its
    own password, and a SANDBOX account may use the Exness demo adapter. A REAL Exness account
    still never has an execution switch, nor a master password; a LIVE account never uses the
    demo adapter; the downgrade refuses while the demo is saved."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            add = (
                "INSERT INTO broker_connections (id, nickname, broker, platform, login, server, "
                "fingerprint, declared_type, password_kind, status, created_at, created_by, "
                "updated_at, updated_by) VALUES ($1, 'n', 'EXNESS', 'MT5', $2, 'Exness-MT5Trial', "
                "'0123456789abcdef', $3, $4, 'NEW', now(), 'u', now(), 'u')"
            )
            for login, declared, kind in ((1, "DEMO", "INVESTOR"), (2, "REAL", "MASTER")):
                with pytest.raises(asyncpg.CheckViolationError):
                    await conn.execute(add, uuid.uuid4(), login, declared, kind)
            demo = uuid.uuid4()
            await conn.execute(add, demo, 3, "DEMO", "MASTER")
            real = uuid.uuid4()
            await conn.execute(add, real, 4, "REAL", "INVESTOR")
            with pytest.raises(asyncpg.CheckViolationError):  # the real one never trades
                await conn.execute(
                    "UPDATE broker_connections SET execution_enabled = true WHERE id = $1", real
                )
            venue = uuid.uuid4()
            await conn.execute(
                "INSERT INTO venues (id, key, name, kind, timezone, session, created_at) "
                "VALUES ($1, 'EXNESS', 'Exness', 'BROKER', 'UTC', 'weekdays', now())",
                venue,
            )
            await conn.execute(SANDBOX_ROW, uuid.uuid4(), "exness-demo", venue, "exness_mt5_demo")
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(
                    SANDBOX_ROW.replace("'SANDBOX'", "'LIVE'"),
                    uuid.uuid4(),
                    "exness-live",
                    venue,
                    "exness_mt5_demo",
                )
        finally:
            await conn.close()
        with pytest.raises(Exception, match="the schema before 0040 cannot hold it"):
            await asyncio.to_thread(downgrade, settings, "0039_exness_read_only", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_both_robots_exness_demos_and_robot_bs_start_and_block_downgrade(
    settings: Settings,
) -> None:
    """0041 (S125, ADR-046): a SANDBOX account may use the robots' own Exness demo adapters
    (terminal 1's for Robot B, terminal 2's for Robot A), never a LIVE one; the owner's START
    when ready may be Robot B's too, one waiting per robot; the downgrade refuses while either
    is saved, and runs once they are gone."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            venue = uuid.uuid4()
            await conn.execute(
                "INSERT INTO venues (id, key, name, kind, timezone, session, created_at) "
                "VALUES ($1, 'EXNESS', 'Exness', 'BROKER', 'UTC', 'weekdays', now())",
                venue,
            )
            robot_b, robot_a = uuid.uuid4(), uuid.uuid4()
            await conn.execute(SANDBOX_ROW, robot_b, "exness-demo-1", venue, "exness_mt5_demo_1")
            await conn.execute(SANDBOX_ROW, robot_a, "exness-demo-2", venue, "exness_mt5_demo_2")
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(
                    SANDBOX_ROW.replace("'SANDBOX'", "'LIVE'"),
                    uuid.uuid4(),
                    "exness-live",
                    venue,
                    "exness_mt5_demo_1",
                )
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(SANDBOX_ROW, uuid.uuid4(), "x-demo", venue, "exness_mt5_demo_3")
            owner = uuid.uuid4()
            await conn.execute(
                "INSERT INTO users (id, username, display_name, password_hash, roles, "
                "password_changed_at, created_at, updated_at) VALUES ($1, 'owner', 'o', 'x', "
                "ARRAY['OWNER'], now(), now(), now())",
                owner,
            )
            row = (
                "INSERT INTO robot_starts (id, robot, owner_id, armed_at, armed_by, expires_at, "
                "terms) VALUES ($1, $2, $3, now(), 'user:o', now() + interval '3 days', '{}')"
            )
            start_b = uuid.uuid4()
            await conn.execute(row, start_b, "ROBOT_B", owner)
            await conn.execute(row, uuid.uuid4(), "ROBOT_A", owner)  # one waiting per robot
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(row, uuid.uuid4(), "ROBOT_B", owner)
            with pytest.raises(asyncpg.CheckViolationError):  # S151a: C and D may; E never
                await conn.execute(row, uuid.uuid4(), "ROBOT_E", owner)
        finally:
            await conn.close()
        with pytest.raises(Exception, match="0041 is not undone"):
            await asyncio.to_thread(downgrade, settings, "0040_exness_demo", name)
        conn = await _superuser(settings, name)
        try:
            await conn.execute(
                "DELETE FROM accounts WHERE broker_adapter IN "
                "('exness_mt5_demo_1', 'exness_mt5_demo_2')"
            )
        finally:
            await conn.close()
        with pytest.raises(Exception, match="a START when ready of Robot B is saved"):
            await asyncio.to_thread(downgrade, settings, "0040_exness_demo", name)
        conn = await _superuser(settings, name)
        try:
            await conn.execute("DELETE FROM robot_starts WHERE robot = 'ROBOT_B'")
        finally:
            await conn.close()
        await asyncio.to_thread(downgrade, settings, "0040_exness_demo", name)
        await asyncio.to_thread(upgrade, settings, "head", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_robot_bs_demo_may_risk_up_to_10_percent_and_blocks_downgrade(
    settings: Settings,
) -> None:
    """0042 (S134): the 1-minute rule (Robot B) may risk up to 10 % a trade, on its own demo;
    every other rule keeps its ceiling; the downgrade runs while no such mandate exists and
    refuses once one does."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        await asyncio.to_thread(downgrade, settings, "0041_robots_on_exness", name)
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            venue, account, owner = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
            await conn.execute(
                "INSERT INTO venues (id, key, name, kind, timezone, session, created_at) "
                "VALUES ($1, 'EXNESS', 'Exness', 'BROKER', 'UTC', 'weekdays', now())",
                venue,
            )
            await conn.execute(SANDBOX_ROW, account, "exness-demo-1", venue, "exness_mt5_demo_1")
            await conn.execute(
                "INSERT INTO users (id, username, display_name, password_hash, roles, "
                "password_changed_at, created_at, updated_at) VALUES ($1, 'owner', 'o', 'x', "
                "ARRAY['OWNER'], now(), now(), now())",
                owner,
            )
            row = (
                "INSERT INTO trading_mandates (id, account_id, strategy_key, instruments, "
                "max_loss_per_trade, max_trades_per_day, max_open_positions, daily_loss_limit, "
                "status, granted_by, granted_at, expires_at, capital, risk_pct, mode, timeframe) "
                "VALUES ($1, $2, $3, ARRAY['CFD:XAU/USD@EXNESS'], 9.81, 5, 2, 29.43, 'ACTIVE', "
                "$4, now(), now() + interval '1 day', 98.11, $5, 'AUTO', '1h')"
            )
            for rule, pct in (("gold_m1", 11), ("gold_reading", 6), ("turtle_20_10", 6)):
                with pytest.raises(asyncpg.CheckViolationError, match="risk_pct"):
                    await conn.execute(row, uuid.uuid4(), account, rule, owner, pct)
            await conn.execute(row, uuid.uuid4(), account, "gold_m1", owner, 10)
        finally:
            await conn.close()
        with pytest.raises(Exception, match="the schema before 0042 cannot hold it"):
            await asyncio.to_thread(downgrade, settings, "0041_robots_on_exness", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_robots_c_and_d_demos_starts_and_d_risk_and_block_downgrade(
    settings: Settings,
) -> None:
    """0045 (S151a, ADR-061): a SANDBOX account may use terminal 4's and terminal 5's Exness demo
    adapters (Robot C's and Robot D's), never a LIVE one; the owner's START when ready may be
    Robot C's or Robot D's; Robot D's rule may risk up to 10 % a trade, Robot C's 5 % as every
    rule; the downgrade refuses while any of them is saved, and runs once they are gone."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            venue, owner = uuid.uuid4(), uuid.uuid4()
            await conn.execute(
                "INSERT INTO venues (id, key, name, kind, timezone, session, created_at) "
                "VALUES ($1, 'EXNESS', 'Exness', 'BROKER', 'UTC', 'weekdays', now())",
                venue,
            )
            robot_c, robot_d = uuid.uuid4(), uuid.uuid4()
            await conn.execute(SANDBOX_ROW, robot_c, "exness-demo-4", venue, "exness_mt5_demo_4")
            await conn.execute(SANDBOX_ROW, robot_d, "exness-demo-5", venue, "exness_mt5_demo_5")
            # A review: the LIVE row carries a key, so that only the adapter check can refuse it.
            live_row = (
                SANDBOX_ROW.replace("'SANDBOX'", "'LIVE'")
                .replace("created_at, updated_at)", "created_at, updated_at, key_fingerprint)")
                .replace("now(), now())", "now(), now(), 'abcdef0123456789')")
            )
            assert "key_fingerprint" in live_row and "'LIVE'" in live_row
            for adapter in ("exness_mt5_demo_4", "exness_mt5_demo_5"):
                with pytest.raises(asyncpg.CheckViolationError, match="accounts_adapter_check"):
                    await conn.execute(
                        live_row, uuid.uuid4(), f"live-{adapter[-1]}", venue, adapter
                    )
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(SANDBOX_ROW, uuid.uuid4(), "x-demo", venue, "exness_mt5_demo_6")
            await conn.execute(
                "INSERT INTO users (id, username, display_name, password_hash, roles, "
                "password_changed_at, created_at, updated_at) VALUES ($1, 'owner', 'o', 'x', "
                "ARRAY['OWNER'], now(), now(), now())",
                owner,
            )
            start = (
                "INSERT INTO robot_starts (id, robot, owner_id, armed_at, armed_by, expires_at, "
                "terms) VALUES ($1, $2, $3, now(), 'user:o', now() + interval '3 days', '{}')"
            )
            await conn.execute(start, uuid.uuid4(), "ROBOT_C", owner)
            await conn.execute(start, uuid.uuid4(), "ROBOT_D", owner)
            with pytest.raises(asyncpg.UniqueViolationError):  # one waiting per robot
                await conn.execute(start, uuid.uuid4(), "ROBOT_D", owner)
            with pytest.raises(asyncpg.CheckViolationError):
                await conn.execute(start, uuid.uuid4(), "ROBOT_E", owner)
            mandate = (
                "INSERT INTO trading_mandates (id, account_id, strategy_key, instruments, "
                "max_loss_per_trade, max_trades_per_day, max_open_positions, daily_loss_limit, "
                "status, granted_by, granted_at, expires_at, capital, risk_pct, mode, timeframe) "
                "VALUES ($1, $2, $3, ARRAY['CFD:XAU/USD@EXNESS'], 1000, 5, 1, 3000, 'ACTIVE', "
                "$4, now(), now() + interval '1 day', 10000, $5, 'AUTO', '1h')"
            )
            for rule, account, pct in (
                ("gold_trend_d", robot_d, 10.01),
                ("gold_trend_c", robot_c, 5.01),
                ("gold_reading", robot_c, 6),
            ):
                with pytest.raises(asyncpg.CheckViolationError, match="risk_pct"):
                    await conn.execute(mandate, uuid.uuid4(), account, rule, owner, pct)
            await conn.execute(mandate, uuid.uuid4(), robot_c, "gold_trend_c", owner, 2)
            await conn.execute(mandate, uuid.uuid4(), robot_d, "gold_trend_d", owner, 10)
        finally:
            await conn.close()
        with pytest.raises(Exception, match="Robot C's or Robot D's Exness demo has an account"):
            await asyncio.to_thread(downgrade, settings, "0044_offsite_copy", name)
        conn = await _superuser(settings, name)
        try:
            await conn.execute("SET session_replication_role = replica")  # mandates refer to them
            await conn.execute(
                "DELETE FROM accounts WHERE broker_adapter IN "
                "('exness_mt5_demo_4', 'exness_mt5_demo_5')"
            )
        finally:
            await conn.close()
        with pytest.raises(Exception, match="a START when ready of Robot C or Robot D is saved"):
            await asyncio.to_thread(downgrade, settings, "0044_offsite_copy", name)
        conn = await _superuser(settings, name)
        try:
            await conn.execute("DELETE FROM robot_starts WHERE robot IN ('ROBOT_C', 'ROBOT_D')")
        finally:
            await conn.close()
        with pytest.raises(Exception, match="a Robot D mandate risks more than 5 percent"):
            await asyncio.to_thread(downgrade, settings, "0044_offsite_copy", name)
        conn = await _superuser(settings, name)
        try:
            await conn.execute("SET session_replication_role = replica")
            await conn.execute("DELETE FROM trading_mandates WHERE strategy_key = 'gold_trend_d'")
        finally:
            await conn.close()
        await asyncio.to_thread(downgrade, settings, "0044_offsite_copy", name)
        conn = await _superuser(settings, name)
        try:  # a review: the narrower checks are back after the downgrade
            venue = await conn.fetchval("SELECT id FROM venues WHERE key = 'EXNESS'")
            with pytest.raises(asyncpg.CheckViolationError, match="accounts_adapter_check"):
                await conn.execute(SANDBOX_ROW, uuid.uuid4(), "c-demo", venue, "exness_mt5_demo_4")
            with pytest.raises(asyncpg.CheckViolationError, match="robot_starts_robot_check"):
                await conn.execute(start, uuid.uuid4(), "ROBOT_C", owner)
            robot_a = uuid.uuid4()
            await conn.execute(SANDBOX_ROW, robot_a, "exness-demo-2", venue, "exness_mt5_demo_2")
            with pytest.raises(asyncpg.CheckViolationError, match="risk_pct"):
                await conn.execute(mandate, uuid.uuid4(), robot_a, "gold_trend_d", owner, 6)
            await conn.execute("SET session_replication_role = replica")
            await conn.execute("DELETE FROM accounts WHERE id = $1", robot_a)
        finally:
            await conn.close()
        await asyncio.to_thread(upgrade, settings, "head", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_a_venues_newest_status_is_read_on_its_own_index(settings: Settings) -> None:
    """S126. Production, 2026-11-28: each risk check's "the venue's newest status" read and
    sorted every status row of the venue (110,000 of HFM's; 130 ms, two or three times an
    order, most of the 0.75 s from a robot's decision to its order). Read by the venue's id,
    it is one backward step on ``venue_status_latest``, whatever the plan cache settles on
    (what it answers: ``tests/integration/test_ingestion.py``, ``tests/e2e/test_bridge_sync.py``)."""
    from cosmic.market import data as md

    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            await conn.execute("SET session_replication_role = replica")
            venue, other, source = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
            for vid, key in ((venue, "HFM"), (other, "EXNESS")):
                await conn.execute(
                    "INSERT INTO venues (id, key, name, kind, timezone, session, created_at) "
                    "VALUES ($1, $2, $2, 'BROKER', 'UTC', 'weekdays', now())",
                    vid,
                    key,
                )
            await conn.execute(
                "INSERT INTO venue_status (id, venue_id, source_id, status, indicator, "
                "description, ingested_at) SELECT gen_random_uuid(), "
                "CASE WHEN n % 5 = 0 THEN $2::uuid ELSE $1 END, $3, "
                "CASE WHEN n = 1 THEN 'OPERATIONAL' ELSE 'DEGRADED' END, 'x', 'x', "
                "now() - n * interval '5 seconds' FROM generate_series(1, 50000) AS n",
                venue,
                other,
                source,
            )
            await conn.execute("SET session_replication_role = origin")
            await conn.execute("ANALYZE")
            await conn.execute("SET plan_cache_mode = force_generic_plan")
            sql, args = _prepared(md.latest_venue_status_statement(venue))
            plan = _reads(await (await conn.prepare(sql)).explain(*args))
            assert ("Index Scan", "venue_status", "venue_status_latest") in plan, plan
            assert all(
                how.startswith("Index") for how, table, _ in plan if table == "venue_status"
            ), plan
        finally:
            await conn.close()
    finally:
        await bootstrap.drop_database(settings, name)


async def test_the_offsite_copy_log_is_append_only_and_the_app_changes_only_what_it_must(
    settings: Settings,
) -> None:
    """0044 (S141e2): the off-site copy's log is never changed; the app may only mark a B2 key
    removed, and on the watchdog only what ``remove`` and ``tick`` write (the S141e review, P3),
    never a sealed address; one key in use; the downgrade gives the whole UPDATE back."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    app = settings.db_app_user
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            owner = uuid.uuid4()
            await conn.execute(
                "INSERT INTO users (id, username, display_name, password_hash, roles, "
                "password_changed_at, created_at, updated_at) VALUES ($1, 'owner', 'o', 'x', "
                "ARRAY['OWNER'], now(), now(), now())",
                owner,
            )
            key = (
                "INSERT INTO ops_offsite_keys (id, nonce, ciphertext, last4, bucket_id, "
                "bucket_name, capabilities, set_at, set_by) VALUES ($1, 'n', 'c', 'abcd', 'b', "
                "'ct-backup-1', ARRAY['writeFiles'], now(), $2)"
            )
            key_id = uuid.uuid4()
            await conn.execute(key, key_id, owner)
            with pytest.raises(asyncpg.UniqueViolationError):
                await conn.execute(key, uuid.uuid4(), owner)
            copy = (
                "INSERT INTO ops_offsite_copies (id, key_id, kind, stem, at, ok, error) "
                "VALUES ($1, $2, $3, $4, now(), $5, $6)"
            )
            await conn.execute(
                copy, uuid.uuid4(), key_id, "UPLOAD", "cosmic-20261223T023000Z", True, None
            )
            for bad in (
                ("UPLOAD", None, True, None),  # a copy names its set
                ("UPLOAD", "not-a-stem", True, None),
                ("UPLOAD", "cosmic-20261223T023000Z", False, None),  # a failure says why
                ("COPY", "cosmic-20261223T023000Z", True, None),
            ):
                with pytest.raises(asyncpg.CheckViolationError):
                    await conn.execute(copy, uuid.uuid4(), key_id, *bad)
            for sql in (
                "UPDATE ops_offsite_copies SET ok = false",
                "DELETE FROM ops_offsite_copies",
            ):
                with pytest.raises(asyncpg.RaiseError, match="append-only"):
                    await conn.execute(sql)

            async def may(table: str, column: str) -> bool:
                return bool(
                    await conn.fetchval(
                        "SELECT has_column_privilege($1, $2, $3, 'UPDATE')", app, table, column
                    )
                )

            assert await may("ops_offsite_keys", "removed_at")
            assert not await may("ops_offsite_keys", "ciphertext")
            assert not await may("ops_offsite_copies", "ok")
            for column in (
                "removed_at",
                "removed_by",
                "last_ping_at",
                "last_fail_at",
                "last_error",
            ):
                assert await may("ops_watchdog", column), column
            for column in ("nonce", "ciphertext", "last4", "set_at", "set_by"):
                assert not await may("ops_watchdog", column), column
            assert await may("notifications", "tried_at")
        finally:
            await conn.close()
        await asyncio.to_thread(downgrade, settings, "0043_reliability", name)
        conn = await _superuser(settings, name)
        try:
            assert await conn.fetchval(
                "SELECT has_column_privilege($1, 'ops_watchdog', 'ciphertext', 'UPDATE')", app
            )
            assert not await conn.fetchval(
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_name = 'notifications' AND column_name = 'tried_at'"
            )
        finally:
            await conn.close()
        assert "ops_offsite_keys" not in await _tables(settings, name)
        await asyncio.to_thread(upgrade, settings, "head", name)
    finally:
        await bootstrap.drop_database(settings, name)


async def test_the_owner_s_choice_of_messages_is_bounded_and_the_downgrade_drops_it(
    settings: Settings,
) -> None:
    """0046 (T8, ADR-062): only the four kinds of news can be stored as switched off, quiet hours
    are both ends or neither, within a day; the app changes a row and never deletes one; the
    downgrade drops the table (every message is sent again), and it comes back empty."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    app = settings.db_app_user
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            owner = uuid.uuid4()
            await conn.execute(
                "INSERT INTO users (id, username, display_name, password_hash, roles, "
                "password_changed_at, created_at, updated_at) VALUES ($1, 'owner', 'o', 'x', "
                "ARRAY['OWNER'], now(), now(), now())",
                owner,
            )
            await conn.execute(
                "INSERT INTO telegram_alert_prefs (user_id, updated_at) VALUES ($1, now())", owner
            )
            row = await conn.fetchrow("SELECT * FROM telegram_alert_prefs")
            assert (row["muted"], row["quiet_from"], row["quiet_to"]) == ([], None, None)
            put = "UPDATE telegram_alert_prefs SET muted = $1, quiet_from = $2, quiet_to = $3"
            every = ["trades", "daily_report", "race", "lessons"]
            for good in ((every, 1320, 420), ([], 0, 480), (["race"], None, None), ([], 0, 1439)):
                await conn.execute(put, *good)
            for bad in (
                (["incident"], None, None),
                (["trades", "emergency_stop"], None, None),
                (["trades", None], None, None),
                (None, None, None),
                ([], 1320, None),
                ([], None, 420),
                ([], 420, 420),
                ([], -1, 420),
                ([], 0, 1440),
            ):
                with pytest.raises((asyncpg.CheckViolationError, asyncpg.NotNullViolationError)):
                    await conn.execute(put, *bad)
            may = "SELECT has_table_privilege($1, 'telegram_alert_prefs', $2)"
            assert [
                await conn.fetchval(may, app, x)
                for x in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")
            ] == [True, True, True, False, False]
        finally:
            await conn.close()
        await asyncio.to_thread(downgrade, settings, "0045_robots_c_d", name)
        assert "telegram_alert_prefs" not in await _tables(settings, name)
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            assert await conn.fetchval("SELECT count(*) FROM telegram_alert_prefs") == 0
        finally:
            await conn.close()
    finally:
        await bootstrap.drop_database(settings, name)


async def test_a_removed_key_or_watchdog_address_stays_removed(settings: Settings) -> None:
    """0044 (the review of S141e2): the app may mark a key removed, never undo or rewrite it."""
    name = f"cosmic_migr_{secrets.token_hex(3)}"
    await bootstrap.bootstrap(settings, name)
    try:
        await asyncio.to_thread(upgrade, settings, "head", name)
        conn = await _superuser(settings, name)
        try:
            owner = uuid.uuid4()
            await conn.execute(
                "INSERT INTO users (id, username, display_name, password_hash, roles, "
                "password_changed_at, created_at, updated_at) VALUES ($1, 'owner', 'o', 'x', "
                "ARRAY['OWNER'], now(), now(), now())",
                owner,
            )
            await conn.execute(
                "INSERT INTO ops_offsite_keys (id, nonce, ciphertext, last4, bucket_id, "
                "bucket_name, capabilities, set_at, set_by) VALUES ($1, 'n', 'c', 'abcd', 'b', "
                "'ct-backup-1', ARRAY['writeFiles'], now(), $2)",
                uuid.uuid4(),
                owner,
            )
            await conn.execute(
                "INSERT INTO ops_watchdog (id, nonce, ciphertext, last4, set_at, set_by) "
                "VALUES ($1, 'n', 'c', 'abcd', now(), $2)",
                uuid.uuid4(),
                owner,
            )
            for table in ("ops_offsite_keys", "ops_watchdog"):
                removal = f"UPDATE {table} SET removed_at = now(), removed_by = $1"  # noqa: S608
                await conn.execute(removal, owner)
                for change in (
                    "removed_at = NULL, removed_by = NULL",
                    "removed_at = now() + interval '1 day'",
                ):
                    with pytest.raises(asyncpg.RaiseError, match="stays removed"):
                        await conn.execute(f"UPDATE {table} SET {change}")  # noqa: S608
            await conn.execute("UPDATE ops_watchdog SET last_error = 'x'")  # the rest may change
        finally:
            await conn.close()
        await asyncio.to_thread(downgrade, settings, "0043_reliability", name)
        await asyncio.to_thread(upgrade, settings, "head", name)
    finally:
        await bootstrap.drop_database(settings, name)
