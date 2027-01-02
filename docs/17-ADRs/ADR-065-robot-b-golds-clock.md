# ADR-065: Robot B's new rule, Gold's Clock: a demo experiment without evidence

- **Status:** Proposed. Written 2027-01-02 (GC-1 to GC-3). The owner's choice of 2027-01-01 and their "yes to the plan" of 2027-01-02.
- **Context:** Robot B's 1-minute rule lost: its demo fell to 64.03 USD and was locked on 23 December 2026 by ten losing trades in a row. The owner chose the lab's trial 40 (Run 14, its BUY side): "a new strategy 'Gold's Clock' … BUY 11:00 New York, close 02:00 New York, one trade a day, demo only, labelled experiment. New run with its own record (old M1 record kept apart, lock count starts fresh with the new run)."
- **What the lab found, and every page says:** no evidence. 5,767 trades from 2004 to August 2026 won 51.15 % and made +0.0106 R each; three of its eight tests failed, among them beating a random hour. On Exness's own prices (November 2022 to August 2026, 972 trades) it made +0.0384 R each. It is traded on a demo because the owner wants to see it, not because it earns.

## Decision

1. **The rule, exactly as the lab tested it** (`gold/golds_clock`, version `golds-clock-1`): a BUY at 11:00 New York on every day gold trades; the stop-loss one average day below the bid, the target two above it; out at 02:00 New York of the next trading day. Friday's trade stays open over the weekend, as tested. One average day is Wilder's average true range of 20 of gold's own trading days, measured each day on Exness's stored hours.
2. **Its limits are shares of its balance** (`mandates.SHARE_ROBOTS`), as Robots C's and D's are: 0.5 % a trade, rounded down, and no trade when one ounce is too much; 1 % a day, of the balance at 00:00 UTC; for good 15 % below its best. It never holds more gold than its balance can pay. The news guard, the lock after ten losses in a row and every risk check stay.
3. **Only on Robot B's own demo, and nothing else there.** `mandates.own_rule` refuses every other rule on that demo and this rule on every other account. A real account is refused, as for every robot.
4. **The old rule is closed for good** (`mandates.ENDED_RULES`). Its run ends by itself once it holds nothing; its record stays; no page or route starts it again.
5. **The lock's count starts at 0 with the first START of the new rule on that demo** (`context_builder.counted`), and only with the first. The losses before it stay in every record. Only that demo is counted so (`fresh_count`): what the checks of Robots A, C and D ask the database is word for word as before.
6. **Its own record everywhere:** the portal, the bot, the morning report, the race, the trade autopsy, the monitor, System health and the Cent books tell the two rules apart. Wherever the new one is shown stands "EXPERIMENT: no evidence in the lab".

## How it acts in its minute

- **It looks at seconds 5, 20, 35 and 50** of the minute after 11:00 New York, never in the first or the last seconds, where the other robots decide. Each look decides anew at the price of that moment; an order leaves within one second of its decision or never (S87). After that minute there is no BUY that day.
- **The same four looks at 02:00**, then one a minute until the trade is closed, whatever stops new trades (PAUSE, the daily limit, the lock). After ten minutes without success: a critical alarm with what to do by hand.
- **One row a day** in `gold_hfm_decisions` at least: its tries, or the reason why there was none. So a day that is missing is a fault, and System health shows it red three minutes after 11:00 New York.
- **OFF ends its run, and with it the close at 02:00.** The trade then keeps the stop and the target that Exness holds; the card says so before the button is pressed.

## What was considered and not done

- **10,000 USD, as first asked:** 0.5 % is 50 USD, and one ounce loses about 90 USD at this stop: on none of 258 days of 2026 would it have traded. 50,000 USD trades on all of them, with 1 to 3 ounces. START refuses a balance that is too small and says which one to set.
- **A nearer stop or a larger share:** the one was never tested, the other is not what the owner asked.
- **The old stop for good of 60 %:** at 0.5 % a trade the lab's deepest fall was about 13 %, so more than 15 % means that something is wrong.
- **Its calendar of holidays** decides only which days count and what is said. An open trade is closed at the first price from 02:00 New York of any later day, whatever the calendar says.

## Consequences

- **No migration:** schema 0046 stays. Two flags `gold_clock` are off outside a demo.
- **A way back needs a hand:** the version before knows no `gold_clock` and never closes its trade at 02:00. Press Robot B's OFF first, and close its open trade, or leave it to its stop and target (docs/15 §8).
- **What it can teach is little.** A year is about 250 trades; luck alone moves it by about 1,300 USD on 50,000. A few months prove nothing, in either direction.
- **Never real money by this path.** A switch to a real account is a decision of its own, and this rule has no evidence to bring to it.
