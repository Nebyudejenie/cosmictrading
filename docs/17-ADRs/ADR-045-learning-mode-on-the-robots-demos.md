# ADR-045: Learning mode on the robots' demos: every signal, stopped for the day, and a learning card

- **Status:** accepted, 2026-11-28 (S124). **Changed 2026-12-14:** the stop for the day after 3 losses in a row is removed for both robots; the daily loss limit (Robot A 100 USD, Robot B 30 USD) is their only daily stop, on demo and real (ADR-053, the owner's final decision).
- **Context:**
  - By 2026-11-28 neither robot had ever traded by itself on its demo.
  - Robot B's 1-minute rule found about 40 setups a weekday. Its calibrated probability stayed at 26.5–27 % (break-even 33.3 %), so the owner's bands rejected every one: 15,532 decisions, no trade.
  - Robot A's trend rule opens by itself only where its record is 30 % or more and made money. Its terminal 2 has been signed in to no account since 2026-11-26.
  - The owner asked: "make the auto trader robots trade … start trade by themselves … find one logic, the percentage of losing and winning and probability … learn … it is demo money".
  - Their answers (2026-11-28):
    - **"Yes, learning mode"**: on the demos only;
    - **"Stop for the day"** after three losses in a row;
    - **"Use an Exness demo"** for Robot A. That move is a separate change.

## Decision

1. **Every signal, by itself, on a demo** (`gold.learning.on`: a SANDBOX account, virtual money).
   - Each robot takes every valid signal of its own logic, with no approval:
     - Robot B: its 1-minute setups, below the 30 % line too. No approval ticket is used.
     - Robot A: its trend signals, below 30 % and where its record made nothing.
   - Everything else still holds:
     - the mandate's money limits;
     - the day ceiling (no trade whose full loss would pass the daily limit);
     - one trade at a time (Robot A) and the most open at once (Robot B);
     - the speed rule, the AI's veto (Robot B) and every risk check (R01–R16, R08's account limits included);
     - the stop-loss and take-profit held by the broker.
   - Each such trade says LEARNING on its intent (`details.learning`), its proposal and the page.
   - A real account never trades this way. No LIVE adapter exists either.
2. **Stopped for the day** (`controls.day_stop`).
   - What stops it: as many losing trades in a row today as the owner's pause allows (3), or the daily loss limit.
   - It stops opening trades until 00:00 UTC. Its status stays RUNNING, so with the next day it trades again by itself.
   - Off a demo, and with learning mode off, the old rules hold: PAUSED or LOSS_LIMIT, ended only by the owner's RESUME.
   - The owner's own PAUSE, and a pause for a stop or target the broker does not hold, are never lifted by the day.
3. **One logic for its odds: the learning card** (`gold.learning.Card`).
   - Each robot's chance of winning starts from its tested record:
     - Robot B: 26.9 % (lab Run 6);
     - Robot A: 34.6 %, BUY and SELL together (lab Run 8).
   - Each closed learning trade moves it: `(30 × record + won) / (30 + trades)`. The record counts as 30 trades.
   - Beside it: the measured win and loss percentages, the 95 % (Wilson) range, the net result and the break-even.
   - Its label is LEARNING · DEMO up to 30 trades, then MEASURED · DEMO. It is never called verified.
   - **The rules are never tuned on these results.** A rule fitted to its own few trades only fools itself. A change of rule is the owner's decision, on evidence.
   - Each closed learning trade is told once, on Telegram and the portal, with the card after it. This is the minute job's work (`gold.robot_setup`), never the robots' one-second step.

## Consequences

- The robots trade on their demos from the next market open without any step from the owner. Robot B's HFM demo is connected.
- The owner was told plainly: Robot B's own record says it should lose about 0.39 USD a trade; the demo now measures whether it does.
- R08's account-wide limits stay as the owner set them (20 % below the account's best, or 10 losses in a row). If one is reached, that account stops until the owner decides.
- To switch learning mode off: `learning.KINDS` empty (a code change with its tests). The old tests of the owner's bands run with it off.
- Tests:
  - `tests/trading/test_robot_learning.py`:
    - Robot B takes a 27 % setup by itself, a loss is counted and told once, a day stop that never pauses it, and it trades again the next day;
    - Robot A sends a 26.7 % SELL by itself;
    - the card's arithmetic;
    - only a demo learns.

## Addendum S133 (2026-12-04): the AI's second opinion is a note on the demo, not a stop

- **The owner's choice of 2026-12-04:** they were offered "keep AI veto" or "AI note only" for Robot B, and answered "make the trade happen".
- **Why:**
  - Learning mode takes every setup, but the AI's second opinion (S68) could still stop each one.
  - From START (2026-11-30 09:28 UTC) to 2026-12-04 07:00 UTC it said WAIT 347 times in 348.
  - It stopped every one of Robot B's setups except one: the 07:32 UTC SELL on 2026-12-04, when it said SELL. That trade filled and Exness's stop-loss closed it at −1.89 USD.
  - So in practice learning mode measured nothing.
- **What changed (`gold.hfm_demo._decide_m1`, `gold.second_opinion`):**
  - On a demo in learning mode, a fresh opinion that disagrees with the setup is recorded as a note ("NOTE — the AI's second opinion … A note only …"), and the trade opens.
  - The trade's intent records what the AI said (`ai_opinion`, `ai_model`), so the notes can later be compared with the trades' outcomes.
  - Where learning mode is off, the opinion still stops the trade (S68).
- **What did not change:**
  - Robot A never had the AI's veto.
  - The money limits, the risk checks R01–R20, the one-second rule, the entry within 0.10 or not at all, and the broker-held stop and target are unchanged.
  - The day stop after three losses in a row and the mandate's daily and total loss limits are unchanged.
- **Honestly:** Robot B's tested record says it loses about 0.39 USD a trade (wins 26.9 %, break-even 33.3 %). The demo measures whether it does. It is an execution test, not a profit strategy.
- **Test:** `test_robot_b_takes_its_setup_on_its_demo_when_the_ai_says_wait_and_notes_it`. With learning mode off, the AI's WAIT stops the setup; on the demo in learning mode, the same WAIT is a note and the trade opens with its stop and target.
