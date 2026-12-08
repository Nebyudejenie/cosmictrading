# ADR-052: Robot A's learning run stops 30 % below its best: two locks

- **Status:** accepted, 2026-12-06 (S139a).
- **Context:**
  - S138 (ADR-050) gave Robot A's learning run on its 10,000 USD demo a stop for good "after 30 % lost" (Directive v3's demo breaker). That stop is the mandate's total loss, counted from the money the run started with.
  - Qodo's review of S137+S138 (PR #1, P1) found the gap. Its demo account's own stop in the risk policy (R08) stayed at 60 % below its best. A run that gains and then gives it back, ending 30 % below its best but above its starting money, passes both checks and keeps trading.
  - The owner's approval of 2026-12-06: "put the 30 % stop in Robot A's decision step now. Also add the same 30 % below-best limit on Robot A's account (exness-demo-2) in the risk policy, so there are two locks."

## Decision

1. **Lock 1, its own decision step (`gold/trend_test`).**
   - Every 15-minute decision of a learning run measures how far its demo is below its best since START (`below_best`). It does so first, before a fresh price, the venue's status or its price step are needed (those only build an order): a stop is latched whenever its equity is known. It uses R08's own measure: the account's equity at the mark now, against its highest equity snapshot since START (and since its money last restarted). The best is never below the money it started with.
   - At 30 % or more (`breaker`), the run stops for good:
     - its status becomes `LOSS_LIMIT`, audited, and the owner is told on Telegram and the portal; the gold page's card says "stopped for good" and why;
     - its entries not yet sent are withdrawn. The withdrawal locks them in the order the sending of an entry does (the entry, then its approval), so a stop and a send of the same entry never deadlock and undo the stop;
     - it opens nothing more and does not start again by itself;
     - an open trade keeps the stop-loss and target its broker holds. Its 24-hour exit still runs: the stop is judged first on every decision, the exit's too.
   - An unknown equity (what it holds has no price) opens nothing: fail closed.
2. **Lock 2, its demo account's own stop in the risk policy (`own_limits`).**
   - A learning run's account limits carry `max_drawdown_pct = 30` (60 for its 100 USD run) and `drawdown_from`, its START: R08 counts that account's best from then (`context_builder.drawdown_from`, when later than its money's last restart), as lock 1 does. A new run on the same money is never stopped by the best of the run before it. A new START sets both with the owner's code.
   - `drawdown_from` is hashed only when set, so every policy version stored before still passes `active_policy`'s integrity check.
   - A run started before S139a keeps 60 %, counted from its money's last restart, until the owner sets it. The gold page shows the button "Set Robot A's account stop at 30 % below its best" (`POST /gold/test/account-stop`, the owner's code, `stop_at_learning_pct`). Only the stop (down to 30) and `drawdown_from` (the run's START) change: every other limit of that account stays as it is, and without limits of its own (its START always sets them) the button refuses rather than pin one the account takes from the policy. Robot B's limits never change.
3. **An approval binds the rules that check its own account** (`RiskPolicyParams.same_for_account`, `execution/entry._same_rules`).
   - Before, any new policy version voided every approved entry not yet sent (R14, "risk policy changed since approval"). Robot A's button would void an entry of Robot B approved in that same second.
   - Now the approval stays valid when the policy it was approved under, read back with its integrity check, checks its account exactly as the active one: every rule that applies to it, its own limits included. Only another account's own limits differ.
   - A change to the policy's own rules, or to that account's own limits, still voids it (`tests/trading/test_acceptance.py`'s AT05). A version that cannot be read back never matches (fail closed). Every risk check still runs again at sending.
4. **Each lock is enough alone.** `tests/trading/test_robots_on_exness.py::test_robot_a_s_learning_run_stops_for_good_30_percent_below_its_best_two_locks` shows each one stopping a trade with the other out of the way. The run gains to 14,500 and falls back to its starting 10,000 (31.03 % below its best, nothing of its money lost).

## Consequences

- Robot A's learning run stops where Directive v3 says, also after a gain. Its 3,000 USD total stop stays as it was.
- The owner presses once, with their code, for the run already going. Nothing else changes for them.
- No size, signal or exit changes. Robot B, the real accounts and the 100 USD run are untouched.
- Qodo's two reviews of S139a (PR #3): all 14 findings fixed. The two first kept as P3 (lock 2 counting from the money's last restart; the button voiding Robot B's approval) were fixed in the second round, with the new ones:
  - the stop latched before the order-building checks;
  - the withdrawal's lock order;
  - no limit pinned by the button;
  - the card says NEEDS ATTENTION when the stopped run still holds a trade and its terminal is silent (its 24-hour exit needs it).
  - Each has a test that fails on the code before it: `tests/trading/test_robots_on_exness.py` (`..._two_locks`, `test_a_new_learning_run_counts_its_account_s_best_from_its_own_start`, `test_robot_a_s_account_stop_leaves_robot_b_s_approved_entry_to_be_sent`, `test_a_stop_and_the_sending_of_the_same_entry_never_deadlock`) and `tests/unit/test_trading_primitives.py`.
- **Qodo's third review (PR #3, c358d34):** 8 findings, 3 of them High. All fixed; the eighth was already fixed in the second round.
  - **One lock order for every writer of an entry and its approval:**
    - the authority state, shared (the emergency stop holds it alone);
    - then the entries, in id order;
    - then their approvals;
    - then the audit chain.

    A robot's stop (`trend_test.latch`) now withdraws its entries before it records itself. The owner's revocation and the expiry sweep lock the entry before its approval. So the stop never deadlocks with:
    - a send that writes its audit record;
    - a revocation;
    - the expiry sweep;
    - the emergency stop.
  - **A risk check reads its policy once:** R08's history window comes from the policy the check judges with (`build_context(policy=)`).
  - **An approval stays valid only if every policy version since it was given checked its account the same way.** Tightening a rule and putting it back voids it.
  - **The button refuses a run that changed after the page was read.** It never moves a new run's boundary back to the run before it.
  - **The card's silent-bridge warning uses the 24-hour exit's own price check.** It shows as soon as the exit would wait.
  - **An unreadable risk policy leaves the card standing.**
  - **Tests** (`tests/trading/test_robots_on_exness.py`):
    - `test_a_robot_s_stop_never_deadlocks_with_whatever_else_holds_its_entry` (send, revoke, expiry, emergency);
    - `test_an_approval_is_void_once_its_account_s_rules_changed_even_if_put_back`;
    - additions to `..._two_locks` and `test_a_new_learning_run_counts_its_account_s_best_from_its_own_start`.
- **Qodo's fourth review (PR #3, 0ea4d0d):** 2 new findings, both High. Both fixed.
  - **A robot's decision takes the authority state first.** Each robot decision transaction (`controls.decision_locks`: Robot A, Robot B, the daily robot, the self-test) takes its run's own lock and then the authority state, shared, before it writes anything. Robot B reaching a profit goal writes its status and audit record and then withdraws its entries. Before this fix it took the authority state only at the withdrawal, so an emergency stop pressed between the two could deadlock with it: the emergency stop holds the authority state and waits for the audit chain. Now the emergency stop waits for the decision to finish.
  - **The expiry sweep locks every entry it may touch in one pass, in id order.** This covers both an entry with a stale approval and an entry that expired itself. Two passes are each ordered but not together, so a robot's stop could hold an older expired proposal while the sweep held a newer entry.
  - **Tests** (`tests/trading/test_robots_on_exness.py`). Each races the real code on two connections and fails on 0ea4d0d:
    - `test_robot_b_s_profit_goal_never_deadlocks_with_the_emergency_stop`;
    - `test_the_expiry_sweep_never_deadlocks_with_a_robot_s_stop_across_its_entries`.

