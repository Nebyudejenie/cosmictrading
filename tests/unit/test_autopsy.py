"""TA-1 (the owner's request of 2026-12-25): a closed trade's one cause label and the other causes
on its card, from facts alone. The limits, their edges and the order are the owner's words of
2026-12-25 and 2026-12-28."""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest

from cosmic.reporting import autopsy as a
from cosmic.reporting.autopsy_facts import ROBOTS, open_minutes, robot_of
from cosmic.trading import mandates, news

AT = datetime(2026, 12, 22, 9, 0, 1, tzinfo=UTC)  # a day without a listed release
STOP_AT, TARGET_AT = D("4090.00"), D("4120.00")


def _exit(how: str = a.STOP, price: str = "4090.00", **changes: Any) -> a.Exit:
    due = {a.STOP: STOP_AT, a.TARGET: TARGET_AT, a.ROBOT: D("4101.00")}.get(how)
    x = a.Exit(AT + timedelta(minutes=30), how, D(2), D(price), "why", due)
    return replace(x, **changes)


def _trade(**changes: Any) -> a.Facts:
    """A BUY of 2 oz at 4,100.00 with its stop 10.00 below: 1 R is 20 USD. It lost at its stop."""
    t = a.Facts(
        intent_id=uuid.uuid4(),
        code="T-20261222-TEST",
        robot="Robot A",
        account="exness-demo-2",
        side="BUY",
        ounces=D(2),
        limit=D("4100.30"),
        stop=STOP_AT,
        target=TARGET_AT,
        risk=D(20),
        risk_pct=D("0.2"),
        why="the 4-hour trend UP and the 15-minute momentum just turned up",
        risk_limit=D(500),
        filled=D(2),
        filled_side="BUY",
        entry=D("4100.00"),
        opened=AT,
        exits=(_exit(),),
        net=D(-20),
        costs=D(0),
        bid=D("4099.70"),
        ask=D("4100.00"),
        price_age=D("0.4"),
        gap=D(3),
        gap_limit=D(50),
        sent_stop=STOP_AT,
        sent_target=TARGET_AT,
        sent_ms=300,
        worst=D(-20),
        best=D(4),
        day=a.Day(D(-20), D(100)),
    )
    return replace(t, **changes)


WON = {"net": D(40), "exits": (_exit(a.TARGET, "4120.00"),), "worst": D(-4), "best": D(40)}


def _found(t: a.Facts, label: str) -> list[a.Check]:
    return [c for c in a.judge(t).causes if c.label == label]


def test_a_trade_with_nothing_wrong_is_a_normal_win_or_loss() -> None:
    lost, won = a.judge(_trade()), a.judge(_trade(**WON))
    assert (lost.label, lost.others, lost.causes, lost.not_judged) == (a.NORMAL_LOSS, (), (), ())
    assert (won.label, won.others, won.causes, won.not_judged) == (a.NORMAL_WIN, (), (), ())
    assert (lost.facts.result_r, won.facts.result_r) == (D(-1), D(2))
    assert lost.robots_own and won.robots_own
    assert set(a.MEANS) == set(a.LABELS) and len(set(a.LABELS)) == len(a.LABELS)
    # Every test that ran is on the card, with what was found and the limit it was judged by.
    assert all(c.found and c.limit and c.broken is False for c in lost.checks)
    assert {c.label for c in lost.checks} == set(a.ORDER) - {a.LUCKY_WIN}  # asked of a win only
    assert {c.label for c in won.checks} == set(a.ORDER)


# (what is changed, the label at the edge, one step beyond it, the label then)
EDGES: dict[str, tuple[dict[str, Any], dict[str, Any], str]] = {
    "sent within a second": ({"sent_ms": 1000}, {"sent_ms": 1001}, a.EXECUTION),
    "requoted": ({"requotes": 0}, {"requotes": 1}, a.EXECUTION),
    "entered worse": (  # 0.10 R is 1.00 an ounce
        {"entry": D("4101.00")},
        {"entry": D("4101.01")},
        a.EXECUTION,
    ),
    "stopped worse": (
        {"exits": (_exit(price="4089.00"),)},
        {"exits": (_exit(price="4088.99"),)},
        a.EXECUTION,
    ),
    "target worse": (
        {**WON, "exits": (_exit(a.TARGET, "4119.00"),)},
        {**WON, "exits": (_exit(a.TARGET, "4118.99"),)},
        a.EXECUTION,
    ),
    "its own exit worse": (
        {"exits": (_exit(a.ROBOT, "4100.00"),)},
        {"exits": (_exit(a.ROBOT, "4099.99"),)},
        a.EXECUTION,
    ),
    "stop moved": (
        {"exits": (_exit(price="4091.00"),)},
        {"exits": (_exit(price="4091.01"),)},
        a.OWNER_ACTION,
    ),
    "target moved": (
        {**WON, "exits": (_exit(a.TARGET, "4121.00"),)},
        {**WON, "exits": (_exit(a.TARGET, "4121.01"),)},
        a.OWNER_ACTION,
    ),
    "an old price": ({"price_age": D(5)}, {"price_age": D("5.1")}, a.DATA),
    "the R10 gap": ({"gap": D(50)}, {"gap": D("50.1")}, a.DATA),
    "a feed that stalled": ({"stalls": ()}, {"stalls": ("its terminal's prices stopped",)}, a.DATA),
    "a loss past its plan": ({"net": D(-24)}, {"net": D("-24.01")}, a.RISK),
    "a plan past its limit": ({"risk_limit": D(20)}, {"risk_limit": D("19.99")}, a.RISK),
    "its day's limit": (
        {"day": a.Day(D(-100), D(100))},
        {"day": a.Day(D("-100.01"), D(100))},
        a.RISK,
    ),
    "a part of its size": ({"filled": D(2)}, {"filled": D(1)}, a.RULE_NOT_FOLLOWED),
    "the other side": ({"filled_side": "BUY"}, {"filled_side": "SELL"}, a.RULE_NOT_FOLLOWED),
    "another stop": ({"sent_stop": STOP_AT}, {"sent_stop": D("4089.99")}, a.RULE_NOT_FOLLOWED),
    "another target": (
        {"sent_target": TARGET_AT},
        {"sent_target": D("4120.01")},
        a.RULE_NOT_FOLLOWED,
    ),
    "a deep win": ({**WON, "worst": D("-15.99")}, {**WON, "worst": D(-16)}, a.LUCKY_WIN),
}


@pytest.mark.parametrize("case", list(EDGES))
def test_each_limit_counts_only_beyond_it(case: str) -> None:
    at, beyond, label = EDGES[case]
    inside, broken = a.judge(_trade(**at)), a.judge(_trade(**beyond))
    assert inside.label in (a.NORMAL_LOSS, a.NORMAL_WIN) and not inside.causes
    assert (broken.label, broken.others) == (label, ())
    assert len(broken.causes) == 1 and broken.causes[0].broken


def test_a_sell_is_judged_the_other_way_round() -> None:
    """Sold at the bid, bought back at the ask: worse is lower for its entry, higher for its
    exits."""
    sold = {
        "side": "SELL",
        "filled_side": "SELL",
        "entry": D("4099.70"),
        "stop": D("4110.00"),
        "sent_stop": D("4110.00"),
        "target": D("4080.00"),
        "sent_target": D("4080.00"),
    }
    stop = _exit(price="4110.00", due=D("4110.00"))
    assert a.judge(_trade(**sold, exits=(stop,))).label == a.NORMAL_LOSS
    late = _trade(**{**sold, "entry": D("4098.69")}, exits=(stop,))
    assert [c.name for c in _found(late, a.EXECUTION)] == ["Entry price"]
    slipped = _trade(**sold, exits=(replace(stop, price=D("4111.01")),))
    assert [c.name for c in _found(slipped, a.EXECUTION)] == ["Stop price"]
    moved = _trade(**sold, exits=(replace(stop, price=D("4108.99")),))
    assert a.judge(moved).label == a.OWNER_ACTION


@pytest.mark.parametrize(
    ("how", "where"), [(a.BY_HAND, "by hand in MT5"), (a.PORTAL, "from the portal")]
)
def test_a_trade_the_owner_closed_leaves_the_robots_statistics(how: str, where: str) -> None:
    """The whole or a part of it: OWNER ACTION, and never judged by a price nobody decided on."""
    whole = a.judge(_trade(exits=(_exit(how, "4095.00"),), net=D(-10)))
    assert (whole.label, whole.robots_own) == (a.OWNER_ACTION, False)
    assert whole.causes[0].found == f"all of it, {where}"
    part = a.judge(
        _trade(exits=(_exit(how, "4095.00", ounces=D(1)), _exit(ounces=D(1))), net=D(-15))
    )
    assert (part.label, part.causes[0].found) == (a.OWNER_ACTION, f"1 oz, {where}")
    assert not part.robots_own


def test_one_main_label_by_the_owners_order_and_the_others_listed() -> None:
    """Everything wrong at once; then one cause less at a time, from the first of the order."""
    before = {"opened": datetime(2026, 12, 23, 13, 20, tzinfo=UTC)}  # US GDP and PCE at 13:30
    out = before["opened"] + timedelta(minutes=30)
    wrong: list[tuple[str, dict[str, Any], dict[str, Any]]] = [
        (
            a.OWNER_ACTION,
            {"exits": (_exit(a.BY_HAND, "4120.00", at=out),)},
            {"exits": (_exit(a.TARGET, "4120.00", at=out),)},
        ),
        (a.RULE_NOT_FOLLOWED, {"filled": D(1)}, {"filled": D(2)}),
        (a.RISK, {"risk_limit": D(1)}, {"risk_limit": D(500)}),
        (a.EXECUTION, {"sent_ms": 4000, "requotes": 2}, {"sent_ms": 300, "requotes": 0}),
        (a.DATA, {"price_age": D(9), "gap": D(90)}, {"price_age": D(1), "gap": D(3)}),
        (a.NEWS_SHOCK, before, {"opened": AT}),
        (a.LUCKY_WIN, {"worst": D(-19)}, {"worst": D(-1)}),
    ]
    assert [label for label, _, _ in wrong] == list(a.ORDER)
    now: dict[str, Any] = {"net": D(40), "best": D(40)}
    for _, broken, _ in wrong:
        now |= broken
    for k, (label, _, well) in enumerate(wrong):
        card = a.judge(_trade(**now))
        assert (card.label, card.others) == (label, a.ORDER[k + 1 :])  # each label once
        assert {c.label for c in card.causes} == set(a.ORDER[k:])
        now |= well
        if label == a.NEWS_SHOCK:  # the exit back on the day without a release too
            now["exits"] = (_exit(a.TARGET, "4120.00"),)
    assert a.judge(_trade(**now)).label == a.NORMAL_WIN


@pytest.mark.parametrize(
    ("opened", "closed", "counts"),
    [
        ("13:14:59", "13:29:59", False),  # over before it
        ("13:14:59", "13:30:00", True),  # open while it came out
        ("13:15:00", "13:16:00", False),
        ("13:30:01", "13:40:00", True),  # just before it opened
        ("13:45:00", "13:50:00", True),  # 15 minutes: counted
        ("13:45:01", "13:50:00", False),
    ],
)
def test_big_us_news_just_before_it_or_while_it_was_open(
    opened: str, closed: str, counts: bool
) -> None:
    def at(clock: str) -> datetime:
        return datetime.fromisoformat(f"2026-12-23T{clock}+00:00")

    t = _trade(opened=at(opened), exits=(_exit(at=at(closed)),))
    card = a.judge(t)
    assert card.label == (a.NEWS_SHOCK if counts else a.NORMAL_LOSS)
    if counts:
        when = "before it opened" if at(opened) > at("13:30:00") else "while it was open"
        assert card.causes[0].found == f"{news.GDP_PCE} at 13:30 UTC, {when}"


def test_a_day_the_calendar_does_not_hold_is_not_judged() -> None:
    for day, judged in (("2026-12-03", False), ("2026-12-04", True)):
        at = datetime.fromisoformat(f"{day}T00:00:00+00:00")
        t = _trade(opened=at, exits=(_exit(at=at + timedelta(minutes=5)),))
        (check,) = [c for c in a.judge(t).checks if c.label == a.NEWS_SHOCK]
        assert (check.broken is None) is not judged


def test_what_is_not_on_record_is_not_judged_and_is_said() -> None:
    """An old trade: its packet, times, prices and day are not there. It is no cause of anything."""
    card = a.judge(
        _trade(
            **{**WON, "worst": None},
            risk=None,
            sent_ms=None,
            price_age=None,
            gap=None,
            gap_limit=None,
            sent_stop=None,
            sent_target=None,
            bid=None,
            ask=None,
            day=None,
        )
    )
    assert (card.label, card.others, card.facts.result_r) == (a.NORMAL_WIN, (), None)
    said = {c.name for c in card.not_judged}
    assert said == {
        "Target moved by hand",
        "Stop sent",
        "Target sent",
        "Its result",
        "Planned loss",
        "Its robot's day",
        "Decision to send",
        "Entry price",
        "Target price",
        "Age of the price",
        "Gap to the second price (R10)",
        "Its worst point",
    }


def test_missing_prices_never_say_a_win_was_not_deep() -> None:
    seen = a.judge(_trade(**{**WON, "worst": D(-17)}, holes=True))
    assert seen.label == a.LUCKY_WIN  # deep enough where it was seen
    unknown = a.judge(_trade(**WON, holes=True))
    assert unknown.label == a.NORMAL_WIN
    assert [c.name for c in unknown.not_judged] == ["Its worst point"]


def test_a_card_tells_the_trade_line_by_line() -> None:
    assert a.told(_trade()) == [
        (
            "Decision",
            "BUY 2 oz at 4,100.30 or better, stop 4,090.00, target 4,120.00; 20.00 USD to lose at "
            "its stop (1 R, 0.20 % of its money). Why: the 4-hour trend UP and the 15-minute "
            "momentum just turned up",
        ),
        (
            "Market at entry",
            "bid 4,099.70, ask 4,100.00 (spread 0.30); 3.0 bps from the second price (R10)",
        ),
        ("News", "the nearest listed news: US GDP and PCE prices, 1 day 4 h after it opened"),
        ("Execution", "left after 300 ms; no requote; filled at 4,100.00, as decided"),
        (
            "While it was open",
            "open 30 min; worst -20.00 USD (-1.00 R); best +4.00 USD (+0.20 R)",
        ),
        ("How it ended", "22 Dec 09:30 UTC: why, at 4,090.00"),
        ("Result", "-20.00 USD, -1.00 R; no commission or swap"),
    ]


def test_a_card_says_what_it_does_not_know_and_never_makes_it_up() -> None:
    by_you = _exit(a.BY_HAND, "4101.00", at=AT + timedelta(minutes=10), ounces=D("0.5"))
    lines = dict(
        a.told(
            _trade(
                exits=(by_you, _exit(ounces=D("1.5"))),
                risk=None,
                risk_pct=None,
                why="",
                bid=None,
                ask=None,
                gap=None,
                sent_ms=None,
                requotes=2,
                worst=None,
                best=None,
                costs=D("0.24"),
            ),
            lambda at: f"{at:%H:%M} sharp",
        )
    )
    assert lines["Decision"] == "BUY 2 oz at 4,100.30 or better, stop 4,090.00, target 4,120.00"
    assert lines["Market at entry"] == a.NOT_KNOWN
    assert lines["Execution"] == (
        "how fast it left is not on record; 2 requotes; filled at 4,100.00"
    )
    assert lines["While it was open"] == "open 30 min; no price data for how far it went"
    assert lines["How it ended"] == (
        "09:10 sharp: 0.5 oz, why, at 4,101.00; 09:30 sharp: 1.5 oz, why, at 4,090.00"
    )
    assert lines["Result"] == "-20.00 USD; commission and swap -0.24 USD, already in it"
    old = dict(a.told(_trade(opened=datetime(2026, 11, 30, tzinfo=UTC), holes=True, best=D(0))))
    assert old["News"] == "no news calendar for that day"
    assert old["While it was open"].endswith(f"best 0.00 USD (0.00 R); {a.HOLES}")


@pytest.mark.parametrize(
    ("seconds", "said"),
    [
        (0, "0 s"),
        (59, "59 s"),
        (3599, "59 min"),
        (3 * 3600 + 5 * 60, "3 h 05 min"),
        (86_400, "1 day 0 h"),
        (2 * 86_400 + 4 * 3600, "2 days 4 h"),
    ],
)
def test_how_long(seconds: int, said: str) -> None:
    assert a.lasted(timedelta(seconds=seconds)) == said


def test_a_winning_trade_never_breaks_its_robots_day() -> None:
    assert a.judge(_trade(**WON, day=a.Day(D(-140), D(100)))).label == a.NORMAL_WIN


def test_each_robot_is_its_rule_on_its_own_demo() -> None:
    """Robots A, C and D trade one signal: never one another's trades (ADR-061)."""
    assert [r.name for r in ROBOTS] == ["Robot A", "Robot B", "Robot C", "Robot D"]
    for r in ROBOTS:
        assert {robot_of(r.rule, x) for x in r.adapters} == {r}
    a_, _, c, d = ROBOTS
    for rule, adapter in (
        (a_.rule, mandates.ROBOT_C_ADAPTER),
        (c.rule, mandates.ROBOT_D_ADAPTER),
        (d.rule, mandates.ROBOT_C_ADAPTER),
        (c.rule, "exness_mt5_demo_2"),
        ("gold_reading", "hfm_mt5_demo"),
        (a_.rule, "exness_mt5_demo"),  # the owner's own demo is no robot's
        (None, None),
    ):
        assert robot_of(rule, adapter) is None


@pytest.mark.parametrize(
    ("start", "end", "minutes"),
    [
        ("2026-12-22T10:00:30", "2026-12-22T10:00:50", 0),
        ("2026-12-22T10:00:30", "2026-12-22T10:03:10", 2),
        ("2026-12-22T10:00:00", "2026-12-22T12:00:00", 120),
        ("2026-12-22T21:00:00", "2026-12-22T23:30:00", 90),  # the daily break, 22:00 to 23:00
        ("2026-12-18T21:00:00", "2026-12-21T00:00:00", 120),  # the weekend
    ],
)
def test_minutes_gold_was_closed_in_are_no_missing_prices(
    start: str, end: str, minutes: int
) -> None:
    a_, b = (datetime.fromisoformat(f"{x}+00:00") for x in (start, end))
    assert open_minutes(a_, b) == minutes
