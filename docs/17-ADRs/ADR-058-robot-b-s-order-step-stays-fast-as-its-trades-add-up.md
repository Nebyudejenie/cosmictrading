# ADR-058: Robot B's order step stays fast as its trades add up

- **Status:** live since 2026-12-16, 10:36 UTC, on the owner's typed "deploy S141f" (c0be3a4). They approved the slice on 2026-12-15 on these terms: "No rule, limit or safety check removed or weakened; the 1-second rule stays exactly as it is."
- **Context:**
  - Robot B's order must leave for Exness within 1 second of its decision, or it is never sent (ADR-028, S87: `decided_at`, `send_within_ms`; `HfmBridgeAdapter.submit` refuses it "too late"). The step that rule judges runs from the decision to the hand-off: the `bridge_commands` row its bridge takes the order from.
  - On production (read-only) that step grew day by day, and the orders refused "too late" with it:

    | Day (UTC) | Entries | Too late | Decision to order row, p50 / p95 | Decision to hand-off, p50 / p95 |
    |---|---|---|---|---|
    | 12-07 | 5 | 0 | 423 / 430 ms | 654 / 674 ms |
    | 12-09 | 10 | 0 | 468 / 536 ms | 695 / 825 ms |
    | 12-11 | 7 | 2 | 594 / 723 ms | 913 / 974 ms |
    | 12-14 | 5 | 0 | 626 / 689 ms | 889 / 977 ms |
    | 12-15 | 41 | 15 | 749 / 983 ms | 900 / 988 ms |
    | 12-16 (to 04:55) | 6 | 5 | 908 / 1,190 ms | one order sent: 900 ms |

    The hand-off's p95 cannot pass 1,000 ms: an order that would have taken longer was refused, not sent.
  - **Measured causes** (production's data, read-only):
    1. `hfm_demo._held_entries`, on every candle: three statements for each entry the robot had ever filled (`entry_available`). 13 ms with 1 filled entry (12-07), 213 to 228 ms with 23 (12-15), 274 ms with 32 (12-16): about 10 ms more for each trade, for ever. With no daily cap since 2026-12-14, Robot B made 41 entries in one day.
    2. The robot's edge (`edge.robot_b`, read by its sizing) was measured inside the order's second whenever ten minutes had passed since the last measuring: 82 to 166 ms, more as its scored setups add up.
    3. The robot's own results (`controls.results`), on every candle, were about to become the next one (found by this slice's independent review): 21 ms at 31 closed trades. PostgreSQL knows nothing of a key inside a JSON field, expected one trade to match the robot's run, and summed every trade's fills again for each trade, between about 20 and 300 of them: 163 ms at 250 on the test setup.
  - **The rest of the step does not grow with its trades, and its time is not the database's.** Production explained all 130 of the step's own reads on its own data (2026-12-16): 51 ms together. The rest is the many small round trips and the Python around them.

## Decision

1. **One read for what the past trades hold** (`proposals.available_by_intent`, joined by `_held_entries`). The tables are read a fixed number of times (orders twice, fills once, the trades twice) and summed by trade, and only trades that still hold something come back. It is value for value what `entry_available` gives one entry at a time: the entry's fills in its own direction, less every fill against it, less every fee paid in the base asset, less the unfilled part of every working exit order on it. Every check that reads the held entries reads the same numbers as before.
   - The first version tied a subquery to each entry. There is no index on an order's intent, so production's own query plan showed the whole orders table read once for every past trade. That would have slowed the step again, with the square of its trades. It was replaced before any release, and the gate now catches it.
   - The statement is built once, when the module loads: building it took 8 ms of Python a call on production, and running it 2 to 3 ms.
   - The sums are made once and kept (`MATERIALIZED`), whatever plan PostgreSQL chooses (added after the release, from the second independent review). After five runs of a statement PostgreSQL may settle on one plan for any values. That plan expects a single entry here, and could go through every trade's sum again for each entry. On production's data it did not (1.3 to 2.5 ms either way, read-only, 2026-12-16); now it cannot.
2. **The robot's own results are summed once** (`controls.results`). The statement reads the account's closed trades, and the run each belongs to is picked in Python instead of inside it. The same rows in the same order: compared on production with the old statement for all 36 runs of both robots, every row equal (21 ms became 5). Robot A, the cards, the reports and `/robots` read the same function and the same numbers.
3. **The edge is measured by the forward test's own job, outside the orders' seconds** (`gold_jobs.keep_edge_fresh`, called by `gold.predictions_score` every 5 minutes, 30 s off the candle closes): after a pass that wrote outcomes (the only thing the edge reads), or when the kept one is 4 minutes old (`edge.REMEASURE`). It is measured first and only then kept, so a failed read leaves the kept one. The step's own rule is unchanged: a decision that finds the kept edge 10 minutes old or older (`edge.FRESH`) measures it itself, as before. So a decision still measures it inside its second when none is kept yet (up to 5 minutes after a restart or a release), or when the job missed two passes, as every decision did before; that costs 47 ms now, not 132. The edge reads one statement now (`predictions.setups_record`), the same figures as `predictions.accuracy`.
4. **Nothing else changes.** Every rule (R01 to R20), limit, lock, audit record, order event and notification stays, and sees the values it saw before. The final check before sending (execution's own transaction: authority, intent, approval, account, policy, the account's books and the risk evaluation) reads the database afresh, as before. The 1-second rule is untouched: the same moment of decision, the same 1,000 ms, the same refusal.

## The speed gate (`tests/trading/test_robot_b_speed.py`)

Production's own path for Robot B (its Exness demo, learning mode, its own sizing, the risk policy of 2026-11-28 with Robot B's own limits, HFM's code dormant): 4 trades in a row, each closed by Exness at its target, the books flat and reconciled after each; a quiet quarter of an hour with the scheduled jobs run as they are registered; then 50, 100, 200 and 400 more past trades (copies of the last one; 400 is about two weeks of its trading); then one more trade. It fails when:
- **the step runs more than 160 database statements up to the hand-off** (157 as production ships), or more with the long history than without it;
- **any of its reads goes through more than 5 times the rows of its tables** at any of those sizes, by PostgreSQL's own account (`EXPLAIN ANALYZE`), both as planned for its own values and as planned for any values. One scan a past trade passes the count and fails here;
- **the edge is measured inside a step.**

Proved by putting each fault back: the old one-by-one reads (1,369 statements and 2.7 to 3.6 s with the 400 past trades), the first version's scan for every trade, the old results statement, and the edge's job stopping without a word all fail it.

**The time is printed, not asserted.** The owner's example was 0.4 s at p95 on the test setup. On this shared development machine the same statements took 0.5 to 3.7 s, and the step's own CPU 0.26 to 1.1 s, as other programs' load swung (load 1 to 9): a time limit there would fail at random and soon be ignored. The two counts do not depend on the machine. The emulated bridges run in the test's own process every 20 ms (on production on their own computer, posting to the web server); they are held still from the decision to the hand-off, so the printed time is the step's own.

## Consequences

- The number of statements in Robot B's step no longer grows with its trades, and none of them reads a table again for every trade. Some still read more rows as rows add up, a fixed number of times each: what the past trades hold (every account's orders, fills and trades), the robot's own results (its account's closed trades, also gone through in Python), the account's ledger entries, equity snapshots (288 a day) and audit events. They grow in a straight line, far more slowly than before. All of the step's reads took 51 ms together on production on 2026-12-16. Expected on production: about 0.25 to 0.4 s less a trade than on 2026-12-16, back to about 0.6 s from the decision to the hand-off, the level of 12-07 when no order was too late. The production report after the release (the step's p50 and p95, and "too late" per day) is the proof.
- A new statement in the step fails the gate until `STATEMENTS` is raised in a reviewed change.
- The values are proved in three places: on production's own 277 intents (read-only, 2026-12-16: all equal, though none held anything at that moment); after every trading test (`tests/trading/conftest.py`: for every intent, in one REPEATABLE READ snapshot, over every flow the tests drive: fees paid in the asset bought, shorts, partial and working exits, stops, hand closes); and the edge's job on its own (`tests/unit/test_forward_test_jobs.py`: measured again after outcomes are written or at 4 minutes, not before; a failed measure keeps the kept one; the decision's own 10-minute rule unchanged).
- **The step's fixed cost is not changed here.** An independent read of its statements (2026-12-15) found about 70 that could be merged into others, value for value (the same pair of quotes read twice, an order read back after each of its own updates, the same intent read three times). They touch the shared risk context and the order states, so each needs its own check and review: work for a later slice, if the owner wants it.
- Rollback: the previous release. Nothing is stored differently; no migration.

## Addendum, S141g (2026-12-17): the robots' own database connections, and a warm-up

The owner's decisions of 2026-12-16 ("warm up before the robots decide") and 2026-12-17 (its own small release, right after the news guard). Live since 2026-12-18, 09:37 UTC, on the owner's typed "deploy S141g" (7c10e25); the worker's first warm-up: 228 reads asked in 5.5 s, the 32 row locks refused as expected, nothing failed.

- **Why orders were still late after S141f:** from 2026-12-16 14:36 to 2026-12-17 13:26 UTC, 17 of Robot B's 52 entries were refused "too late", and 3 of Robot A's 4 signals of 12-17. The step's statements no longer grew, but most of them were new to the connection they ran on:
  - the worker's 5 connections are shared by all its jobs, and each keeps only its last 100 statements prepared, so the other jobs pushed the step's out;
  - every connection is renewed after 30 minutes, and then knows nothing.
- **Measured on production (read-only, 2026-12-17), the step's 130 reads:** 350 ms on a connection that knows them; 460 ms after other jobs used it; 600 to 690 ms on a new one. With room for 500 statements: 340 ms, also after other jobs. Two other explanations were tested and were wrong: the time since the last order, and connections opened all the time.

**Decision**

1. **The robots' step runs on its own connections** (`Database.own_lane`, the worker only: 2, at most 2 more). A step uses one at a time; there are two because one run of the robots' loop can hand over to the next in the middle of a step. Nothing else uses them; each keeps 500 statements prepared; the one used last is used next; none is renewed while it works (a broken one is replaced when it is next asked for). The same database, transactions, locks and checks.
2. **A warm-up before the worker's first job** (`gold/warm.py`): on each of those connections, one at a time as a step uses them, it asks what each robot's order asks, about its account's last order. Every transaction in it is READ ONLY (`Database.read_only`), so PostgreSQL itself refuses any write and any row lock: no proposal, approval or order can come of it. What fails costs only speed: a read that raises is named in a warning and the next one is asked, one robot's trouble never leaves the other cold, and after 10 seconds the robots start as before.
3. **Nothing else changes:** every rule, limit, lock, check and record, and the 1-second rule.

**The gates** run the robots' steps on those connections, as the worker does (`tests/trading/test_robot_b_speed.py`; Robot A: `tests/trading/test_robots_warm_up.py`). They fail when:
- a part of a step runs on another connection;
- a later order of Robot B runs a statement its connection has not prepared, whatever the other jobs ran in between;
- the warm-up writes anything, opens more than the two connections or closes one, or a part of it fails;
- the first order after a restart runs more than 32 (Robot B) or 28 (Robot A) statements its connection has not prepared: 28 of 157 and 24 of 152 as shipped, the writes first of all; 76 and 79 without the warm-up;
- Robot A's first order ever, on an account with no order yet, after a restart, runs more than 28 such statements: 24 as shipped, 45 with the warm-up as first reviewed.

**Found in review, before the release (2026-12-17):**
- Qodo (PR #14, P1): the warm-up asked about the account's last proposal. One that was refused has no approval packet, and the warm-up ended there. It asks about the last entry that became an order now.
- Qodo (medium): a read that raised was skipped without a word, and the log still said the robots were warm. It is named in a warning now (`robots_warm_up_incomplete`).
- Our own measuring: the warm-up held a connection while it asked the last reads on another, so it opened four, and the pool closed two of them: of the two left, one knew 100 statements and the other 7. Now it opens two, and each knows over 100. It also asked the fast path's read with a bridge version too old for it, so that read was never made.
- Qodo's second review (2026-12-18, P1): on an account with no order yet, the warm-up asked nothing about an order, so a new robot's first order still prepared 45 statements. It now asks the same reads about an id that is no row's: none found, and that is expected there only; the risk checks with a request of the account, its gold and BUY, the only parts of a request they read by.
- Qodo's second review (low): any write refused in the READ ONLY transaction was counted as an expected row lock. Only the four row locks may be refused now; any other refusal is named in the warning.

**What it does not do**

- It does not change the server's busiest hours (14 to 16 UTC, when the machine under it takes 5 to 8 % of its processor) nor a price that moves away. Estimated from the 17 late orders above: 3 to 6 of them would still have been late. The count per day after the release is the proof.
- An order's writes are not warmed: that would take a pretended order. The first order after a restart still prepares them.

**Cost:** 2 to 4 more connections to PostgreSQL (17 of 80 in use on production, read-only, 2026-12-17), and a few seconds (10 at most) before the worker's first job at each start.

**Rollback:** the previous release. Nothing is stored; no migration.
