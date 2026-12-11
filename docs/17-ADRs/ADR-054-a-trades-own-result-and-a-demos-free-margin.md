# ADR-054: A trade's own result, and a demo's free margin

- **Status:** proposed, 2026-12-10 (S141b). Decisions 1 and 2 change what the robots count and what Robot B may open, so they go live only with the owner's OK.
- **Context:** faults in how trades are recorded and allowed, three found while answering Qodo's review of PR #8 and one by this slice's own review. All are older than S141.
  - **The books hold one average cost.** An account's position in gold has one average entry price (`fills.apply_fill`), and a trade's review took its result from it. With two trades open at once, a part of one's result was written to the other: ounces bought at 4100 and 4104, the first closed at 4101, read as 1.00 lost instead of 1.00 won. The total was always right. Of the robots' 17 closed trades up to 2026-12-10, two overlapped (2026-12-08); each was recorded 0.021 USD off, and no win or loss changed places.
  - **The books hold a demo CFD as if paid in full** (ADR-028), and the cash check (R07) read their cash. With 1 ounce bought, that cash is about 3,700 USD below zero, so a second BUY was always refused: three times since 2026-11-30 ("needs 7.56 … free cash is -3684.83"). With 1 ounce sold, it is as much above zero, so for a second SELL the check said nothing. Robot B's rule allows two trades open.
  - **The review was written for a BUY** (QNT-11), and SELLs came later (S66). For a SELL it recorded the entry's price as the exit's, and the parts of its result and its entry slippage with the wrong sign. The result in USD was right.
  - **Nothing refused a trade against an open one.** Exness's demos are hedging accounts: a SELL beside an open BUY is a second position there. The books hold one direction (`fills.apply_fill`), so that fill would never be booked: the position would be missing from every count, and its alarm (`accounting.direction`) blocks every account (R15). A SELL beside a BUY was refused only by accident, by the cash check above; a BUY beside an open SELL was let in. It never happened on production.

## Decision

1. **A trade's result is its own** (`fills.own_result`): its own fills alone, booked by the same arithmetic as the books (`fills.book`, one function for both). A trade that was alone in its market has the very figure it had before, to the last decimal. What the books realized on it is kept beside it (`actual.realized_in_the_books`). The books themselves do not change: the position, its average cost, the cash and the reconciliation.
2. **On a demo with CFDs on margin, R07 judges the free margin:** the account's equity, less what its open positions and its resting entries hold back at the risk policy's leverage (`margin_for`). A BUY and a SELL hold back the same. With its equity or a price unknown, the check is UNKNOWN and nothing opens. Everywhere else, real money included, R07 still needs the trade's whole value in free cash.
3. **The review is right for a SELL:** its exit is the orders that closed it, its parts and its slippage have a SELL's signs.
4. **A short counts against the real-money cap (R20) as a long does.** It was left out. Real trading stays off; no account can reach this check today.
5. **An account holds one direction at a time in a market** (R12, for every account, the owner's demo and real money too): an entry against an open position is refused, and one while the positions are unknown is not judged safe. Exits and stops are not touched. Robot B's decision says it plainly first: "WAIT — a BUY is open: it holds one direction at a time".

## Consequences

- **Robot B** may open a second BUY beside an open one, as it already could a second SELL. Its other limits are unchanged and still judge it: two trades open, its size, the loss if every stop is hit, the day's loss limit, 5 filled trades a day.
- **A trade against an open one** waits until that one is closed, on every account. The page for trades by hand still says "a hedge" beside such a trade; its order is refused with the reason.
- **Robot A** holds one trade at a time: nothing changes for it.
- **The robots' counts** (losses in a row, won and lost, R, the learning card, the Cent book) are each trade's own from the next closed trade on. Past reviews are append-only and stay as written.
- **When to release it, or roll it back:** only while no account holds an open trade that was open beside one already closed. Two such trades reviewed by different versions would not add up to what the account made (each version alone does). The runbook's rule for any release (§8: nothing open on any terminal) covers it.
- **The training page** takes the exit price and the slippage from the fills, so past SELLs are right there too. Its "how far it went" columns read the trade's own broker's candles: they read HFM's alone, so every trade at Exness had none. The page of a SELL reviewed before S141b says that its parts are not shown, and that its result is the books'.
- **The owner's own Exness demo** has the policy's 50 times at most. An ounce holds back about 75 USD of its roughly 100, so a second ounce is still refused, bought or sold.
