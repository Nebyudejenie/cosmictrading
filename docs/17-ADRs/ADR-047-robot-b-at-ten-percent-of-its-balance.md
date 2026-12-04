# ADR-047: Robot B at 10 % of its balance a trade, on its own Exness demo

- **Status:** accepted, 2026-12-04 (S134).
- **Context:**
  - Since its START on its own Exness demo (2026-11-30, ADR-046), Robot B risked at most 2 USD a trade. These were the owner's 100 USD rules of 2026-11-10: 2 a trade, 6 a day, 20 in all. At its stop of 2.00 an ounce, that is 1 ounce.
  - On 2026-12-04 the owner asked: "take 10 % of the balance for each trade risk the robots that way". When offered the choices, they said "10 % for Robot B" and then chose both offers: 10 % for Robot B, with its limits raised for that.
  - They were told before choosing:
    - 10 % would stop Robot A from trading at all. Its stop of 15 to 17.50 an ounce does not fit 10 USD, so Robot A keeps its terms.
    - Robot B's tested record says it loses a little on average (the target first about 27 times in 100, 33.3 needed to break even). 10 % makes those losses larger.
  - The demo's balance was 98.11 USD after its first fill (2026-12-04 07:32 UTC, −1.89).
  - Exness gives that demo 1:2000 (its own report: hedging, USD).
  - The risk policy (v10) refused a trade of 10 % there in four places:
    - R05: 5,000 an order;
    - R06: 10,000 held, and 50 × the equity on margin;
    - R19: 4 % of the equity at risk;
    - R08: 20 % below the best, where three losses of 10 % in a day are about 27 %.
  - Robot B's mandate also allowed at most 5 % a trade (the database checks it again) and open trades worth 50 × its money.

## Decision

1. **Robot B's terms** (`gold.hfm_demo.robot_b_terms`): 10 % of its money a trade, of at most 100 USD of its demo's balance at START.
   - The daily limit is three trades' worth. In learning mode it also stops for the day after three losses in a row.
   - It stops for good after 60 % of its money is lost.
   - At most two trades are open at once.
   - At 98.11 USD: 9.81 a trade, 29.43 a day, 58.86 in all.
2. **Each trade risks 10 % of the balance at that trade** (`of_balance`, `trade_budget`, `balance_base`).
   - The balance comes from the books, or the equity when that is lower (a trade open at a loss). An open trade with no fresh price means no trade.
   - The share is never more than the mandate's loss a trade (10 % of its START money). After a loss the trade shrinks. After a win it never grows past that until the owner starts Robot B again.
   - Whole ounces only, rounded down. At 98.11: 4 ounces, 8.00 at the stop.
   - A Robot B run granted before at 2 USD, and every other rule, is sized as before. The share of the balance applies only to the 1-minute rule above 5 %.
3. **The mandate's ceilings for the 1-minute rule:**
   - `max_risk(gold_m1)` = 10 %.
   - Migration 0042: the database's own check allows `gold_m1` up to 10 %. The downgrade refuses while such a mandate exists.
   - Open trades may be worth up to 500 × its money (`M1_SHARE_EXPOSURE`), only above 5 %. Below that it stays at 50 ×.
4. **Its demo's own limits in the risk policy** (`AccountLimits`, `for_account`; set with the owner's code).
   - New optional fields of an account's own limits: `max_order_notional`, `max_position_notional`, `max_gross_exposure` and `margin_leverage`. They apply on a demo account only (`ACCOUNT_LIMIT_KINDS`).
   - Their ceilings are code constants: 100,000 and 500 ×. They must stay in order (order ≤ position ≤ exposure).
   - The leverage applies only where the venue already allows margin. Real money is never on margin.
   - Unset, they are left out of the policy's hash, so every stored version keeps its hash. `active_policy` re-checks it and fails closed.
   - `exness-demo-1`'s limits:

     | Limit | Value | Why |
     |---|---|---|
     | Order | 25,000 | 5 ounces (10 USD at its 2.00 stop) at up to 5,000 an ounce |
     | Held and exposure | 50,000 | two such trades at once |
     | Margin | 500 × the equity | 10 % a trade is about 190 × at today's price, two trades about 380 × |
     | Open risk | 20 % | two trades of 10 % |
     | Largest drop below its best | 60 % | as the owner's other demos |
5. **How it is set:**
   - The gold page offers "Robot B: risk 10 % of its balance a trade" while Robot B runs at its earlier terms.
   - With the owner's code (`POST /gold/robot-b/start`): its demo's own limits go into the risk policy, then its run is replaced by one at 10 %. A trade it has open keeps the stop and target Exness holds. Robot A's demo and limits are untouched.
   - START when ready (`/gold/robot-b/arm`) sets the same limits with the owner's code when they approve it.
   - A START from an approval given before is refused while its demo lacks those limits.
6. **Unchanged:**
   - Robot A (1 ounce, 30 a trade);
   - learning mode and its day stop (ADR-045);
   - the one-second rule;
   - the entry within 0.10 or not at all;
   - the broker-held stop and target;
   - every other risk check (R01–R20);
   - every other account's limits;
   - the owner's real account (read-only; no order route points at it);
   - no live adapter.

## Consequences

- At 10 % a trade the demo's balance moves about five times as much per trade as at 2 USD.
  - Three losses in a row (a day's stop) cost about 24 % of it.
  - The stop for good comes after about 60 % lost.
- A trade still loses at most its stop, which Exness holds. A sudden jump past the stop (a weekend, big news) costs about four times what it does at 1 ounce.
- Robot B's results stay labelled LEARNING. It is an execution-chain test with negative expectancy, never presented as a profitable strategy.
- While a run granted before 10 % is going, nothing changes until the owner presses the button with their code.
- Tests:
  - `tests/unit/test_robot_b_ten_percent.py`: terms, the share of the balance, runs before and other rules, the exposure.
  - `test_a_demo_accounts_own_sizes_and_leverage_apply_to_it_alone` and `test_an_accounts_own_limits_stored_before_its_size_limits_keep_their_hash`.
  - `test_robot_bs_ten_percent_trade_fits_its_own_demos_limits_and_no_other_account`: R05, R06, R07 and R19 through the engine.
  - `test_the_owner_moves_robot_b_to_10_percent_of_its_balance_with_their_code` and the updated `test_robot_b_sets_up_its_own_exness_demo_and_takes_a_setup_there_by_itself`: 5 ounces sent and filled on the emulated demo.
  - `test_robot_bs_demo_may_risk_up_to_10_percent_and_blocks_downgrade`.
