"""S151c (Robots C and D, part 3): who may grant their rules, and where. Robot C's rule is
granted only on its own demo account on terminal 4, Robot D's only on terminal 5, only on the
terms their START sets; their demos take no other rule; never on a real account."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal as D
from typing import Any

import pytest
from sqlalchemy import select

from cosmic.core.clock import FrozenClock
from cosmic.core.config import Settings
from cosmic.core.errors import ConflictError, PermissionDeniedError
from cosmic.core.ids import uuid7
from cosmic.db.engine import Database
from cosmic.db.schema import notifications
from cosmic.db.schema_execution import trading_mandates
from cosmic.db.schema_market import venues
from cosmic.db.schema_trading import accounts
from cosmic.gold import robot_setup, trend_cd
from cosmic.gold.trend_cd import ROBOT_C, ROBOT_D
from cosmic.sources.ingest import ensure_registry
from cosmic.trading import ledger, mandates
from cosmic.trading.accounts import create_paper_account, get_account
from cosmic.trading.mandates import MandateTerms
from cosmic.trading.policy import active_policy, ensure_default_policy
from tests.helpers import TestUser, make_user, principal_for

# The product as it ships: Exness's gold is the market data, HFM's code dormant.
pytestmark = [pytest.mark.exness_market, pytest.mark.hfm_dormant]

NOW = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)  # a Tuesday: gold trades
C, DD = mandates.GOLD_TREND_C, mandates.GOLD_TREND_D
OTHER_ADAPTERS = [
    "exness_mt5_demo",
    "exness_mt5_demo_1",
    "exness_mt5_demo_2",
    "hfm_mt5_demo",
    "hfm_mt5_demo_2",
    "binance_spot_testnet",
]


async def _world(db: Database) -> tuple[FrozenClock, TestUser]:
    clock = FrozenClock(NOW)
    async with db.transaction() as conn:
        await ensure_registry(conn, NOW)
        await ensure_default_policy(conn, NOW)
    return clock, await make_user(db, clock)


async def _account(
    db: Database, alias: str, adapter: str, kind: str = "SANDBOX", money: str = "10000"
) -> None:
    """An account with ``money`` of demo money booked (its robot's own setup opens it, S151d)."""
    account_id = uuid7()
    async with db.transaction() as conn:
        await conn.execute(
            accounts.insert().values(
                id=account_id,
                alias=alias,
                kind=kind,
                venue_id=await conn.scalar(select(venues.c.id).where(venues.c.key == "EXNESS")),
                broker_adapter=adapter,
                base_currency="USD",
                status="ACTIVE",
                reconciliation_status="OK",
                created_at=NOW,
                updated_at=NOW,
                key_fingerprint="0" * 16 if kind == "LIVE" else None,
            )
        )
        await ledger.post(
            conn,
            account_id=account_id,
            kind="CAPITAL",
            ref_type="account_funding",
            ref_id=str(account_id),
            description="demo money",
            entries=[
                ledger.Entry("CASH", "USD", D(money)),
                ledger.Entry("CAPITAL", "USD", -D(money)),
            ],
            now=NOW,
            is_simulated=kind != "LIVE",
        )


async def _grant(
    db: Database, settings: Settings, owner: TestUser, terms: MandateTerms
) -> uuid.UUID:
    async with db.transaction() as conn:
        return await mandates.grant_approved_in_advance(
            conn,
            owner=owner.user_id,
            actor=robot_setup.ACTOR,
            terms=terms,
            now=NOW,
            settings=settings,
        )


def _terms(p: trend_cd.RobotProfile, **change: Any) -> MandateTerms:
    return trend_cd.terms_for(p, D(10_000)).model_copy(update=change)


@pytest.mark.parametrize(("p", "own"), [(ROBOT_C, ROBOT_C), (ROBOT_D, ROBOT_D)])
async def test_each_is_granted_on_its_own_demo_with_its_own_words(
    db: Database, settings: Settings, p: trend_cd.RobotProfile, own: trend_cd.RobotProfile
) -> None:
    clock, owner = await _world(db)
    await _account(db, own.alias, own.adapter)
    async with db.transaction() as conn:  # and from the owner's own code
        mandate_id = await mandates.grant(
            conn,
            principal=principal_for(owner, clock),
            terms=_terms(p),
            now=NOW,
            settings=settings,
        )
    async with db.connect() as conn:
        row = (
            await conn.execute(select(trading_mandates).where(trading_mandates.c.id == mandate_id))
        ).one()
        text = (await conn.execute(select(notifications.c.payload))).scalars().all()
        assert not await mandates.tell_size_changes(conn, NOW)  # never at half size
    assert (row.strategy_key, row.risk_pct, row.capital) == (p.key, p.risk_pct, D(10_000))
    assert row.max_loss_per_trade == p.loss_cap and row.total_loss_limit == D(10_000)
    said = " ".join(t["text"] for t in text if "text" in t)
    pct = {ROBOT_C.key: ("6", "50"), ROBOT_D.key: ("30", "80")}[p.key]
    assert (
        f"no new trades in a day after losing {pct[0]} % of its balance at 00:00 UTC; it stops "
        f"for good {pct[1]} % below its best."
    ) in said
    assert f"Rule {mandates.AUTO_RULES[p.key]}, Gold (Exness demo); " in said
    assert "loss in a day" not in said and "in total" not in said


NOT_ITS_OWN = "on its own demo account on terminal [45] only|this demo account is Robot [CD]'s own"


async def test_robot_cs_rule_never_on_another_account(db: Database, settings: Settings) -> None:
    _, owner = await _world(db)
    for n, adapter in enumerate([*OTHER_ADAPTERS, ROBOT_D.adapter]):
        alias = f"other-{n}"
        await _account(db, alias, adapter)
        with pytest.raises(ConflictError, match=NOT_ITS_OWN):
            await _grant(db, settings, owner, _terms(ROBOT_C, account_alias=alias))
    await _account(db, "paper-1", "paper", kind="PAPER")
    with pytest.raises(ConflictError, match=NOT_ITS_OWN):
        await _grant(db, settings, owner, _terms(ROBOT_C, account_alias="paper-1"))


async def test_robot_ds_rule_never_on_another_account(db: Database, settings: Settings) -> None:
    _, owner = await _world(db)
    for n, adapter in enumerate([*OTHER_ADAPTERS, ROBOT_C.adapter]):
        alias = f"other-{n}"
        await _account(db, alias, adapter)
        with pytest.raises(ConflictError, match=NOT_ITS_OWN):
            await _grant(db, settings, owner, _terms(ROBOT_D, account_alias=alias))


@pytest.mark.parametrize("p", [ROBOT_C, ROBOT_D])
async def test_never_on_a_real_account(
    db: Database, settings: Settings, p: trend_cd.RobotProfile
) -> None:
    _, owner = await _world(db)
    await _account(db, "real-1", "binance_spot_live", kind="LIVE")
    with pytest.raises(PermissionDeniedError):
        await _grant(db, settings, owner, _terms(p, account_alias="real-1"))
    async with db.connect() as conn:
        assert (await active_policy(conn))[0] == 1  # nothing raised, nothing changed


@pytest.mark.parametrize("p", [ROBOT_C, ROBOT_D])
async def test_its_demo_takes_no_other_rule(
    db: Database, settings: Settings, p: trend_cd.RobotProfile
) -> None:
    """Every other rule, granted by the owner's own code (the approval in advance takes a
    robot's rule only, so this is the path a research rule would come by)."""
    clock, owner = await _world(db)
    await _account(db, p.alias, p.adapter)
    for key in mandates.AUTO_RULES:
        if key == p.key:
            continue
        with pytest.raises(ConflictError, match=f"this demo account is {p.label}'s own"):
            async with db.transaction() as conn:
                await mandates.grant(
                    conn,
                    principal=principal_for(owner, clock),
                    terms=_terms(p, strategy_key=key),
                    now=NOW,
                    settings=settings,
                )


@pytest.mark.parametrize("p", [ROBOT_C, ROBOT_D])
@pytest.mark.parametrize(
    "change",
    [
        {"timeframe": "1d"},
        {"mode": "ASK"},
        {"instruments": ("CFD:XAU/USD@HFM",)},
        {"capital": None},
        {"risk_pct": D(1)},
        {"max_open_positions": 2},
        {"total_loss_limit": D(9_999)},
        {"max_loss_per_trade": D("199.99")},  # its cap exactly, never less
        {"max_loss_per_trade": D("1000.01")},
        {"daily_loss_limit": D("599.99")},
        {"days": 30},
        {"auto_renew": True},
    ],
)
async def test_only_on_the_terms_its_start_sets(
    db: Database, settings: Settings, p: trend_cd.RobotProfile, change: dict[str, Any]
) -> None:
    _, owner = await _world(db)
    await _account(db, p.alias, p.adapter)
    words = "only a \\$100 rehearsal renews itself" if "auto_renew" in change else "START sets"
    with pytest.raises(ConflictError, match=words):
        await _grant(db, settings, owner, _terms(p, **change))


@pytest.mark.parametrize("p", [ROBOT_C, ROBOT_D])
async def test_it_starts_with_its_demos_whole_balance_only(
    db: Database, settings: Settings, p: trend_cd.RobotProfile
) -> None:
    """The review of S151c: with less than its demo's whole balance its total stop (its money)
    would end it before its own stop for good (5,000 of 10,000: at 49 % down)."""
    _, owner = await _world(db)
    await _account(db, p.alias, p.adapter, money="9500.37")
    for money in ("5000", "9500.36"):
        with pytest.raises(ConflictError, match="starts with its demo's whole balance"):
            await _grant(db, settings, owner, trend_cd.terms_for(p, D(money)))
    with pytest.raises(ConflictError, match=r"holds 9,500\.37; the money .* cannot be more"):
        await _grant(db, settings, owner, trend_cd.terms_for(p, D(10_000)))
    assert await _grant(db, settings, owner, trend_cd.terms_for(p, D("9500.37")))


async def test_the_research_rule_is_still_refused_from_an_approval_in_advance(
    db: Database,
    settings: Settings,
) -> None:
    _, owner = await _world(db)
    await _account(db, ROBOT_C.alias, ROBOT_C.adapter)
    with pytest.raises(ConflictError, match="only a robot is started"):
        await _grant(db, settings, owner, _terms(ROBOT_C, strategy_key=mandates.GOLD_READING))


async def test_their_own_limits_go_to_their_own_demos_only(
    db: Database, settings: Settings
) -> None:
    """Each START writes its demo's own row into the risk policy, with the owner's code: C's
    50 % and 6 %, D's 80 %, 30 % and 500,000 of gold; any other account is refused before the
    policy is read, and the other accounts keep their own rows."""
    clock, owner = await _world(db)
    await _account(db, ROBOT_C.alias, ROBOT_C.adapter)
    await _account(db, ROBOT_D.alias, ROBOT_D.adapter)
    await _account(db, "exness-demo-2", "exness_mt5_demo_2")
    p = principal_for(owner, clock)
    async with db.transaction() as conn:
        version, _ = await active_policy(conn)
        for robot in (ROBOT_C, ROBOT_D):
            for alias in ("exness-demo-2", ROBOT_D.alias if robot is ROBOT_C else ROBOT_C.alias):
                with pytest.raises(ConflictError, match="own limits go to its own demo"):
                    await trend_cd.own_limits(
                        conn,
                        p=robot,
                        principal=p,
                        account=await get_account(conn, alias=alias),
                        now=NOW,
                        settings=settings,
                    )
        assert (await active_policy(conn))[0] == version
        for robot in (ROBOT_C, ROBOT_D):
            own = await get_account(conn, alias=robot.alias)
            assert await trend_cd.own_limits(
                conn, p=robot, principal=p, account=own, now=NOW, settings=settings
            )
            # the same START again changes nothing
            assert not await trend_cd.own_limits(
                conn, p=robot, principal=p, account=own, now=NOW, settings=settings
            )
        now_version, policy = await active_policy(conn)
    assert now_version == version + 2
    c = policy.for_account(ROBOT_C.alias, "SANDBOX")
    d = policy.for_account(ROBOT_D.alias, "SANDBOX")
    assert (c.max_drawdown_pct, c.max_order_notional) == (D(50), D(100_000))
    assert (d.max_drawdown_pct, d.max_order_notional) == (D(80), D(500_000))
    assert policy.daily_loss_limit(ROBOT_C.alias, "SANDBOX", D(10_000)) == D("600.00")
    assert policy.daily_loss_limit(ROBOT_D.alias, "SANDBOX", D(10_000)) == D("3000.00")
    assert policy.for_account("exness-demo-2", "SANDBOX") == policy  # no row of its own


@pytest.mark.parametrize("p", [ROBOT_C, ROBOT_D])
async def test_their_own_limits_never_go_to_another_name_on_their_terminal(
    db: Database, settings: Settings, p: trend_cd.RobotProfile
) -> None:
    clock, owner = await _world(db)
    await _account(db, "not-its-name", p.adapter)
    async with db.transaction() as conn:
        version, _ = await active_policy(conn)
        with pytest.raises(ConflictError, match="own limits go to its own demo"):
            await trend_cd.own_limits(
                conn,
                p=p,
                principal=principal_for(owner, clock),
                account=await get_account(conn, alias="not-its-name"),
                now=NOW,
                settings=settings,
            )
        assert (await active_policy(conn))[0] == version


@pytest.mark.parametrize("alias", ["exness-demo-4", "exness-demo-5"])
async def test_a_paper_account_never_takes_their_demos_name(db: Database, alias: str) -> None:
    """A review: the page's paper-account form could take the name, and C's or D's setup could
    then never open its demo under it."""
    clock, owner = await _world(db)
    async with db.transaction() as conn:
        with pytest.raises(ConflictError, match="kept for a robot's own demo account"):
            await create_paper_account(
                conn,
                alias=alias,
                venue_key="EXNESS",
                base_currency="USD",
                initial_capital=D(1_000),
                now=NOW,
                actor=principal_for(owner, clock).actor,
            )
