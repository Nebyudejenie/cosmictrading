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

