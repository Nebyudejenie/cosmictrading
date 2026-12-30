# ADR-064: The Trade Monitor: an open trade, minute by minute

- **Status:** Proposed. Written 2026-12-30 (TM-1). The owner's plan of 2026-12-13, confirmed on 2026-12-25; it follows the owner's order of work after ADR-063.
- **Context:** the owner wants to see what each open trade does now, and why it is as big as it is: "the price, the floating result in R, USD and pips, the distance to the stop and the target, the best and worst point so far, the spread, any news window, and the robot's new probability that the target comes before the stop. It uses the robot's own model; where no model fits an open trade, it says 'not calibrated' instead of a guess." The bot's `/trades` had the entry, the price, the result and the two distances only. The robots' records say how often a NEW trade reaches its target; nothing said it of a trade already open.

## Decision

1. **It only watches.** The monitor changes no stop, target, size or order, and no robot's step calls it. Moving a stop, taking a part of the profit and break-even are part 2, and only as a stored simulation first.
2. **A page, `/gold/monitor`,** read again every minute: a card for each open trade of Robots A, B, C and D with its result, its distances, its best and worst so far, the chance, the price gap, the broker's own confirmation of its stop and target, the news window, and why it opened and is that big. The bot's `/trades` has the best and worst, the chance and the price gap too.
3. **The chance is measured, never modelled freely** (`gold/odds`, version `m15-open-1`): what became of the 2,096 past trades of the rule of Robots A, C and D (August 2021 to August 2026) that stood at the same place, in quarters of R, after the same time, in stretches of six hours. How many trades stood there is said with it.
4. **"Not calibrated", with the reason,** for: Robot B's trades (its 1-minute rule has a record for a new trade only); a stop that is not the one its rule set, or that the broker does not confirm now; no fresh price; a trade past its 24 hours.
5. **Three messages, each told once:** +1 R reached (by its best so far); near its stop (three quarters of the way, a starting value); a news window that starts while it is open. Robots A, C and D take the same signal, so one message tells of all three. They belong to the owner's "Trades" switch and quiet hours.
6. **Why this size, from the record:** the measured edge and its lower bound, the chance and the volatility at the decision, as the robot stored them then. For an open trade also how far its demo is below its best. The same line stands on a closed trade's autopsy card. A trade whose robot stored no reason says so.

## How well the chance is known

| Check | Result |
|---|---|
| The same table made of 2021 to 2024, read on 2025 and 2026 | it said 39.6 % on average, 41.9 % happened |
| By tenths of what it says, on those years | 2.8 points off on average (BUY 4.3, SELL 4.0) |
| Each year read from the other years | 3.0 to 6.5 points off |

It is a guide of a few points, and the page says so. Neighbouring moments of one trade are not independent, so the count beside it is of different trades. A place where fewer than 50 stood is read together with the next one towards the entry.

## How it is read

- **R** is of what filled: the distance from the entry to the stop the trade planned. The autopsy's R is of the planned loss, so the two can differ a little (ADR-063).
- **A pip** is 0.01 USD of gold's price, as it is commonly counted; the page says it beside the figure. The bot stays with USD and R.
- **Best and worst:** the broker's stored 1-minute candles and 15-second quotes since it opened (`autopsy_facts.ranges`), and the price now.
- **The minute job** (`notify.trade_watch`) starts at second 30 of each minute. The robots decide at the candle closes and must send within a second (S87), so it never starts beside them. With no open trade it asks two questions a robot.
- **One robot that cannot be read is named** and never hides the others.

## Consequences

- No migration, no new right (the reader's own `READ_ACCOUNT`), no change to trading.
- Nothing is stored a minute at a time: what is shown is worked out again from the stored prices.
- **Limits of it:** the chance knows only where a trade stands and for how long, not the market around it. A new table comes only by a code change with its own evidence.
- **Next:** part 2 stores what HOLD, BREAK-EVEN and PARTIAL would have made of each trade, beside the real one, after the owner's answers to that plan.
