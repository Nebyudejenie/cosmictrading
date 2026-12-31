# 18 — User Guide (owner / operator)

For the person who runs COSMICTRADING QUANT and approves trades. It describes the system as built on 2026-10-11: **paper trading only**. Nothing here can place a real order — there is no live broker, and the go-live gates are not passed.

## 1. First sign-in

1. The administrator creates your account with `cosmic admin create-owner` (it asks for a username and a password of at least 12 characters; nothing is passed on the command line).
2. Open the portal and sign in. The first time, you are sent to **Set up your authenticator**: add the key shown to an authenticator app (TOTP, 6 digits, 30 seconds) and enter a code. The key is shown once; reloading the page makes a new one.
3. Every later sign-in asks for a code. Privileged actions (approving a trade, changing the mode or risk limits, resuming after a stop) need a code from the last 10 minutes; the portal asks again when needed. Each code works once.
4. Five wrong passwords lock the account for 15 minutes. Sessions end after 30 minutes idle or 12 hours.

## 2. The command center (home page)

**Robots A and B come first (both on Exness since 30 Nov 2026).** The **Robot cockpit** shows each of them on its own Exness demo account, with virtual money:

- **Robot A** (the 4-hour and 1-hour trend rule) on Exness demo 2, and **Robot B** (the 1-minute rule) on Exness demo 1;
- for each: DEMO account, Exness connected or NOT REPORTING, MT5 ready, its status and why;
- its balance, today's trades, its open trade with the stop-loss and take-profit Exness holds, and its learning card;
- **Speed:** an order leaves for Exness within one second of its prediction, or it is not sent.

**When you change a demo's balance in your Exness Personal Area,** the books still hold the old money, so that robot's checks fail and it opens nothing new. The cockpit then says so and offers **Accept Exness's balance** (with your code): the books then hold Exness's balance, and the robot trades again within a minute.

**The menu, gold on Exness only (since 6 Dec 2026):**
- **Dashboard:** the robots and the statuses, each "yes" only on evidence.
- **Gold analysis:** gold's price and candles from Exness, read on 1-minute to daily candles, and BUY, SELL or WAIT with the reasons.
- **My Gold Auto-Trader:** your four robots (START, PAUSE, their limits and records), the SIMULATED 100 USD Cent book, and the simulation.
- **Manual Trading:** your real Exness account, read-only, with your PDF plan's next trade.
- **Exness demo:** your own Exness demo, where the portal's BUY and SELL are tested.
- **Broker connections**, **AI**, **Risk settings** and **System health**.

The rest is under **More**; the Binance pages are marked paused.

**Robots A and B, on My Gold Auto-Trader:**
1. **START** (with your code): the robot sets itself up on its own Exness demo (its safety check, then its account) and starts by itself.
2. **Learning mode on the demo:** it takes every signal by itself, all day (your choice of 14 Dec 2026: no daily number of trades). It stops for the rest of the day after losing 100 USD (Robot A) or 30 USD (Robot B), and starts again at 03:00 your time. Ten losing trades in a row lock its account: then it opens nothing more, unless a trade still open then does not lose. Otherwise only a higher limit, which you set with your code, ends the lock.
3. **Its size:** each robot sizes its own trades from its measured edge. While an edge is unproven that is a small probe: Robot B's smallest trade, and Robot A's 0.5 % of its money until 100 of its own demo trades show an edge.
4. **PAUSE** (no code needed): no new trades; open ones keep the stop-loss and take-profit Exness holds. **RESUME** (with your code) ends it.
5. On Telegram, press ☰ Menu (or type `/start`) and choose:
   - **Status:** everything on one screen.
   - **One robot's card**, **Open trades**, **Today**, **This week**, **Last trade**.
   - **Why (no) trade:** what the robot last decided and why, in plain words.
   - **Gold now:** the price, today's range and the trends the robots see. Facts, no advice.
   - **Robot race:** the robots side by side.
   - **System health** and **News windows**.
   - **Lesson of the day** (one question; press your answer) and **Explain a word** (or type `/explain spread`).
   - **Pause a robot:** its letter, then CONFIRM. No code, so it is fast. (Or type `/pause A`.)
   - **Resume a robot:** its letter, then your 6-digit code as a message of its own; the bot deletes that message at once. Any other message with a code in it is deleted too and does nothing: wait for the app's next one. It ends only a pause you made, and only while Exness holds every open trade's stop, no order is on its way and the robot's terminal reports its own demo. Anything else (a robot that stopped or paused itself) you decide in the portal. (Or type `/resume A`.)
   - **Emergency stop:** one CONFIRM button.
   - **Choose your messages:** switch trades, reports, the race and the lessons on or off, and choose quiet hours. Alarms and everything about safety always come. What you do not get in Telegram is on the portal, under Alerts. (Or type `/alerts`.)
6. **A lesson every day at 18:00** your time, with one question: press 1, 2 or 3 and the answer appears.

**Robots C and D (demo only).** They trade Robot A's rule on the same signals, just after Robot A, each on its own Exness demo with virtual money. Only their size and limits differ:

| | Robot C (terminal 4) | Robot D (terminal 5) |
|---|---|---|
| Risk a trade | 2 % of its balance, at most 200 USD | 10 % of its balance, at most 1,000 USD |
| Stopped for today after losing | 6 % of its balance at 00:00 UTC (or when another full loss would pass that) | 30 % of its balance at 00:00 UTC (the same) |
| Stopped for good | 50 % below its best | 80 % below its best |

Each has its own card on My Gold Auto-Trader, with these limits in USD now. A figure the system does not know shows as UNKNOWN.

**Robots A, C and D together.** They trade one rule, so all three can hold the same signal at once. Then one move of gold decides all three trades. While at least two of them hold gold, the **Dashboard** and `/status` on Telegram show them as one:
- whether it is the same signal, and how many ounces they hold together;
- **If every stop is hit:** what all of them together would lose, and each one's part;
- their result now, before any fee.

Each demo has its own virtual money: one robot's loss never touches another's. This is for you to see. It changes no trade and no limit. Robot B has a rule of its own and is not counted.
1. **START** (with a new code each time) works once its demo account is open. It uses the demo's whole balance. If START is refused, the card says why. Near a full minute the robots are deciding, so it may ask you to press again in about ten seconds.
2. **PAUSE** (no code): no new trades. An open trade keeps the stop-loss and target Exness holds, and still closes after 24 hours. **RESUME** needs a new code too.
3. **OFF** (no code): the run ends. An open trade keeps its stop-loss and target at Exness, but the 24-hour exit no longer runs. You can START again once that trade has closed.
4. **Stopped for today** ends by itself at 00:00 UTC. You do nothing. Usually three full losses in one day are enough: what is left of the day's limit is then less than one more full loss, and the card says so.
5. **Stopped for good** does not end by itself. Only a new START, with your code, begins again, and its best then counts from that START.
6. **Ten losing trades in a row** lock that demo's account (the number is in your risk policy). Neither RESUME nor a new START opens it again.
7. **Money you add** to its demo while it runs is not traded until you press OFF and START again.

**Robot race:** from the day C or D first starts, one Telegram message each morning shows the four robots side by side: balance, change since the start, trades won and lost, best and worst trade, and the deepest fall below the best. On Mondays a picture comes with it: one line for each robot. The change counts only what the robot's own trades made of the money it started with: money you add or take out, and your own trades on its demo, are not in it.

**Trade monitor** (open it from My Gold Auto-Trader, or under More): every open trade of your robots, read again every minute.
- **Now:** the result in USD, in R and in pips, how far the stop and the target are, and the best and the worst it has been. 1 R is what the trade loses if its stop is hit. A pip is 0.01 USD of gold's price.
- **Target before stop:** what became of past trades of the same rule that stood at the same place for as long. It was 3 to 7 points off on average on years it had not seen, so it is a guide, not a promise. For Robot B's trades it says "not calibrated": its rule was not measured for an open trade.
- **Why this size:** the lot, the USD at risk, the part of the robot's money, and the robot's own reason when it opened. A closed trade has the same line on its autopsy card.
- **On Telegram:** `/trades` shows it, and you are told once when a trade reaches +1 R, when it has gone three quarters of the way to its stop, and when a news window starts while it is open. Robots A, C and D take the same signal, so one message tells of all three. The "Trades" switch in `/alerts` turns these messages off too.
- It only watches. It moves no stop, closes nothing and changes no size.

**Trade autopsy** (open it from My Gold Auto-Trader, or under More): one card for every closed trade of your robots. It says what the robot decided and why, the market at that moment, the nearest big US news, how the order went, how far the trade went for and against you, how it ended, and one main label for why.
- **The labels, in your order; the first that applies is the main one:** OWNER ACTION (you closed it, or moved its stop or target), RULE NOT FOLLOWED, RISK, EXECUTION, DATA, NEWS SHOCK, LUCKY WIN. When nothing went wrong: NORMAL WIN or NORMAL LOSS. A normal loss is part of trading: it lost no more than planned.
- **Other causes** found are on the same card. Only the main label counts in a summary.
- **Every test shows its limit.** "Not judged" means that the fact is not on record; it is never guessed.
- A card never changes a robot. No AI writes it.

**Refused and missed signals** (a link at the top of Trade autopsy): one card for every signal of your robots that became no trade.
- **REFUSED:** a check or a limit of yours said no. Examples: the news guard, the daily limit, too much to lose on one trade, a stop for good (only the first signal after it).
- **MISSED:** the robot wanted the trade and nothing was filled. Examples: the order was too slow, Exness asked for a new price (a requote), the price had moved on, the terminal was silent.
- **What the price did after** says whether the target or the stop would have come first. It is SIMULATED: no order was sent, and a real one could have filled worse or not at all.
- **No card, only counted** in the week's table: you had paused the robot, a trade was already open, or its rule's own filters said no.

**Week by week** (the third link at the top of Trade autopsy): why each robot's week went as it did.
- **Closed trades, by cause:** one row for each label, one column for each robot: how many trades, their result after costs, and in R (1 R is a trade's planned loss). Each trade counts once.
- **The robot's own** leaves out a trade you closed, or whose stop or target you moved. Its money is still in the total.
- **Refused and missed signals** stand under it, by what stopped them.
- **The week before** and **The week after** show the other weeks.
- **In Telegram:** `/week` has the same in two short lines for each robot, and `/lasttrade` shows the last trade's whole card.

Pausing Robot A, or switching it off, does not stop C or D. On the **Auto-trader** page, the button **Stop all** does stop them too.

**The SIMULATED 100 USD Cent book:** Robots A's and B's Exness demo trades replayed on a 100 USD book at a real account's limits (1 % a trade for the first 100 trades, 2 % after; at most 3 % at risk at once; no new trade after a 6 % day). It is never an account and never trades: it shows what your 100 USD real account would have done with each robot's trades, and whether a real account would take them today.

**The simulation** (SIMULATED; nothing is sent to a broker):
1. Write **your amount** (for example $50). The simulation starts with it.
2. Choose **automation** (ON or OFF) and **permission** (Automatic, or Ask me first).
3. Press **Review, then START**. The next page shows what the system calculated from your amount:
   - the risk per trade (2 %), the most a day may lose (6 %), the most at risk at once (5 %);
   - the stop-loss and take-profit distances, the spread and the swap;
   - the size of a trade now, or why it would wait.

   **Advanced** lets you change any limit. Press **START** with your code.
4. The status says what it does:
   - **WAITING** for an opportunity (with the reason);
   - **RUNNING** with a trade open;
   - **PAUSED** (automation OFF);
   - **NEEDS ATTENTION** (a trade waits for your answer, the price feed is silent, or it has not decided for 3 minutes while the market is open);
   - **STOPPED**.
5. **Change your settings** at any time: they are saved in place, and the simulation keeps running.
6. **Automation OFF** stops new trades; open trades keep their stop-loss and take-profit. It needs no code; ON does.
7. With **Ask me first**, each trade waits on the panel for 5 minutes: Approve (with your code) or Reject. Telegram tells you, and never asks for your code for a trade.

When a trade would need more than your risk allows, it says "WAIT — Your selected trading amount is too small for this opportunity at your chosen risk level", and from which amount it would trade at your risk. Your amount and risk are never changed.

**The AI's second opinion.** When a free AI is switched on, it reads gold's candles and may stop a trade (WAIT), never start one. Until then the page says "AI: off" and the rules decide alone.

**Approvals:** trades are approved in the portal only, with your authenticator code there. Telegram alerts you, lets you reject a trade, pauses a robot and stops everything without a code. It asks for your code in one place only: when you resume a robot you paused.

**Gold analysis** also says whether now suits a trade (open, too quiet, too wild, too costly, or closed), which sessions are open, and when London and New York are next open together (gold's busiest hours, a habit and not a promise). News is not checked.

**Your own trades, made by hand in MT5:** trade by hand on your own demo whenever you like. Such trades are yours, kept apart from the robots' money:

- the panel marks them "(yours, by hand)", and a sell as "sell";
- one line gives what they have made or lost after costs;
- the system never touches them, and its limits and results do not count them;
- "Is my money protected?" does count them: a trade of yours without a stop-loss makes it "no", until you set one in MT5 or close it.

Do not close or change the robots' own trades by hand: the system treats that as a disagreement with Exness and stops new trades until it is understood.

**STOP ALL NEW TRADES** blocks every new trade at once; open trades keep their stop-losses, and starting again needs your code. A stop-loss is not a guaranteed limit: when gold jumps past it (at the weekend opening, on news), Exness closes the trade at the next price.

The paper rehearsals are folded below, marked SIMULATED and "not broker money": nothing simulated is shown as a broker account.

Then, top to bottom:

- **Authority banner** — the current mode. `RESEARCH_ONLY` (default): nothing trades. `PAPER_TRADING`: simulated trades only. `EMERGENCY_STOP`: no new exposure. Live modes do not exist in this build.
- **Needs attention** — anything that blocks trading or needs you: reconciliation not OK, orders in an unknown state, degraded protection, stale worker, open critical incidents, an open recovery checklist.
- **Market events and sources** — every price shows where it came from, when, and a label.
- **Pending approvals**, **tasks and research**, **system health** and **account health** — kept separate on purpose: the system can be healthy while an account is not.

## 3. Alerts

**Alerts** (top of the menu) lists everything the system wants you to know, unread first; the command center shows how many are unread. Each alert answers six questions: *what happened*, *what is verified*, *what is uncertain*, *the risk now*, *what was already done*, and *what you should do*. Mark an alert as read once you have dealt with it. Alerts appear here whether or not Telegram is set up.

**Every morning** (about 08:00 in Addis Ababa) Telegram brings a short daily report:
- first, your robots: for each, whether it runs, its balance at Exness, the trades it closed in the last 24 hours with each one's result in R and in USD, wins and losses, its record since START, what is open, and what kept its entries from the market (its daily cap, a risk check, the broker's answer, a terminal that is not reporting); then your 100 USD real account, SIMULATED;
- the mode and the system's health;
- each account on its own line (PAPER, TESTNET or DEMO), in its own currency, never added together;
- trades closed in the last day;
- whether any strategy qualifies.

Send `/status` for the health lines at any time. On Mondays a weekly report compares each account with the week before, and on the 1st a monthly report does the same for the month. Each lists trades closed, fees, the largest drawdown and how each figure is defined. Money you add to an account or take out of it is named on a line of its own: it counts neither as profit nor as loss.

**Operations → Workers → Backups** shows the newest backup and the last restore drill. An alert opens when a backup is late or incomplete, or a monthly drill is due.

**Fees.** Under **Risk policy → Fee per venue**, enter your real fee for each venue in bps (10 bps = 0.10 %), e.g. `BINANCE=10, EXNESS=0`. Proposals, the cost check and paper fills then use it. Venues you leave out are estimated at a cautious 60 bps. Take the numbers from your own accounts: Binance's fee page shows your tier, and MT5's History shows each Exness deal's commission.

## 4. What the labels mean

| Label | Meaning |
|---|---|
| `DELAYED` | Real public market data, not real-time. All market data in this build is DELAYED. |
| `SIMULATED` | Produced by the paper venue. Fills, balances and P&L in paper mode are simulated — never real money. |
| `STALE` | Older than its freshness limit. Anything that needs a current price is blocked. |
| `UNKNOWN` / `UNAVAILABLE` | The system does not know. Unknown never counts as safe: new exposure is blocked. |
| `ASSUMPTION` | A number the system had to assume (for example the 60 bps fee estimate) because the real value is not confirmed. |
| `VERIFIED` / `INFERRED` / `CONTRADICTED` | For research claims: checked by code against data / stated by AI or reasoning only / contradicted by data. |

## 5. Paper trading, step by step

1. **Operations → Paper account**: create an account (for example `paper-binance`), keep **Prices from: BINANCE (USDT)** and give simulated capital (for example 10,000 USDT). Fills are simulated against Binance's own prices. Coinbase and Bitstamp are being retired (ADR-027): the old `paper-main` uses Coinbase prices, so close its position before Coinbase is switched off.
2. **Operations → Authority mode → Switch to**: choose `PAPER_TRADING`, give a reason and press **Switch mode**. If your last authenticator code is more than 10 minutes old, the form asks for a new one.
3. **Portfolio → Reconcile now** (or wait for the worker): new exposure is blocked until the account's reconciliation is `OK`.
4. **Approvals → Create a manual proposal** (or wait for a research mission to propose one). Fill in the terms: instrument, quantity, limit price, a price band, maximum slippage, an optional stop and take-profit, and the reasoning — summary, thesis, strongest counterargument, red-team view, scenario, invalidation, entry conditions.
5. The system runs 18 deterministic risk checks for a buy. Two of them, added on 2026-10-16, limit how many positions an account holds at once (3 by default) and how much it could lose if every stop were hit (3 % of equity by default; a trade without a stop counts its whole value). Change them under Risk policy. If any fails, the proposal is `NON_EXECUTABLE` and the page says exactly which check failed and why (for example "R10: cross-venue check unavailable", "R03: reconciliation is UNKNOWN"). Nothing can override a failed check.
6. **Review** an executable proposal: the plain-language summary comes first, then every term — costs (fees are an *assumption*), estimated maximum loss with its warning, market data at proposal time, the checks, the management plan and the actions the system will *not* take.
7. **Approve exact trade**: you confirm a short-lived challenge bound to this exact packet. Approval is single-use; it expires; any change to the terms needs a new proposal and a new approval.
8. The worker re-checks risk immediately before submitting. If anything changed (price outside the band, data stale, limits, mode), it does not submit and tells you why.
9. **Orders** shows each step with its source: `LOCAL` (our request) or `BROKER` (venue confirmed). "Submitted" is not "filled"; only a broker-confirmed event counts.
10. After a fill, the protective stop is placed as a separate order (there is no atomic bracket). A stop is **not** a guaranteed maximum loss: prices can gap past it, and a stop-limit may not fill.
11. **Closing a position:** on **Portfolio**, give a reason next to the position and press **Propose closing**. You get an ordinary proposal to approve:
    - It sells at once or not at all (IOC), 0.1% under the bid.
    - Approving it cancels the position's protective stop first, then sells.
    - If the sale doesn't fill, the stop is placed again automatically.
    - It never sells more than you hold.

## 5a. Trading on Binance's test network (virtual funds)

Binance runs a test copy of its exchange (the Spot Test Network) with free, virtual money. Orders there meet Binance's real matching engine, so it is the step between paper trading and any real account. Everything about it is labelled **SIMULATED**.

1. **Key** (done 2026-10-15). On testnet.binance.vision, the server's public key (Ed25519) is registered, and the API key Binance showed is saved on the server (runbook §9). This kind of key has no "secret key".
2. **Check** (passed 2026-10-15). The administrator runs the contract check. **Operations → Binance test network** shows `SUCCESS` with the key's fingerprint, or `FAILED` with the reason.
3. **Open the account.** Same card: choose an alias (for example `binance-test`) and how much USDT it manages, at most what the test account holds.
   - The rest of the test account's money is shown as *unmanaged*: it is counted when balances are checked, but never traded or included in equity.
   - If opening is refused, the reason appears under Incidents.
4. **Allow it in the risk policy.** Open **Risk policy → What may be traded**. Add `, SPOT:BTC/USDT@BINANCE_TESTNET` to `allowed_instruments`, `, BINANCE_TESTNET` to `allowed_venues` and `, USDT` to `allowed_quote_currencies`. Give a reason and a fresh code. Without all three, the page tells you which one is missing.
5. **Propose, approve, watch.** Use **Approvals → Create a manual proposal** with that account and instrument, then approve as in section 5.

Differences from paper:
- Binance takes a buy's fee in the coin you receive. Buying 0.004 BTC leaves 0.003996 BTC (at 0.1%); the cost per coin includes the fee.
- Binance only trades whole steps (0.00001 BTC). Stops and exits use whole steps, and a leftover smaller than one step ("dust") stays on the account. Nothing tries to sell it.
- Binance resets the test network about once a month. The account then fails its balance check and stays blocked (safe); retiring it is not built yet.

## 5b. The robots' Exness accounts (MetaTrader 5)

Exness is reached through MetaTrader 5 on the Windows virtual machine: one terminal for each account, each with a small program beside it, the **bridge**, bound to that one account:

- terminal 1: Robot B's Exness demo;
- terminal 2: Robot A's Exness demo;
- terminal 3: your real Exness account, read-only (its bridge refuses every order), and your own Exness demo;
- terminal 4: Robot C's Exness demo;
- terminal 5: Robot D's Exness demo.

Keep MT5 signed in and the bridges running. If one stops, its robot shows NOT REPORTING and nothing new is sent. **Broker connections** lists your accounts and the terminals, each as Exness reports it.

What is different at a broker:
- **These are CFDs.** You hold a price contract, not metal. Gold may be held on margin on the demos, within the limits of your risk policy.
- **Stops.** Each trade's stop-loss and take-profit are held by Exness with the position, even when the bridge or the computer is offline. When touched, the trade closes at the market price (it can fill past the stop in a fast market).
- **Costs.** The spread at every trade, and the overnight swap, booked as fees.

### The 100 USD robot

Your real account will start with 100 USD, so **My Gold Auto-Trader** offers one button, *Start the 100 USD robot* (it needs your code). The robot then trades 100 USD on Exness's live gold prices, from 0.01 ounce: 2 % (2 USD) a trade, profit target at twice the risk, buying and selling, by itself.
- It has its own account, limits and records. Your robots' Exness demos and their trades are never touched.
- The emergency stop halts it like every other robot.

It is marked SIMULATED: nothing is sent to a broker until a 100 USD Cent account is connected.

Its rules, as you set them on 10 Nov 2026:
- **The most a trade can lose:** 2 USD, counting the spread, an estimated slippage at both fills, and any commission.
- **The profit target:** 4 USD, twice the risk.
- **The most a day can lose:** 6 USD. A trade that could pass it does not open.
- **Losing trades in a row:** after 3, the robot pauses itself and tells you. It trades again when you switch automation ON.
- **One trade at a time,** and never a bigger trade after a loss.
- **When it does not trade:** when the size or the stop cannot be calculated, it waits and says why.

## 6. Emergency stop

**Operations → Emergency stop** (or on Telegram: ☰ Menu → 🛑 Emergency stop, or `/stop <reason>`; then CONFIRM). It immediately blocks all new exposure, revokes unconsumed approvals, cancels unfilled entry orders and starts a reconciliation. It does **not** close positions or cancel protective stops.

To resume: the recovery checklist must be complete (every account reconciled after the stop, no unknown orders, critical incidents acknowledged), you confirm that you reviewed positions and protective orders, give a reason and a fresh code, and choose a mode no more permissive than before the stop.

## 7. Risk policy

**Risk policy** shows every limit with what it measures, its currency, boundary, and what happens when data is missing. Changing a limit creates a new immutable version (needs the capability, a fresh code and a reason). Approvals made under the old version must be re-approved. Leverage, short selling and market orders cannot be enabled.

## 8. AI

AI is optional and free-only. Without provider keys (the current state), research missions pause at the narrative step (`WAITING_FOR_AI`) and no AI-researched proposal is made; prices, risk checks, approvals, orders and reconciliation all work without AI. To enable a provider, an administrator adds its key as a secret file, then you attest its free status and approve specific free model IDs on the **AI** page. Any sign of billing disables the provider.

## 9. What you cannot do (yet)

- **Trade real money:** no live broker adapter exists and live modes can't be selected (B-06/B-07). Binance's test network (virtual funds, section 5a) is the step before that. Exness is blocked until its API documentation and a demo trading account are available.
- **Use AI-written research:** no free AI keys are configured yet (B-04). The strategy library (section 12) works without AI.

The staging portal is at `https://staging.cosmictrading.bond` (behind Cloudflare Access), and Telegram is linked.

## 10. Searching research

**Search** finds research claims (each marked VERIFIED, INFERRED or CONTRADICTED), mission reports and — if you can read accounts — proposals. Use plain words, "quoted phrases", OR, and -word to exclude. Search covers stored research, not live prices.

## 11. When something looks wrong

Use the **Audit** page: every proposal, decision, order step and mode change is recorded in a tamper-evident log, and `cosmic audit verify` checks it. `docs/15-operations-runbook.md` lists the first actions for each incident type.

## 11a. The auto-trader: what to expect, and the market radar

- **Before you start:** on **Auto-trader → Start** (or **Change money or settings**), enter your money and care level and press **Show my plan**. Under **What to expect**, the auto-trader's own rule is replayed on the last 12 months of hourly prices with exactly that plan. You see:
  - what it would have made or lost;
  - how often it traded and won;
  - its typical win and loss;
  - its worst losing streak and deepest drop;
  - each month and each market.
- **Read it as a rehearsal, not a promise.** A rule that made money last year can lose next year, and a loss is shown just as plainly. The costs are assumptions; open **How this was tested** for every detail.
- **Start with $100 (since 24 Oct 2026):** the menu item **Start with $100** explains, in plain numbers, what $100 can do in gold and starts a rehearsal: 100 USDT of simulated money on Binance gold prices, treated exactly like your real $100 will be. First set your Binance fee under Risk policy. The rehearsal decides once a day, risks at most 2 % of its money a trade, and stops for good at 80.
- **Two rehearsals to compare (27 Oct to 6 Dec 2026):** besides Binance gold, a second $100 rehearsal ran with a Cent account's terms (tiny 0.01-ounce trades, no commission, the nightly swap charged). Since 6 Dec 2026 the SIMULATED 100 USD Cent book on My Gold Auto-Trader shows that from the robots' own Exness trades; the old rehearsal's records are kept. Gold closes at weekends, so a Friday signal is acted on at Monday's open.
- **Your choices after the audit (since 3 Nov 2026):**
  - **A missed morning is tried again:** if the 03:00 decision is refused only because some data was not there yet, it tries again each hour that day; you are told once.
- **Daily rules (since 24 Oct 2026):** on the setup page you can choose **daily bars** instead of 1-hour bars. A daily rule trades a few times a year and holds for weeks, so fees weigh much less; with $100 that matters most. It decides once a day, around 03:00 in Addis Ababa, and trades by itself (it cannot ask first, because the proposal would expire while you sleep). **What to expect** then replays the rule over up to five years of daily prices.
- **Your risk policy comes first (since 24 Oct 2026):** besides the auto-trader's own limits, every trade passes your risk policy, which applies to the whole account. The auto-trader now makes a trade smaller rather than have it refused. The setup page tells you where the policy is stricter at your money, and which value to set. The most important one: after **4 losing trades in a row** (max_loss_streak), the policy refuses every new trade on that account until you change it. "What to expect" now shows this too.
- **More than one auto-trader:** each paper or demo account can run its own, for example a demo account on 1-hour bars and a $100 rehearsal on daily bars. The auto-trader page lists them; each is changed and stopped on its own.
- **Half size after a bad run:** after five losing trades' worth below its best result, the auto-trader risks half as much on each trade until it recovers; Telegram tells you when it switches.
- **Every morning on Telegram:** the daily report ends with your auto-trader's state and result, the rule competition's verdict and leader, and gold's price and trend.
- **Deciding a trade:** every proposal to buy shows "Should I take this trade?". It checks:
  - whether the rule has proven itself in the competition;
  - whether the trade goes with the daily trend;
  - whether it is a busy trading hour;
  - whether the spread is normal right now;
  - how much of the risk the costs eat;
  - how big the trade is for your account.
  Many ❌ marks mean waiting is the better choice. It is a guide, not advice.
- **The total loss stop:** besides the daily stop, the auto-trader switches itself off for good after losing ten trades' worth (10 % of your money at Normal). It never starts a trade that could take it past that. If it stops, the page says STOPPED ITSELF; start it again only when you want to.
- **Ideas and the race:** the competition page also has "Ideas from the research" and "The forward test: the race on new prices". Ideas count only on prices after 23 Oct 2026, so the race is free of hindsight. Check it every week or two.
- **The rule competition:** **See the leaderboard** on the auto-trader page shows every published rule tried the way the auto-trader would trade it. Each rule is chosen on older prices and checked on newer prices it never saw, then scored on new prices from 23 Oct 2026.
  - **PROMISING:** it made money on the unseen prices, but not clearly beyond luck.
  - **QUALIFIED:** it passed every test.
  - **EARNED:** it is qualified and also made money forward. Only an earned rule can be suggested for your auto-trader, and you decide.
- **The radar:** each market on the auto-trader page has a chart of its last 48 hours.
  - **Waiting:** the dashed orange line is where it buys.
  - **In a trade:** the green dashed line is where it sells, the dotted line is your stop, and a dot marks where it bought.

## 11b. Gold

- **Open Gold in the menu.** (On Telegram, `/gold` is another screen: Exness's gold as the robots see it.) It shows:
  - gold's price and how it moved;
  - whether it is trending, and how wild it is today;
  - which trading session is open now;
  - whether one ounce fits your money.
- **"Why the auto-trader lost on gold"** replays its rule on the last year twice, with and without costs. It shows what costs took, how trades ended, which hours lost most, and how the trend mattered, in plain sentences.
- **"How to win on gold"** lists the levers. The biggest is cost: tell the system the real commission (MT5 → History → Commission column; then Risk policy → Fee per venue).
- **"Gold over the long run"** shows what buying a fixed amount every month and holding would have done. It is the bar any gold trading has to beat. It is a benchmark, not advice.

## 12. The strategy library (BTC and gold)

**Strategies** lists 100 published rules (moving averages, breakouts, momentum, mean reversion, volatility, volume, calendar effects, and five BTC/gold rotations). Each has its rule in plain words and its source.

**How they were tested:**

- Every rule is tested once, with its published settings and nothing tuned to our data. BTC uses Bitstamp BTC/USD daily since 2011; gold uses Binance PAXG/USDT daily since 2020.
- It is tested under two cost assumptions: Binance-like and Coinbase-like.
- The first year is skipped. The rest is split into an earlier "development" part and a later "validation" part.
- The question asked: did the rule's **timing** beat simply holding the same average amount all the time?
- Because 100 rules were tried, the best ones look good partly by luck. The **deflated Sharpe probability** corrects for that.

**Tiers:**

- **QUALIFIED:** the timing skill is significant after that correction, held up in validation, survives double costs, made at least 10 trades and fell less than buy-and-hold.
- **WATCH:** the timing was positive in both periods but isn't proven.
- **REJECTED:** everything else.

Expect few or none to qualify. That's the honest result.

**Switching a rule on (paper only):**

1. Open the rule, choose the instrument (Coinbase BTC/USD or PAXG/USD), give a reason and confirm with your authenticator code.
2. A WATCH rule also needs you to tick "forward test, not a proven edge".

At most 10 rules can be on at once. REJECTED rules can't be switched on.

**What a switched-on rule does:**

- After each daily close, if the rule turns long, it creates an ordinary proposal. The proposal shows the rule's evidence, its tier, its counterarguments and a protective stop at 3× the 20-day average daily range.
- That stop is required by the risk policy. It is not part of the tested rule, so results can differ from the backtest.
- When the rule turns flat, it proposes selling exactly what this rule bought. Approving that exit cancels the rule's protective stop first, then sells.
- Every trade still needs your approval of the exact terms.

**Gold notes:**

- Gold is held as PAXG: a token backed by one troy ounce of gold, with issuer and custody risk, and it can trade slightly above or below spot gold.
- Binance's XAUUSDT contract and Exness XAUUSD are leveraged products, outside the risk policy.

