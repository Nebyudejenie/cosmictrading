# ADR-053: Robot B's daily cap counts its filled trades

- **Status:** accepted, 2026-12-07 (S139c).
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
