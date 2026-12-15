# ADR-050: The 100 USD real account simulated, the governor, and Robot A's learning run

- **Status:** accepted, 2026-12-06 (S138).
- **Context:**
  - The owner's decisions of 2026-12-06:
    - the real account will start with 100 USD, and the demos must prove the robots can trade 100 USD safely;
    - Robot A's demo is set to 10,000 USD for learning, its results counted in R;
    - Option A now: a simulated 100 USD Cent book for both robots, labelled SIMULATED and kept apart from every other account (Exness has no Standard Cent demo).
  - The owner and the reviewer (Reply #1 of 2026-12-06):
    - Robot A sizes itself (AdaptiveRisk ENFORCE) at 10,000;
    - its Kelly comes from its many outcomes (target, stop, timed exits), moved so their mean is the edge's lower bound;
    - the reviewer's oracle (`reference_risk_math.py`) runs in CI.
  - The owner's rule, later on 2026-12-06: the lab's trend trial failed its pre-registration (t 2.12, random-entry p 0.115) and 2026 lost 0.110 R a trade, so the 2025-2026 test's lower bound of +0.105 R is not trusted evidence. Until Run 10 gives a verdict, Robot A uses the 0.5 % probe for every trade, calm-market BUY included; on a demo, R results are the same at any size, so no learning is lost. Raised only by a Run 10 result or 100+ demo trades with a 95 % lower bound above 0.
  - Found on 2026-12-06 (read-only): a demo balance changed in the broker's Personal Area blocks that robot. The books keep the old money, so every check fails on it (both demos from 12:10 UTC). The owner's existing "Accept the broker's balance" keeps the system's money when the broker holds more; the rest stays apart as the owner's.

## Decision

1. **`gold/cent_book.py`, the SIMULATED 100 USD Cent book.** Each robot's filled trades on its own Exness demo are replayed in time order on a 100 USD book, the way a real account would have to take them.
   - **Size:** the most a real account may risk (Directive v3 Addendum A):
     - 1 % of the book's balance for its first 100 trades (half the real ceiling), 2 % after;
     - times the governor's multiplier;
     - within the real heat (3 % open at once);
     - in whole 0.01-ounce steps, never rounded up; refused below the smallest trade.
   - **Result:** the demo trade's own result per ounce (Exness's fills, spread and swap) times the book's ounces.
   - **Beside each trade:** what AdaptiveRisk's real rules say today, with the robot's edge as measured now. An unproven edge is never traded on a real account. The book shows the sizing and the limits a switch would run under, not a promise that it would trade.
   - **Kept apart:** computed from the demo's records whenever it is shown. It is never stored and never an account, an order or a balance; no limit, report or robot reads it.
   - **Assumed until a real Cent account is read (Option B):** the 0.01-ounce minimum and step, and a spread equal to the Standard demo's (0.14).
   - **Shown** on the gold page and in Telegram's /robots.
2. **`trading/governor.py`: Directive v3 §4, pure Decimal.**
   - The streak ladder: 3, 5 and 7 losses in a row give ×0.75, ×0.5 and ×0.25. A step is held until two wins or a new best.
   - The drawdown ladder: 5 %, 10 % and 20 % below the best give ×0.75, ×0.5 and ×0.25.
   - The multiplier is the smaller of the two; they do not compound.
   - The hard breakers: a day's loss of 6 % stops new entries until the next server day; 30 % (demo) or 15 % (real) below the best suspends.
   - Never above 1, so never a martingale. Used by the Cent book; the robots do not use it yet (it is Directive v3's `capital.governor_v3`, still to come).
3. **Robot A's learning run (`gold/trend_test`, `trading/venue_balance`, the gold page).**
   - **One START, with the owner's code.** When its demo holds at least 1,000 USD at Exness, START:
     - accepts the broker's balance (if the check failed on it);
     - gives Robot A all of it (`venue_balance.manage_all`: the money kept apart joins the system's, audited; R08's best counts from there);
     - sets its demo's own size limits in the risk policy: 100,000 USD of gold an order, held and in all, on margin at up to 50 × its money;
     - replaces its run with a learning run: at most 5 % a trade (its ceiling), 6 % a day (v3's day breaker), a stop for good after 30 % lost (v3's demo breaker), one trade at a time.
   - **Sizing.** A learning run sizes itself (`flags`: Robot A ENFORCE).
     - Its edge is its own closed Exness demo trades in R (`gold/edge.robot_a`: each net over what it would lose at its stop from its entry; n, the mean and a one-sided 95 % lower bound by their own spread). It counts only from 100 of them (`choose(min_trades=100)`) with a lower bound above 0; until then every trade is the probe, 0.5 %. The lab's record is not used.
     - It is never more than its mandate's loss a trade or 100,000 USD of gold.
     - Costs include its 0.30 entry allowance.
     - Its 100 USD run keeps 1 ounce and records its own size beside it (SHADOW) until the owner presses START.
   - **Results in R.** Each closed trade's result in R (its net over what it would lose at its stop from its entry) is on its learning card and in its Telegram message.
4. **`adaptive_risk.kelly_outcomes`, `choose(outcomes=…)` and `choose(min_trades=…)`:** for a robot whose trades end in many sizes, the Kelly fraction maximises the mean of ln(1 + f·R) over its measured outcomes, moved so that their mean is the edge's lower bound, then quartered. Robot A's outcomes are its own demo results in R, binned to 0.05 R, used only once its edge counts. `min_trades`: the measured trades an edge needs before it counts (never fewer than 30; Robot A's 100).
5. **The reviewer's oracle in CI (`tests/oracles/`):**
   - kept byte for byte (its hash is checked) and excluded from ruff;
   - numpy, a development dependency only (the production image installs none).
   - Its analytic values match ours within 1e-9: Kelly, the effective reward and multi-outcome Kelly against the two-outcome formula.
   - Its Monte Carlo matches Manual Trading's plan simulation within 3 standard errors and 2 % on the medians, and its own exact checks within 3 standard errors.
6. **Corrected:**
   - the gold page no longer says Robot B trades "about 4 ounces": since S137 it is its own size, 1 ounce while its edge is unproven;
   - the home page's balance alert names the demo's broker (it said "HFM" for the Exness demos).

## Consequences

- The owner can see what their 100 USD real account would have done with each robot's trades, labelled SIMULATED, before any switch.
  - Today Robot B would not trade there at all (no proven edge).
  - Robot A would not trade there either until 100 of its own demo trades show a lower bound above zero.
- **Robot A at 10,000:** 0.5 % a trade (about 50 USD: 2 to 6 ounces by its stop) on every trade, calm markets included, until Run 10 or 100 of its own demo trades say otherwise; never 5 %, which 100,000 USD of gold stops first.
- Robot B and its demo are untouched. A real account is never traded; no live order path is added.
- **Not yet built (Directive v3):**
  - the governor in the robots (shadow, then enforce);
  - the counterfactual labels and EdgeStats per regime from them;
  - Robot N;
  - the goal tracker;
  - the READY light, and the owner's "Switch to REAL".
    - **The owner's requirement for it (2026-12-14):** the switch page shows each robot's daily loss limit and stop-for-good level, in USD and as % of the real account's balance. The owner must confirm them, or type new USD values, before the switch completes. The robots' limits are in USD (Robot A 100 a day, Robot B 30), and Robot A's 100 would be all of a 100 USD account in one day.
    - **Its acceptance test, when it is built:** the switch does not complete without that confirmation; the values shown match the account's balance; a value typed is the one used.
    - **Until it exists:** no robot can start on a real account (`tests/trading/test_robot_b_cap.py::test_a_robot_never_sets_itself_up_on_a_real_account`).
