"""GC-3 (Gold's Clock, ADR-065): what the owner reads of Robot B's new rule, part by part: its hours
on their clock in winter and in summer, its label wherever it is shown, a day without its decision,
why it did not buy, and its trade in the monitor, the autopsy, the messages and its Cent book.

The pages and screens with a database: ``tests/trading/test_golds_clock_pages.py``."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cosmic.gold import (
    cent_book,
    controls,
    golds_clock,
    golds_clock_step,
    golds_clock_view,
    learning,
    robot_setup,
    trend_cd,
)
from cosmic.notify.telegram.screens import decisions, facts, lasttrade, words
from cosmic.notify.telegram.screens.common import clock
from cosmic.reporting import (
    autopsy,
    autopsy_facts,
    autopsy_signals,
    monitor,
    morning,
    race,
    robot_panel,
    size,
    system_health,
    trade_watch,
)
from cosmic.reporting.autopsy import utc
from cosmic.reporting.race import Racer
from cosmic.trading import mandates, news
from cosmic.trading.brokers.mt5_bridge import ADAPTER_EXNESS_1
from tests.unit.test_autopsy import _trade
from tests.unit.test_autopsy_signals import STATUSES, _signal
from tests.unit.test_monitor import NOW as OPEN_NOW
from tests.unit.test_monitor import trade
from tests.unit.test_robot_race import NOW as RACE_NOW
from tests.unit.test_telegram_see import _held, _now

# The product as it ships: Robot B's old rule is closed, its demo takes Gold's Clock alone.
pytestmark = [pytest.mark.exness_market, pytest.mark.usefixtures("golds_clock")]

CLOCK, M1 = mandates.GOLD_CLOCK, mandates.GOLD_M1
LABEL = "Gold's Clock, EXPERIMENT: no evidence in the lab"
TAG = "EXPERIMENT: no evidence in the lab"


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def spec_b() -> robot_setup.Spec:
    (found,) = [s for s in robot_setup.robots() if s.name == "Robot B"]
    return found


# --- its hours and its label ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("now", "buys", "closes", "coming"),
    [
        ("2027-01-04 05:00", "19:00", "10:00", "Mon 04 Jan 19:00 your time (16:00 UTC)"),
        ("2027-01-04 16:00:01", "19:00", "10:00", "Tue 05 Jan 19:00 your time (16:00 UTC)"),
        ("2027-01-09 12:00", "19:00", "10:00", "Mon 11 Jan 19:00 your time (16:00 UTC)"),
        # New York's summer time starts on Sunday 14 March: that Friday's trade, and all after it
        ("2027-03-12 10:00", "19:00", "09:00", "Fri 12 Mar 19:00 your time (16:00 UTC)"),
        ("2027-03-14 10:00", "18:00", "09:00", "Mon 15 Mar 18:00 your time (15:00 UTC)"),
        ("2027-07-01 05:00", "18:00", "09:00", "Thu 01 Jul 18:00 your time (15:00 UTC)"),
    ],
)
def test_its_hours_are_said_on_the_owners_clock(
    now: str, buys: str, closes: str, coming: str
) -> None:
    now_ = at(now)
    assert golds_clock_view.times(now_) == (buys, closes)
    assert golds_clock_view.next_words(now_) == coming
    said = golds_clock_view.rule_words(now_)
    assert f"one BUY a day at {buys} your time (11:00 New York), closed at {closes} the" in said
    assert golds_clock_view.waits_words(now_) == (
        f"waiting for its next BUY: {coming}, one trade a day"
    )


def test_only_its_rule_has_the_label() -> None:
    assert golds_clock_view.label() == golds_clock_view.label_of(CLOCK) == LABEL
    assert golds_clock_view.tag_of(CLOCK) == TAG
    for rule in (M1, mandates.GOLD_TREND_BUY, mandates.GOLD_TREND_C, mandates.GOLD_TREND_D):
        assert golds_clock_view.label_of(rule) == golds_clock_view.tag_of(rule) == ""
    assert golds_clock_view.which(CLOCK) == LABEL
    assert golds_clock_view.which(M1) == "its old 1-minute rule"
    assert golds_clock_view.which(mandates.GOLD_TREND_BUY) == ""


def test_what_the_lab_found_is_said_as_it_was() -> None:
    """+0.0106 R a trade on 5,767 trades (Run 14, trial 40, its BUY side)."""
    assert "5,767 trades" in golds_clock_view.IN_THE_LAB
    assert "about 1 cent for each dollar it risked" in golds_clock_view.IN_THE_LAB
    assert "no better than buying at a random hour" in golds_clock_view.IN_THE_LAB
    record = learning.RECORDS[CLOCK]
    assert (record.robot, record.p_win, record.break_even) == ("Robot B", D("0.512"), D("0.494"))
    assert "no evidence" in record.where


# --- a day without its decision ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("since", "last", "now", "day"),
    [
        # started on the Monday before 11:00 New York: due from three minutes after it
        ("2027-01-04 09:00", None, "2027-01-04 15:59:59", None),
        ("2027-01-04 09:00", None, "2027-01-04 16:02:59", None),
        ("2027-01-04 09:00", None, "2027-01-04 16:03:00", "2027-01-04"),
        ("2027-01-04 09:00", "2027-01-04 16:00:05", "2027-01-04 23:00", None),
        # the last thing it wrote that day was its close of the trade before
        ("2027-01-04 09:00", "2027-01-05 07:00:05", "2027-01-05 16:04", "2027-01-05"),
        # a START after 11:00: that day is not its own, the next one is
        ("2027-01-04 17:00", None, "2027-01-04 20:00", None),
        ("2027-01-04 17:00", None, "2027-01-05 15:00", None),
        ("2027-01-04 17:00", None, "2027-01-05 16:04", "2027-01-05"),
        # a weekend, and Good Friday: nothing is due on them
        ("2027-01-04 09:00", "2027-01-08 16:00:05", "2027-01-10 12:00", None),
        ("2027-01-04 09:00", "2027-01-07 16:00:05", "2027-01-10 12:00", "2027-01-08"),
        ("2027-01-04 09:00", "2027-03-25 15:00:05", "2027-03-29 14:00", None),
        ("2027-01-04 09:00", "2027-03-25 15:00:05", "2027-03-29 15:03", "2027-03-29"),
    ],
)
def test_a_day_is_missed_once_its_decision_is_due_and_not_written(
    since: str, last: str | None, now: str, day: str | None
) -> None:
    found = golds_clock_view.missed(at(since), None if last is None else at(last), at(now))
    assert found == (None if day is None else date.fromisoformat(day))


def test_system_health_judges_it_by_its_days_not_by_candles() -> None:
    since = at("2027-01-04 09:00")
    new = system_health.once_a_day("Robot B", since, None, at("2027-01-04 09:10"))
    assert new.ok is True
    assert new.detail == (
        "started 10 min ago; its next BUY is due Mon 04 Jan 19:00 your time (16:00 UTC)"
    )
    # 20 hours after its last decision is no fault: the next one is not due yet
    wrote = at("2027-01-04 16:00:05")
    fine = system_health.once_a_day("Robot B", since, wrote, at("2027-01-05 12:00:05"))
    assert fine.ok is True and fine.detail.startswith("last decision 20 h ago; its next BUY is due")
    late = system_health.once_a_day("Robot B", since, wrote, at("2027-01-05 16:10"))
    assert late.ok is False
    assert late.detail.startswith("no decision on Tue 05 Jan: it did not look at 11:00 New York; ")


# --- why it did not buy -----------------------------------------------------------------------


def _text(node: ast.expr) -> str | None:
    """A reason written in the code, its values filled in as 7; None when it is a name."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(str(v.value) if isinstance(v, ast.Constant) else "7" for v in node.values)
    return None


def _inside(module: Any, name: str) -> ast.AST:
    tree = ast.parse(Path(str(module.__file__)).read_text())
    (found,) = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == name
    ]
    return found


def _returned(module: Any, name: str) -> list[str]:
    """Every text a function returns."""
    return [
        text
        for n in ast.walk(_inside(module, name))
        if isinstance(n, ast.Return) and n.value is not None
        if (text := _text(n.value)) is not None
    ]


# What stands in a reason that is not written out where it is given: every text it can be.
NAMED = {
    "why": [x.removeprefix("WAIT — ") for x in STATUSES],  # its status, with its reason
    "words": ["the account is locked: 10 losing trades in a row (your limit is 10)"],
    "average": _returned(golds_clock, "average_day"),
    "found": _returned(golds_clock, "levels"),
    "sized.removeprefix('WAIT — ')": [
        x.removeprefix("WAIT — ") for x in _returned(trend_cd, "size")
    ],
    "no_room.removeprefix('WAIT — ')": [
        x.removeprefix("WAIT — ") for x in _returned(trend_cd, "day_room")
    ],
    "st.stopped_today.removeprefix('WAIT — ')": [
        "stopped for today: today's loss 512.40 reached its daily limit of 500.00 (1 % of its "
        "balance at 00:00 UTC); it starts again by itself at 00:00 UTC"
    ],
    "held_back.removeprefix('WAIT — ')": [
        "news window: the US jobs report, 12:15 to 12:45 UTC",
        "the news calendar ends 31 Dec 2027: next year's dates are needed before a new trade",
    ],
}


def _reasons(call: str) -> Iterator[str]:
    """Every reason ``_buy`` can give to ``again`` or ``none_today``."""
    for n in ast.walk(_inside(golds_clock_step, "_buy")):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == call:
            text = _text(n.args[0])
            yield from [text] if text is not None else NAMED[ast.unparse(n.args[0])]


def _settled() -> list[str]:
    """Every reason ``_settle`` gives by itself: not its last try's, whose own row says it, nor a
    day gold was closed, which is no signal."""
    out = [
        text
        for n in ast.walk(_inside(golds_clock_step, "_settle"))
        if isinstance(n, ast.Assign)
        and isinstance(n.targets[0], ast.Name)
        and n.targets[0].id == "why"
        if (text := _text(n.value)) is not None
    ]
    assert len(out) == 3  # its tries, its whole minute, and that it did not look
    (whole,) = [x for x in out if x.startswith("in the whole first minute")]
    (blind,) = [x for x in out if x.startswith("the program did not look")]
    assert whole == "in the whole first minute after 11:00 New York 7"
    return [blind, *(whole[:-1] + each for each in _reasons("again"))]


def test_every_reason_it_gives_is_sorted_and_said_in_plain_words() -> None:
    once, waited, after = [*_reasons("none_today")], [*_reasons("again")], _settled()
    assert len(once) >= 15 and len(waited) >= 6 and len(after) == 1 + len(waited)
    for reason in (*once, *waited, *after):
        line = f"WAIT — {reason}"
        sorted_ = autopsy_signals._ALL_MINUTE.sub("", line)
        assert any(p.search(sorted_) for p, _, _ in autopsy_signals._LINES), reason
        said = words.known(line, OPEN_NOW)
        if said is None:  # shown as recorded: then it must read well as it is
            said = words.cleaned(line, OPEN_NOW)
            assert reason in AS_RECORDED, reason
        assert said and "WAIT" not in said and "UTC" not in said, (reason, said)


# Reasons that are plain as they stand, and too rare for words of their own.
AS_RECORDED = {
    "this is not 7's own demo: it trades nothing",
    *_returned(golds_clock, "average_day"),
    *_returned(golds_clock, "levels"),
    "loss limit: its reason",
    "target reached: its reason",
    "stopped for good: 7",
    "its loss at the stop (7) would pass its budget (7)",
}


@pytest.mark.parametrize(
    ("line", "kind", "what"),
    [
        (
            "in the whole first minute after 11:00 New York terminal 1 shows no fresh gold price "
            "of its own",
            autopsy_signals.MISSED,
            autopsy_signals.NO_PRICE,
        ),
        (
            "in the whole first minute after 11:00 New York an order could not leave within a "
            "second: its fast lane is silent",
            autopsy_signals.MISSED,
            autopsy_signals.SLOW,
        ),
        (
            "the program did not look in the first minute after 11:00 New York (it was stopped, or "
            "busy)",
            autopsy_signals.MISSED,
            autopsy_signals.NOT_THERE,
        ),
        (
            "gold's prices of Thu 31 Dec are missing, so its stop cannot be measured (the last day "
            "stored is Wed 30 Dec)",
            autopsy_signals.MISSED,
            autopsy_signals.NO_DAYS,
        ),
        ("paused: paused by the owner", None, autopsy_signals.PAUSED),
        (
            "Robot B holds one trade at a time, and one is still open",
            None,
            autopsy_signals.HELD,
        ),
    ],
)
def test_what_stopped_its_one_buy_of_the_day(line: str, kind: str | None, what: str) -> None:
    found = autopsy_signals.line(f"WAIT — {line}")
    assert (found.kind, found.what, found.why) == (kind, what, line)


def test_an_order_withdrawn_for_a_new_try_ran_out_of_time() -> None:
    found = autopsy_signals.proposal("BLOCKED", golds_clock_step.ANEW)
    assert (found.kind, found.what) == (autopsy_signals.MISSED, autopsy_signals.LAPSED)


def test_the_bot_says_what_came_of_its_day() -> None:
    now = at("2027-01-05 16:30")

    def seen(why: str, action: str = "WAIT", side: str = "BUY", **kw: Any) -> decisions.Seen:
        fields: dict[str, Any] = {
            "at": at("2027-01-05 16:01:20"),
            "side": side,
            "action": action,
            "why": why,
            "size": None,
            "intent_id": None,
            "status": None,
            "reason": None,
            "order": None,
            "price": None,
            "net": None,
            "by_owner": False,
        }
        return decisions.Seen(**{**fields, **kw})

    whole = "WAIT — in the whole first minute after 11:00 New York terminal 1 shows no fresh gold "
    assert decisions.line(seen(whole + "price of its own"), now) == (
        "19:01 BUY: not traded: in its whole first minute no fresh price from the broker"
    )
    tries = (
        "WAIT — none of its 3 tries in the first minute after 11:00 New York filled: venue "
        "rejected: 10004 Requote"
    )
    assert decisions.line(seen(tries), now) == (
        "19:01 BUY: not traded: its BUY did not go through in its first minute, so there is none "
        "that day"
    )
    shut = "WAIT — gold was closed at 11:00 New York (Good Friday)"
    assert decisions.decided(seen(shut, side="WAIT"), now).endswith(
        "gold was closed at its hour (Good Friday)"
    )
    closes = "closing the buy of 2 ounces at 02:00 New York, as the rule says"
    assert decisions.came(seen(closes, action="EXIT", side="WAIT")) == (
        "closed its trade at its time, 02:00 New York, as its rule says"
    )


# --- its trade, open and closed ---------------------------------------------------------------

AVERAGE_DAY = {"usd": "90.300", "ends": "2026-12-29", "days": 250}


def its_trade(**changed: Any) -> monitor.Watched:
    """Two ounces bought at 11:00 New York on Tue 29 Dec, 90 USD from its stop."""
    fields: dict[str, Any] = {
        "opened": at("2026-12-29 16:00:06"),
        "details": {
            "average_day": AVERAGE_DAY,
            "share_size": {"balance": "50000", "risk_pct": "0.5", "budget": "250.00"},
        },
        "risk_pct": D("0.36"),
        "why": "its hour",
    }
    return trade(ounces="2", rule=CLOCK, robot="Robot B", risk="90", **{**fields, **changed})


def test_its_open_trade_says_its_rule_its_hour_and_that_nothing_is_calibrated() -> None:
    w = its_trade()
    assert (w.label, w.tag) == (LABEL, TAG)
    assert w.chance == (
        "EXPERIMENT: no evidence in the lab, and no record of its trades once they are open"
    )
    said = dict(monitor.told(w, utc))
    assert next(iter(said)) == "Its rule" and said["Its rule"] == LABEL
    assert said["Chance now"] == f"not calibrated: {w.chance}"
    # 02:00 New York of the next day gold trades, whatever its 24 hours are
    assert said["Open since"].endswith("; its robot closes it at 30 Dec 07:00 UTC at the latest"), (
        said["Open since"]
    )
    assert said["Volatility when it opened"] == (
        "its stop stood one average day of gold away, 90.30 USD of price then: the wider the stop, "
        "the fewer the ounces"
    )
    assert "0.5 %" in said["Why this size"]
    names = list(said)
    assert names.index("At the broker") == names.index("So far") - 1
    friday = its_trade(opened=at("2027-01-08 16:00:06"), now=at("2027-01-09 08:00"))
    assert monitor.ends(friday, utc) == "; its robot closes it at 11 Jan 07:00 UTC at the latest"
    # the other robots' cards have no such line, and keep their 24 hours
    a = trade()
    assert (a.label, a.tag) == ("", "") and "Its rule" not in dict(monitor.told(a, utc))
    assert monitor.ends(a, utc) == "; its robot closes it at 31 Dec 07:30 UTC at the latest"
    assert monitor.ends(trade(rule=M1), utc) == ""


def test_why_its_stop_is_that_far_when_nothing_is_recorded() -> None:
    assert size.volatility(False, D(90), {"average_day": {"usd": "x"}}) is None
    assert "always stands about as far away" in str(size.volatility(False, D(90), {}))


def test_a_message_of_its_trade_carries_its_label() -> None:
    own = partial(clock, now=OPEN_NOW)
    calm = {"low": D(4099), "high": D(4101)}
    near = its_trade(bid="4020.00", low=D(4019), high=D(4101))
    ((_, text),) = trade_watch.due([near], OPEN_NOW, own)
    assert text.split("\n")[:2] == [
        "📉 Robot B: BUY of gold, near its stop",
        f"Robot B: {LABEL}",
    ]
    ahead = its_trade(bid="4195.00", low=D(4099), high=D(4196))
    ((_, text),) = trade_watch.due([ahead], OPEN_NOW, own)
    assert text.split("\n")[1] == f"Robot B: {LABEL}" and "Chance now" not in text

    r = news.next_window(OPEN_NOW)
    assert r is not None
    now = r.start + timedelta(seconds=30)
    both = [
        trade(bid="4104.00", **calm, now=now, opened=r.start - timedelta(hours=1)),
        its_trade(bid="4104.00", **calm, now=now, opened=r.start - timedelta(hours=1)),
    ]
    ((_, text),) = trade_watch.due(both, now, own)
    assert f"Robot B: {LABEL}" in text.split("\n") and text.count(LABEL) == 1


@pytest.mark.parametrize(
    ("summary", "said"),
    [
        (
            "Robot B closes the 2 oz of gold, its time is out (02:00 New York).",
            "its time is out (02:00 New York)",
        ),
        ("It closes the 3 oz of gold: its stop for good.", "its stop for good"),
        ("Robot A closes the 3 oz of gold after 24 hours.", "after 24 hours"),
    ],
)
def test_why_its_robot_closed_it_is_read_from_its_own_words(summary: str, said: str) -> None:
    assert autopsy_facts._own_words(summary) == said


def test_the_words_of_its_close_are_the_ones_the_step_writes() -> None:
    """``_own_words`` and ``lasttrade._why`` read what ``golds_clock_step._exit`` writes."""
    (summary,) = [
        text
        for n in ast.walk(_inside(golds_clock_step, "_exit"))
        if isinstance(n, ast.Dict)
        for key, value in zip(n.keys, n.values, strict=True)
        if key is not None and _text(key) == "plain_summary"
        if (text := _text(value)) is not None
    ]
    assert "its time is out" in autopsy_facts._own_words(summary), summary
    assert lasttrade._why("EXIT", {"exit_intent_id": "x"}, summary, OPEN_NOW) == (
        "its time was out (02:00 New York), so the robot closed it, as its rule says",
        False,
    )


def test_its_closed_trades_card_says_the_hour_alone_was_why() -> None:
    t = SimpleNamespace(thesis="anything")  # as an open trade's row: it does not name its rule
    assert autopsy_facts.why(CLOCK, None, t) == (
        "Gold's Clock buys at 11:00 New York on every day gold trades, whatever the price did "
        "(EXPERIMENT: no evidence in the lab)"
    )
    plain = _trade()
    assert plain.rule == "" and "Its rule" not in dict(autopsy.told(plain))
    its = dict(autopsy.told(replace(plain, rule=golds_clock_view.which(CLOCK))))
    assert next(iter(its)) == "Its rule" and its["Its rule"] == LABEL
    old = dict(autopsy.told(replace(plain, rule=golds_clock_view.which(M1))))
    assert old["Its rule"] == "its old 1-minute rule"


def test_both_of_robot_bs_rules_are_its_own_in_the_autopsy() -> None:
    (b,) = [r for r in autopsy_facts.ROBOTS if r.name == "Robot B"]
    assert (b.rule, b.rules) == (CLOCK, {CLOCK, M1})
    for rule in (CLOCK, M1):
        assert autopsy_facts.robot_of(rule, ADAPTER_EXNESS_1) is b
    assert autopsy_facts.robot_of(mandates.GOLD_TREND_BUY, ADAPTER_EXNESS_1) is None


def test_a_signal_of_it_ends_at_its_own_hour() -> None:
    out = autopsy_signals.After(autopsy_signals.TIME, OPEN_NOW, D("3600.00"))
    mine = _signal(rule=LABEL, time_out="02:00 New York", after=out)
    said = autopsy_signals.told(mine)
    assert said[0] == ("Its rule", LABEL)
    assert dict(said)[autopsy_signals.SIMULATED] == (
        "neither its target nor its stop came before its time was out, 02:00 New York: -0.27 R, "
        "-11.01 USD"
    )
    other = autopsy_signals.told(_signal(after=out))
    assert other[0][0] == "Signal"
    assert "within 24 hours" in dict(other)[autopsy_signals.SIMULATED]


# --- its Cent book, the race, and its state ---------------------------------------------------


def test_each_of_robot_bs_rules_has_its_own_cent_book(monkeypatch: pytest.MonkeyPatch) -> None:
    a, its, old = cent_book.replayed()
    assert [r.key for r in (a, its, old)] == ["gold_trend_buy", "gold_clock", "gold_m1"]
    assert (a.title, its.title, old.title) == (
        "Robot A",
        f"Robot B ({LABEL})",
        "Robot B's old 1-minute rule (closed)",
    )
    now = at("2027-01-05 05:00")
    books = [cent_book.run(r, [], lambda _t: None, now) for r in (a, its, old)]
    assert [b.robot.key for b in cent_book.living(books)] == ["gold_trend_buy", "gold_clock"]
    told = "\n".join(cent_book.summary(books))
    assert told.count("SIMULATED 100 USD Cent book") == 2 and "1-minute" not in told
    assert morning.book_lines(books) == [f"  • {x}" for x in cent_book.summary(books)]
    assert {r.key for r in cent_book.ROBOTS} <= {
        mandates.GOLD_TREND_BUY,
        mandates.GOLD_M1,
        mandates.GOLD_CLOCK,
    }

    monkeypatch.setattr(mandates, "ENDED_RULES", frozenset())  # before it was closed: as it was
    assert [(r.key, r.title) for r in cent_book.replayed()] == [
        ("gold_trend_buy", "Robot A"),
        ("gold_m1", "Robot B"),
    ]


def test_the_race_says_what_robot_b_does_and_that_it_is_an_experiment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        Racer(x, RACE_NOW - timedelta(days=1), D(10_000), D(10_000), D(0))
        for x in ("A", "B", "C", "D")
    ]
    text = race.message(rows, RACE_NOW)["text"]
    assert (
        "C 2 % and D 10 % of the balance. B buys once a day by the clock and risks 0.5 % "
        "(EXPERIMENT: no evidence in the lab)." in text
    )
    # before Robots C and D join: its label is there from its own START, and only then
    alone = "B buys once a day by the clock and risks 0.5 % (EXPERIMENT: no evidence in the lab)."
    assert alone in race.message(rows[:2], RACE_NOW)["text"].splitlines()
    assert "B buys" not in race.message(rows[:1], RACE_NOW)["text"]
    monkeypatch.setattr(mandates, "ENDED_RULES", frozenset())
    assert "of the balance. B has its own rule." in race.message(rows, RACE_NOW)["text"]
    assert "B buys" not in race.message(rows[:2], RACE_NOW)["text"]


def test_its_state_says_what_comes_next_while_it_runs_only() -> None:
    spec = spec_b()
    assert spec is robot_setup.ROBOT_B_CLOCK and spec.profile is not None and not spec.follows_a
    runs = _now(spec)  # Monday 28 December, 17:30 of the owner's time
    assert runs.clock and facts.state(runs) == (facts.GREEN, "running")
    assert facts.coming(runs) == "its next BUY: Mon 28 Dec 19:00 your time"

    bought = replace(runs, held=(_held("BUY", "2"),), closes=at("2026-12-29 07:00"))
    assert facts.coming(bought) == (
        "its time is out Tue 29 Dec 10:00 your time, unless its stop or target comes first"
    )
    assert facts.coming(replace(bought, closes=None)) is None  # not known: nothing made up

    assert runs.run is not None
    paused = replace(
        runs,
        ctl=controls.Controls(
            runs.run.id, status=controls.PAUSED, status_reason="paused by the owner"
        ),
    )
    assert facts.coming(paused) is None
    assert facts.coming(replace(runs, run=None)) is None
    others = [s for s in robot_setup.robots() if s.name != "Robot B"]
    assert len(others) == 3
    for other in others:
        n = _now(other)
        assert not n.clock and facts.coming(n) is None


def test_without_a_run_it_says_why_its_start_would_be_refused() -> None:
    """Never "ready" when START would refuse (found with production's data, 2 January 2027: its demo
    held 64.03 USD); as its card in the portal, without what stands in brackets there."""
    off = replace(_now(), spec=spec_b(), run=None, ctl=None, runs=())
    assert facts.state(off) == (facts.OFF, "ready: it waits for your START")
    low = (
        "set Robot B's demo balance to 50,000 USD first: its smallest trade (1 ounce) loses 89.93 "
        "USD at its stop now, more than 0.5 % of its demo's 64.03 (0.32)"
    )
    said = (
        "START is refused now: set Robot B's demo balance to 50,000 USD first: its smallest trade "
        "loses 89.93 USD at its stop now, more than 0.5 % of its demo's 64.03"
    )
    assert facts.state(replace(off, refused=low)) == (facts.OFF, f"not started; {said}")
    ran = replace(off, runs=_now().runs)
    assert ran.runs and facts.state(ran)[1] == "switched off: it waits for a new START"
    assert facts.state(replace(ran, refused=low)) == (facts.OFF, f"switched off; {said}")
    # a trade still open after OFF is said once, in its own words
    still = facts.state(replace(ran, refused="a trade of Robot B is still open", held=(_held(),)))
    assert still[1].startswith("switched off: it waits for a new START; a trade is still open, ")


@pytest.mark.parametrize(
    ("statuses", "start_is_next"),
    [
        ([], True),  # no run of it goes on its demo
        ([controls.LOSS_LIMIT], True),  # its last was stopped for good: only a START begins again
        ([controls.RUNNING], False),
        ([controls.PAUSED], False),
        ([None], False),
    ],
)
async def test_a_changed_balance_is_taken_over_by_start_when_start_is_its_next_step(
    monkeypatch: pytest.MonkeyPatch, statuses: list[str | None], start_is_next: bool
) -> None:
    """The Home page then names that START instead of a second button with a second code; the
    demos of the robots with other rules keep "accept" (Robot A's here)."""

    async def running(*_: Any) -> list[Any]:
        return [SimpleNamespace(id=s) for s in statuses]

    async def own(_: Any, run: str | None) -> Any:
        return None if run is None else SimpleNamespace(status=run)

    monkeypatch.setattr(robot_setup, "running", running)
    monkeypatch.setattr(controls, "get", own)
    conn: Any = None
    changed: Any = [SimpleNamespace(alias=a) for a in ("exness-demo-1", "exness-demo-2")]
    found = await robot_panel._started_by(conn, RACE_NOW, changed)
    assert found == ({"exness-demo-1": ("Robot B", "robot-b-h")} if start_is_next else {})
    assert await robot_panel._started_by(conn, RACE_NOW, []) == {}
