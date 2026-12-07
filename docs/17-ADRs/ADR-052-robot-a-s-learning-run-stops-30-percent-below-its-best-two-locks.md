# ADR-052: Robot A's learning run stops 30 % below its best: two locks

- **Status:** accepted, 2026-12-06 (S139a).
- **Context:**
  - S138 (ADR-050) gave Robot A's learning run on its 10,000 USD demo a stop for good "after 30 % lost" (Directive v3's demo breaker). That stop is the mandate's total loss, counted from the money the run started with.
  - Qodo's review of S137+S138 (PR #1, P1) found the gap. Its demo account's own stop in the risk policy (R08) stayed at 60 % below its best. A run that gains and then gives it back, ending 30 % below its best but above its starting money, passes both checks and keeps trading.
  - The owner's approval of 2026-12-06: "put the 30 % stop in Robot A's decision step now. Also add the same 30 % below-best limit on Robot A's account (exness-demo-2) in the risk policy, so there are two locks."

## Decision

1. **Lock 1, its own decision step (`gold/trend_test`).**
   - Every 15-minute decision of a learning run measures how far its demo is below its best since START (`below_best`). It uses R08's own measure: the account's equity at the mark now, against its highest equity snapshot since START (and since its money last restarted). The best is never below the money it started with.
   - At 30 % or more (`breaker`), the run stops for good:
     - its status becomes `LOSS_LIMIT`, audited, and the owner is told on Telegram and the portal; the gold page's card says "stopped for good" and why;
     - its entries not yet sent are withdrawn;
     - it opens nothing more and does not start again by itself;
     - an open trade keeps the stop-loss and target its broker holds. Its 24-hour exit still runs: the stop is judged first on every decision, the exit's too.
   - An unknown equity (what it holds has no price) opens nothing: fail closed.
2. **Lock 2, its demo account's own stop in the risk policy (`own_limits`).**
   - A learning run's account limits carry `max_drawdown_pct = 30` (60 for its 100 USD run). A new START sets it with the owner's code.
   - A run started before S139a keeps 60 % until the owner sets it. The gold page shows the button "Set Robot A's account stop at 30 % below its best" (`POST /gold/test/account-stop`, the owner's code, `stop_at_learning_pct`). Only that value changes, and only down: every other limit of that account stays as it is. Robot B's limits never change.
3. **Each lock is enough alone.** `tests/trading/test_robots_on_exness.py::test_robot_a_s_learning_run_stops_for_good_30_percent_below_its_best_two_locks` shows each one stopping a trade with the other out of the way. The run gains to 14,500 and falls back to its starting 10,000 (31.03 % below its best, nothing of its money lost).

## Consequences

- Robot A's learning run stops where Directive v3 says, also after a gain. Its 3,000 USD total stop stays as it was.
- The owner presses once, with their code, for the run already going. Nothing else changes for them.
- No size, signal or exit changes. Robot B, the real accounts and the 100 USD run are untouched.
- Known, from Qodo's review of S139a (P3, kept):
  - Lock 2 counts from when the account's money last restarted, not from a run's START. A new learning run on the same money, already 30 % below an older best, is refused by it until the owner accepts a new balance. It is stricter, never looser.
  - The button makes a new policy version, as every change of the risk policy does. An entry of Robot B approved in that same second would not be sent; its next setup is.
