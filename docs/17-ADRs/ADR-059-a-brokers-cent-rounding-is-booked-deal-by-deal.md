# ADR-059: A broker's cent rounding is booked deal by deal

- **Status:** proposed, 2026-12-18 (S141i, the owner's decision that day: "record each trade's rounding exactly as Exness reports it, so this never stops Robot B again", right after S141g).
- **Context:** Exness prices gold to 3 decimals but books each closed trade's profit in whole cents; the books hold the exact result. Since S121 (2026-11-27) the check booked the difference as one sum, and only when nothing was open and the difference was under a cent. On 2026-12-18 two of Robot B's trades closed (07:30:42 and 07:33:22 UTC) and a third opened (07:35:02) before the next check ran with nothing open: their roundings (+0.004 and +0.008) made 1.2 cents with a trade open, then 1.0 cent with nothing open. The check failed from 07:35 UTC on, R03 refused Robot B's new trades (07:41 and 07:48, and every one after), and nothing could clear it but the owner accepting Exness's balance with their code. Exness's own differences on Robot B's last 20 closes (2026-12-17 and 18) ran from 0.006 below to 0.008 above the exact result (-1.698 credited as -1.69), never a cent: trades that close within one check add up.

## Decision

1. **Each closing deal's rounding is booked once, as Exness reports it** (`reconcile._book_deal_roundings`): the profit Exness booked for the deal against the exact result of Exness's own prices for it, the deal's price against its position's opening price, times the ounces (`HfmBridgeAdapter.deal_roundings`). Open trades or not. One balanced ledger transaction per deal (`ADJUSTMENT_RECONCILE`, `venue_deal_rounding`, the deal's ticket as its reference, so never twice), labelled with both amounts.
2. **Only a rounding** (`reconcile.bookable`): a profit in whole cents, less than a cent from the exact result. A cent or more is a real difference: it is not booked, and the check shows it as before.
   MT5 reports money as a double (-1.93 came as -1.9300000000000002): within a billionth of a whole cent it is that cent (`mt5_bridge._money`).
3. **Only the system's own deals the books hold as a fill recorded after the books last equalled Exness's balance** (`reconcile.books_equal_since`: the start of the latest check that passed, the last S121 sum or acceptance by the owner, or the account's opening). Each of these moments is its time and its ID: a trade that closes in the very instant a check began, after it, is told from one before it by the IDs, which only increase (Qodo's review of PR #15). A fill from before then has its rounding in the books already (the S121 sum, or the owner's acceptance): it is never booked again. A trade the owner made by hand is theirs and is booked as Exness booked it (S59): no rounding. A deal whose position was not opened by one deal of the same gold in the bridge's report is left out.
4. **The S121 sum stays**, after the deals: with nothing open, a difference under a cent that the deals could not tell is still booked, as before.

## Consequences

- Trades that close within one check no longer stop a robot: the books equal Exness's to the cent at every check, with trades open (`tests/trading/test_deal_rounding.py`, the morning of 2026-12-18 replayed: without this, the check fails on 1.2 cents).
- The money is the same: Exness's balance was always the truth; it is now matched deal by deal instead of once flat.
- Nothing else changes: every rule (R01-R20), limit and check; no migration (the ledger's own transaction kind and its idempotency per reference).
