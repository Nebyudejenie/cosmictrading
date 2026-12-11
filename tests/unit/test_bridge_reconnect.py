"""S141a: MT5 signing in again by itself on the robot's own demo, its account not loaded yet (no
currency), is told apart from every account the server must not trade, and said as it is."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from cosmic.core.clock import FrozenClock
from cosmic.trading import bridge_sync, connections, reconcile
from cosmic.trading import jobs as trading_jobs
from cosmic.trading.bridge_sync import reconnecting
from cosmic.trading.brokers.mt5_bridge import NOT_LOADED, OTHER_ACCOUNT, account_problem
from cosmic.worker.context import WorkerContext
from cosmic.worker.registry import Registry

OWN: dict[str, Any] = {"trade_mode": "DEMO", "currency": "", "fingerprint": "f1"}


def test_only_the_demo_opened_here_without_its_currency_is_reconnecting() -> None:
    assert reconnecting(OWN, "f1")
    assert reconnecting({k: v for k, v in OWN.items() if k != "currency"}, "f1")
    for account, expected in (
        ({**OWN, "currency": "USD"}, "f1"),  # complete
        ({**OWN, "currency": "USC"}, "f1"),  # another currency
        ({**OWN, "fingerprint": "f2"}, "f1"),  # another account
        ({**OWN, "trade_mode": "REAL"}, "f1"),
        ({**OWN, "trade_mode": "CONTEST"}, "f1"),
        ({**OWN, "trade_mode": None}, "f1"),
        (OWN, None),  # no account opened here: nothing to recognise it by
        ({**OWN, "fingerprint": None}, None),
        ({}, "f1"),  # signed in to no account
        ({}, None),
    ):
        assert not reconnecting(account, expected), (account, expected)


@pytest.mark.parametrize(
    ("account", "expected", "words"),
    [
        (OWN, "f1", NOT_LOADED),
        # no login on record to recognise it by: never "reconnecting" (Qodo's review of PR #9)
        (OWN, None, "the account's money is in an unknown currency;"),
        ({**OWN, "fingerprint": "f2"}, "f1", OTHER_ACCOUNT),
        ({**OWN, "trade_mode": "REAL"}, "f1", "the MT5 terminal is not on a demo account"),
        ({**OWN, "currency": "USC", "fingerprint": "f2"}, "f1", "the account's money is in USC;"),
    ],
)
def test_an_account_not_loaded_yet_is_refused_and_said_as_it_is(
    account: dict[str, Any], expected: str | None, words: str
) -> None:
    """Refused like any other problem (no order, nothing reconciled): only its words are its own."""
    problem = account_problem({"account": account}, expected)
    assert problem is not None and problem.startswith(words)


def test_the_owner_is_asked_for_nothing_while_mt5_reconnects() -> None:
    """A reconciliation that meets the reconnect told the owner to log MT5 back into the demo it
    was already on."""
    assert reconcile._advice(f"the bridge: {NOT_LOADED}").startswith("Nothing: MetaTrader 5")
    # its own cause: the same terminal silent afterwards is another alarm, with its own advice
    cause = reconcile._cause(f"the bridge: {NOT_LOADED}")
    assert cause == ":reconnecting" and cause in reconcile.CAUSES
    assert reconcile._cause("the bridge last reported 300 s ago") == ""
    assert reconcile._advice("the account's money is in USC; only USD").startswith("Log Meta")
    assert reconcile._advice(OTHER_ACCOUNT).startswith("Log MetaTrader 5")


async def test_the_health_job_asks_for_reconnects_that_never_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every 30 seconds, report or not; and a failure there never keeps the accounts' own health
    from being checked."""
    now = datetime(2026, 12, 10, 1, 47, 50, tzinfo=UTC)
    ctx = WorkerContext(settings=None, db=None, clock=FrozenClock(now), worker_id="t")  # type: ignore[arg-type]
    registry = Registry()
    trading_jobs.register(registry, ctx)
    (job,) = [p for p in registry.periodic if p.kind == "broker.health"]
    assert job.interval_seconds == 30
    asked: list[str] = []
    fails = False

    async def late(_db: Any, at: datetime) -> list[str]:
        assert at == now
        asked.append("reconnects")
        if fails:
            raise RuntimeError("the database is away")
        return ["exness-demo-1"]

    async def health(_db: Any, _at: datetime) -> list[str]:
        asked.append("health")
        return []

    monkeypatch.setattr(bridge_sync, "late_reconnects", late)
    monkeypatch.setattr(connections, "check_health", health)
    for fails in (False, True):  # noqa: B007 (read by ``late``)
        await registry.handlers["broker.health"](ctx, {})
    assert asked == ["reconnects", "health"] * 2
