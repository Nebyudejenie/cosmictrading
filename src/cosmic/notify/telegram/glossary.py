"""The words of /explain (T7, the owner's request of 2026-12-25: "simple explanation of a trading
word"): fixed texts in simple English, each with an example on a 100 USD account. No AI, no advice,
nothing about where a price will go; written for this bot, not copied from a book.

``sums``: the example's arithmetic, as data. ``tests/unit/test_telegram_learn.py`` works each one
out again and finds its result in the text, so no example can carry a wrong number."""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Word:
    key: str  # on its button's data: short, lower case
    name: str  # on its button and as its title
    text: str
    example: str
    others: tuple[str, ...] = ()  # what else the owner may type for it
    also: tuple[str, ...] = ()  # two words to read next, by key
    sums: tuple[str, ...] = ()  # "4000.25 - 4000.00 = 0.25"


WORDS: tuple[Word, ...] = (
    Word(
        "spread",
        "Spread (price gap)",
        "Gold always has two prices: a higher one to buy at and a lower one to sell at. The gap "
        "between them is the spread. It is paid on every trade, won or lost.",
        "with 4,000.00 and 4,000.25, a trade of 1 ounce starts 0.25 USD behind.",
        ("price gap", "gap", "bid", "ask", "bid ask"),
        ("slippage", "swap"),
        ("4000.25 - 4000.00 = 0.25",),
    ),
    Word(
        "lot",
        "Lot",
        "A lot is the broker's measure of size. 1 lot of gold is 100 ounces, so 0.01 lot is 1 "
        "ounce, the smallest trade on the robots' demos.",
        "with 0.01 lot, a move of 1 USD in gold's price makes or costs 1 USD: 1 % of 100 USD.",
        ("lots", "lot size", "size", "volume"),
        ("ounce", "risk"),
        ("0.01 * 100 = 1", "1 / 100 * 100 = 1"),
    ),
    Word(
        "ounce",
        "Ounce (oz)",
        "Gold's price is for one ounce, about 31.1 grams. What a trade wins or loses is its "
        "ounces times the move of the price.",
        "2 ounces and a move of 1.50 USD make 3.00 USD, won or lost: 3 % of 100 USD.",
        ("oz", "ounces"),
        ("lot", "risk"),
        ("2 * 1.50 = 3.00", "3 / 100 * 100 = 3"),
    ),
    Word(
        "point",
        "Point",
        "A point is the smallest step of a price. On the robots' Exness gold it is 0.001 USD; "
        "other brokers count differently. So this bot always says distances in USD.",
        "a stop 2,000 points away is 2 USD away: with 1 ounce, 2 USD of a 100 USD account.",
        ("points", "pip", "pips", "tick"),
        ("spread", "stop"),
        ("2000 * 0.001 = 2",),
    ),
    Word(
        "candle",
        "Candle",
        "A candle shows what the price did in a stretch of time: where it opened and closed, its "
        "highest and its lowest price. The robots decide on closed candles only, so nothing they "
        "read can still change.",
        "a 15-minute candle from 3,998 at its lowest to 4,003 at its highest moved 5 USD: on 1 "
        "ounce that is 5 % of 100 USD.",
        ("candles", "bar", "candlestick"),
        ("trend", "momentum"),
        ("4003 - 3998 = 5", "5 / 100 * 100 = 5"),
    ),
    Word(
        "trend",
        "Trend",
        "The way the price has been moving over many candles: up, down or flat. The robots work "
        "it out from two averages of the price. It says what has happened, not what comes next.",
        "a buy in an up trend still loses its 2 of 100 USD when the price turns first.",
        ("up trend", "down trend", "uptrend", "downtrend", "direction"),
        ("candle", "momentum"),
    ),
    Word(
        "momentum",
        "Momentum (RSI)",
        "RSI is a number from 0 to 100 that weighs the latest rises against the latest falls. "
        "Above 50 the rises were stronger, below 50 the falls. Robots A, C and D wait for it to "
        "cross 50 the way of the big trend. It measures the past, not the future.",
        "at 20 the falls were 4 times as strong as the rises; at 50 they were even.",
        ("rsi", "strength"),
        ("trend", "setup"),
        ("(100 - 20) / 20 = 4",),
    ),
    Word(
        "setup",
        "Setup (signal)",
        "The moment when everything a robot's rule asks for is there at once. Most of the time it "
        "is not, and the robot waits: that is normal. A setup is a reason to trade by the rule, "
        "not a promise to win.",
        "with a rule that wins 4 of 10 trades, 6 of 10 setups still lose their 2 of 100 USD.",
        ("signal", "signals", "entry"),
        ("trend", "winrate"),
        ("10 - 4 = 6",),
    ),
    Word(
        "stop",
        "Stop-loss",
        "The price at which a losing trade is closed, set before the trade opens. The broker "
        "holds it, so it works even when this system or your internet is off.",
        "1 ounce bought at 4,000 with its stop at 3,998 loses about 2 USD: 2 % of 100 USD.",
        ("stop loss", "sl", "stoploss"),
        ("target", "slippage"),
        ("(4000 - 3998) * 1 = 2", "2 / 100 * 100 = 2"),
    ),
    Word(
        "target",
        "Take-profit (target)",
        "The price at which a winning trade is closed by itself, set before the trade opens and "
        "held by the broker too.",
        "1 ounce bought at 4,000 with its target at 4,004 wins about 4 USD: twice the 2 USD at "
        "risk with a stop at 3,998.",
        ("take profit", "tp", "takeprofit", "profit target"),
        ("stop", "r"),
        ("(4004 - 4000) * 1 = 4", "4 / 2 = 2"),
    ),
    Word(
        "r",
        "R",
        "R is the money a trade loses at its stop. Said in R, trades of any size can be compared: "
        "+2 R won twice what was at risk, -1 R is one full loss.",
        "with 2 of 100 USD at risk, a win of 4 USD is +2 R and a loss of 1 USD is -0.5 R.",
        ("1r", "r multiple", "risk unit", "1:2", "reward"),
        ("risk", "expectancy"),
        ("4 / 2 = 2", "1 / 2 = 0.5"),
    ),
    Word(
        "risk",
        "Risk per trade",
        "The money one trade loses if its stop is hit, costs included. Kept small, no single "
        "trade matters much, and a bad week can be survived.",
        "at 2 USD a trade, five losses in a row leave 90 of 100 USD; at 10 USD a trade, 50.",
        ("risk per trade", "money at risk"),
        ("streak", "r"),
        ("100 - 5 * 2 = 90", "100 - 5 * 10 = 50"),
    ),
    Word(
        "equity",
        "Equity and balance",
        "The balance is your money with every closed trade counted. The equity adds the result of "
        "the trades still open, as if they were closed now.",
        "a balance of 100 USD and an open trade at -1.50 USD make an equity of 98.50 USD.",
        ("balance", "money"),
        ("drawdown", "margin"),
        ("100 - 1.50 = 98.50",),
    ),
    Word(
        "drawdown",
        "Drawdown",
        "How far the money is below its highest point so far, in % of that best. It is counted "
        "from the best, not from the start.",
        "100 USD grows to 120 and falls to 90: the drawdown is 30 USD, 25 % of the best.",
        ("draw down", "below its best"),
        ("fall", "equity"),
        ("120 - 90 = 30", "30 / 120 * 100 = 25"),
    ),
    Word(
        "fall",
        "Worst fall",
        "The deepest drawdown so far: the hardest moment of the whole run. It shows what had to "
        "be sat through to get the result.",
        "100 USD that goes to 130, to 91 and to 140 ends 40 % up, but its worst fall was 30 %.",
        ("worst fall", "deepest fall", "max drawdown", "maximum drawdown"),
        ("drawdown", "streak"),
        ("(140 - 100) / 100 * 100 = 40", "(130 - 91) / 130 * 100 = 30"),
    ),
    Word(
        "margin",
        "Margin",
        "The money the broker sets aside while a trade is open. It is no cost: it is free again "
        "when the trade closes.",
        "1 ounce at 4,000 with a leverage of 1:200 needs 20 USD, so 80 of 100 USD stay free.",
        ("free margin", "used margin"),
        ("leverage", "equity"),
        ("4000 / 200 = 20", "100 - 20 = 80"),
    ),
    Word(
        "leverage",
        "Leverage",
        "Leverage lets a small margin hold a large trade. It changes the margin, not the result: "
        "what a trade wins or loses comes from its size and the price. The danger is the size it "
        "makes possible.",
        "1 ounce at 4,000 needs 20 USD of margin at 1:200 and 2 USD at 1:2000. A move of 2 USD "
        "makes or costs 2 USD in both.",
        ("1:200", "1:2000", "gearing"),
        ("margin", "risk"),
        ("4000 / 200 = 20", "4000 / 2000 = 2"),
    ),
    Word(
        "swap",
        "Swap",
        "What the broker charges, or pays, for a trade kept open overnight. It is counted for "
        "each night, and on one day of the week for three nights at once, for the weekend.",
        "at -0.30 USD an ounce a night, 1 ounce held for 4 nights costs 1.20 USD of the 100.",
        ("overnight", "swaps", "rollover"),
        ("spread", "lot"),
        ("4 * 0.30 = 1.20",),
    ),
    Word(
        "slippage",
        "Slippage",
        "The difference between the price asked for and the price got. It is largest when the "
        "price moves fast, as at big news.",
        "1 ounce bought at 4,000 with its stop at 3,998, filled at 3,997.50: it loses 2.50 of "
        "100 USD, not 2.00.",
        ("slip", "slipped"),
        ("requote", "news"),
        ("4000 - 3997.50 = 2.50", "4000 - 3998 = 2"),
    ),
    Word(
        "requote",
        "Requote",
        "The broker's answer that the price has already changed: it fills nothing. The robots "
        "never pay more than their own limit to get in, so a signal can be missed this way.",
        "a buy at 4,000.00 while the price is 4,000.60 already: nothing opens, and the 100 USD "
        "stay 100.",
        ("not filled", "rejected", "off quotes"),
        ("slippage", "setup"),
    ),
    Word(
        "news",
        "News window",
        "The minutes around a big economic release, when gold can jump and the spread widens. The "
        "robots open no new trade in it; open trades keep their stop and target.",
        "a spread of 2.00 instead of 0.25 costs 1 ounce 2 USD: the whole risk of a trade on a "
        "100 USD account.",
        ("news window", "release", "cpi", "jobs", "fed"),
        ("spread", "slippage"),
        ("1 * 2.00 = 2",),
    ),
    Word(
        "daylimit",
        "Daily loss limit",
        "The most that may be lost in one day. Once it is reached, no new trade opens until the "
        "next day: for the robots at 03:00 your time.",
        "with 6 USD a day and 2 USD a trade, 3 full losses end the day at 94 of 100 USD.",
        ("daily limit", "day limit", "daily loss", "stopped for today"),
        ("risk", "forgood"),
        ("6 / 2 = 3", "100 - 3 * 2 = 94"),
    ),
    Word(
        "forgood",
        "Stop for good",
        "A robot that has lost too much of its money switches itself off. It does not start again "
        "by itself: only you can start it anew.",
        "with a limit of 50 % below its best of 100 USD, it stops at 50 USD.",
        ("stop for good", "stopped for good", "switched off", "loss limit"),
        ("daylimit", "drawdown"),
        ("100 - 100 * 50 / 100 = 50",),
    ),
    Word(
        "streak",
        "Losing streak",
        "Several losing trades one after the other. It comes by plain chance too: with a rule "
        "that wins 4 of 10 trades, the next five all lose about 8 times in 100. Too many in a row "
        "lock a robot's demo: its card says the number.",
        "5 losses at 2 USD cost 10 of 100 USD; at 10 USD a trade they cost 50.",
        ("losses in a row", "locked", "lock", "loss streak"),
        ("risk", "martingale"),
        ("0.6 * 0.6 * 0.6 * 0.6 * 0.6 * 100 ~ 8", "5 * 2 = 10", "5 * 10 = 50"),
    ),
    Word(
        "martingale",
        "Martingale",
        "Doubling the size after every loss, to win it all back at once. One losing streak then "
        "empties the account. The robots never do it.",
        "from 2 USD, five losses in a row cost 2, 4, 8, 16 and 32: 62 of 100 USD, and the next "
        "trade would need 64.",
        ("doubling", "double", "averaging down"),
        ("streak", "risk"),
        ("2 + 4 + 8 + 16 + 32 = 62", "2 * 32 = 64"),
    ),
    Word(
        "winrate",
        "Win rate",
        "How many trades of a hundred win. Alone it says little: how large the wins and the "
        "losses are matters as much.",
        "on 100 USD, 40 wins of 4 and 60 losses of 2 make +40 USD; 90 wins of 1 and 10 losses of "
        "12 make -30 USD.",
        ("win rate", "wins", "winning trades", "hit rate"),
        ("expectancy", "r"),
        ("40 * 4 - 60 * 2 = 40", "10 * 12 - 90 * 1 = 30"),
    ),
    Word(
        "expectancy",
        "Expectancy",
        "What one trade brings on average: wins, losses and costs together. Only a rule whose "
        "expectancy is above zero can earn over many trades, and it takes many trades to know it.",
        "40 wins of 4 USD and 60 losses of 2 make 40 USD in 100 trades: 0.40 USD a trade, +0.2 R.",
        ("average result", "edge", "expected value"),
        ("winrate", "r"),
        ("40 * 4 - 60 * 2 = 40", "40 / 100 = 0.40", "0.40 / 2 = 0.2"),
    ),
    Word(
        "demo",
        "Demo account",
        "An account at the broker with its prices and virtual money. It is for testing: nothing "
        "won there is real, and nothing lost. Orders are often filled more easily than with real "
        "money.",
        "+10 USD on a demo of 100 USD says how the rule did. It is not money you earned.",
        ("virtual money", "practice", "test account"),
        ("simulated", "slippage"),
    ),
    Word(
        "simulated",
        "SIMULATED",
        "Worked out by this system itself, with no order at a broker. It is always labelled, so "
        "it is never mixed up with a broker's result.",
        "the Cent book works out what 100 USD would have made of the robots' demo trades. No "
        "broker holds that money.",
        ("simulation", "simulate", "cent book"),
        ("demo", "delayed"),
    ),
    Word(
        "delayed",
        "DELAYED",
        "A price here is never called live: it was read a moment ago, and the time beside it says "
        "when. The robots read their own, newer price when they trade.",
        "in a fast minute the price now may be 0.50 USD away from the one shown: with 1 ounce, "
        "0.50 of 100 USD.",
        ("live", "live price", "price time"),
        ("simulated", "spread"),
        ("1 * 0.50 = 0.50",),
    ),
)
BY_KEY = {w.key: w for w in WORDS}
_PUNCTUATION = re.compile(r"[^\w:\s]+")


def _plain(said: str) -> str:
    """As it is looked up: lower case, one space between words, no punctuation ("Stop-Loss?")."""
    return " ".join(_PUNCTUATION.sub(" ", said.lower()).split())


def _spellings() -> dict[str, Word]:
    out: dict[str, Word] = {}
    for w in WORDS:
        for said in (w.key, w.name, w.name.split(" (")[0], *w.others):
            out.setdefault(_plain(said), w)
    return out


SPELLINGS = _spellings()


def find(said: str) -> Word | None:
    """The word meant, by any of its spellings; None for one not explained here."""
    return SPELLINGS.get(_plain(said))


def near(said: str, n: int = 4) -> list[Word]:
    """Words written almost like it, the nearest first."""
    out: list[Word] = []
    for spelling in difflib.get_close_matches(_plain(said), SPELLINGS, n=2 * n, cutoff=0.6):
        w = SPELLINGS[spelling]
        if w not in out:
            out.append(w)
    return out[:n]
