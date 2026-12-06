# How to review CosmicTrading

You are an independent reviewer. Report findings; never push or rewrite code. The developer decides each fix, and asks you to review it again.

## What the system is

- Two robots trade gold (XAUUSD) on Exness DEMO accounts through MetaTrader 5, one terminal each:
  - Robot A: the 4-hour/1-hour trend rule, on `exness-demo-2`.
  - Robot B: the 1-minute rule, on `exness-demo-1`.
- A small bridge program beside each terminal (`bridge/`) carries orders and reports.
- The owner's real Exness account is connected read-only. It must never receive an order.
- Every money figure is `Decimal`. Simulated figures are labelled SIMULATED.

## Rank every finding

- **P0, critical:** a security hole, a wrong risk or size calculation, an uncontrolled order, or an order without its stop-loss and take-profit.
- **P1, blocking:** it prevents reliable demo trading or correct order execution.
- **P2, important:** a weakness in the strategy, prediction, market data, broker integration or trade management.
- **P3, quality:** maintainability, performance, duplication.
- **P4, optional.**

Each finding gives:
- the exact file and function;
- the problem;
- the evidence (a reproducible explanation);
- the impact on trading;
- a recommended correction;
- a test that proves the correction.

Report nothing without evidence.

## Check first

1. **The two robots stay apart.** Separate accounts, orders, trade records, learning records and statistics. One robot can never send an order with the other's account or configuration. Shared code must never mix their decisions or results.
2. **Sizing respects the real account.** Balance, the broker's volume step and minimum, spread, slippage, costs and margin are all counted. The size never exceeds the mandate's loss per trade, the policy's limits or the governor's multiplier. An unproven edge gets only the probe size.
3. **Every order is protected.** It carries its stop-loss and take-profit, held by the broker. A missing protection or an execution failure stops new trades and says so. A price that has moved is never chased.
4. **Probability is honest.** A model's confidence is never shown as a proven win rate without calibration. Demo learning results are counted in R.
5. **Risk checks fail closed.** Missing data, a stale price, a failed reconciliation or an unknown order state block new exposure.
6. **Nothing reaches a real account,** and no change raises the authority mode or enables live trading.
7. **No secret** is logged, printed, committed, or sent to a page, Telegram or an AI.

## Do not

- Reopen a resolved finding without new evidence.
- Suggest raising the 100 USD starting capital to hide a defect.
- Spend findings on cosmetics while a money-path question is open.
