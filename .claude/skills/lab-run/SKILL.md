---
name: lab-run
description: A pre-registered test of a trading rule in the gold lab (backtest, control, verdict, trial count). Use only when the owner asks for a strategy test - research is stopped since 2026-12-10.
---

# A pre-registered lab run

The lab is `~/.cache/cosmic-checks/lab`; `PREREGISTRATION.md` there holds every run and its trial numbers. Nothing in it touches production.

1. **Register first**, before any price of the test is looked at: the rule in full, the data and its dates, spread, swap and entry price, the tests, the numbers that mean "passed", what is kept back for the end. Each rule gets its own trial number, and BUY and SELL are judged apart.
2. **Freeze it:** copy the registration to a file with its UTC time, and send it to the owner (their Telegram holds the time).
3. **The control before the tests:** the engine must repeat a known result exactly, and random entries must make nothing. If it does not, stop and mend the engine.
4. **Each test once.** No second look, no changed number. A change needs an amendment with its time, written before the run.
5. **The verdict is the registered one.** Count every trial so far. "No evidence" is a result, and is told like one.
6. **Report** (skill `report-to-owner`), results into `PREREGISTRATION.md`, the new trial count into the memory notes.

**What went wrong before**
- Gold rose for years: a BUY rule must beat random BUYs with the same exits, not zero.
- A candle is known only when it has closed; news and macro figures only from their release on.
- The stop comes first when a candle touches both. Thin hours and wide spreads cost.
- An idea seen in the same data is not evidence for it.

A rule that passes reaches a robot only with the owner's OK, on a demo first, with its own record.
