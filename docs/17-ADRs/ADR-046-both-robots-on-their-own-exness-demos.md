# ADR-046: Both robots on their own Exness demos; gold's market data from Exness

- **Status:** accepted, 2026-11-28 (S125).
- **Context:**
  - Robot B traded on terminal 1's HFM demo. Robot A was to trade on terminal 2's HFM demo, which has had no account since 2026-11-26.
  - HFM's terminal 1 was also the system's market data. Its prices and its 1-, 5-, 15-minute, 1- and 4-hour candles fed both robots' signals and Manual Trading.
  - The owner's real account is at Exness. On 2026-11-28 they chose Exness for Robot A ("Use an Exness demo"), then decided to "permanently migrate both Robot A and Robot B to Exness". They sign terminals 1 and 2 in to an Exness demo of each robot's own; the system must be ready, so that their connection is the only dependency left.

## Decision

1. **One terminal, one bridge, one demo and one account for each robot.** Each bridge is bound in the bridge computer's own config to its demo (bridge 17, `only_account`), and is silent while any other account is signed in.

   | Terminal | Bridge | Adapter | Account | Who |
   |---|---|---|---|---|
   | 1 | `exness-demo-1` | `exness_mt5_demo_1` | `exness-demo-1` | Robot B (`gold_m1`, the 1-minute rule) |
   | 2 | `exness-demo-2` | `exness_mt5_demo_2` | `exness-demo-2` | Robot A (`gold_trend_buy`, the trend rule) |
   | 3 | `exness-demo` | `exness_mt5_demo` | `exness-demo` | the owner's demo (tests the portal) |
   | 3 | `hfm-real` | none | none | the owner's real account, read-only |

   - Each terminal keeps its own token. That token syncs as either of the terminal's own two bridges: its robot's Exness demo bridge, or the HFM demo bridge it ran before the move (so the move never depends on the order of steps). It never syncs as another terminal's bridge.
   - `mt5_account_in_use` refuses the same MT5 account on two bridges.
2. **Market data from Exness** (`hfm_candles.FEED = EXNESS`).
   - Gold's prices and candles are Exness's (`CFD:XAU/USD@EXNESS`, source `exness_mt5_bridge`, Exness's server clock UTC).
   - They come from one bridge at a time (`mt5_bridge.feeds_market`): the first of terminal 1's, terminal 2's and the owner's demo on terminal 3 that has reported within 15 s.
   - The candle history is paged from that bridge. It is asked every 10 minutes while the newest 15-minute candle is over half an hour old, then once an hour. Paging the lab's years of history is off, so as to spare the terminals' one MT5 thread for orders.
   - Gold's trading week is still New York + 7 hours (`week_clock`).
   - HFM's own accounts keep HFM's prices for as long as their terminal reports them.
   - The rules read these candles as they read HFM's. Robot B's 1-minute model was measured on HFM's candles, so on Exness it is labelled as measured on HFM, and its learning card (ADR-045) measures it on Exness.
   - HFM's stored history is kept.
3. **Each robot sets itself up** (`gold.robot_setup`, one spec per robot). While a robot's own demo account is not open:
   - its terminal must report its own Exness demo in USD;
   - once gold's market is open, its safety check runs (the broker contract);
   - its account opens.
   - With the owner's START when ready (their code, once per robot), the robot then starts by itself in learning mode on its demo. Robot B's terms: 100 USD, 2 a trade, 6 a day, 20 in all (since S134, ADR-047: 10 % of its balance a trade, by the owner's choice of 2026-12-04). Robot A's: 100 USD, 30 a trade, 30 a day, 60 in all, its demo's stop 60 % below its best.
4. **The HFM demos retire, only by the owner's START** (S128: "do not silently switch Robot B from HFM to Exness").
   - A robot's own Exness account merely opening changes nothing on its HFM demo.
   - Once the owner's START has the robot running on its Exness account, its HFM run opens nothing more. It is PAUSED while a trade of it is still open there (the broker holds that trade's stop and target), then it ends.
   - That HFM account is then DISABLED (`accounts.disable`): its books are kept, and it is no longer reconciled or traded.
   - The HFM terminal slots stay, for the connections saved on them, and take no new account.
5. **Unchanged:**
   - learning mode (ADR-045);
   - every risk check;
   - the owner's real account (read-only; portal execution LOCKED, ADR-038);
   - the owner's own Exness demo on terminal 3;
   - no live adapter.

## Consequences

- Until the owner signs terminals 1 and 2 in to their demos and their bridges are bound to them, neither robot trades.
  - Gold's Exness prices then come only from terminal 3's demo bridge, while the owner's demo is signed in there.
  - The pages say what is missing.
- Fail closed: a terminal signed in to another account than its robot's own is refused every order (`OTHER_ACCOUNT`), and its bound bridge reports nothing.
- S130: the HFM bridge a terminal ran before the move raises its alarms when the owner signs that terminal in to the robot's Exness demo (an account not its HFM demo). That program never reports again once the terminal's bridge is rebound, so those alarms (one is CRITICAL and stops every account) end when the terminal's bound bridge reports its own demo, and only after the old bridge has been silent for two minutes.
- The home page's HFM sections are hidden once the HFM demo account is disabled. The robots' card and the gold page show each robot's own Exness demo. The gold page has a START-when-ready button for each robot.
- Tests:
  - `tests/trading/test_robots_on_exness.py` (marked `exness_market`, the product's own setting): the candle feed and its failover; each robot setting itself up and trading only its own demo; the move; a terminal on another account.
  - The 0041 migration test.
  - The earlier HFM tests run with HFM's market data (`conftest._hfm_market_data`).
- The bridge computer's part (after the owner's sign-in), for each terminal:
  1. read the demo's fingerprint (`demo_fp.py`);
  2. rebind its bridge (`rebind.ps1`: bridge 17, the new bridge name, `only_account`; everything replaced is backed up first, and `undo-rebind.ps1` restores it).
