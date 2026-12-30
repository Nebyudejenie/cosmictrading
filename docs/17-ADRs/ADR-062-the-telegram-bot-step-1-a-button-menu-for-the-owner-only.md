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

## Addendum T2 (2026-12-29): the screens to see and understand (steps 2 to 4 of the plan)

- **Context:** the owner's list of 2026-12-25: `/status`, `/trades`, `/robot A`, `/today`, `/week`, `/health`, `/why A`, `/lasttrade`. All read only, so they go out in one release.
- **Decision:**
  1. Each screen is one file and one line in the registry, with step 1's guards. A screen of one robot takes its letter; the letters are buttons under it.
  2. **One reading of a robot** (`screens/facts`): its state comes from the functions its own step judges by (its day's stop, its account's lock, the check that its terminal reports its own account), so no screen can say another state than the robot's.
  3. **Reasons in plain words** (`screens/words`): each reason a robot can write has its sentence. One that is not known there is shown as recorded, without its tag and version: never hidden, never guessed. A test reads the robots' code and fails if a reason would show a tag, a version or a UTC time.
  4. **Why a trade ended** is read from the orders that closed it, never worked out from its result. A trade the owner ended by hand, in whole or in part, shows no R and is no win or loss of the robot's.
  5. **What a robot still holds** is read in one statement (`facts.holding`), tested equal to the morning report's own count, which asks again for every trade ever made.
  6. A robot that cannot be read says UNKNOWN and hides no other (a savepoint each).
  7. `/health` leaves out what belongs behind the portal's sign-in: the watchdog's address and the backup bucket's name and key, even in part.
- **Consequences:** nothing trades differently; no migration; no new right. The old `/why` text goes out of `notify/telegram/robots.py`.

## Addendum T5, T7 and T9 (2026-12-29): gold, words, lessons and the race (step 3 of the owner's plan)

- **Context:** the rest of "understand and learn" in the plan approved on 2026-12-25: `/gold`, `/explain <word>`, `/lesson` and `/race`. Read only, one release. The daily lesson message comes with `/alerts` (step 5), where it can be switched off.
- **Decision:**
  1. **`/gold` is Exness's gold as the robots see it.** Each trend comes from the function its robot decides by: `trend_test.reading_now` for Robots A, C and D, and Robot B's last stored prediction. Looking never makes a prediction: that is the robot's to do, and the record is append-only. The old board (another market's daily candles) stays in the portal.
  2. **The day's range** is counted from 00:00 UTC, as Exness's own daily candle and the robots' day: from 1-hour candles, because a finished one is the broker's own and has every price, while the forming daily candle is built from the reports.
  3. **`/race` shows the daily message's own table.** Before Robot C or D first starts it shows the robots there are, each from the START of its newest run.
  4. **Words and lessons are fixed texts in the code**, 30 of each, in simple English with a 100 USD account: no AI, no database, nothing stored about an answer. Each example's arithmetic is kept as data, and a test works it out again. The lesson of a day follows from the owner's date.
  5. **Facts, never advice:** a test refuses phrases of advice or promise in every word and lesson.
  6. A screen may now show lines in one width (a table) and may take a word after its name; both are part of the registry, for later screens too.
- **Consequences:** nothing trades differently; no migration; no new right. `/gold` no longer runs the research replay on a press, which was the bot's heaviest answer.

## Addendum T6 (2026-12-29): control: /pause and /resume (step 4 of the owner's plan)

- **Context:** the owner's request of 2026-12-25 ("control with my code only") and their answer to the plan the same day: `/pause` and `/stop` need only the CONFIRM button, because they only reduce risk and an emergency must be fast; `/resume` needs their 6-digit code, and the bot deletes that message at once. It lifts only a pause they made, and only when Exness holds every open trade's stop and the robot's terminal reports its own account. Two independent reviewers for this step.
- **Decision:**
  1. **`/pause A` asks once; its CONFIRM acts.** The button carries only the robot's letter and the moment it was asked, and is good for 3 minutes; an older one asks again. A pause withdraws an entry not sent yet, as Robot C's and D's PAUSE in the portal does (Robot A's and B's there does not), and says so when one was sent just before and may still fill. An open trade keeps the stop and target Exness holds. CONFIRM is offered even when the robot cannot be read: a pause only takes risk away.
  2. **`/resume A` first checks, then asks for the code.** Refused, with the reason and without asking for a code: a robot that paused itself, reached a goal or stopped for good (that is decided in the portal); a terminal without a fresh report of the robot's own demo; an open trade whose stop or target Exness's own record does not confirm; an order of the robot on its way; a trade Exness reports that the books do not hold yet. Also a pause of Robot B's own that the owner's hides: it stops itself when its broker does not hold a trade's stop, but writes that only while it runs. After the code all of it is checked again, behind the robot's own locks, just before its status changes: minutes may have passed.
  3. **It changes the robot's status and nothing else,** as the portal's RESUME. Its daily loss limit, its account's lock after losses in a row, the news guard, the emergency stop and every risk check judge the next entry as before; the answer says which of them still holds it.
  4. **Which pause is the owner's** is told by its reason, one constant (`controls.BY_THE_OWNER`) that only the owner's own acts write; a test fails if a robot's code used it.
  5. **The code** (`notify/telegram/codes`):
     - **Deleted at once:** every message that holds six digits by themselves, alone or among other words, asked for or not, also when they are put into an earlier message. It is checked meanwhile, so a slow Telegram holds nothing up; a deletion that failed is tried again after the answer, and the owner is told if that fails too.
     - **Acts only alone:** a message that is nothing but the code, for the newest question. The bot answers messages at the same time, so a question ends the one before it before its own checks begin, and a code never reaches an older one.
     - **Used up everywhere:** any other code seen in the chat is used up too, so it is no longer good in the portal. Beside `/stop` it is only left out of the reason: an emergency waits for nothing.
     - **Counted one at a time,** behind the lock of the owner's own row, however many arrive together. Every try is audited, never the code itself. Ten wrong ones within five minutes close this step for five minutes, counted in the audit log, so a restart of the bot forgives none; the owner is told once, on the portal and on Telegram.
     - **An authenticator not confirmed yet is none,** and `identity.require` asks a Telegram principal for a fresh code as any other: only the check of a code gives one.
  6. **No account can be named.** A letter is one of four fixed robots, each on its own demo; what is typed is never an account, a run or a number.
  7. **An act holds nothing up:** it takes the locks a robot's decision takes, in the same order, waits at most 3 seconds for each and 5 for any statement, and reads the robot's new state only after it has committed. A run that ended while it waited (a START or an OFF at that moment) is looked for again. Every screen kept for a moment is read again after an act.
  8. **The emergency stop is kept apart from every other question,** so nothing asked after it undoes its CONFIRM. Any press that fails says so ("nothing is confirmed"), where until now it ended in silence.
  9. **Nothing else in the bot can change anything:** a test reads the code of everything the bot can reach (`tests/writers.py`) and lists every name in it that can change something: called or only handed on, by whatever import or object, and the bot's own statements. It fails on one more.
- **Reviews:** two independent ones of the first version, one of its correctness and one of its security: no P0, one P1 (an order on its way was not asked about), eight P2, eighteen P3, several of them found by both. Every one is fixed, each with a test.
- **What this replaces:** the owner's rule of 2026-11-04 (never an authenticator code in Telegram), for `/resume` only. A trade is still approved in the portal only.
- **Consequences:** no migration; no limit, check, mode or order route changes. The owner can stop a robot from a phone in two presses. Whoever holds the owner's unlocked phone could pause a robot or press the emergency stop, which only take risk away; to resume one they would need the authenticator app too, so that app should have its own lock when it is on the same phone.

## Addendum T8 (2026-12-29): which messages come: /alerts and the daily lesson (step 5 of the owner's plan)

- **Context:** the owner's request of 2026-12-25: "choose which messages I get (trades, daily report, race, lessons) and quiet hours; safety alarms always on", and one lesson a day with an answer to press. Their answer to the plan: what is held back stays on the portal, with one line when quiet hours end; the lesson comes at 18:00 their time.
- **Decision:**
  1. **Only what is named can be held back** (`notify/categories`): four switches, and the kinds of message each covers. Every other message is always sent, and so is a kind the file does not know. A test reads the code for every kind that is sent and fails on one that nobody sorted.
  2. **An alarm is an alarm whatever its kind:** a message with the six answers of an alert is always sent. So is a trade the owner closed by hand.
  3. **A robot's own messages** share one kind. Its sender marks the few that only tell of a trade; a pause, a lock, a refusal, a question or its setup is never marked, and a test lists the marked ones.
  4. **Held back means `SKIPPED` at once,** with the reason, never waiting: neither the watchdog nor the health page can take the owner's choice for a stopped Telegram. The portal's copy is untouched.
  5. **Quiet hours are four fixed choices** in the owner's time; nothing is typed. When they are over (or the owner ends them), one message counts what they held back; a restart of the bot neither loses nor repeats it.
  6. **When the choices cannot be read, everything is sent.**
  7. **A button names the state it sets,** never "the other one", so an old message or a double press does what it says. Each change is audited (`telegram.alerts_changed`). No code: it can hold back news only.
  8. **The daily lesson** is `/lesson`'s own, a fixed text, sent by the worker between 15:00 and 18:00 UTC, once; after a longer stop of the worker the next one is tomorrow's. An answer is told and never stored.
- **Consequences:** migration 0046 adds one small table (`telegram_alert_prefs`); its downgrade drops it, and every message is sent again. Nothing trades differently.
