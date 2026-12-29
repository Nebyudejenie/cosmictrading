# ADR-061: Robots C and D, each on its own Exness demo (part 1: terminals 4 and 5)

- **Status:** proposed, 2026-12-25 (S151a, the first of slices S151a to S151g).
- **Context:**
  - **The owner's request (2026-12-22):** two more robots on Robot A's rule, each on its own new Exness demo (Pro, MT5, USD, 10,000, 1:2000):
    - Robot C risks 2 % of its balance a trade, its daily limit is 6 %, and it stops for good 50 % below its best;
    - Robot D risks 10 %, its daily limit is 30 %, and it stops for good 80 % below its best; its demo alone may go past today's demo limits (up to 500,000 USD of gold an order, margin up to 100x), never real.
  - **Their answers of the same day (OWNER-DECISIONS.md):**
    - risk from the balance at each trade, never above 200 / 1,000 USD;
    - the daily limit as a % of the balance at 00:00 UTC;
    - only the 50 % / 80 % stops end C and D for good;
    - A decides first, C and D 1 to 4 seconds later, each within its own second;
    - C and D independent of A's pause and stops, the governor off for them;
    - the "Robot race" message daily after the 05:00 UTC report, and its chart on Mondays;
    - terminal 4 for C, terminal 5 for D, both Exness Pro demos.
  - The plan (seven slices, four releases) was checked against the code on 2026-12-22. This part makes the two terminals known to the server and nothing else: no robot uses them yet.

## Decision

1. **Two new demo bridges, each bound to its own demo:**
   - `exness-demo-4` (adapter `exness_mt5_demo_4`, "Terminal 4 · Exness demo (Robot C)");
   - `exness-demo-5` (adapter `exness_mt5_demo_5`, "Terminal 5 · Exness demo (Robot D)").

   Like terminals 1 and 2 they are Exness demos (`EXNESS_DEMOS`), labelled DEMO with virtual funds, and their stop-loss and take-profit are held by Exness. **They never feed Exness's market** (`feeds_venue` is False for them, a review): the gold candles, prices, symbol rules and venue status every robot reads (R10 among them) keep coming from terminals 1, 2 and 3 (`MARKET_BRIDGES` unchanged), so Robot A's and Robot B's data does not change. Their reports keep only their own state and their own commands. Whether C's and D's orders are later checked against terminal 4's and 5's own prices (Exness Pro demos, a different spread) is decided in S151c.

2. **Each terminal has its own token** (`exness_demo4_token`, `exness_demo5_token`):
   - it is made once on production by `deploy.sh` while it is empty, never printed and never replaced, as the others were;
   - it is mounted in the web process only;
   - a token syncs only as its own bridge (403 as any other), and no other terminal's token syncs as 4 or 5.

3. **Migration 0045 widens three checks, and changes nothing else:**
   - a SANDBOX account may use the two adapters (a LIVE account still only `binance_spot_live`);
   - the owner's START when ready may be Robot C's or Robot D's;
   - the rule `gold_trend_d` (Robot D) may risk up to 10 % a trade. Robot C's 2 % fits the 5 % every rule has.

   The downgrade refuses while such an account, START or mandate is saved. The risk check cannot see the account (as for `gold_m1`'s 10 % and `gold_trend_buy`'s 30 %): confining `gold_trend_d` to Robot D's own demo is its grant code's job in S151c, refused on any other account or adapter, with a test. No code grants it yet.

4. **The web process may hold 10 database connections (+10 at a peak) instead of 5 (+5).** Six bridges may each hold one for up to a second (their reports and long polls). Every process's pools together (web 20, worker 10 plus its lane 4, bot 10) stay well under Postgres's 80.

5. **Dormant until the terminals are set up.** No account, mandate or robot uses the adapters. The worker builds a connection for each bridge, but it is used only through an account. Broker Connections lists the two terminals, and nothing can be placed on a terminal that does not report.
   - **Their demos are opened only by their robot's own setup** (S151d; `ROBOT_OPENED`): the Operations page shows no form for them, and the route and the worker refuse one by hand.
   - **Their reconnects are not the non-demo alarm** (a review): while no account is opened on its adapter, a bound bridge reporting its DEMO account with only the currency missing (MT5's full synchronization, S141a) is a reconnect note, not a CRITICAL SECURITY alarm that would stop every account (R15). Any other mode, another currency, an unbound bridge or a report without its fingerprint stays CRITICAL.

## Consequences

- After this release the Windows computer can be set up: two MT5 copies, two bridge folders bound to their demos, their tokens copied without being shown (the owner signs the demos in on the computer's screen).
- Robot A, Robot B, the owner's demo and the real account's read-only terminal are unchanged.
- **Next parts:**
  - S151b: a demo account's own daily loss %, and Robot D's ceilings;
  - S151c: C's and D's rules and sizing;
  - S151d: their setups;
  - S151e: their cards, START and runtime;
  - S151f and S151g: the race message and its weekly chart.

## Addendum (S151b, 2026-12-25): a demo account's own daily loss %, and Robot D's ceilings

1. **A demo account's own limits may set a daily loss %** (`AccountLimits.max_daily_loss_pct`, at most 30): R08 then stops new trades once the day's loss reaches that % of the account's **balance at 00:00 UTC** (the owner's answer of 2026-12-22). The balance is worked out as today's equity less today's closed and open results, so a day that gained first does not raise the limit. The amount is in cents, rounded down: never a cent more than the %. Robots C and D get 6 % and 30 % with their setup (S151d); until then no account sets it.
   - Every other account keeps the policy's `max_daily_loss` (100 USD) and R08's words byte for byte. The % applies only to a demo account (`ACCOUNT_LIMIT_KINDS`, a code constant): a policy can never extend it to real money or a paper account.
   - The field is left out of a policy's hash while unset (`ACCOUNT_LIMITS_ADDED_LATER`), so every stored policy's hash stays valid.
   - The portfolio page shows each account's own daily limit as R08 judges it, and UNKNOWN when its figures are missing.
   - Money the owner accepts into the demo during the day (the balance step, only with nothing open) counts in that day's start, so it raises that day's limit; the next day starts from the new balance.
   - **Stored without the unset later limits** (a review): a policy keeps an account's own limits added later (S134, S139a, S151b) only while they are set. The version before S151b forbids unknown keys; a stored `"max_daily_loss_pct": null` would make it refuse the whole policy after a rollback and block every new trade. Hashes are unchanged (they already left those keys out).
2. **The demo ceilings rise for Robot D's own demo:** stop for good up to 80 % below its best (was 60) and up to 500,000 USD of gold an order (was 100,000). The margin ceiling (500x) already covers its 100x.
3. **Nothing else moves with the ceilings.** The accounts that took the old ceilings keep them by their own constants: Robot B's 60 % stop (`hfm_demo.ROBOT_B_DRAWDOWN_PCT`), the owner's Exness demo's 60 % (`EXNESS_DRAWDOWN_PCT`), and Robot A's 100,000 USD an order (`trend_test.LEARNING_NOTIONAL`). A test pins their policies' hashes as computed on production's code (a398a58).


## Addendum (S151c, 2026-12-28): Robots C's and D's rules, sizing and limits as code

Nothing runs them yet: their setups (S151d) and their cards, START and runtime (S151e) use what this part adds. Robot A's own code (`gold/trend_test.py`) is not touched; the decision step C and D share with A moves in S151e, with a golden test of A's decisions.

1. **Their rules** (`trading/mandates`): `gold_trend_c` and `gold_trend_d`, last in `AUTO_RULES` (the default rule unchanged), each with its owner's settings written once (`ROBOTS_CD`: C 2 % of its balance a trade, at most 200 USD, 6 % a day, stop for good 50 % below its best; D 10 %, 1,000 USD, 30 %, 80 %).
   - **Granted on its own demo only:** C's rule only on a SANDBOX account on terminal 4's adapter, D's only on terminal 5's, only automatically, on hourly bars, Exness gold alone, one trade at a time, its risk exactly its %, its loss a trade exactly its USD cap, its daily record its % of its money, its stored total its whole money, until stopped, never renewing itself. Anything else is refused. **Their demos take no other rule.** A real account is refused before any of it (as every rule).
   - **The mandate's total stop does not apply to them** (`Mandate.total_stops`: `stop_due` and `entry_refusal` pass them by): only their own stop for good, 50 % / 80 % below their best (`trend_cd.breaker`, and R08's drawdown on their demo's own row), ends them, as the owner decided. Their stored total is a record of START. (With the total stop, a START below 5,000 for D, e.g. again after its own 80 % stop, or below 400 for C, would have been ended by it first: the reviews.)
   - **Its START money is its demo's whole balance** (as Robot A's START gives it all of its demo's money, `venue_balance.manage_all`); the grant refuses any other amount, so its money cap and its records match the balance its % is taken from. There is no ceiling of 10,000: a balance grown past it still starts (up to the 1,000,000 any mandate may hold, refused in plain words above it); it must hold one full losing trade (C 200, D 1,000 or more).
   - **Its loss a trade is its USD cap** (200 / 1,000): its size takes its share of its balance at each trade, so a balance grown past START's risks up to its cap, as the owner's rule says.
   - **Their stored day term is a record only** (at most 5,000, the term's ceiling): their daily stop is their % of the balance at 00:00 UTC (R08, S151b; `trend_cd.day_room`), never a fixed amount. Robots A's and B's own daily steps never judge a C or D mandate by that term: `controls.day_room` refuses their entries (fail closed), and `controls.day_stop` says nothing for them (the morning report and the board read it too; it must not show them stopped every day). **For S151e,** before a C or D mandate can exist (none can before S151d's setup): the readers that show the stored day or total term or reuse Robots A's and B's paths must use C's and D's own (`trend_cd.day_limit`, `day_room`, `breaker`): `reporting/robot_panel`, `reporting/autotrader`, `reporting/hfm_home`, `reporting/hfm_settings`, `reporting/morning` (its "stopped for today" line), `reporting/ready` (its room for another full loss), `gold/board`, `gold/robot_setup` (its START words), `notify/telegram/robots`, `gold/warm` (it would warm a C or D mandate as Robot B), and the Operations page's rule list (it lists C and D as A and B are listed; its form fails closed for them).
   - **No half size, no governor, no edge sizing** (`flags`: OFF by name). The research auto-trader never runs their rules (not in the catalog).
   - Their grant message says their own day and their stop for good in % (Robots A's and B's words unchanged).
2. **Only Robot D's demo may go past the demo limits** (`policy.AccountLimits`): a policy row for any other account that asks for more than a 60 % stop, 100,000 USD of gold or a 6 % day is refused when the policy is read or changed. Robot D's own demo may take up to 80 %, 500,000 USD and 30 % (the ceilings of S151b).
3. **Their sizing** (`gold/trend_cd.size`): the budget is the smaller of the mandate's loss a trade, its cap and its % of its balance at that trade, in whole cents; the ounces are the budget over the loss an ounce at the stop, **rounded down** to the volume step, within its demo's gold limit, its margin (C 50x, D 100x its balance) and its mandate's money left. When one step would lose more than the budget it is a **WAIT** (Robot A sends one step; C and D never risk past their %). An unknown balance or price, or a figure that is not a number, is a WAIT. Worked example (ask 4,100.000, the stop 14.200 below, the limit 0.300 above): C at 10,000 → 13 oz, 188.50 at risk; D → 68 oz, 986.00.
4. **Their daily limit is a ceiling one more full loss never passes** (`trend_cd.day_room`), as Robots A's and B's daily limits are (`controls.day_room`, "the owner's 6 USD is a ceiling, never passed by one more trade"): an entry whose full loss would take the day past the limit WAITs. D on 10,000 thus stops for the day after three full losses (27.1 %), instead of a fourth that could end it at 34.4 %. R08 stops new trades at the limit too. **Their daily stop and R08 agree to the cent:** one formula for the day's start (`AccountState.day_start_balance`, equity less today's closed and open results) is used by R08, the portfolio page and the robots' own stop. Not cash less today's result: the books hold a CFD as fully paid, so with a trade open the cash is far from the balance.
5. **Their stop for good** (`trend_cd.breaker`): at 50 % / 80 % below its best since START it stops for good; an open trade keeps the stop-loss and target its broker holds; it never starts again by itself.
6. **Their demos' names are kept** (`ROBOT_DEMOS`): no account may be opened by hand as `exness-demo-4` or `-5`, neither a demo on any adapter (the page's route and the worker refuse) nor a paper account (`create_paper_account` refuses), so only their own setup ever owns those names.
7. **A rollback after their limits are stored** (S151d onwards): a policy holding C's or D's own row (a daily %, D's 80 % and 500,000) cannot be read by a release before S151b, which would then block every new trade, Robots A's and B's included. Before such a rollback, their rows must be taken out of the policy (the owner's code), or the rollback must stop at S151b or later.
8. **The lock covers only what it names:** a stop below the best, gold in USD and a daily %. The margin (any demo up to 500x, as before; Robot B's uses it) and the loss at once are not locked to D's demo.
9. **A fresh reviewer** (AGENTS.md, a sizing and risk change): no P0 or P1. Its three P2s are fixed above (the whole balance at START, the fixed term never judging them, one more full loss never past the limit); its P3s too (the budget in whole cents, a figure that is not a number, two wrong comments, the lock's scope and the rollback written down, four tests made stronger).
   **Then four independent reviewers** (sizing; grant isolation and real money; Robots A and B unchanged; the fixes), each finding checked by an adversarial verifier: no P0 or P1 confirmed. Confirmed P2s, fixed: the total stop still acting first below 5,000 (D) / 400 (C) (now it does not apply to them) and the test that skipped that range; `day_stop`/`day_room` reading a field a stand-in mandate lacks (an existing test failed); `day_stop` that would have shown C and D stopped every day. Confirmed P3s: their demo names now kept from paper accounts too; START money above 1,000,000 refused in words; the warm-up and the Operations list written down for S151e. Two findings were refuted (the grant does not read their own policy row, as for Robots A and B; the golden file's coverage).
   Sizing was brute-forced over 300,000 random inputs and the daily stop against R08 over 120,000 random states: no case passed a budget, a cap, a step or the daily limit, and R08 and the robots' own stop agreed to the cent.
10. **Robots A and B unchanged, proven:** a golden file captured on the code before this part (037a65b) pins Robots A's and B's terms, limits, risk, exposure, the words of their refusals and stops, their names and records, and their policy constants; it passes before and after.


## Addendum (S151d, 2026-12-28): Robots C's and D's setups; nothing trades

1. **Each demo opens by itself** (`gold/robot_setup`, `ROBOT_C`, `ROBOT_D`, built from `trend_cd`'s profiles; `robots()` is A, B, C, D on Exness): its terminal reports its own demo, gold's market is open, its safety check passes (one buy limit far below the price with its stop-loss, found and cancelled), and its account opens, as Robots A's and B's do.
2. **With its demo's whole balance,** not at most 10,000 (the plan's words): S151c's grant takes no other amount. It opens only with money its START would accept (C from 200, D from 1,000, both up to 1,000,000); otherwise the owner is told to set the balance to 10,000.
3. **No START yet.** `arm` and `_start` refuse C and D, and `Spec.terms` and `Spec.start` raise, so they never fall into Robot A's 100 USD terms and no setup step can start them. Their START, with the owner's code, comes with their cards (S151e); it also writes their demo's own limits (`trend_cd.own_limits`), which part 2's text placed at the setup.
4. **What their terminal must say before anything opens** (C and D only): that its bridge is bound to its own demo (`only_account`, reported since bridge 15), its login's fingerprint, and that no other terminal reports that login now. The account opens once and for good on the login it reads: its name cannot be opened again, and any other login there later is a security alarm, which stops every account's new trades (R15), Robots A's and B's included.
5. **To replace C's or D's demo later:** disable its account first, then bind the bridge to the new demo. The name `exness-demo-4` or `-5` cannot be opened twice, so a new name needs a release. Set a new demo's balance to 10,000 before binding its terminal: money added after its account opened is an accounting difference until the owner accepts it.
6. **Whose account a terminal is signed in to** is now named by its adapter (`HOLDERS`), for every robot; Robots A's and B's texts about each other are unchanged.
7. **The warm-up knows Robots A and B only** (`warm.WARMED`); C's and D's reads come with their step. `LANE_CONNECTIONS` stays 2: nothing new uses the robots' lane.
8. **The 05:00 UTC report is two messages,** the robots', then health, accounts and briefing, each cut on its own, so four robots never push the health lines out. The outbox does not try the second before the first was tried; then both are retried in step, inside the watchdog's 15 minutes. For the watchdog a report's two messages that failed are one failure (the owner's decision of 2026-12-23: one lost message is no alarm); on System health "Morning report" is the robots' message.
9. **Not automatic, as for Robots A and B:** the owner's own hand proposal, with their approval, can still name C's or D's demo once it is open.
10. **Robots A and B unchanged:** a golden file captured on S151c (af80e27) before the first edit pins their set-up values.
11. **Reviews:** an independent check of the plan before the code (three findings built in: 4, and the report's two in 8), then three independent reviewers of the code (dormancy, real accounts and money; Robots A and B and every caller; the report and the outbox) with an adversarial verifier: no P0, P1 or P2; one P3 fixed (the status line said a check was running when it had passed and the balance was the reason).


## Addendum (S151e1, 2026-12-28): Robots C's and D's step; still no START

C and D can decide, size and send their orders. Nothing can start them: no route calls `trend_cd.start`, so no run of theirs can exist until the next part (their START and cards) is released.

1. **A step of its own** (`gold/trend_cd_step`), beside Robot A's. This changes the S151c addendum, which planned to move A's step into shared code: A's sizing, day, edge and governor branches are the riskiest lines for "A exactly as today", and C and D need almost none of them. What both do alike is the same code: the reading, the levels, the order's and the exit's text (`trend_test._entry`, `_exit`, `lane_problem` take a label or a terminal's name; the defaults are A's words). The cost is a second copy of the order of the checks: **a change to A's rule must be made in both**, and a test holds A, C and D to the same side, price, stop and target.
2. **The order of the checks:** its run; the candle not decided yet; closed after its START; its own demo (the last guard); its stop for good, latched even without a price; the price; the reading; the 24-hour exit; equity unknown; stopped for good; its controls, stopped or paused; the lock after losses in a row; stopped for today; the news guard; no signal; one trade at a time; shorts; the fast path; its own terminal's price and volume step; its size; room left today. Then the same risk checks, approval and second look before sending as every robot (R01 to R20).
3. **The price** is terminal 2's, as A's; the market data's own when terminal 2 is silent. Its own terminal must have a fresh price too; that one is written into the trade's details (`own_price`), never into the shared quotes. Its bridge never fills past the limit, so a price that differs is an order not filled.
4. **A first, then C, then D** (`gold/jobs.cd_now`, after A's step in every round). Two guards, both in the worker's memory, with no lock and no statement added to A's step:
   - a candle A has not decided on yet waits for A, at most 3 seconds (`A_FIRST`). **If A runs but its step ends without a decision, C and D go first** and A may decide after them: A as today, but not "A first". If A's step itself hangs (its database transaction stalls), they wait as long as it does, as every run asks A first; they are then late or miss that candle, and nothing is sent late;
   - C and D pass while another run's step of A, C or D began less than 3 seconds ago.
5. **Robot B never waits behind them.** The 1- and 15-minute candles complete at the same moment, so before C and again before D a new 1-minute candle is given to B first.
6. **Each sends only its own order** (`execute_intent`), within one second of its own decision (`send_within_ms`), and one's fault stops neither the other nor A and B. Left as it is: `execute_approved` (A's, B's and the trading cycle's) sends every approved entry, so in an overlapping run it can pick C's or D's order up, once, never twice, and then waits for that terminal's answer (at most 25 seconds) before its own.
7. **A terminal that takes an order and does not answer** holds that run of the loop for up to 25 seconds; the next run starts 5 seconds later and goes on.
8. **A candle that closed before its START** is recorded as a WAIT and not traded: a START at 10:07 does not take the 10:00 signal at another price.
9. **The lock after ten losses in a row** (R08; the owner keeps it for both, 2026-12-28) is said as a plain WAIT, told once a run.
10. **The warm-up** warms Robots A and B exactly as before (both connections, both rounds, 10 seconds at most), then the first of C and D that runs (both ask the same statements). No read of theirs starts after the 8th second, and PostgreSQL ends any statement of theirs after 400 ms (`Database.read_only(at_most_ms=...)`): the 10-second limit does not cancel them, as that would close a connection A and B were just warmed on. Only a database that hangs is left, 10 seconds later, so the worker always starts.
11. **Robots A and B unchanged, proven:** their story in eleven chapters, told through the real `gold.sim_tick` handler on S151d's code (captured before the first edit, and again on that same code after the recorder was corrected; `golden_s151e_robots_a_b.json`: decisions, orders, approval packets, messages, statuses, bridge commands and every statement up to the hand-off), is the same with C and D absent, trading beside them, and failing at every step. Not in the story: A's day stop and day room and a missing volume step (untouched), Robot B's own holding, stops, refusals and exits (untouched), and A's silent, slow or old fast path: `trend_test.lane_problem` was edited (the terminal's name in its words), and `tests/trading/test_robots_c_d_step.py` holds A's words to what they were.
12. **Not measured:** the real times with four robots on production, the price gap between terminal 2 and terminals 4 and 5, and the web process's load with five trading bridges. To be looked at, read only, before the owner presses START.
