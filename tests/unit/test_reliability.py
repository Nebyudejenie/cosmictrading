"""S141e, reliability: the outside watchdog's address, the disk's forecast, the expiry dates read
from outside."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from cosmic.gold import sim
from cosmic.notify import watchdog
from cosmic.ops import long_run
from cosmic.reporting import system_health
from cosmic.sources.connectors import expiry

T0 = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    "address",
    [
        "https://hc-ping.com/0f4d3c4a-8a5e-4a51-9a8e-1b2c3d4e5f60",
        "https://hc-ping.com/AbCdEfGhIjKl/cosmictrading-alive",
        "  https://hc-ping.com/0f4d3c4a-8a5e-4a51-9a8e-1b2c3d4e5f60/  ",
    ],
)
def test_a_healthchecks_ping_address_is_taken(address: str) -> None:
    assert watchdog.problem(address) is None


@pytest.mark.parametrize(
    "address",
    [
        "http://hc-ping.com/0f4d3c4a-8a5e-4a51-9a8e-1b2c3d4e5f60",  # not https
        "https://evil.example/0f4d3c4a-8a5e-4a51-9a8e-1b2c3d4e5f60",  # another host
        "https://hc-ping.com.evil.example/0f4d3c4a-8a5e",  # a look-alike
        "https://127.0.0.1/0f4d3c4a-8a5e-4a51-9a8e-1b2c3d4e5f60",  # an address
        "https://hc-ping.com:8443/0f4d3c4a-8a5e-4a51-9a8e-1b2c3d4e5f60",  # another port
        "https://hc-ping.com/0f4d3c4a?x=1",  # a query
        "https://user@hc-ping.com/0f4d3c4a-8a5e-4a51",  # a user
        "https://hc-ping.com/abc",  # no check's code
        "not a web address",
    ],
)
def test_anything_else_is_refused(address: str) -> None:
    assert watchdog.problem(address) is not None


async def test_a_refused_address_is_never_called() -> None:
    assert await watchdog.ping("https://evil.example/x" * 3) == (
        "the watchdog's address is not a ping address"
    )


def test_the_disk_forecast_is_the_measured_growth_to_where_a_release_is_refused() -> None:
    """``df`` says 85 % from just above 84 % (it rounds up) of the used and available space,
    which is what ``sample`` stores as the disk's size: the forecast is to 84 %."""
    gb = D(1_073_741_824)
    points = [(T0 + timedelta(days=d), (D(40) + D(d) * D("0.7")) * gb) for d in range(15)]
    per_day = long_run.growth(points)
    assert per_day is not None and abs(per_day / gb - D("0.7")) < D("0.0001")
    used, total = int(points[-1][1]), int(100 * gb)  # 49.8 of 100 GB
    days = long_run.days_until_full(used, total, per_day)
    assert days == 48  # (84 - 49.8) / 0.7, rounded down
    assert long_run.days_until_full(used, total, D(0)) is None  # not growing: no date
    assert long_run.days_until_full(int(90 * gb), total, per_day) == 0  # already past it
    assert long_run.growth(points[:1]) is None
    assert long_run.growth([points[0], (T0 + timedelta(hours=5), points[1][1])]) is None


def test_the_domains_expiry_is_read_from_its_rdap_record() -> None:
    record = {
        "events": [
            {"eventAction": "registration", "eventDate": "2026-10-11T09:12:00Z"},
            {"eventAction": "expiration", "eventDate": "2027-10-11T09:12:00Z"},
        ]
    }
    assert expiry.expiry_in(record) == datetime(2027, 10, 11, 9, 12, tzinfo=UTC)
    assert expiry.expiry_in({"events": [{"eventAction": "registration"}]}) is None
    assert expiry.expiry_in({"events": [{"eventAction": "expiration"}]}) is None
    hosts = ["127.0.0.1", "localhost", "web", "staging.cosmictrading.bond"]
    assert expiry.public_host(hosts) == "staging.cosmictrading.bond"
    assert expiry.public_host(["127.0.0.1", "localhost"]) is None
    assert expiry.registered_domain("staging.cosmictrading.bond") == "cosmictrading.bond"


def test_a_port_that_is_not_a_number_is_a_wrong_address_not_a_crash() -> None:
    """The review: ``urlsplit(...).port`` raises for such a port, with the typed text in its
    message; the address must be refused in words, never logged in an error."""
    why = watchdog.problem("https://hc-ping.com:0f4d3c4a-8a5e-4a51-9a8e-1b2c3d4e5f60")
    assert why == "it is not a web address"


TUESDAY = datetime(2027, 1, 12, 15, 0, tzinfo=UTC)  # 10:00 in New York: gold trades
SATURDAY = datetime(2027, 1, 16, 15, 0, tzinfo=UTC)  # the weekly break


def test_a_quiet_feed_in_market_hours_is_a_stalled_feed_not_a_closed_market() -> None:
    """The review: the price feed says MARKET_CLOSED after 5 minutes without a new price, also
    when only the feed has stalled. Gold's own calendar tells the two apart."""
    stalled, closed = system_health.prices_part(None, sim.MARKET_CLOSED, TUESDAY)
    assert not stalled.ok and not closed and "the feed has stalled" in stalled.detail
    weekend, closed = system_health.prices_part(None, sim.MARKET_CLOSED, SATURDAY)
    assert weekend.ok and closed
    silent, closed = system_health.prices_part(None, sim.BRIDGE_SILENT, SATURDAY)
    assert not silent.ok and not closed  # a silent bridge is red, whatever the day


def test_a_failed_match_with_exness_is_red_at_once() -> None:
    """The review: the newest check decides; the last match is still shown."""
    passed = SimpleNamespace(started_at=TUESDAY - timedelta(minutes=6), status="PASSED")
    failed = SimpleNamespace(started_at=TUESDAY - timedelta(minutes=1), status="FAILED")
    part = system_health.books_part("Robot B", failed, passed, TUESDAY)
    assert not part.ok and part.last_good == passed.started_at
    assert part.detail == "last match 6 min ago; the newest check 60 s ago: FAILED"
    assert system_health.books_part("Robot B", passed, passed, TUESDAY).ok
    late = SimpleNamespace(started_at=TUESDAY - timedelta(minutes=11), status="PASSED")
    assert not system_health.books_part("Robot B", late, late, TUESDAY).ok  # over 10 minutes


@pytest.mark.parametrize(
    "record",
    [
        [{"eventAction": "expiration", "eventDate": "2027-10-11T09:12:00Z"}],  # a list
        "expiration",
        {"events": 5},
        {"events": ["expiration", ["x"], None]},
        {"events": [{"eventAction": "expiration", "eventDate": None}]},
    ],
)
def test_an_rdap_answer_of_another_shape_is_no_date_never_an_error(record: object) -> None:
    """The review: the answer comes from outside; a list, a string or odd events raised out of the
    long-run job and silenced its alarms."""
    assert expiry.expiry_in(record) is None


def _report(*, connected: bool = True, algo: bool = True, version: str = "17") -> dict:
    return {
        "version": version,
        "terminal": {"connected": connected, "trade_allowed": algo, "tradeapi_disabled": False},
    }


@pytest.mark.parametrize(
    ("snap", "lane_ago", "ok", "says"),
    [
        (_report(), 1, True, None),
        (_report(algo=False), 1, False, "Algo Trading is off in MT5: MT5 refuses every order"),
        (_report(connected=False), 1, False, "MT5 has lost its link to the broker"),
        (_report(), 61, False, "silent, no order can leave"),  # over the lane alarm's 60 s
        (_report(version="7"), 61, True, None),  # a bridge before the fast lane: no lane to judge
    ],
)
def test_a_terminal_is_green_only_when_mt5_would_take_an_order(
    snap: dict, lane_ago: int, ok: bool, says: str | None
) -> None:
    """The review: a fresh report alone showed green while Algo Trading was off in MT5, MT5 had
    lost the broker, or the fast lane was silent; then no robot can send an order."""
    part = system_health.terminal_part(
        "Terminal 1 · Robot B's demo",
        TUESDAY - timedelta(seconds=3),
        TUESDAY - timedelta(seconds=lane_ago),
        snap,
        TUESDAY,
    )
    assert part.ok is ok, part.detail
    assert says is None or says in part.detail


def test_a_silent_terminal_is_red_whatever_its_last_report_said() -> None:
    old = TUESDAY - timedelta(seconds=16)  # over the report's 15 s
    part = system_health.terminal_part("Terminal 2 · Robot A's demo", old, old, _report(), TUESDAY)
    assert not part.ok and "MT5 refuses" not in part.detail
    never = system_health.terminal_part("Terminal 3 · your Exness demo", None, None, None, TUESDAY)
    assert not never.ok and never.detail.endswith("its fast lane never")
