---
name: report-to-owner
description: Write or send the owner of CosmicTrading a report, a result, a question or a file. Use for every message about a release, a check, a trade result or a decision they must make.
---

# A report to the owner

They are not a developer, read on a phone, and decide on what we write.

- **Short, in plain words.** What is done, what it means for them, what waits for them. A technical name only with its meaning.
- **Real figures, with their proof.** From a read-only look at production or a finished check, with the time in UTC and in their time (UTC+3). Money in USD. Practice results are labelled SIMULATED.
- **What failed is said first,** not hidden in the middle. "Not known" is an answer.
- **One thing to do,** never a list of technical steps. A question that needs their yes stands last, alone, and names each action and its target.
- **Never** a secret, a password, a code or a full account number.

**Sending.** They open neither local paths nor private links, so a file goes to their Telegram:
```bash
~/.cache/cosmic-checks/send_owner_file.sh <file> "<one line>"
~/.cache/cosmic-checks/send_owner_text.sh "<a few lines>"
```
Both print only counts: `sent: 1` is the proof. A copy stays in `for-owner/`, which is never committed.

**A PDF:** build HTML from the figures, print it with headless Chromium, and look at pictures of its pages before sending. The builder checks each quoted figure against its source.
