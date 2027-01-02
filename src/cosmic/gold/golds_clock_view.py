"""What Gold's Clock does next, in the owner's words (GC-3, ADR-065): for its card, its Telegram
card and the reports. Read only, and never asked by its step: nothing here decides a trade.

Every figure is made with the step's own functions (``golds_clock``, ``trend_cd.size``), so what the
owner reads is what the step would do at these prices. ``NO_EVIDENCE`` goes with the robot wherever
it is shown (the owner's request of 2027-01-01: "labelled experiment")."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncConnection

from cosmic.core.clock import ADDIS
from cosmic.core.errors import ConflictError
from cosmic.gold import golds_clock as rule
from cosmic.gold import golds_clock_step as step
from cosmic.gold import hfm_demo, hfm_selftest, trend_cd, trend_test
from cosmic.gold.home import of as home_of
from cosmic.market import data as md
from cosmic.market import gold_holidays, hfm_candles
from cosmic.trading import mandates
from cosmic.trading.accounts import Account
from cosmic.trading.policy import active_policy

P = trend_cd.ROBOT_B_CLOCK
NO_EVIDENCE = rule.NO_EVIDENCE
WRITTEN = timedelta(minutes=3)  # the row of a day without a trade is written within the next one
# The lab's result in plain words: +0.0106 R a trade is about one cent for each dollar at risk.
IN_THE_LAB = (
    "In the lab's test on past prices (2004 to 2026, 5,767 trades) it won about 1 cent for each "
    "dollar it risked and was no better than buying at a random hour"
)


def hour(at: datetime) -> str:
    """ "19:00" on the owner's clock."""
    return f"{at.astimezone(ADDIS):%H:%M}"


def times(now: datetime) -> tuple[str, str]:
    """When it buys and when it closes on the owner's clock, for its next trade: an hour earlier
    while New York has summer time."""
    buys = rule.next_buy(now)
    return hour(buys), hour(rule.close_time(buys))


def rule_words(now: datetime) -> str:
    """The rule, as the plan the owner said yes to has it."""
    buys, closes = times(now)
    return (
        f"Gold's Clock: one BUY a day at {buys} your time (11:00 New York), closed at {closes} the "
        "next day gold trades (02:00 New York); Friday's trade stays open until Monday. Its "
        "stop-loss is one average day of gold below the price, its target twice as far: both go "
        "with the order and are held by Exness"
    )


def label() -> str:
    """The rule's name with its label, for a line of its own."""
    return f"{rule.NAME}, {NO_EVIDENCE}"


def label_of(key: str) -> str:
    """The label a rule carries wherever its trades are shown; "" for a rule without one."""
    return label() if key == mandates.GOLD_CLOCK else ""


def tag_of(key: str) -> str:
    """The same label for the tag beside a heading; "" for a rule without one."""
    return NO_EVIDENCE if key == mandates.GOLD_CLOCK else ""


def which(key: str) -> str:
    """Which of Robot B's two rules a trade is of, where both can stand side by side; "" for the
    other robots, which have one."""
    if key == mandates.GOLD_M1:
        return "its old 1-minute rule" if key in mandates.ENDED_RULES else "its 1-minute rule"
    return label_of(key)


def next_words(now: datetime) -> str:
    """ "Mon 04 Jan 19:00 your time (16:00 UTC)"."""
    return step.your_time(rule.next_buy(now))


async def closes(conn: AsyncConnection, entry: uuid.UUID) -> datetime | None:
    """When its open trade's time is out."""
    bought = await trend_test._opened_at(conn, entry)
    return None if bought is None else rule.close_time(bought)


def missed(since: datetime, last: datetime | None, now: datetime) -> date | None:
    """The newest day on which its one decision was due and never written (``last``: when it wrote
    its newest), or None. ``since``: its START; the day of a START after 11:00 is not its own."""
    day = rule.trading_date(now)
    while not gold_holidays.trades_on(day) or rule.buy_time(day) + WRITTEN > now:
        day -= rule.DAY
    due = rule.buy_time(day)
    return None if due < since or (last is not None and last >= due) else day


def waits_words(now: datetime) -> str:
    """What it waits for while it runs and holds nothing."""
    return f"waiting for its next BUY: {next_words(now)}, one trade a day"


@dataclass(frozen=True)
class Outlook:
    """Its next BUY at the prices now. ``why``: why there would be none, or why it is not known."""

    buys: datetime
    closes: datetime  # its time out, if it buys then
    distance: Decimal | None = None  # one average day now: its stop's distance, USD an ounce
    ounces: Decimal | None = None
    loses: Decimal | None = None  # at its stop, costs included
    why: str | None = None

    @property
    def at(self) -> str:
        """Its hour on the owner's clock, "19:00"."""
        return hour(self.buys)

    @property
    def on(self) -> str:
        """Its day there, "Mon 04 Jan"."""
        return f"{self.buys.astimezone(ADDIS):%a %d %b}"

    @property
    def size(self) -> str | None:
        """ "2 ounces"."""
        if self.ounces is None:
            return None
        return f"{self.ounces.normalize():f} {hfm_demo._ounces(self.ounces)}"


async def outlook(
    conn: AsyncConnection, account: Account, st: trend_cd.Standing | None, now: datetime
) -> Outlook:
    """Its next BUY at the last stored price, whatever the market does now. ``st``: its standing,
    or None without a run (then no size: START's own words say what its balance allows)."""
    buys = rule.next_buy(now)
    closes = rule.close_time(buys)
    average = rule.average_day(await hfm_candles.candles(conn, "1h", rule.HOURS), now)
    if isinstance(average, str):
        return Outlook(buys, closes, why=average)
    out = Outlook(buys, closes, average.distance)
    if st is None:
        return out
    home = home_of(account)
    inst = await md.instrument_by_key(conn, home.gold)
    quote = await md.latest_quote(conn, inst.id, now)
    report = await hfm_selftest._report(conn, account.id)
    volume = trend_test.ounce_step(report, home.symbol)
    smallest = trend_test.ounce_step(report, home.symbol, "volume_min")
    if quote.bid is None or quote.ask is None:
        return Outlook(buys, closes, average.distance, why="no price of its gold is stored yet")
    if inst.tick_size is None or volume is None or smallest is None:
        return Outlook(buys, closes, average.distance, why=f"{P.terminal} has not reported yet")
    try:
        _, policy = await active_policy(conn)
    except ConflictError:
        return Outlook(buys, closes, average.distance, why="the risk policy cannot be read now")
    found = rule.levels(average.distance, quote.bid, quote.ask, inst.tick_size, trend_test.SLIPPAGE)
    if isinstance(found, str):
        return Outlook(buys, closes, average.distance, why=found)
    fee = 2 * found.limit * policy.fee_bps_for(inst.venue_key) / 10_000
    sized = trend_cd.size(
        P,
        max_loss=P.loss_cap,
        base=st.balance,
        limit=found.limit,
        per_unit=found.per_ounce + fee,
        step=volume,
        minimum=smallest,
        money_cap=st.balance,
    )
    if isinstance(sized, str):
        return Outlook(buys, closes, average.distance, why=sized.removeprefix("WAIT — "))
    return Outlook(buys, closes, average.distance, sized.ounces, sized.risk)
