# ADR-055: A trade the owner closes by hand is the owner's

- **Status:** live since 2026-12-16, 14:36 UTC, on the owner's typed "deploy S141c" (f0fe6eb). Written 2026-12-11 (S141c, the owner's request of that day). It changes what the robots' records and their measured edge count.
- **Context:** on 2026-12-09 the owner closed Robot A's trade T-20261209-AEKW by hand in MT5, on purpose, to see how the robot handles it. Production showed (read-only, 2026-12-11):
  - **Detected** in about 5 s: Exness's deal at 12:53:58 UTC, the stop seen gone at 12:54:02, the close booked from Exness's own deal at 12:54:03 by the next order cycle (`reconcile.adopt_venue_close`, S71 and S86).
  - **Booked exactly:** +14.22 USD, Exness's own profit for that deal (commission and swap 0); the three reconciliations after it passed; it counted in the day and in Robot A's limits.
  - **Counted as Robot A's own win:** its learning card (3 trades, won 2, +0.33 R), its chance of a win (37.5 %), the edge that will size it (3 trades) and the morning report's record. (The training page lists Robot B's rule and the older ones, never Robot A's, so its statistics did not hold it.)
  - **Told in three Telegram messages,** none of which said the owner closed it: "WIN +14.22", the hand-close alert without the robot's name or result, and the learning card.
  - **The robot went on** checking every 15-minute close, with no alarm.

## Decision

1. **A trade the owner closes by hand in MT5 is marked as theirs** (`trading.hand_close.closed_by_owner`): one of its exits was booked from the broker's deal made by hand, the mark of its first event (`closed_by_hand`). A part closed by hand counts too. It is read from the close itself, so a trade closed before S141c is read the same. Reviews are append-only: a new one also records `closed_by_owner`, but no report reads that field, because an older review does not have it.
2. **It counts where money counts:** the books, the reconciliation, the day's result and loss limit, the losses in a row (R08 and the robots' own day stops), the account's stops and the governor's measures.
3. **It does not count where the robot is judged:** its learning card and its Telegram card, its record in the morning report, its win rate and results in R, its chance of a win, the training page's statistics (for the rules it lists: Robot B's), and Robot A's measured edge (AdaptiveRisk, ADR-049). It stays listed, marked "closed by you in MT5", with its money and without a result in R.
4. **Told once, in the owner's words:** "Robot A: trade closed by the owner in MT5, result +14.22 USD." The hand-close alert stays in the portal when the deal closed the whole trade.
5. **A close only in part is two events, each told once:** the part, when the owner closes it ("a part of the system's trade … was closed by hand", with what is still open and still the robot's); then the trade's result, when the rest closes ("closed in part by the owner in MT5 and the rest by its own exit, result …").

## Consequences

- Robot A's record becomes its own exits only: from 2026-12-11, 2 trades (won 1, lost 1) instead of 3. Its measured edge has 2 trades; its size stays its probe size until 100 trades, as before.
- A loss the owner takes by hand still counts in the losses in a row and the day's limit, so it can stop a robot for the day.
- Robot B's measured edge is from its model's forward outcomes, not its trades, so it is unchanged; its learning card and record follow the same rule.
- No order, rule, limit or size changes. One order's final state does (below).
- **The independent review (2026-12-13) found two more readers, both fixed:**
  - The Auto-trader board (`/trader`, its page, the daily report's lines) and the weekly and monthly account lines now count the owner's close in the money, not as a win or a loss. They say "closed by you in MT5".
  - When the owner closes only a part and the robot's own stop or target closes the rest, the message says "closed in part by the owner in MT5 and the rest by its own exit". It no longer says the owner closed it all. The trade stays out of the record either way.
- **Qodo's review of PR #12 (2026-12-16; 4 minor findings), all answered:**
  - The Auto-trader board and the weekly and monthly lines read the mark from the review, which a review written before S141c does not have: the owner's own trade of 2026-12-09 still counted there as Robot A's win. They read the exit's own mark now, as every other report does.
  - The daily report's list of closed trades did not say whose exit it was. It does now, and so do the Portfolio page's list and the trade's own page (found by reading every place that lists closed trades).
  - The training page and its CSV showed a result in R for a trade the owner closed. They show none.
  - Two messages for a close only in part: they are two events (decision 5). The first said "the position is closed"; it now says what is still open.
- **A fault found by the test of a close in part, older than this slice:** the stop at the broker had been placed for the whole position. When the owner had closed a part by hand and that stop closed the rest, our record of the stop stayed "partly filled" for ever. The trade then never got its result: the owner was not told it, and its loss never counted in the robot's day or its losses in a row. The books themselves were right. It had never happened on production (every close by hand so far was of a whole trade, read-only, 2026-12-16). Now, once the broker is done with a stop and the books hold nothing more of its trade, the stop ends with what it filled (`execution/sync.py`, `_nothing_left_to_close`). While the books still hold any of it, it stays open and is asked again, as before.
- For a list of trades the closes by hand are read once, and each trade is looked up among them (`closed_by_owner`): there is no index on an order's trade, and reading the orders again for each one is what slowed Robot B (ADR-058).
