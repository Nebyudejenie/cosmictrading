# 11 — UI and Telegram Experience

## 1. Principles

Decisions over decoration. Plain language first, details one click away. Every market value shows its timestamp and freshness label. Every simulated value shows `SIMULATED`. A blocked item is shown as blocked with its reason, never hidden behind a green aggregate. Application health and trading-account health are separate panels. Every control performs a real action and shows loading (form disabled on submit), success, failure and disabled states; there are no decorative controls or invented metrics.

Implementation: server-rendered HTML (Jinja2), one CSS file, no JavaScript framework, no CDN assets, strict CSP. Charts are server-generated inline SVG from stored bars (no client library). Semantic HTML (`<main>`, `<nav>`, `<table>` with `<th scope>`), labelled form fields, visible focus styles, skip link, colour never the only signal (labels carry text), responsive single-column layout below 760 px, works with keyboard only.

## 2. Views (priority order, §11 / V6 §1824)

| View | Content |
|---|---|
| **Command center** `/` | Mode banner (mode, "Live order submission: DISABLED — no live broker configured"); what changed (recent market events, source status changes); what matters now (proposals awaiting approval with expiry countdown text, open incidents); verified vs inferred (latest mission report claim counts by status); contradictions; risks/incidents; work running/blocked/overdue (task counts); system health (DB, worker heartbeat, AI status, source freshness) separate from account health (reconciliation status, unknown orders, protection state) |
| Robots A, C and D together, on `/` | They trade one rule, so one move of gold can decide all their trades. While two of them hold gold: whether it is the same signal, the ounces together, the result now, and what all of them lose or win if every stop or every target is hit; under it each one's own trade, with what its stop costs in % of its own demo's balance. A total with a part that is not on record says "not known". Robot B and the owner's hand trades are not counted (CE-1) |
| Sources `/sources` | Registry with label, last success, last error, freshness limit, terms status; fetch-run history; NOT_CONFIGURED sources listed (coverage gaps) |
| Market `/market` | Watchlist with last price, bid/ask, spread, label, age; instrument page with SVG chart (complete bars), indicators, regime, cross-source deviation, instrument rules with provenance |
| Research `/research`, `/tasks` | Missions, task board by status, artefacts, reviews, reports |
| Strategies `/strategies` | Versions, backtests, walk-forward results with assumptions and disclaimer |
| Portfolio & risk `/portfolio` | Paper balances/positions (SIMULATED), exposure, P&L (realised/unrealised, estimated vs actual), drawdown, limit proximity bars with numbers |
| Trade monitor `/gold/monitor` | Every open trade of the robots, read again every minute: the result now in USD, R and pips, the distance to its stop and target, a drawing between the two with its best and worst so far, the chance that the target comes first (measured, or "not calibrated" with the reason), the price gap, the broker's own confirmation of its stop and target, the news window, why it opened and why it is that big. It only watches (TM-1, ADR-064) |
| Trade autopsy `/gold/autopsy` | One card for every closed trade of the robots (`?robot=A` for one of them): the decision, the market at entry, the nearest listed news, the execution, how far it went, how it ended, the result; one main cause label by the owner's fixed order, the other causes listed and not counted, every test with its limit (TA-1, ADR-063) |
| Refused and missed signals `/gold/autopsy/signals` | One card for every signal of the robots that became no trade (`?robot=A`, `?kind=refused` or `missed`): what it wanted, what stopped it, the market then, the nearest listed news, its order, and what the price did after it, marked SIMULATED; on top, this week's numbers with the ones that have no card (TA-2, ADR-063) |
| Trade autopsy, week by week `/gold/autopsy/week` | Each robot's week by cause (`?of=2026-12-21`: the week that date is in): its closed trades by main label with their result, the robot's own won and lost, and its refused and missed signals by what stopped them; nothing SIMULATED is added up (TA-3, ADR-063) |
| Approvals `/approvals`, `/approvals/{id}` | Queue; packet in plain language → detail tabs (evidence, counterarguments, risk checks, portfolio impact, costs, management plan, technical); confirm screen with exact terms and MFA field |
| Orders `/orders`, `/reconciliation`, `/audit` | Lifecycle with broker-confirmed vs local states, fills, reconciliation runs and items, audit search |
| AI providers `/ai` | Per provider: status, attestation and review dates, approved models, last success, rate-limit state, breaker, last error — never keys |
| Operations `/ops` | Kill switch (prominent), protection-only, recovery checklist, mode change form, go-live readiness, workers, jobs, incidents, resources |
| Settings | Risk policy (view + change with MFA + reason), Telegram linking, MFA |

## 3. Telegram (bot process; V6 §1823)

- Private chats only; group/channel updates are ignored. The sender's immutable `from.id` must equal a linked user's `telegram_user_id`; otherwise the bot replies with nothing actionable. Since T1 that user must also be the owner (§3.2).
- Linking: portal generates a one-time code (10 min) → `/link <code>` in a private chat. Since T1 only for the owner.
- Commands: `/start` (the button menu), the screens of §3.3 (`/status`, `/robots`, `/robot A`, `/trades`, `/today`, `/week`, `/health`, `/why A`, `/lasttrade A`, `/news`), `/pause A` and `/resume A` (§3.4), `/alerts` (§3.5), `/approvals`, `/stop <reason>` (kill switch, with a confirm button), `/help`; `/gold` still answers.
- Proposal message: plain summary — action, instrument, quantity, limit, account alias, key risk, expiry, status `PROPOSED` — with buttons `REVIEW DETAILS`, `EVIDENCE`, `COUNTERARGUMENTS`, `RISK`, `PORTFOLIO IMPACT`, `APPROVE EXACT TRADE`, `REJECT`, `REQUEST CHANGES`.
- `APPROVE EXACT TRADE` → confirmation message restating exact quantity, instrument, side, account alias, order type, price constraint and permitted exits, plus `CONFIRM APPROVAL` (callback carries an opaque challenge reference) → if TOTP-in-chat is enabled (default), the bot asks for the 6-digit code → server-side approval. Any free text such as "ok" is ignored for approval purposes.
- Status messages use explicit labels: `PROPOSED`, `APPROVED`, `SUBMITTED`, `ACKNOWLEDGED`, `PARTIALLY FILLED`, `FILLED`, `REJECTED`, `CANCELLED`, `UNKNOWN`, plus `SIMULATED` in paper mode.
- No secrets, keys, full account numbers or e-mail addresses are ever sent; account aliases only.
- If Telegram is down the portal remains a complete route; approvals are never inferred from another channel.

### 3.1 The robots on Telegram (S136, the owner's request of 2026-12-05)

- **Commands, and Telegram's command menu** (`set_my_commands`):
  - `/robots`: each robot's card, with Refresh and "Why no trade?" buttons. It shows status, balance at its broker, what a trade risks now, today, the open trade, the learning record and the last setup.
  - `/why` and `/status`: since T2 the bot's own screens (§3.3).
  - `/approvals`, `/stop <reason>` and `/help` as before. `/gold` still answers; `/trader`, `/rehearsal` and `/golive` say which portal page has their board (T1).
  - Since T1 the bot serves the owner only, and the buttons open their screens in the same message (§3.2).
- **The robots' own messages** (`notify/telegram/robots.robot_text`, for the robots' own demo accounts only) are short and plain:
  1. 🤖 sent: the robot, BUY or SELL, ounces, entry, stop, target, and what it can lose;
  2. ✅ filled;
  3. ⏭️ not filled, or ⛔ not placed, with the reason in words (a requote, the one-second rule, the price moving past the entry allowance); a close that was refused says that its trade is as it was, and a close done in part says "(part)";
  4. ✅/❌ the result;
  5. the learning card in three lines.
- They carry no order codes, environment tags or long decimals.
- A stop or target filling is said by the close message that follows. For Telegram it is recorded SKIPPED, and the portal still has it.
- Every other account's messages are unchanged.

### 3.2 The button menu, for the owner only (T1, the owner's plan of 2026-12-25; ADR-062)

- **`/start` shows the menu** (so does `/help`, under its text):
  - groups See, Understand, Learn, Control and Alerts, each shown once it has a button;
  - step 1: Robots now, Why no trade?, Status, News windows, Trades waiting for you, 🛑 Emergency stop; the others since then (§3.3).
- **A pressed button opens its screen in the same message**, with 🔄 Refresh and ☰ Menu under it:
  - an unchanged screen sends nothing, and the button says "Up to date";
  - a message too old to edit gets a new one;
  - a typed command always answers with a new message.
- **Screens** (`notify/telegram/screens`) only read (a READ ONLY transaction, at most 3 seconds a statement), fit one Telegram message (else "… more in the portal."), and say "Not done: this screen could not be read now…" when they fail. At most 30 a minute.
- **`/news`:** the next five news windows in the owner's time (UTC+3), a window open now, and the calendar's end.
- **Owner only:** anyone else linked is told "This bot serves the owner only." for every command and button. Link codes are made only for the owner.
- **Masking:** every message (answers, edited screens, alerts) shows a stored MT5 login, or any other bare number of 7+ digits, as "…" and its last four digits. Decimals, prices and the date in a trade code stay whole.
- **The menu's 🛑 Emergency stop** asks once, with one CONFIRM button valid 3 minutes (the owner's choice: no code, so it is fast).

### 3.3 What the owner can ask (T2 to T5, T7 and T9, the bot's plan; ADR-062, addenda)

| Screen | Command | What it says |
|---|---|---|
| Status | `/status` | One screen: for each robot, running or why not, its balance at Exness, today, its open trade, its last decision and why; Robots A, C and D together while two of them hold gold (CE-1); then the system's health, the gold price and the next news window |
| Robots now | `/robots` | The robots' cards (§3.1), with a button for each robot's full card |
| One robot's card | `/robot A` | Its rule in a sentence, what a trade risks now, its limits, its results today, this week and since its START, its worst fall |
| Open trades | `/trades` | Each open trade of the robots: entry, price now, result in USD and R, how far its stop and target are, and whether Exness holds both; its best and worst so far, the chance now, the price gap, and the news window (TM-1) |
| Today, This week | `/today`, `/week` | Each robot's result and together, the best and the worst trade; in `/week` also its trades by cause, and its missed and refused signals (TA-3) |
| System health | `/health` | What is red first, with why; the green ones counted |
| Why (no) trade | `/why`, `/why A` | Each robot's last decision in plain words; for one robot, its last six setups and what came of each |
| Last trade | `/lasttrade`, `/lasttrade A` | Entry, exit, result, and why it ended; under it the trade's whole autopsy card (TA-3) |
| Robot race | `/race` | The daily race's table now (T9), in the owner's time; before Robot C or D starts, Robots A and B, each from its own START |
| Gold now | `/gold` | Exness's gold as the robots see it (T5): sell and buy price, the price gap and its usual, the day's high, low and range, the open sessions, the 4-hour and 1-hour trends and the 15-minute momentum of Robots A, C and D, Robot B's own two trends, and what each robot waits for |
| Lesson of the day | `/lesson` | One of 30 fixed lessons a day (T7): risk, discipline, testing; an example on a 100 USD account and a question with three answers |
| Explain a word | `/explain spread` | One of 30 trading words in simple English (T7), with an example on a 100 USD account |

- **A robot's letter** is typed in any case (`/why b`, `/why robot b`) or pressed: A, B, C and D stand under each screen of one robot, the one shown marked, and Refresh keeps it.
- **States in words, by the test the robot's own step uses:** running, paused by you, stopped for today, stands still, locked after losses in a row, stopped for good, switched off, not started, or running without its terminal's report.
- **Never guessed:** a figure that is not known now says so. A balance is shown only from a report of the robot's own account, with the time of that report when it is older than a minute. The price is called DELAYED, with its time. A stop or target is "held" only by the broker's own record in a fresh report.
- **The owner's own closes by hand** count in the money and apart from the robot's won, lost and R (S141c).
- **The robots' day** runs from 03:00 to 03:00 of the owner's time (00:00 UTC, when their daily limits start again); the week from Monday 03:00.
- **Facts, never advice:** no screen says where the price will go or what to do. `/gold` took the place of the old research board, which stays on the portal's Gold page. The lessons and words are fixed texts, written for this bot: no AI writes them, and an answer to a lesson is told and not stored.
- **Not on Telegram:** order codes, rule versions, the watchdog's address and the backup bucket's name.

### 3.4 Control (T6; ADR-062, addendum)

| Act | How | What it needs |
|---|---|---|
| Pause a robot | `/pause A`, the menu's ⏸, or ⏸ on its card; then **CONFIRM: pause Robot A** | the button, within 3 minutes; no code |
| Resume a robot | `/resume A`, the menu's ▶, or ▶ on its card; then the 6-digit code as a message of its own | the code, within 3 minutes; the bot deletes that message at once |
| Emergency stop | the menu's 🛑, or `/stop <reason>`; then **CONFIRM EMERGENCY STOP** | the button, within 3 minutes; no code (§3.2) |

- **`/pause` and `/resume` alone** show the four robots' states, with a letter each to press.
- **The question says** what the robot does now, whether Exness holds the stop and target of an open trade, and what will stay as it is. A robot that cannot be read can still be paused.
- **After a pause** the answer says what became of an order not sent yet (withdrawn), and of one sent just before (it may still fill; Exness then holds its stop and target).
- **`/resume` refuses, with the reason and without asking for a code:** a robot that paused or stopped itself (the portal decides that), a terminal that does not report the robot's own demo now, an open trade whose stop or target is not confirmed at Exness, an order on its way, a trade at Exness that the books do not hold yet. All of it is checked again after the code, just before the robot runs.
- **After a resume** the answer says what still holds the robot: its daily limit, its account's lock, a news window or the emergency stop. None of them is lifted here.
- **A wrong code** changes nothing and the question stands; ten within five minutes close the step for five minutes, and the owner is told.
- **A code is for the newest question only.** One that nobody asked for, or among other words ("/resume A 123456"), does nothing, is deleted all the same and is used up: the app's next one is needed.
- **Cancel** ends its own question. Under one that is over already it says so, and what the robot does now.
- **A press that fails says so:** "nothing is confirmed", and where to look.

### 3.5 Which messages come (T8; ADR-062, addendum)

`/alerts`, or the menu's 🔔 **Choose your messages**: a button for each switch and for the quiet hours. A press shows the new state in the same message.

| Switch | What it holds back |
|---|---|
| Trades | a trade sent, filled, not filled or closed; a setup the robot's own rule left; the setups for the owner's own trading |
| Reports | the daily, weekly and monthly reports |
| Robot race | the daily table and Monday's picture |
| Lessons | the lesson of the day |

- **Quiet hours:** never, 22:00 to 07:00, 23:00 to 07:00 or 00:00 to 08:00, the owner's time. These four kinds are not sent then. When they are over, one line counts them: "While quiet: 5 messages (3 about trades, 1 report, 1 lesson)".
- **Always sent, whatever is chosen:** every alarm and incident; the emergency stop; a robot that paused, stopped, stopped for good or was locked, and its own setup; a trade that was refused; an order or a stop that is not confirmed; a trade the owner closed by hand; permissions; approvals waiting. So is every kind of message that `notify/categories` does not know.
- **Nothing is lost:** the portal's Alerts page keeps every message.
- **The lesson of the day** comes at 18:00 the owner's time with its three answers as buttons; the answer appears in the same message.

The Telegram Mini App is deferred (ADR-021): the portal covers the same functions with less attack surface while the first release is built.
