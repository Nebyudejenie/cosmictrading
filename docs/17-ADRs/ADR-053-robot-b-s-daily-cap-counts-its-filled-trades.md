# ADR-053: Robot B's daily cap counts its filled trades

- **Status:** accepted, 2026-12-07 (S139c). **Superseded 2026-12-14** by the owner's decision that Robot B has no daily trade cap at all (S141b; see the end of this ADR).
- **Context:**
  - Robot B's demo mandate allows 5 trades a day (`MONEY_TRADES_PER_DAY`). `mandates.usage` counted each entry approved under the mandate that day, filled or not.
  - On Exness most of Robot B's approved entries do not fill. In the 7 days to 2026-12-07, 48 of its proposals ended as follows:
    - 13 were refused while demo execution was off;
    - 3 were requoted;
    - 3 expired unfilled;
    - 2 filled.
  - On 2026-12-07 one real trade (BUY at 08:57, stopped out at −1.00 R) used all five approvals. From 09:03 UTC every setup was refused with "today's 5 auto trades are used".
  - The owner's choice of 2026-12-07, option (b): "count only filled trades. The daily loss limit stays as it is. Add a test: unfilled, expired and requoted entries never count toward the cap; a filled trade does."

## Decision

1. **For Robot B's rule (`CAP_COUNTS_FILLS = {gold_m1}`), the cap counts an approved entry that filled, or that may still fill.**
   - An entry still on its way (`IN_FLIGHT`) counts until it is known not to fill, so five fills in a day are never passed.
   - An approved entry that was never handed on for sending stops counting once its time to leave has passed (`mandates.too_late`: its decision plus `send_within_ms`, 1 s). The bridge refuses to send it after that time. This frees its place at once, without waiting for the execution's next cycle or the expiry sweep.
   - An entry handed on whose answer was lost (`UNKNOWN_ORDER_STATE`) may have filled. It keeps its place past that time, until its outcome is known.
   - An entry requoted, expired, or refused by the broker or its terminal (`EXECUTION_FAILED`, with no fill on its entry order) never counts.
   - A part-filled entry counts.
2. **Nothing else changes:**
   - the daily loss limit, the open-position limit, the total stop and the risk policy;
   - the day it is counted in, still the approval's UTC day;
   - every other rule's cap, Robot A's too, which still counts its approved entries.
3. **Never chase:** an entry that did not fill is not sent again. A later setup is a new decision on a new candle, under every check.

## Consequences

- Robot B can take as many setups in a day as the broker's refusals require until five fill. The daily loss checks are unchanged.
  - They admit an entry by its estimated loss at its stop. Once the day's realised loss reaches the limit (30 USD), they stop new entries.
  - They do not guarantee a maximum realised loss. A trade can close beyond its stop when gold gaps, so a day can end more than 30 USD down before the stop takes effect.
- **Tests** (`tests/trading/test_robot_b_cap.py`):
  - Seven entries in one day go unfilled (five requoted, one expired, one refused by the terminal), and the count stays 0. The eighth fills and is the first to count.
  - Qodo's review of S139c, both sides of the cap on one day:
    1. Four fills.
    2. A fifth approved entry holds its place.
    3. Past its time to leave, still unsent, it frees the place with no expiry sweep run.
    4. A replacement fill takes the place.
    5. The next setup is refused for the cap, and no order leaves.
  - An entry whose answer was lost keeps its place past its time.

## Superseded: the robots' own day (the owner's decisions of 2026-12-14, final)

The owner, after Robot B's 5 trades on 2026-12-14 had filled before 01:10 UTC and its cap held 15 SELL setups for the rest of that day, decided in three steps that day. Their final word, for both robots, on demo and real, as one setting of each robot's rule:

> "1. NO daily trade cap for Robot A and Robot B. They take every valid setup, all day. 2. The ONLY daily stop is money lost in the day: Robot A: stops new trades for the day after 100 USD lost. Robot B: stops new trades for the day after 30 USD lost. A trade already open keeps its stop and target at Exness. They start again at 00:00 UTC. 3. REMOVE the 'stop for the day after 3 losses in a row' for both robots. Losses in a row must not stop them; the daily loss limit does that job."

- **Settings of the rules, never of an account kind:** `mandates.ROBOT_RULES` (`gold_m1`, `gold_trend_buy`) with:
  - `NO_DAILY_TRADE_CAP`: read through `Mandate.daily_cap`, which is None;
  - `RULE_DAILY_LOSS_LIMIT` (`{gold_m1: 30, gold_trend_buy: 100}`): read through `Mandate.day_limit` by every reader: the mandate's check, the robot's day (`controls`), its card, the pages, the reports and `/robots`;
  - `NO_LOSS_STREAK_STOP`: `controls.streak_stops`.

  The terms stored with a mandate are kept. A switch to real needs no change.
- **The daily loss stops the day on any account** (`controls.robots_day`): until 00:00 UTC, never the robot for good, on a real account as on a demo. Before, a real account's daily loss would have stopped it for good.
  - No new entry whose full loss at its stop would pass the limit.
  - An open trade keeps its stop and target at Exness.
- **Losses in a row** neither pause nor stop either robot, on any account. The account's own lock after 10 in a row (R08, the risk policy) stays, the last safety lock. With no streak stop there is nothing for the governor's shadow to be recorded beside; the governor stays in SHADOW beside each entry.
- **Before:**
  - Robot B: 5 trades a day; three trades' worth a day (29.43 USD); a stop for the day after 3 losses in a row.
  - Robot A: 5 trades a day; 600 USD a day in its terms (the account's 100 USD stopped it first); a stop for the day after 3 losses in a row.
- **Unchanged:**
  - their own sizing (Robot A's 0.5 % probe), their open trades at most, their stop for good below their best (Robot A 30 %);
  - one direction at a time, the news guard, the broker-held stop and target, and every risk check;
  - READY and the owner's switch with their code.
  - Every other rule keeps its cap, its loss stop and its pause after losses.
- **Shown:**
  - each robot's card gives its daily loss limit, "no daily trade cap", and that losses in a row never stop it;
  - its mandate and start texts say the rule's figure.
- **Tests:**
  - `tests/unit/test_robots_own_day.py`:
    - no cap for either robot;
    - each limit, refused at it and not 0.01 under it, with no entry that would pass it;
    - no stop after 3, 5 or 9 losses in a row, on demo and real;
    - on a real account, the day stops and the robot is never shut;
    - other rules unchanged; the account's lock at 10; Robot B granted 30 on any account.
  - `tests/trading/test_robot_b_cap.py`: Robot B's sixth trade of a day fills at Exness, and each robot's card shows its own day.
