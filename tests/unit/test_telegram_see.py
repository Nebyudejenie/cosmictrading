"""T2 to T4, the owner's request of 2026-12-25: what the bot's "See" screens say, from figures worked
out by hand. What they read from the database is in ``tests/trading/test_telegram_see.py``."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from typing import Any

import pytest

from cosmic.core.config import Settings
from cosmic.gold import controls, loss_lock, robot_setup, sim, trend_cd
from cosmic.gold.trend_test import BelowBest
from cosmic.notify.telegram.screens import (
    decisions,
    facts,
    health,
    lasttrade,
    periods,
    results,
    status,
    trades,
)
from cosmic.notify.telegram.screens.common import Ask, clock, lasted, signed
from cosmic.reporting import morning
from cosmic.reporting.robot_panel import OpenTrade
from cosmic.reporting.system_health import Part
from cosmic.trading import mandates, news

pytestmark = pytest.mark.exness_market  # the robots on their own Exness demos, as shipped

NOW = datetime(2026, 12, 28, 14, 30, tzinfo=UTC)  # a Monday, 17:30 of the owner's time, no news
A, B, C, D_ = robot_setup.robots()


def _mandate(rule: str, **kw: Any) -> mandates.Mandate:
    fields: dict[str, Any] = {
        "id": uuid.uuid4(),
        "account_id": uuid.uuid4(),
        "strategy_key": rule,
        "timeframe": "15m",
        "instruments": ("XAU-USD",),
        "max_loss_per_trade": D(10),
        "max_trades_per_day": 20,
        "max_open_positions": 1,
        "daily_loss_limit": mandates.RULE_DAILY_LOSS_LIMIT.get(rule, D(600)),
        "status": "ACTIVE",
        "granted_by": uuid.uuid4(),
        "granted_at": NOW - timedelta(days=3),
        "expires_at": NOW + timedelta(days=300),
        "ended_at": None,
        "end_reason": None,
        "capital": D(10_000),
    }
    return mandates.Mandate(**{**fields, **kw})


def _snap(balance: str = "10172.26", equity: str = "10172.26") -> dict[str, Any]:
    return {"account": {"balance": balance, "equity": equity}, "terminal": {"connected": True}}


def _now(spec: robot_setup.Spec = A, **kw: Any) -> facts.Now:
    """A robot that runs, with a fresh report of its own account and nothing open."""
    m = _mandate(spec.rule)
    today = controls.Results(D(0), D(0), D(0), D(0), 0)
    standing = None
    if spec.profile is not None:
        standing = trend_cd.Standing(
            p=spec.profile,
            balance=D(10_000),
            equity=D(10_000),
            day_start=D(10_000),
            below=BelowBest(D(10_000), D(10_000)),
            streak=0,
            lock=10,
        )
    fields: dict[str, Any] = {
        "account": SimpleNamespace(id=m.account_id, kind="SANDBOX"),
        "runs": (m.id,),
        "started": m.granted_at,
        "run": m,
        "ctl": controls.Controls(m.id),
        "term": morning.Terminal(_snap(), NOW - timedelta(seconds=4), None),
        "res": today,
        "standing": standing,
    }
    return facts.Now(spec, NOW, **{**fields, **kw})


def _held(side: str = "BUY", ounces: str = "3") -> morning.Held:
    return morning.Held(uuid.uuid4(), side, uuid.uuid4(), D(ounces), D(0))


def test_a_robot_that_runs_and_what_ends_by_itself() -> None:
    assert facts.state(_now()) == ("🟢", "running")
    for spec in (A, B, C, D_):
        assert facts.state(_now(spec))[0] == "🟢", spec.name
    n = _now()
    lost = replace(n, res=replace(n.res, today=D("-100.20")))  # type: ignore[type-var]
    assert facts.state(lost) == (
        "🟠",
        "stopped for today: it lost 100.20 USD (its daily limit is 100.00); it starts again by "
        "itself at 03:00",
    )
    still = replace(_now(B), still="its smallest trade would lose 2.02 USD, more than 5 % of it")
    mark, said = facts.state(still)
    assert mark == "🟠" and said.startswith("stands still: its smallest trade would lose 2.02 USD")
    release = news.RELEASES[-1]
    windowed = replace(n, at=release.start + timedelta(minutes=1))
    windowed = replace(windowed, term=replace(n.term, at=windowed.at))  # type: ignore[type-var]
    ends = f"{release.end.astimezone(status.OWNER_ZONE):%H:%M}"
    assert facts.state(windowed) == ("🟢", f"running; no new trade until {ends} (news)")


def test_a_robot_that_only_the_owner_or_a_new_start_can_set_going() -> None:
    n = _now()
    assert n.ctl is not None
    paused = replace(n, ctl=replace(n.ctl, status="PAUSED", status_reason="paused by the owner"))
    assert facts.state(paused) == ("⏸", "paused by you")
    locked = loss_lock.Locked(10, 10, NOW)
    assert facts.state(replace(n, lock=locked)) == (
        "🔴",
        "locked after 10 losses in a row: it opens nothing more",
    )
    # Robot B may hold two trades at once: one still open may end the lock
    assert facts.state(replace(n, lock=replace(locked, holding=True)))[1] == (
        "locked after 10 losses in a row: it opens nothing more unless its open trade wins"
    )
    # both are said, the lock too: a RESUME alone would not set it going (production, 2026-12-29)
    assert facts.state(replace(paused, lock=locked)) == (
        "⏸",
        "paused by you (and locked after 10 losses in a row)",
    )
    ended = replace(n.ctl, status="LOSS_LIMIT", status_reason="its total loss limit was reached")
    assert facts.state(replace(n, ctl=ended)) == (
        "🔴",
        "stopped for good: its total loss limit was reached",
    )
    # switched off, and never started
    off = replace(n, run=None, ctl=None)
    assert facts.state(replace(off, lock=locked)) == (
        "⚪",
        "switched off, and locked after 10 losses in a row: a new START would open nothing",
    )
    assert facts.state(off) == ("⚪", "switched off: it waits for a new START")
    assert facts.state(replace(off, held=(_held(),)))[1] == (
        "switched off: it waits for a new START; a trade is still open, its stop and target held "
        "by the broker"
    )
    assert facts.state(replace(off, runs=())) == ("⚪", "ready: it waits for your START")
    new = facts.Now(C, NOW, setup=robot_setup.Setup("WAITING", "terminal 4 has not reported yet"))
    assert facts.state(new) == ("⚪", "not started: terminal 4 has not reported yet")
    # as its panel has it, without what stands in brackets there, whole and in the owner's time
    silent = (
        "terminal 4 (Robot C's own MT5 on the Windows computer) is not reporting Robot C's Exness "
        "demo: sign that demo in on terminal 4 (File → Open an Account → Exness), and its bridge "
        "is then set up for it"
    )
    assert facts.state(replace(new, setup=robot_setup.Setup("WAITING", silent)))[1] == (
        "not started: terminal 4 is not reporting Robot C's Exness demo: sign that demo in on "
        "terminal 4, and its bridge is then set up for it"
    )
    failed = "its safety check failed at 14:05 UTC (a step); it tries again at 14:15 UTC"
    assert facts.state(replace(new, setup=robot_setup.Setup("CHECKING", failed)))[1] == (
        "not started: its safety check failed at 17:05; it tries again at 17:15"
    )


async def test_a_locked_robot_does_not_say_that_it_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Production, 2026-12-29: "locked: it opens nothing more", and under it "15:38 waits: ..."."""

    async def no_trade(*_: Any) -> tuple[list[morning.Closed], D]:
        return [], D(0)

    async def judged(*_: Any) -> decisions.Seen:
        why = "WAIT — no 1-minute setup on this candle"
        return decisions.Seen(NOW - timedelta(minutes=5), "WAIT", "WAIT", why, None)

    monkeypatch.setattr(status, "today", no_trade)
    monkeypatch.setattr(decisions, "last", judged)
    conn: Any = None
    running = await status.robot_lines(conn, _now())
    assert len(running) == 3 and running[-1].startswith("   17:25 waits: no setup: ")
    locked = replace(_now(), lock=loss_lock.Locked(10, 10, NOW))
    told = await status.robot_lines(conn, locked)
    assert len(told) == 2 and "locked after 10 losses in a row" in told[0]


def test_robots_c_and_d_are_judged_by_their_own_shares() -> None:
    n = _now(D_)
    st = n.standing
    assert st is not None
    day = replace(st, equity=D(6_900))  # 31 % of the 10,000 it had at 00:00 UTC
    mark, said = facts.state(replace(n, standing=day))
    assert mark == "🟠" and said.startswith("stopped for today: it lost 3,100.00 USD (its daily")
    # 2,500 lost of its 3,000: less than one more full loss (750) is left
    full = replace(st, equity=D(7_500), balance=D(7_500))
    assert facts.state(replace(n, standing=full)) == (
        "🟠",
        "what is left of today's limit (500.00 USD) is less than one more full loss: it waits "
        "until 03:00",
    )
    assert facts.state(replace(n, standing=full, held=(_held(),))) == ("🟢", "running")
    gone = replace(st, below=BelowBest(D(1_990), D(10_000)))  # 80 % below its best
    mark, said = facts.state(replace(n, standing=gone))
    assert mark == "🔴" and said == "stopped for good: its money fell 80.10 % below its best"
    assert facts.state(replace(n, standing=replace(st, streak=10))) == (
        "🔴",
        "locked after 10 losses in a row: it opens nothing more",
    )
    assert facts.state(replace(n, standing=replace(st, equity=None))) == (
        "🟠",
        "its money is not known this moment (a price or a booking is missing)",
    )
    assert facts.state(replace(n, ctl=None)) == (
        "🟠",
        "its controls are missing: it opens nothing",
    )


def test_a_silent_or_another_account_s_terminal_is_said_and_shows_no_money() -> None:
    n = _now()
    assert facts.money(n) == "10,172.26 USD"
    old = replace(n, term=morning.Terminal(_snap(), NOW - timedelta(minutes=12), None))
    assert facts.state(old) == ("🟠", "running, but terminal 2 has not reported since 17:18")
    assert facts.money(old) == "10,172.26 USD (last report 17:18)"
    never = replace(n, term=morning.Terminal(None, None, None))
    assert facts.state(never) == ("🟠", "running, but terminal 2 has never reported")
    assert facts.money(never) == "balance not known now" and facts.balance(never) is None
    other = morning.Terminal(None, NOW, "it is signed in to another account")
    assert facts.state(replace(n, term=other)) == (
        "🟠",
        "running, but terminal 2 does not report its own demo (it is signed in to another account)",
    )
    assert facts.money(replace(n, term=other)) == "balance not known now"
    assert facts.equity(replace(n, term=other)) is None


PRICE = sim.Price(D("4552.30"), D("4552.60"), NOW, "Exness", None)


def _open(side: str, ounces: str, entry: str, stop: str, target: str, floating: str) -> OpenTrade:
    return OpenTrade(side, D(ounces), D(entry), D(stop), D(target), D(floating), None)


def test_an_open_buy_s_distances_and_results_worked_out_by_hand() -> None:
    """3 oz bought at 4,548.10, stop 17.90 below, target 35.80 above; closed at the bid."""
    t = _open("BUY", "3", "4548.10", "4530.20", "4583.90", "12.60")  # (4552.30 - 4548.10) x 3
    plan = {"stop_loss": {"stop_price": "4530.20"}}
    shape = trades.Shape(NOW - timedelta(hours=2, minutes=5), plan)
    assert trades.lines_of(t, shape, PRICE, NOW) == [
        "BUY 3 oz, open 2 h 05 min (since 15:25)",
        "Entry 4,548.1 · price now 4,552.3",
        "Result now: +12.60 USD, +0.23 R",  # of 53.70 at risk
        "Stop 4,530.2: 22.10 USD of price away; if hit, -53.70 USD",
        "Target 4,583.9: 31.60 USD of price away; if hit, +107.40 USD",
    ]


def test_an_open_sell_is_measured_at_the_ask_and_the_other_way_round() -> None:
    """2 oz sold at 4,560.00: closed at the ask, 4,552.60."""
    t = _open("SELL", "2", "4560.00", "4570.00", "4540.00", "14.80")  # (4560.00 - 4552.60) x 2
    shape = trades.Shape(NOW - timedelta(seconds=42), {"stop_loss": {"stop_price": "4570.00"}})
    assert trades.lines_of(t, shape, PRICE, NOW) == [
        "SELL 2 oz, open 42 s (since 17:29)",
        "Entry 4,560 · price now 4,552.6",
        "Result now: +14.80 USD, +0.74 R",
        "Stop 4,570: 17.40 USD of price away; if hit, -20.00 USD",
        "Target 4,540: 12.60 USD of price away; if hit, +40.00 USD",
    ]
    # the price already past a level: never a distance below zero
    past = replace(PRICE, bid=D("4539.50"), ask=D("4539.80"))
    assert trades.level("Target", D("4540.00"), t, past) == (
        "Target 4,540: the price is there now; if hit, +40.00 USD"
    )


def test_an_open_trade_without_a_price_or_a_level_shows_no_number_for_it() -> None:
    t = OpenTrade("BUY", D(1), D("4548.10"), None, D("4583.90"), None, None)
    assert trades.lines_of(t, None, None, NOW) == [
        "BUY 1 oz",
        "Entry 4,548.1 · price now not known",
        "Result now: not known without a price",
        "Stop: not on record",
        "Target 4,583.9; if hit, +35.80 USD",
    ]


@pytest.mark.parametrize(
    ("purpose", "first", "own", "said", "by_you"),
    [
        ("STOP_LOSS", {}, None, "its stop was hit", False),
        ("TAKE_PROFIT", {}, None, "its target was hit", False),
        ("EXIT", {"closed_at_take_profit": True}, None, "its target was hit", False),
        ("EXIT", {"closed_by_hand": True}, None, "you closed it by hand in MT5", True),
        (
            "EXIT",
            {"exit_intent_id": "x"},
            "Robot A closes the 3 oz of gold: 24 hours have passed",
            "it was still open after 24 hours, so the robot closed it, as its rule says",
            False,
        ),
        (
            "EXIT",
            {"exit_intent_id": "x"},
            "It closes the 3 oz of gold: its total loss limit was reached.",
            "the robot closed it: its total loss limit was reached",
            False,
        ),
        ("EXIT", {}, None, "the robot closed it", False),
    ],
)
def test_why_a_trade_ended_is_read_from_the_order_that_closed_it(
    purpose: str, first: dict[str, Any], own: str | None, said: str, by_you: bool
) -> None:
    assert lasttrade._why(purpose, first, own, NOW) == (said, by_you)


def _exit(minutes_ago: int, ounces: str, price: str, why: str, by_you: bool = False) -> Any:
    at = NOW - timedelta(minutes=minutes_ago)
    return lasttrade.Exit(at, D(ounces), D(price), why, by_you)


def test_the_last_trade_closed_in_parts_by_the_owner_and_its_stop() -> None:
    t = lasttrade.Trade(
        spec=B,
        code="T-20261228-AB12",
        side="SELL",
        size=D(3),
        entry=D("4550.000000"),
        opened=NOW - timedelta(hours=1, minutes=10),
        net=D("-4.18"),
        r=D("-0.70"),
        exits=(
            _exit(60, "2", "4551.00", "you closed it by hand in MT5", True),
            _exit(30, "1", "4552.00", "its stop was hit"),
        ),
    )
    assert lasttrade.shown(t, NOW) == [
        "Robot B · SELL 3 oz",
        "In: 16:20, at 4,550",
        "Out: 17:00, at 4,551.33, open 40 min",  # (2 x 4,551 + 4,552) / 3
        "❌ Lost -4.18 USD, after costs",  # no R: the robot did not choose that end
        "Why it ended: 2 oz: you closed it by hand in MT5; 1 oz: its stop was hit.",
        "So it counts in the money, never as a win or a loss of the robot.",
        "Its code in the portal: T-20261228-AB12",
    ]
    whole = replace(t, exits=(_exit(30, "3", "4550.00", "its target was hit"),), net=D("6.10"))
    said = lasttrade.shown(replace(whole, r=D("1.02")), NOW)
    assert "✅ Won +6.10 USD, +1.02 R, after costs" in said
    assert "Why it ended: its target was hit." in said and not any("counts in" in x for x in said)
    assert "✅ Won +6.10 USD, R not known, after costs" in lasttrade.shown(
        replace(whole, r=None), NOW
    )
    bare = lasttrade.shown(replace(whole, exits=(), opened=None), NOW)
    assert "Why it ended: not on record." in bare and not any(x.startswith("Out:") for x in bare)


def test_a_period_adds_the_usd_and_never_the_percentages() -> None:
    def share(spec: robot_setup.Spec, change: str | None, **kw: Any) -> periods.Share:
        return periods.Share(spec, results.Tally(**kw), None if change is None else D(change), None)

    a = share(
        A,
        "0.42",
        won=1,
        lost=1,
        net=D("42.10"),
        r=D("0.9"),
        r_of=2,
        best=D("95.40"),
        worst=D("-53.30"),
    )
    b = share(B, None, lost=1, net=D("-2.06"), r=D(-1), r_of=1, worst=D("-2.06"))
    assert periods.lines_of(a) == [
        "Robot A: +42.10 USD (+0.42 %)",
        "   2 trades: 1 won, 1 lost, +0.90 R",
    ]
    assert periods.lines_of(b) == [
        "Robot B: -2.06 USD",
        "   1 trade: 0 won, 1 lost, -1.00 R",
    ]
    assert periods.lines_of(share(C, "0")) == ["Robot C: no trade closed"]
    assert periods.together([a, b]) == [
        "Together: +40.04 USD, 3 trades (demo, virtual money).",
        "Best trade: Robot A, +95.40 USD · worst: Robot A, -53.30 USD.",
        "Each % is of that robot's own money, so they are not added up.",
    ]
    assert periods.together([b])[1] == "Worst: Robot B, -2.06 USD."
    assert periods.together([share(C, "0")]) == ["No trade closed in it yet."]


def _seen(**kw: Any) -> decisions.Seen:
    fields: dict[str, Any] = {
        "at": NOW - timedelta(minutes=5),
        "side": "BUY",
        "action": "PROPOSED",
        "why": "LEARNING BUY 3 ounces",
        "size": D(3),
    }
    return decisions.Seen(**{**fields, **kw})


def test_what_came_of_each_setup() -> None:
    trade = uuid.uuid4()
    filled = {"intent_id": trade, "status": "EXECUTED", "order": "FILLED", "price": D("4548.1")}
    for kw, held, said in (
        ({**filled}, {trade}, "filled at 4,548.1, open now"),
        ({**filled}, set(), "filled at 4,548.1, its result is being booked"),
        ({**filled, "net": D("95.4")}, set(), "won +95.40 USD"),
        ({**filled, "net": D("-52.1")}, set(), "lost -52.10 USD"),
        ({**filled, "net": D("0")}, set(), "ended even, 0.00 USD"),
        ({**filled, "net": D("-3"), "by_owner": True}, set(), "closed by you, -3.00 USD"),
        ({"status": "EXECUTING"}, set(), "on its way to the broker"),
        ({"status": "REJECTED", "order": "EXPIRED"}, set(), "not filled: the price moved past its"),
        (
            {"action": "REFUSED", "why": "BUY: refused: R08: daily loss 101 reached limit 100"},
            set(),
            "not traded: today's loss 101 USD reached the limit of 100",
        ),
        (
            {"action": "WAIT", "why": "WAIT — a trade of this gold is already on its way"},
            set(),
            "not traded: a trade was on its way already",
        ),
        (
            {
                "side": "WAIT",
                "action": "EXIT",
                "why": "EXIT — closing the BUY: 24 hours have passed",
            },
            set(),
            "closed its trade after 24 hours, as its rule says",
        ),
    ):
        assert decisions.came(_seen(**kw), held).startswith(said), kw
    assert decisions.line(_seen(**filled), NOW, {trade}) == (
        "17:25 BUY 3 oz: filled at 4,548.1, open now"
    )


def test_a_robot_that_waits_says_so_and_a_closed_market_is_not_now() -> None:
    wait = {"side": "WAIT", "action": "WAIT", "size": None}
    turn = "WAIT — the 15-minute momentum has not just turned up (RSI through 50)"
    said = "the big trend is up: it waits for the 15-minute price to turn up with it"
    assert decisions.decided(_seen(**wait, why=turn), NOW) == f"17:25 waits: {said}"
    old = _seen(**wait, why=turn, at=NOW - timedelta(days=2))
    assert decisions.decided(old, NOW) == f"Sat 26 Dec 17:30 waited: {said}"
    assert decisions.decided(None, NOW) == "it has not decided yet"


def test_health_names_what_is_red_and_keeps_the_portal_s_own_details_there(
    settings: Settings,
) -> None:
    ask = Ask(None, NOW, settings)
    ok = Part("Worker", True, NOW, "beats")
    red = Part("Backups", False, None, "none since 23 Dec 02:00 UTC")
    assert health.in_short([ok, ok]) == "System: all 2 parts green"
    assert health.in_short([ok, red]) == "System: 1 of 2 green · red: Backups"
    many = [Part(f"P{i}", False, None, "x") for i in range(6)]
    assert health.in_short(many).endswith("red: P0, P1, P2, P3 and 2 more")
    assert health.detail(red, ask) == "none since 23 Dec 05:00"  # the owner's clock
    for text in (
        "address …/abc123; last asked 14:20 UTC",
        "bucket cosmic-x, key …9f3a; last copy 14:20 UTC",
    ):
        told = health.detail(Part("Off-site copy", False, None, text), ask)
        assert "17:20" in told and "abc123" not in told and "cosmic-x" not in told, told
        assert "9f3a" not in told
    told = health.detail(Part("Off-site copy", False, None, "type your B2 key below"), ask)
    assert told == "type your B2 key on the portal's System health page"


def test_times_and_lengths_for_a_phone() -> None:
    assert clock(NOW, NOW) == "17:30"
    assert clock(NOW - timedelta(hours=18), NOW) == "Sun 27 Dec 23:30"
    # after 21:00 UTC the owner's day is already the next one
    assert clock(datetime(2026, 12, 28, 21, 5, tzinfo=UTC), NOW) == "Tue 29 Dec 00:05"
    for seconds, said in (
        (-5, "0 s"),
        (42, "42 s"),
        (12 * 60, "12 min"),
        (3 * 3600 + 5 * 60, "3 h 05 min"),
        (24 * 3600, "1 day 0 h"),
        (52 * 3600, "2 days 4 h"),
    ):
        assert lasted(NOW, NOW + timedelta(seconds=seconds)) == said


def test_a_result_has_its_sign_and_zero_has_none() -> None:
    said = {
        "95.4": "+95.40",
        "-1002.1": "-1,002.10",
        "0": "0.00",
        "-0.004": "0.00",
        "0.005": "0.00",
    }
    assert {x: signed(D(x)) for x in said} == said


def test_the_next_news_window_or_that_the_calendar_has_ended() -> None:
    release = news.RELEASES[0]
    inside = release.start + timedelta(minutes=1)
    assert status.news_line(inside).startswith(f"News now: {release.what}; no new robot trade")
    before = status.news_line(release.start - timedelta(hours=2))
    assert before.startswith("Next news: ") and before.endswith(f", {release.what}")
    ended = datetime(news.KNOWN_UNTIL.year + 1, 6, 1, tzinfo=UTC)
    assert "the calendar has ended" in status.news_line(ended)
