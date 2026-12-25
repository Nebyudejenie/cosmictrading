# 11 — UI and Telegram Experience

## 1. Principles

Decisions over decoration. Plain language first, details one click away. Every market value shows its timestamp and freshness label. Every simulated value shows `SIMULATED`. A blocked item is shown as blocked with its reason, never hidden behind a green aggregate. Application health and trading-account health are separate panels. Every control performs a real action and shows loading (form disabled on submit), success, failure and disabled states; there are no decorative controls or invented metrics.

Implementation: server-rendered HTML (Jinja2), one CSS file, no JavaScript framework, no CDN assets, strict CSP. Charts are server-generated inline SVG from stored bars (no client library). Semantic HTML (`<main>`, `<nav>`, `<table>` with `<th scope>`), labelled form fields, visible focus styles, skip link, colour never the only signal (labels carry text), responsive single-column layout below 760 px, works with keyboard only.

## 2. Views (priority order, §11 / V6 §1824)

| View | Content |
|---|---|
| **Command center** `/` | Mode banner (mode, "Live order submission: DISABLED — no live broker configured"); what changed (recent market events, source status changes); what matters now (proposals awaiting approval with expiry countdown text, open incidents); verified vs inferred (latest mission report claim counts by status); contradictions; risks/incidents; work running/blocked/overdue (task counts); system health (DB, worker heartbeat, AI status, source freshness) separate from account health (reconciliation status, unknown orders, protection state) |
| Sources `/sources` | Registry with label, last success, last error, freshness limit, terms status; fetch-run history; NOT_CONFIGURED sources listed (coverage gaps) |
| Market `/market` | Watchlist with last price, bid/ask, spread, label, age; instrument page with SVG chart (complete bars), indicators, regime, cross-source deviation, instrument rules with provenance |
| Research `/research`, `/tasks` | Missions, task board by status, artefacts, reviews, reports |
| Strategies `/strategies` | Versions, backtests, walk-forward results with assumptions and disclaimer |
| Portfolio & risk `/portfolio` | Paper balances/positions (SIMULATED), exposure, P&L (realised/unrealised, estimated vs actual), drawdown, limit proximity bars with numbers |
| Approvals `/approvals`, `/approvals/{id}` | Queue; packet in plain language → detail tabs (evidence, counterarguments, risk checks, portfolio impact, costs, management plan, technical); confirm screen with exact terms and MFA field |
| Orders `/orders`, `/reconciliation`, `/audit` | Lifecycle with broker-confirmed vs local states, fills, reconciliation runs and items, audit search |
| AI providers `/ai` | Per provider: status, attestation and review dates, approved models, last success, rate-limit state, breaker, last error — never keys |
| Operations `/ops` | Kill switch (prominent), protection-only, recovery checklist, mode change form, go-live readiness, workers, jobs, incidents, resources |
| Settings | Risk policy (view + change with MFA + reason), Telegram linking, MFA |

## 3. Telegram (bot process; V6 §1823)

- Private chats only; group/channel updates are ignored. The sender's immutable `from.id` must equal a linked user's `telegram_user_id`; otherwise the bot replies with nothing actionable. Since T1 that user must also be the owner (§3.2).
- Linking: portal generates a one-time code (10 min) → `/link <code>` in a private chat. Since T1 only for the owner.
- Commands: `/start` (the button menu), `/robots`, `/why`, `/status`, `/news`, `/approvals`, `/stop <reason>` (kill switch, with a confirm button), `/help`; `/gold` still answers.
- Proposal message: plain summary — action, instrument, quantity, limit, account alias, key risk, expiry, status `PROPOSED` — with buttons `REVIEW DETAILS`, `EVIDENCE`, `COUNTERARGUMENTS`, `RISK`, `PORTFOLIO IMPACT`, `APPROVE EXACT TRADE`, `REJECT`, `REQUEST CHANGES`.
- `APPROVE EXACT TRADE` → confirmation message restating exact quantity, instrument, side, account alias, order type, price constraint and permitted exits, plus `CONFIRM APPROVAL` (callback carries an opaque challenge reference) → if TOTP-in-chat is enabled (default), the bot asks for the 6-digit code → server-side approval. Any free text such as "ok" is ignored for approval purposes.
- Status messages use explicit labels: `PROPOSED`, `APPROVED`, `SUBMITTED`, `ACKNOWLEDGED`, `PARTIALLY FILLED`, `FILLED`, `REJECTED`, `CANCELLED`, `UNKNOWN`, plus `SIMULATED` in paper mode.
- No secrets, keys, full account numbers or e-mail addresses are ever sent; account aliases only.
- If Telegram is down the portal remains a complete route; approvals are never inferred from another channel.

### 3.1 The robots on Telegram (S136, the owner's request of 2026-12-05)

- **Commands, and Telegram's command menu** (`set_my_commands`):
  - `/robots`: each robot's card, with Refresh and "Why no trade?" buttons. It shows status, balance at its broker, what a trade risks now, today, the open trade, the learning record and the last setup.
  - `/why`: each robot's recent setups and what came of each (sent, refused by which check, waited and why), and what it waits for now.
  - `/status`, `/approvals`, `/stop <reason>` and `/help` as before. `/gold` still answers; `/trader`, `/rehearsal` and `/golive` say which portal page has their board (T1).
  - Since T1 the bot serves the owner only, and the buttons open their screens in the same message (§3.2).
- **The robots' own messages** (`notify/telegram/robots.robot_text`, for the robots' own demo accounts only) are short and plain:
  1. 🤖 sent: the robot, BUY or SELL, ounces, entry, stop, target, and what it can lose;
  2. ✅ filled;
  3. ⏭️ not filled, or ⛔ not placed, with the reason in words (a requote, the one-second rule, the price moving past the entry allowance);
  4. ✅/❌ the result;
  5. the learning card in three lines.
- They carry no order codes, environment tags or long decimals.
- A stop or target filling is said by the close message that follows. For Telegram it is recorded SKIPPED, and the portal still has it.
- Every other account's messages are unchanged.

### 3.2 The button menu, for the owner only (T1, the owner's plan of 2026-12-25; ADR-062)

- **`/start` shows the menu** (so does `/help`, under its text):
  - groups See, Understand, Learn, Control and Alerts, each shown once it has a button;
  - step 1: Robots now, Why no trade?, Status, News windows, Trades waiting for you, 🛑 Emergency stop.
- **A pressed button opens its screen in the same message**, with 🔄 Refresh and ☰ Menu under it:
  - an unchanged screen sends nothing, and the button says "Up to date";
  - a message too old to edit gets a new one;
  - a typed command always answers with a new message.
- **Screens** (`notify/telegram/screens`) only read (a READ ONLY transaction, at most 3 seconds a statement), fit one Telegram message (else "… more in the portal."), and say "Not done: this screen could not be read now…" when they fail. At most 30 a minute.
- **`/news`:** the next five news windows in the owner's time (UTC+3), a window open now, and the calendar's end.
- **Owner only:** anyone else linked is told "This bot serves the owner only." for every command and button. Link codes are made only for the owner.
- **Masking:** every message (answers, edited screens, alerts) shows a stored MT5 login, or any other bare number of 7+ digits, as "…" and its last four digits. Decimals, prices and the date in a trade code stay whole.
- **The menu's 🛑 Emergency stop** asks once, with one CONFIRM button valid 3 minutes (the owner's choice: no code, so it is fast).

The Telegram Mini App is deferred (ADR-021): the portal covers the same functions with less attack surface while the first release is built.
