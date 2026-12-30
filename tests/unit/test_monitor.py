"""TM-1, the Trade Monitor part 1 (the owner's plan of 2026-12-13): an open trade's figures, the
measured chance, why it is as big as it is, its drawing and its messages. Every number here is
worked out by hand."""

from __future__ import annotations

import itertools
import re
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from functools import partial
from typing import Any

import pytest

from cosmic.gold import odds, sim
from cosmic.notify.categories import TRADES
from cosmic.notify.categories import of as category_of
from cosmic.notify.telegram.screens.common import clock
from cosmic.reporting import monitor, size, trade_watch
from cosmic.reporting.autopsy import HOLES, utc
from cosmic.reporting.monitor import Watched
from cosmic.reporting.robot_panel import OpenTrade
from cosmic.trading import mandates, news
from cosmic.web.charts import Mark, track
from cosmic.web.routes.monitor import drawn

NOW = datetime(2026, 12, 30, 12, 30, tzinfo=UTC)
HELD = ("its stop and target with Exness (protection check OK)", False)
PROBE = {
    "p_win": "0.324",
    "regime": "calm",
    "expected_r": "0.059",
    "adaptive_risk": {
        "mode": "ENFORCE",
        "branch": "PROBE",
        "reason": "unproven: edge LCB -0.494 R (n=10, mean +0.256 R), fewer than the 100 trades "
        "it needs; probe size 0.50 % → risk 0.50 %",
        "quantity": "4",
        "target_pct": "0.5000",
    },
}


def trade(
    side: str = "BUY",
    ounces: str = "4",
    bid: str | None = "4108.50",
    *,
    rule: str = mandates.GOLD_TREND_BUY,
    robot: str = "Robot A",
    risk: str = "10",
    **changed: Any,
) -> Watched:
    """An open trade: entry 4,100.00, its stop ``risk`` USD away and its target twice as far; the
    price gap 0.16 USD; open for 5 hours."""
    sign, entry = (1 if side == "BUY" else -1), D(4100)
    stop, target = entry - sign * D(risk), entry + sign * 2 * D(risk)
    price = None if bid is None else sim.Price(D(bid), D(bid) + D("0.16"), NOW, D(2000))
    out = None if price is None else price.bid if side == "BUY" else price.ask
    floating = None if out is None else (out - entry) * sign * D(ounces)
    w = Watched(
        robot=robot,
        rule=rule,
        broker="Exness",
        entry_id=uuid.UUID(int=7),
        code="T-1",
        now=NOW,
        trade=OpenTrade(side, D(ounces), entry, stop, target, floating, D(risk) * D(ounces)),
        opened=NOW - timedelta(hours=5),
        plan={"stop_loss": {"stop_price": str(stop)}, "take_profit_price": str(target)},
        price=price,
        signal=NOW - timedelta(hours=5),
        spread_then=D("0.15"),
        low=D(4094),
        high=D(4112),
        why="the 4-hour trend is up",
        details=PROBE,
        risk_pct=D("0.41"),
        guard=HELD,
        below=D("1.8"),
    )
    return replace(w, **changed)


def test_a_trades_figures_by_hand() -> None:
    buy = trade()  # a BUY closes at the bid, 8.50 above its entry; 1 R is 10.00 an ounce
    assert (buy.one_r, buy.now_r, buy.pips) == (D(10), D("0.85"), D(850))
    assert (buy.to_stop, buy.to_target) == (D("18.50"), D("11.50"))
    assert (buy.best, buy.worst) == (D(12), D(-6))
    assert monitor.result(buy) == "+34.00 USD, +0.85 R, +850 pips"

    sell = trade("SELL", "3", "4107.84", low=D(4098), high=D("4108.50"))  # closes at the ask
    assert sell.out == D(4108)
    assert (sell.now_r, sell.pips) == (D("-0.8"), D(-800))
    assert (sell.to_stop, sell.to_target) == (D(2), D(28))
    assert (sell.best, sell.worst) == (D(2), D("-8.50"))
    assert monitor.result(sell) == "-24.00 USD, -0.80 R, -800 pips"

    # the price now counts in the best and worst even before it is stored, and neither has a
    # sign it cannot have
    fresh = trade(low=None, high=None)
    assert (fresh.best, fresh.worst) == (D("8.50"), D(0))
    assert monitor.so_far(fresh) == "best +34.00 USD, +0.85 R; worst 0.00 USD, 0.00 R"
    past = trade(bid="4125.00")
    assert past.to_target == D("-5.00") and past.best == D(25)

    silent = trade(bid=None)
    assert silent.now_r is None and silent.pips is None and silent.to_stop is None
    assert monitor.result(silent) == "not known now: no fresh price"
    assert (silent.best, silent.worst) == (D(12), D(-6))  # what it has been through stays known


def test_the_card_says_it_in_words() -> None:
    assert monitor.told(trade(), utc) == [
        ("Entry and price now", "4,100.00, now 4,108.50"),
        ("Its stop", "4,090.00: 18.50 USD of price away; if hit, -40.00 USD, -1.00 R"),
        ("Its target", "4,120.00: 11.50 USD of price away; if hit, +80.00 USD, +2.00 R"),
        ("At the broker", "its stop and target with Exness (protection check OK)"),
        ("So far", "best +48.00 USD, +1.20 R; worst -24.00 USD, -0.60 R"),
        (
            "Chance now",
            "target first 60 %, stop first 30 %, closed by the 24-hour limit 10 % (what became "
            "of 671 past trades of its rule that stood here)",
        ),
        ("Price gap (spread) now", "0.16 USD (0.15 when it decided)"),
        (
            "Open since",
            "30 Dec 07:30 UTC, 5 h 00 min; its robot closes it at 31 Dec 07:30 UTC at the latest",
        ),
        ("Why it opened", "the 4-hour trend is up"),
        (
            "Its size",
            "0.04 lot (4 oz); 40.00 USD to lose at its stop (1 R, 0.41 % of its money as planned)",
        ),
        (
            "Why this size",
            "its edge is not proven yet (10 results: +0.26 R each on average, at worst -0.49 R; "
            "it needs 100), so it risks at most its small test share, 0.5 % of its money",
        ),
        (
            "Chance when it opened",
            "32.4 % by its rule's record in calm markets like that one, +0.06 R a trade on average",
        ),
        (
            "Volatility when it opened",
            "its stop stood 10.00 USD of price from its entry, about twice the usual 15-minute "
            "move then: the wider the stop, the fewer the ounces",
        ),
        (
            "Its demo's money",
            "1.8 % below its best since START; each trade's size is taken from the money it has "
            "then",
        ),
    ]
    # a Friday's trade: its 24 hours end on the weekend
    friday = datetime(2027, 1, 8, 10, 0, tzinfo=UTC)
    weekend = trade(opened=friday, now=friday + timedelta(hours=2))
    assert dict(monitor.told(weekend, utc))["Open since"] == (
        "08 Jan 10:00 UTC, 2 h 00 min; its 24 hours end while gold is closed, so its robot closes "
        "it when gold opens again, about 10 Jan 23:00 UTC"
    )
    # one of New Year's Eve: the holiday, then the weekend (SH-1)
    eve = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)
    holiday = trade(opened=eve, now=eve + timedelta(hours=2))
    assert dict(monitor.told(holiday, utc))["Open since"].endswith("about 03 Jan 23:00 UTC")
    # what is not known says so, never a figure
    unknown = dict(
        monitor.told(
            trade(
                bid=None,
                details={},
                risk_pct=None,
                below=None,
                spread_then=None,
                holes=True,
                guard=("its stop and target not confirmed: terminal 2 has never reported", True),
            ),
            utc,
        )
    )
    assert unknown["Entry and price now"] == "4,100.00, no fresh price now"
    assert unknown["Its stop"] == "4,090.00; if hit, -40.00 USD, -1.00 R"
    assert unknown["At the broker"].startswith("WARNING: its stop and target not confirmed")
    assert unknown["So far"].endswith(HOLES)
    assert unknown["Chance now"].startswith("not calibrated: ")
    assert unknown["Price gap (spread) now"] == "not known now"
    assert unknown["Its size"] == "0.04 lot (4 oz); 40.00 USD to lose at its stop (1 R)"
    assert unknown["Why this size"] == "its robot recorded no reason"
    assert unknown["Chance when it opened"] == "none on record"
    assert unknown["Its demo's money"] == "not known now"


@pytest.mark.parametrize(
    ("changed", "why"),
    [
        ({"rule": mandates.GOLD_M1}, "its rule has a record for a new trade only"),
        ({"plan": {}}, "its stop is not the one its rule set"),
        ({"plan": {"stop_loss": {"stop_price": "4091"}}}, "its stop is not the one its rule set"),
        ({"guard": ("its stop not confirmed", True)}, "Exness does not confirm its stop"),
        ({"price": None}, "there is no fresh price"),
        ({"price": sim.Price(D(4090), D(4091), NOW, D(1))}, "the price is at its stop"),
        ({"price": sim.Price(D(4120), D(4121), NOW, D(1))}, "the price is at its target"),
        ({"opened": NOW - timedelta(hours=24)}, "its 24 hours are over"),
    ],
)
def test_never_a_guess_where_nothing_was_measured(changed: dict[str, Any], why: str) -> None:
    found = replace(trade(), **changed).chance
    assert isinstance(found, str) and found.startswith(why)
    assert monitor.chance(replace(trade(), **changed)) == f"not calibrated: {found}"


def test_the_measured_table() -> None:
    assert len(odds.TABLE) == 12 and {len(row) for row in odds.TABLE} == {4}
    assert {mandates.GOLD_TREND_BUY, mandates.GOLD_TREND_C, mandates.GOLD_TREND_D} == odds.RULES
    for row in odds.TABLE:
        for target, stop, trades in row:
            assert target >= 0 and stop >= 0 and target + stop <= 100
            assert 50 <= trades <= odds.TRADES  # never a place with fewer
    for hours in range(4):  # the nearer the target, the likelier it (a point or four of noise)
        column = [row[hours] for row in odds.TABLE]
        for below, above in itertools.pairwise(column):
            assert above[0] >= below[0] - 4 and above[1] <= below[1] + 1

    hour = timedelta(hours=1)
    # each edge belongs to the place it opens
    assert odds.read(D(-1), 0 * hour) == odds.Odds(7, 90, 334)
    assert odds.read(D("-0.7501"), 5 * hour) == odds.Odds(7, 90, 334)
    assert odds.read(D("-0.75"), 6 * hour) == odds.Odds(12, 79, 203)
    assert odds.read(D(0), 12 * hour) == odds.Odds(40, 40, 175)
    assert odds.read(D("1.9999"), 24 * hour - timedelta(seconds=1)) == odds.Odds(69, 5, 56)
    found = odds.read(D(0), 0 * hour)
    assert found is not None and found.time == 100 - 35 - 52
    for r, long in ((D("-1.01"), hour), (D(2), hour), (D(0), 24 * hour), (D(0), -hour)):
        assert odds.read(r, long) is None

    # filled a little better than decided, a trade can stand past 2 R with its target still ahead
    ahead = trade(bid="4120.10")
    ahead = replace(ahead, trade=replace(ahead.trade, take_profit=D("4120.30")))
    assert ahead.chance == odds.Odds(85, 11, 231)


def test_why_this_size() -> None:
    small = {
        "probability": "0.2684",
        "expected": "-0.39",
        "adaptive_risk": {
            "mode": "ENFORCE",
            "branch": "MIN_LOT",
            "reason": "unproven: edge LCB -0.192 R (n=1130, mean -0.126 R); at this trade's 1.95 "
            "to 1 after costs, -0.205 R; probe size 0.50 %; below the smallest trade, which risks "
            "3.13 % (a demo allows it up to 5.00 %)",
            "quantity": "1",
            "target_pct": "0.5000",
        },
    }
    assert size.why(small, D(1)) == (
        "its edge is not proven (1,130 results: -0.13 R each on average, at worst -0.19 R), and "
        "its small test share, 0.5 % of its money, is less than the broker's smallest trade: it "
        "took that one"
    )
    assert size.chance(small) == "26.8 % by its model, -0.39 USD a trade on average"
    share = {
        "p_win": "0.347",
        "regime": "normal",
        "share_size": {"balance": "10000", "risk_pct": "2", "budget": "200", "risk": "187.32"},
    }
    assert size.why(share, D(14)) == (
        "a fixed 2 % of its balance (10,000.00 USD then), costs counted, in whole ounces rounded "
        "down"
    )
    assert size.chance(share) == "34.7 % by its rule's record in normal markets like that one"

    proven = {"adaptive_risk": PROBE["adaptive_risk"] | {"branch": "CEILING", "target_pct": "5"}}  # type: ignore[operator]
    proven["adaptive_risk"]["reason"] = "edge LCB +0.120 R (n=140, mean +0.300 R): capped"
    assert size.why(proven, D(3)) == (
        "its edge is proven (140 results: +0.30 R each on average, at worst +0.12 R): a quarter "
        "of what that edge allows, 5 % of its money, the most it may, cut to 3 oz by its limits"
    )
    # sized another way (a shadow beside it, before S137, a hand-made record): no reason is made up
    shadow = {"adaptive_risk": PROBE["adaptive_risk"] | {"mode": "SHADOW"}}  # type: ignore[operator]
    odd = {"adaptive_risk": PROBE["adaptive_risk"] | {"branch": "NEW"}}  # type: ignore[operator]
    for details in ({}, shadow, odd, {"adaptive_risk": None}, {"share_size": {}}):
        assert size.why(details, D(4)) is None
    assert size.chance({}) is None and size.chance({"p_win": "none"}) is None

    assert size.line(PROBE, D(4), True, D(-10)) == (
        "0.04 lot (4 oz): its edge is not proven yet (10 results: +0.26 R each on average, at "
        "worst -0.49 R; it needs 100), so it risks at most its small test share, 0.5 % of its "
        "money. Its chance of the target then: 32.4 % by its rule's record in calm markets like "
        "that one, +0.06 R a trade on average. Volatility: its stop stood 10.00 USD of price from "
        "its entry, about twice the usual 15-minute move then: the wider the stop, the fewer the "
        "ounces"
    )
    assert size.line(small, D(1), False, None).endswith(
        "Volatility: its stop always stands about as far away; how lively the market was is in "
        "its model's chance"
    )
    assert size.line({}, D(1), True, None) == (
        "0.01 lot (1 oz); its robot recorded no reason for it"
    )


def test_each_message_is_for_its_signal_and_says_what_holds() -> None:
    own = partial(clock, now=NOW)
    a = trade(bid="4110.50")
    c = trade(ounces="19", bid="4110.50", rule=mandates.GOLD_TREND_C, robot="Robot C")
    d = trade(ounces="96", bid="4110.50", rule=mandates.GOLD_TREND_D, robot="Robot D")
    ((key, text),) = trade_watch.due([a, c, d], NOW, own)
    assert key == "trade-watch:gained:2026-12-30T07:30:BUY"
    assert text.split("\n") == [
        "📈 Robots A, C and D: BUY of gold, +1 R reached",
        "Robot A, 4 oz: best so far +48.00 USD, +1.20 R; now +42.00 USD, +1.05 R",
        "Robot C, 19 oz: best so far +228.00 USD, +1.20 R; now +199.50 USD, +1.05 R",
        "Robot D, 96 oz: best so far +1,152.00 USD, +1.20 R; now +1,008.00 USD, +1.05 R",
        "1 R is what a trade risks: at its best it was that much ahead.",
        "Chance now: target first 67 %, stop first 23 %, closed by the 24-hour limit 10 % (what "
        "became of 461 past trades of its rule that stood here).",
        "Exness holds their stops and targets; nothing was changed.",
        "Demo accounts, virtual money. /trades shows them now.",
    ]
    # the same key a minute later, whoever of them is left: the outbox tells it once
    assert trade_watch.due([replace(c, now=NOW + timedelta(minutes=1))], NOW, own)[0][0] == key

    # just before a line, nothing; from it on, a message
    assert not trade_watch.due([trade(high=D("4109.99"))], NOW, own)
    assert trade_watch.due([trade(high=D(4110))], NOW, own)
    calm = {"low": D(4099), "high": D(4101)}
    assert not trade_watch.due([trade(bid="4092.51", **calm)], NOW, own)
    ((key, text),) = trade_watch.due([trade(bid="4092.50", **calm)], NOW, own)
    assert key == "trade-watch:near-stop:2026-12-30T07:30:BUY"
    assert text.split("\n")[:3] == [
        "📉 Robot A: BUY of gold, near its stop",
        "Robot A, 4 oz: now -30.00 USD, -0.75 R; its stop is 2.50 USD of price away",
        "At least three quarters of the way to the stop is gone. The stop is there to end the "
        "loss.",
    ]

    # Robot B's trade is told by itself and has no measured chance; a stop its broker does not
    # confirm is never said to be held
    b = trade("SELL", "1", "4107.84", rule=mandates.GOLD_M1, robot="Robot B", signal=None, **calm)
    b = replace(b, guard=("its stop and target not confirmed: terminal 1 is silent", True))
    ((key, text),) = trade_watch.due([b], NOW, own)
    assert key == f"trade-watch:near-stop:{b.entry_id}"
    assert "Chance now" not in text and "Exness holds" not in text
    assert "⚠️ Robot B: its stop and target not confirmed: terminal 1 is silent" in text
    assert not trade_watch.due([trade(bid=None, **calm)], NOW, own)  # no price: nothing is near

    assert category_of(trade_watch.KIND, {"text": text}) == TRADES  # the owner's switch holds it


def test_a_news_window_is_told_once_with_every_trade_open_at_its_start() -> None:
    r = news.next_window(NOW)
    assert r is not None and r.start.date() == datetime(2027, 1, 8, tzinfo=UTC).date()
    calm = {"low": D(4099), "high": D(4101), "bid": "4104.00"}
    at = r.start + timedelta(seconds=30)
    a = trade(**calm, now=at, opened=r.start - timedelta(hours=1))
    late = trade(**calm, robot="Robot B", rule=mandates.GOLD_M1, now=at, opened=r.start)
    own = partial(clock, now=at)
    ((key, text),) = trade_watch.due([a, late], at, own)
    assert key == f"trade-watch:news:{r.start:%Y-%m-%dT%H:%M}"
    assert text.split("\n")[:3] == [
        "📰 A news window has started: the US jobs report, 16:15 to 16:45 your time",
        "Open now:",
        "Robot A's BUY 4 oz: +16.00 USD, +0.40 R",
    ]
    assert "Robot B" not in text
    assert not trade_watch.due([a], r.start - timedelta(seconds=1), own)
    assert not trade_watch.due([a], r.end, own)
    assert monitor.news_line(at, own) == (
        "News window now: the US jobs report, until 16:45. No new trade opens; an open one keeps "
        "its stop and its target."
    )
    assert monitor.news_line(NOW, utc) == (
        "Next news window: the US jobs report, from 08 Jan 13:15 UTC, for 30 minutes."
    )
    assert "next year's dates are needed" in monitor.news_line(news.KNOWN_UNTIL, utc)


def test_the_drawing() -> None:
    svg = drawn(trade())
    assert svg is not None
    assert re.findall(r"<text[^>]*>([^<]+)</text>", svg) == [
        "Stop",
        "4,090.00",
        "Entry",
        "4,100.00",
        "+1 R",
        "4,110.00",
        "Target",
        "4,120.00",
        "+0.85 R now",
    ]
    assert "So far between -0.60 R and +1.20 R" in svg
    assert 'aria-label="Robot A&#39;s BUY 4 oz between its stop and its target: now +0.85 R"' in svg
    # from the stop (x = 44) to the target (x = 416), 124 for each R
    assert re.search(r'<circle class="end-dot" cx="([\d.]+)"', svg)[1] == "273.4"  # type: ignore[index]
    assert re.search(r'class="been" x1="([\d.]+)" y1="46" x2="([\d.]+)"', svg)
    down = drawn(trade("SELL", bid="4097.84"))  # the same way round: the stop on the left
    assert down is not None and "+0.20 R now" in down and "4,110.00</text>" in down

    # a result past an end is drawn at that end, and its own words say how far it went
    far = track([Mark(-1, "Stop", "1"), Mark(0, "Entry", "2"), Mark(2, "Target", "3")], now=9)
    assert 'cx="416.0"' in far and "+9.00 R now" in far
    assert "<b>" not in track([Mark(-1, "<b>", "1"), Mark(1, "x", "2")], now=None, label="<b>")
    # nothing to draw it between: no drawing, the words stay
    for broken in ({"plan": {}}, {"plan": {"stop_loss": {"stop_price": "4105"}}}):
        assert drawn(replace(trade(), **broken)) is None
    bare = trade()
    for level in ("stop", "take_profit", "entry"):
        assert drawn(replace(bare, trade=replace(bare.trade, **{level: None}))) is None
    assert drawn(replace(bare, trade=replace(bare.trade, stop=D(4101)))) is None  # moved past it
