"""TA-2 (the owner's request of 2026-12-25, ADR-063): what counts as refused, as missed and as
neither; the simulated result; and the words of a card. Every reason the robots' code can write is
sorted here, so a new one fails this test instead of being called "another reason"."""

from __future__ import annotations

import ast
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from cosmic.gold import (
    controls,
    hfm_demo,
    probability,
    second_opinion,
    trend_buy,
    trend_cd,
    trend_cd_step,
    trend_test,
)
from cosmic.gold.trend_cd_start import OFF_WHY
from cosmic.notify.telegram.robots import CHECKS, MORE_CHECKS
from cosmic.reporting import autopsy_signals as s
from cosmic.reporting.autopsy import NOT_KNOWN
from cosmic.trading import mandates, news

AT = datetime(2026, 12, 29, 2, 15, 1, tzinfo=UTC)
TAGS = ("WAIT — ", "NO TRADE — ", "REJECTED — ", "ASK — ")
# The lines a robot writes when its rule itself saw no setup: no signal, so nothing to sort.
NO_SIGNAL = ("NO TRADE — no reliable estimate: ", "WAIT — no 1-minute setup on this candle: ")
STATUSES = [
    f"WAIT — {x.replace('_', ' ').lower()}: its reason"
    for x in (controls.PAUSED, controls.TARGET_REACHED, controls.LOSS_LIMIT)
]
WIDE = [
    probability.levels(probability.MODEL, "BUY", D(4000), D(4009), D("0.01")),
    trend_buy.levels(1.0, D(4000), D(4009), D("0.01"), D("0.30"), "SELL"),
    trend_buy.levels(0.0, D(4000), D("4000.3"), D("0.01"), D("0.30"), "BUY"),
]
OPINION = SimpleNamespace(model_id="m", at=AT, recommendation="WAIT", why="a quiet market")
# What stands in a line that begins with a value: every text the value can be.
VALUES = {
    "ctl.status": STATUSES,
    "found": [f"{tag}{x}" for x in WIDE for tag in ("WAIT — ", "NO TRADE — ")],
    "why": ["WAIT — Exness's smallest gold trade (1 ounce) would lose about 60.00 at the stop"],
    "_says": [second_opinion.stop(OPINION, "BUY")],
}


def _lines(module: Any) -> list[tuple[str, ast.JoinedStr | None]]:
    """Every text of a module that begins like a robot's decision line: a value in it written as
    7, and the template itself when it begins with a value."""
    out: list[tuple[str, ast.JoinedStr | None]] = []
    tree = ast.parse(Path(module.__file__).read_text())
    parts = {id(v) for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) for v in n.values}
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            text = "".join(
                str(v.value) if isinstance(v, ast.Constant) else "7" for v in node.values
            )
            if text.startswith(TAGS):
                out.append((text, node if text.split(" — ", 1)[1].startswith("7") else None))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if id(node) not in parts and node.value.startswith(TAGS) and node.value not in TAGS:
                out.append((node.value, None))
    return out


def _sorted_by_a_rule(text: str) -> bool:
    return any(pattern.search(text) for pattern, _, _ in s._LINES)


@pytest.mark.parametrize(
    "module",
    [hfm_demo, trend_test, trend_cd_step, trend_cd, controls, second_opinion, news],
    ids=lambda m: m.__name__.rsplit(".", 1)[-1],
)
def test_every_reason_a_robot_writes_is_sorted_by_a_rule(module: Any) -> None:
    found = _lines(module)
    assert found
    for text, template in found:
        if text.startswith(NO_SIGNAL) or _sorted_by_a_rule(text):
            continue
        assert template is not None, text  # a new reason: say what it is in autopsy_signals
        first = next(v for v in template.values if isinstance(v, ast.FormattedValue))
        names = [k for k in VALUES if ast.unparse(first.value).startswith(k)]
        assert len(names) == 1, ast.unparse(template)
        for each in VALUES[names[0]]:
            assert isinstance(each, str) and _sorted_by_a_rule(each), each


LINES = {
    "WAIT — news window: US jobs report, 13:15 to 13:45 UTC": (s.REFUSED, s.NEWS),
    "WAIT — the news calendar ends 31 Dec 2027: next year's dates are needed before a new trade": (
        s.REFUSED,
        s.NEWS,
    ),
    "WAIT — stopped for today: today's net realized result -100.20 reached the daily loss limit "
    "of 100.00; it starts again by itself at 00:00 UTC": (s.REFUSED, s.DAY),
    "WAIT — a full loss on this trade (40.40) would take today past the daily limit of 100.00 "
    "(lost so far 80.61)": (s.REFUSED, s.DAY),
    "WAIT — stopped for good: its demo's equity 6,990.00 is 30.10 % below its best": (
        s.REFUSED,
        s.FOR_GOOD,
    ),
    "WAIT — loss limit: its stop for good; it trades again only when you resume it": (
        s.REFUSED,
        s.FOR_GOOD,
    ),
    "WAIT — target reached: the daily profit goal of 5.00 is reached": (s.REFUSED, s.GOAL),
    "WAIT — the account is locked: 10 losing trades in a row (your limit is 10)": (
        s.REFUSED,
        s.LOCK,
    ),
    "WAIT — the robot's own size: the smallest trade would risk 3.06 %, over 3.00 %": (
        s.REFUSED,
        s.A_TRADE,
    ),
    "WAIT — Robot C's smallest trade (1 oz) would pass its 2 % of 200.00 (4.00): one ounce": (
        s.REFUSED,
        s.A_TRADE,
    ),
    hfm_demo.NO_SHORTS: (s.REFUSED, s.SELLING),
    "WAIT — paused: paused by the owner": (None, s.PAUSED),
    "WAIT — Robot A holds one trade at a time, and one is open": (None, s.HELD),
    "WAIT — 2 trade(s) open: the most at once is 2": (None, s.HELD),
    "WAIT — a BUY is open: it holds one direction at a time": (None, s.HELD),
    "WAIT — a trade of this gold is already on its way": (None, s.ON_ITS_WAY),
    "WAIT — the demo self-test is running; trading starts after it": (None, s.TESTING),
    "WAIT — the AI's second opinion (m, 14:00 UTC) says WAIT: a quiet market": (None, s.FILTERED),
    "REJECTED — BUY at 27.1% is below your 30 % threshold: not opened": (None, s.FILTERED),
    "ASK — SELL at 33.0% needs your approval, and none is waiting": (None, s.FILTERED),
    "WAIT — REJECTED, below your 30 %: SELL 1 oz": (None, s.FILTERED),
    "WAIT — an order could not leave within a second: its fast lane is silent": (s.MISSED, s.SLOW),
    "NO TRADE — an order could not leave for the broker within one second of its prediction now: "
    "the bridge is slow": (s.MISSED, s.SLOW),
    "WAIT — no current Exness price": (s.MISSED, s.NO_PRICE),
    "WAIT — terminal 4 has no fresh gold price of its own": (s.MISSED, s.NO_PRICE),
    "WAIT — terminal 2 has not reported its gold's volume step yet": (s.MISSED, s.NOT_READY),
    "WAIT — Exness's gold has no price step stored yet": (s.MISSED, s.NOT_READY),
    "WAIT — its balance is not known now (a price or a booking is missing)": (
        s.MISSED,
        s.NO_MONEY,
    ),
    "WAIT — its demo's equity is unknown now (what it holds has no fresh price)": (
        s.MISSED,
        s.NO_MONEY,
    ),
    "WAIT — its controls are missing: it opens nothing": (s.MISSED, s.OTHER),
}


@pytest.mark.parametrize("text", list(LINES))
def test_what_a_robots_own_line_says_stopped_it(text: str) -> None:
    found = s.line(text)
    assert (found.kind, found.what) == LINES[text]
    assert found.why and not found.why.startswith(TAGS) and found.why in text


def test_a_reason_nobody_sorted_is_shown_with_its_own_words() -> None:
    assert s.line("WAIT — the moon is in the way") == s.Stop(
        s.MISSED, s.OTHER, "the moon is in the way"
    )
    assert s.line("") == s.Stop(s.MISSED, s.OTHER, "")


def _run(**changes: Any) -> Any:
    return SimpleNamespace(
        **{
            "max_loss_per_trade": D(40),
            "daily_cap": None,
            "max_open_positions": 1,
            "strategy_key": mandates.GOLD_TREND_BUY,
            "day_limit": D(100),
            "total_stops": False,
            "total_limit": D(400),
            "money_cap": None,
            "capital": D(100),
            "instruments": ("CFD:XAU/USD@EXNESS",),
            "risk_pct": D(2),
        }
        | changes
    )


def _used(**changes: Any) -> Any:
    return SimpleNamespace(
        **{
            "trades_today": 0,
            "open_positions": 0,
            "realized_today": D(0),
            "realized_total": D(0),
            "open_value": D(0),
        }
        | changes
    )


@pytest.mark.parametrize(
    ("m", "u", "loss", "kind", "what"),
    [
        (_run(), _used(), D(41), s.REFUSED, s.A_TRADE),
        (_run(daily_cap=5), _used(trades_today=5), D(1), s.REFUSED, s.TRADES_A_DAY),
        (_run(), _used(open_positions=1), D(1), None, s.HELD),
        (_run(), _used(realized_today=D(-100)), D(1), s.REFUSED, s.DAY),
        (_run(total_stops=True), _used(realized_total=D(-399)), D(1), s.REFUSED, s.RUN),
        (_run(), _used(), None, s.REFUSED, s.RUN),
    ],
    ids=["loss a trade", "trades a day", "one open", "day", "total", "no stop"],
)
def test_what_its_runs_own_limits_say(m: Any, u: Any, loss: D | None, kind: str, what: str) -> None:
    why = mandates.entry_refusal(m, u, loss)
    assert why is not None
    assert s.proposal("BLOCKED", f"demo mandate: {why}") == s.Stop(kind, what, why)


PROPOSALS: dict[str, tuple[tuple[str, str, str | None, str | None], s.Stop]] = {
    "a check, as proposed": (
        ("NON_EXECUTABLE", "R08: 10 consecutive losing trades (limit 10)", None, None),
        s.Stop(s.REFUSED, "the loss limits (R08)", "10 consecutive losing trades (limit 10)"),
    ),
    "two checks: the first": (
        ("NON_EXECUTABLE", "R03: reconciliation is FAILED; R15: an alarm", None, None),
        s.Stop(
            s.REFUSED,
            "its books were being checked against the broker (R03)",
            "reconciliation is FAILED; R15: an alarm",
        ),
    ),
    "a check, just before it was sent": (
        ("BLOCKED", "Blocked: R15 open critical incident(s): DATA", None, None),
        s.Stop(s.REFUSED, "an alarm that is still open (R15)", "open critical incident(s): DATA"),
    ),
    "a check then, its time over since": (
        ("EXPIRED", "intent expired", "R10: mid 3936.20 outside approved band", None),
        s.Stop(s.REFUSED, "the price check (R10)", "mid 3936.20 outside approved band"),
    ),
    "a news window that opened": (
        ("BLOCKED", "R13 a news window", None, "never transmitted: R13 a news window"),
        s.Stop(s.REFUSED, "a news window (R13)", "a news window"),
    ),
    "the trading mode": (
        (
            "BLOCKED",
            "PROTECTION_ONLY: new exposure is blocked",
            None,
            "never transmitted: PROTECTION_ONLY: new exposure is blocked",
        ),
        s.Stop(s.REFUSED, "the trading mode (R01)", "PROTECTION_ONLY: new exposure is blocked"),
    ),
    "its time": (
        ("EXPIRED", "intent expired", None, None),
        s.Stop(s.MISSED, s.LAPSED, "intent expired"),
    ),
    "a requote": (
        ("EXECUTION_FAILED", "venue rejected: 10004 Requote", None, "10004 Requote"),
        s.Stop(s.MISSED, s.REQUOTE, "10004 Requote"),
    ),
    "too late here": (
        (
            "EXECUTION_FAILED",
            "venue rejected: not sent: its time to leave for the broker had passed (too late)",
            None,
            "not sent: its time to leave for the broker had passed (too late)",
        ),
        s.Stop(s.MISSED, s.SLOW, "its time to leave for the broker had passed (too late)"),
    ),
    "too late at its bridge": (
        (
            "EXECUTION_FAILED",
            "venue rejected: late: its time to be sent had passed; nothing was sent",
            None,
            "late: its time to be sent had passed; nothing was sent",
        ),
        s.Stop(s.MISSED, s.SLOW, "late: its time to be sent had passed; nothing was sent"),
    ),
    "switched off": (
        ("EXECUTION_FAILED", "venue rejected: not sent: DEMO execution is off for r", None, None),
        s.Stop(s.MISSED, s.SWITCHED_OFF, "not sent: DEMO execution is off for r"),
    ),
    "its terminal": (
        ("EXECUTION_FAILED", "x", None, "not sent: another account is signed in"),
        s.Stop(s.MISSED, s.NOT_READY, "another account is signed in"),
    ),
    "its bridge": (
        (
            "EXECUTION_FAILED",
            "venue unavailable",
            None,
            "venue unavailable, not accepted: the bridge did not take the request in time",
        ),
        s.Stop(s.MISSED, s.BRIDGE, "the bridge did not take the request in time"),
    ),
    "a restart": (
        (
            "EXECUTION_FAILED",
            "interrupted before transmission; propose again",
            None,
            "never transmitted (process restarted before sending)",
        ),
        s.Stop(s.MISSED, s.RESTARTED, "never transmitted (process restarted before sending)"),
    ),
    "the price gone": (
        (
            "EXECUTION_FAILED",
            "entry EXPIRED unfilled",
            None,
            "ask above the limit (immediate or cancel)",
        ),
        s.Stop(s.MISSED, s.GONE, "ask above the limit (immediate or cancel)"),
    ),
    "the price gone, in an old record": (
        ("EXECUTION_FAILED", "entry EXPIRED unfilled", None, None),
        s.Stop(s.MISSED, s.GONE, "entry EXPIRED unfilled"),
    ),
    "the broker": (
        ("EXECUTION_FAILED", "venue rejected: 10021 No prices", None, "10021 No prices"),
        s.Stop(s.MISSED, s.BROKER, "10021 No prices"),
    ),
    "paused": (
        ("BLOCKED", controls.BY_THE_OWNER, None, None),
        s.Stop(None, s.PAUSED, controls.BY_THE_OWNER),
    ),
    "off": (("BLOCKED", OFF_WHY, None, None), s.Stop(None, s.PAUSED, OFF_WHY)),
    "the emergency stop": (
        ("BLOCKED", "emergency stop", None, None),
        s.Stop(None, s.PAUSED, "emergency stop"),
    ),
    "its approval taken back": (
        ("REVOKED", "I changed my mind", None, None),
        s.Stop(None, s.PAUSED, "I changed my mind"),
    ),
    "nobody sorted it": (
        ("BLOCKED", "no approval on record", None, None),
        s.Stop(s.MISSED, s.OTHER, "no approval on record"),
    ),
}


@pytest.mark.parametrize("case", list(PROPOSALS))
def test_what_stopped_a_trade_it_proposed(case: str) -> None:
    (status, reason, at_send, answer), expected = PROPOSALS[case]
    assert s.proposal(status, reason, at_send=at_send, answer=answer) == expected


def test_a_stop_for_good_withdraws_an_entry_in_words_it_is_known_by() -> None:
    p = trend_cd.ROBOT_C
    why = trend_cd.breaker(p, SimpleNamespace(pct=D("50.1"), equity=D(4990), best=D(10_000)))  # type: ignore[arg-type]
    assert why is not None
    assert s.proposal("BLOCKED", why) == s.Stop(s.REFUSED, s.FOR_GOOD, why)
    goal = "the daily profit goal of 5.00 is reached (net realized: 5.10)"
    assert s.proposal("BLOCKED", goal) == s.Stop(s.REFUSED, s.GOAL, goal)
    assert {s.FOR_GOOD, s.GOAL} == s.ENDS


def test_every_risk_check_has_its_name() -> None:
    for n in range(1, 21):
        code = f"R{n:02}"
        if code == "R17":  # an exit's own check: never an entry's
            continue
        found = s.proposal("NON_EXECUTABLE", f"{code}: why")
        assert (found.kind, found.why) == (s.REFUSED, "why")
        assert found.what == f"{(CHECKS | MORE_CHECKS)[code]} ({code})"


def _signal(**changes: Any) -> s.Signal:
    return s.Signal(
        **(
            {
                "id": uuid.UUID(int=1),
                "robot": "Robot A",
                "account": "exness-demo-2",
                "at": AT,
                "side": "SELL",
                "stop": s.Stop(s.MISSED, s.REQUOTE, "10004 Requote"),
                "why": "the 4-hour trend DOWN",
                "bid": D("3596.33"),
                "ask": D("3596.47"),
                "session": "Asia (00–07 UTC)",
                "plan": s.Plan(D("3596.03"), D("3609.43"), D("3570.14"), True),
                "ounces": D(3),
                "sent_ms": 863,
                "code": "T-1",
                "after": s.After(s.STOPPED, AT + timedelta(minutes=29), D("3609.43")),
            }
            | changes
        )
    )


def test_the_simulated_result_is_from_the_price_it_was_decided_on() -> None:
    sell = _signal()
    assert sell.entry == D("3596.33")
    assert sell.result_r == (D("3596.33") - D("3609.43")) / D("13.40")
    won = _signal(after=s.After(s.TARGET, AT, D("3570.14")))
    assert won.result_r == (D("3596.33") - D("3570.14")) / D("13.40")
    buy = _signal(
        side="BUY",
        plan=s.Plan(D("3596.77"), D("3583.37"), D("3622.66"), True),
        after=s.After(s.TARGET, AT, D("3622.66")),
    )
    assert buy.entry == D("3596.47")
    assert buy.result_r == (D("3622.66") - D("3596.47")) / D("13.40")
    for nothing in (
        {"after": None},
        {"after": s.After(s.OPEN)},
        {"after": s.After(s.NO_DATA)},
        {"plan": None},
        {"bid": None},
        {"plan": s.Plan(D(1), D(1), D(1), True)},
    ):
        assert _signal(**nothing).result_r is None


def test_a_card_tells_the_signal_line_by_line() -> None:
    assert s.told(_signal()) == [
        (
            "Signal",
            "SELL 3 oz at 3,596.03 or better, stop 3,609.43, target 3,570.14; 40.20 USD to lose at "
            "its stop (1 R). Why: the 4-hour trend DOWN",
        ),
        ("What stopped it", "a requote: the broker asked for a new price: 10004 Requote"),
        ("Market then", "bid 3,596.33, ask 3,596.47 (spread 0.14); Asia (00–07 UTC)"),
        ("News", "the nearest listed news: US GDP and PCE prices, 5 days 12 h before it"),
        ("Its order", "reached the broker 863 ms after its decision; nothing was filled"),
        (
            "What the price did after · SIMULATED",
            "its stop would have come first, at 29 Dec 02:44 UTC: -0.98 R, -39.30 USD",
        ),
    ]


def test_a_card_says_what_it_does_not_know_and_never_makes_it_up() -> None:
    bare = dict(s.told(_signal(plan=None, ounces=None, bid=None, ask=None, session="", after=None)))
    assert bare["Signal"].startswith("SELL; its stop and target were not set. Why: ")
    assert bare["Market then"] == NOT_KNOWN
    assert bare[s.SIMULATED].startswith("not judged: ")

    refused = s.Stop(s.REFUSED, s.NEWS, "news window: US jobs report")
    later = dict(
        s.told(
            _signal(stop=refused, ounces=None, sent_ms=None, plan=s.Plan(D(9), D(8), D(11), False))
        )
    )
    assert "worked out by its rule afterwards" in later["Signal"] and "USD" not in later["Signal"]
    assert later["Its order"] == "none reached the broker"
    assert "USD" not in later[s.SIMULATED] and " R" in later[s.SIMULATED]

    said = {
        how: dict(s.told(_signal(after=s.After(how))))[s.SIMULATED] for how in (s.OPEN, s.NO_DATA)
    }
    assert said[s.OPEN].startswith("not over yet") and said[s.NO_DATA].startswith("not known")
    ended = _signal(after=s.After(s.TIME, AT + s.HOLD, D("3600.00")))
    assert dict(s.told(ended))[s.SIMULATED] == (
        "neither its target nor its stop came within 24 hours: -0.27 R, -11.01 USD at their end"
    )
    at_broker = _signal(sent_ms=None, stop=s.Stop(s.MISSED, s.GONE, "entry EXPIRED unfilled"))
    assert dict(s.told(at_broker))["Its order"] == "reached the broker; nothing was filled"


def test_the_ones_without_a_card_on_one_line_the_most_frequent_first() -> None:
    assert s.counted(Counter()) == "none"
    assert s.counted(Counter({s.PAUSED: 2, s.HELD: 1_200, s.SILENT: 0})) == (
        "1,200 × a trade was already open · 2 × it was paused or off"
    )
