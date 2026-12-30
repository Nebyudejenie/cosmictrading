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
5. **1 R is the planned loss:** the loss at the stop that the checks approved before the order left. Telegram's R is of what filled, so the two can differ a little. Each card says so.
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
- **Next:** TA-2, cards for refused and missed signals; TA-3, the weekly summary by cause and robot, and the bot's `/lasttrade`.
- **Limits of it:** the calendar holds only four kinds of US news, so another shock is invisible to it. The size of a requote is not known: the bridge reports only that it happened.
