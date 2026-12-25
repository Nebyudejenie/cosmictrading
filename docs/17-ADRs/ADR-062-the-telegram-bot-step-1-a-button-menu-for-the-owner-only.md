# ADR-062: The Telegram bot, step 1: a button menu for the owner only

- **Status:** proposed, 2026-12-25 (T1, the first of the five steps of the owner's bot plan).
- **Context:**
  - **The owner's request (2026-12-25):** the bot "to the maximum useful level": a button menu so they never type commands, then screens to see, understand and learn, control "with my code only", and alerts. It must be planned first, built only in waiting time, and never delay bridge 18, S151a or Robots C/D. It is for the owner only, and never shows a secret or a full account number.
  - **The plan, approved the same day** with one change: `/pause` and `/stop` are a CONFIRM button only, with no code, because they only reduce risk and must be fast in an emergency; `/resume` asks for the owner's 6-digit code, and that message is deleted at once (step 4).
  - **What the bot was:** typed commands only; every answer a new message, so pressing Refresh again and again filled the chat; any linked user with the right to read accounts could use it; full numbers in a message went to Telegram as written; `/trader`, `/rehearsal` and `/golive` answered with boards about Binance and the road to real money that the owner no longer uses.
  - **The robots share the bot's database.** A screen pressed many times, or one slow reading, must never slow an order (the owner's 1-second rule).

## Decision

1. **A button menu.** `/start` (and `/help`) shows it:
   - Buttons grouped as See, Understand, Learn, Control and Alerts. A group with nothing in it yet is not shown. Two buttons a row.
   - Step 1's buttons: Robots now, Why no trade?, Status, News windows, Trades waiting for you, and 🛑 Emergency stop.
   - Every menu button's data starts with `m:`, which no other button of the bot uses (`rb`, `v`, `a`, `p`, `r`, `rc`, `c`, `k`). Each fits Telegram's 64 bytes. If a button ever did not fit, the message goes without its buttons rather than not at all.
2. **A pressed button opens its screen in the same message**, with Refresh and ☰ Menu under it:
   - If the screen has not changed, nothing is sent and the button says "Up to date".
   - If the message can no longer be edited (too old, deleted), a new message carries the screen.
   - A typed command always answers with a new message.
   - The buttons on messages sent before step 1 (`rb:r`, `rb:w`) open their screens the same way.
3. **Every screen comes from one registry** (`notify/telegram/screens`), so each one gets the same guards:
   - Its database reading is a READ ONLY transaction: PostgreSQL itself refuses any write or row lock.
   - Each statement may take at most 3 seconds.
   - The robots' card, Why and Status are kept for 15 seconds, so one pressed twice is read once.
   - A screen is cut to Telegram's 4,096 characters, ending "… more in the portal.".
   - A screen that fails answers in fixed words ("Not done: this screen could not be read now…"). Its error is logged and never shown.
   - At most 30 screens a minute: a stuck button never floods the database.
   - A later screen is one new file and one line in the registry. The bot's handlers and runner do not change.
4. **`/news`** shows the next five news windows in the owner's time (UTC+3), a window open now, and when the calendar ends. It reads no database.
5. **The bot serves the owner only:**
   - Any linked user without the owner's role is refused every command and every button with fixed words, and nothing is done.
   - A link code is made only for an active owner: in the code itself (`create_link_code_for`), in `/link`, and in the portal (the button shows only to the owner; the form answers 403 to anyone else).
6. **Every message is masked before Telegram:** answers, edited screens and the outbox's alerts alike.
   - The MT5 logins the portal stores are read every 5 minutes (only for this) and shown as "…" and their last four digits, however short.
   - Any other bare number of 7 or more digits is shown the same way.
   - Kept whole: a number inside a decimal or a price (4,512.34), and the date in a trade code (T-20261225-7F3K).
7. **`/trader`, `/rehearsal` and `/golive` leave Telegram.** They answer which portal page has the board. Their two line builders that had no other use are removed.
8. **The menu's emergency stop is one CONFIRM button,** valid 3 minutes, as `/stop <reason>` already was. It blocks all new exposure and does not close positions.
9. **`cosmic.notify` may not import `cosmic.ai` or `cosmic.workforce`** (`tests/unit/test_architecture.py`): no AI text reaches the bot except through the reports it is given.

## Consequences

- The owner reaches each step-1 screen in one press, and pressing Refresh again edits the message instead of filling the chat.
- A viewer or analyst linked before step 1 can no longer use the bot. On production only the owner is linked.
- A bare 7-digit or longer number in a message (an order ID, a ticket) now shows only its last four digits. The full number stays in the portal.
- Nothing trades differently: no limit, check, mode or order route changes, and no real account is touched. The emergency stop does what it did.
- Steps 2 to 5 (more screens, control with `/pause`, `/resume` and `/stop`, alerts) follow the approved plan, each in its own slice with the owner's deploy.
