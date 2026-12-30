# ADR-063: Trade autopsy: one card and one cause for every closed trade of the robots

- **Status:** Proposed. Written 2026-12-30 (TA-1). The owner's request of 2026-12-25, and their answers of 2026-12-25 and 2026-12-28.
- **Context:** the owner wants to know why each trade won or lost, from facts only. A read-only check of the code (2026-12-28) showed that every fact is already stored: the decision, the checks' runs, the orders with their times, the fills, the broker's prices, the alarms. No report put them together, and only Robot B's trades had their best and worst moments.

## Decision

1. **One card for every closed trade of Robots A, B, C and D** (`/gold/autopsy`, under My Gold Auto-Trader and More): the decision, the market at entry, the nearest listed news, the execution, how far it went each way, how it ended, the result. Every test is shown with what was found and the limit it was judged by.
2. **No AI, and nothing changes by itself.** A card is arithmetic over stored facts (`reporting/autopsy`). It changes no rule, size or order, and is never called from a robot's step.
3. **One main label**, the first in this order whose test is broken; with none, NORMAL WIN or NORMAL LOSS. The other causes found stand on the same card and are never counted in a summary.

| Order | Label | Its tests (the owner's starting values) |
|---|---|---|
| 1 | OWNER ACTION | the owner closed it, or a part of it, by hand in MT5 or from the portal; or its stop or target filled more than 0.10 R better than decided, which means it was moved by hand |
| 2 | RULE NOT FOLLOWED | its side, size, stop or target was not as the robot decided |
| 3 | RISK | it lost more than 1.2 R; or its planned loss, or its robot's day, was beyond that robot's limit |
| 4 | EXECUTION | its order left more than 1,000 ms after the decision; or was requoted; or filled more than 0.10 R worse |
| 5 | DATA | its price was older than 5 s; or the gap to the second price was outside R10's limit; or its terminal's prices stopped while it was open |
| 6 | NEWS SHOCK | a listed US release came within 15 minutes before its entry, or while it was open |
| 7 | LUCKY WIN | it won after its worst point had reached −0.8 R |

4. **OWNER ACTION is asked first.** Such a trade counts in the money and never in the robot's own statistics (ADR-055). RULE NOT FOLLOWED is a robot's fault only.
5. **1 R is the planned loss:** the loss at the stop that the checks approved before the order left. The R in Telegram's messages is of what filled, so the two can differ a little (`/lasttrade` shows the card's: addendum TA-3). Each card says so.
6. **What is not on record is not judged,** and the card says "not judged". Examples: the news before the calendar's first day (4 Dec 2026), a robot's own day before it existed (15 Dec 2026).

## How the facts are read

- **A robot** is its rule on its own demo's adapter: both must match, so Robot C's trades are never Robot A's. The self-tests are left out.
- **The result** is of the trade's own fills (ADR-054), never of a review written before that.
- **Best and worst point:** the broker's 1-minute candles and 15-second quotes while it was open, and its own exit prices. A part closed earlier counts as closed. When more than a tenth of the minutes gold was open have no candle, the card says that prices are missing; the daily break and the weekend are no missing prices.
- **Prices stopped:** only the alarms of the robot's own terminal. When another terminal is off, the market data comes from the next.
- **A planned loss beyond the limit** is a broken limit. A stop that fills a little past it is slippage (EXECUTION), until the loss is beyond 1.2 R (RISK).

## Consequences

- No migration, no new right (the reader's own `READ_ACCOUNT`), no change to trading.
- `gold/learning` and the robots' records are unchanged.
- **Next:** TA-2, cards for refused and missed signals; TA-3, the weekly summary by cause and robot, and the bot's `/lasttrade` (the addenda below).
- **Limits of it:** the calendar holds only four kinds of US news, so another shock is invisible to it. The size of a requote is not known: the bridge reports only that it happened.

## Addendum TA-2 (2026-12-30): the signals that became no trade

The owner's answers of 2026-12-28 to the plan of that day.

1. **A card for every signal of a robot that was refused or missed** (`/gold/autopsy/signals`): what it wanted, what stopped it, the market then, the nearest listed news, whether its order reached the broker, and what the price did after it.
2. **REFUSED:** a risk check, the news guard, the daily limit, the limit of loss on one trade, or a stop for good said no. Of the signals that meet a stop for good, only the first has a card.
3. **MISSED:** its rule said trade and nothing was filled, for another reason: too slow or too late, a requote or another refusal of the broker, the price past its limit, its bridge or terminal silent, or a price step, a volume or a balance not known.
4. **Only counted, on one line a week:** the robot was paused or off; a trade was already open or on its way; its rule's own filters said no; it had stopped for good before; and the candles it wrote no decision on.
5. **What stopped it is the last line its robot wrote,** or its proposal's and its order's own record. A reason that nobody sorted is MISSED with its own words. A test reads every such line from the robots' code, so a new one must be sorted before it can be merged.
6. **What the price did after is SIMULATED,** one method for all four robots: from the price it was decided on, by the broker's stored 1-minute candles, which came first within 24 hours, its target or its stop. Both in one candle count as the stop. A SELL closes at the ask, so with the spread of its decision. Before swap and commission. Where candles are missing before that, the card says "not known".
7. **Its stop and target** are its proposal's. Of one stopped before that they are worked out by its rule's own arithmetic, and the card says so.
8. **Robot B's side** is its forecast's on that candle when it was stopped before it read its rule (paused, stopped for the day).

It reads only. No migration, no new right, no AI, no change to trading. Such results do not add up to what a robot would have made: signals close together often end the same way, and a real order could have filled worse or not at all. The page says both.

## Addendum TA-3 (2026-12-30): each robot's week by cause, and the whole card in Telegram

The plan sent to the owner on 2026-12-25.

1. **The week by cause** (`/gold/autopsy/week`): for each robot its closed trades by their cards' main label, with how many, their result after costs and in R; under them all its trades, and the robot's own won, lost and R. Then its refused and missed signals by what stopped them, and the ones that are only counted. Any earlier week by its date.
2. **Each trade counts once, by its main label,** so the labels add up to the trades and to the money. The other causes on a card are never counted, as the owner decided.
3. **OWNER ACTION** is a row of its own: its money is in the total, and it is never in the robot's won, lost and R.
4. **A trade belongs to the week in which its last part closed,** Monday 00:00 UTC to the next Monday, as in the bot's `/week` and the morning report.
5. **What the price did after a refused or missed signal is not added up:** it is SIMULATED, and signals close together often end the same way. The page says so.
6. **The bot:** `/week` has two short lines more for each robot (its labels; its missed and refused signals by the commonest reasons). `/lasttrade` shows the trade's whole card under the short answer, in the owner's time: the label and what it means, each broken test, what happened line by line, and every test with its limit. With a card, the R of that answer is the card's (planned loss). If the causes or the card cannot be read, the rest is still shown.
7. **The reader asks as many questions for a hundred trades as for one** (124 trades: 17 statements, before 263), for the bot's screens read the database that the robots use. The facts are the same: compared field by field on all 124 trades of production.

It reads only. No migration, no new right, no AI, no change to trading. The Monday chart of the robot race stays as it is.
