---
name: review-cycle
description: The independent review of a pull request that can reach real money - who reviews, how findings are checked, fixed and answered. Not for demo-only changes unless the owner asks.
---

# The review cycle

**When:** every change that can reach real money (the owner, 2026-12-19). Changes that only touch the demos need none: the automatic tests, then "deploy" (the owner, 2026-12-21).

**Who:** a fresh session that did not write the code; the session that wrote it never judges it. Give the owner one line to paste there:
`Review PR <n> against REVIEW.md: run /code-review and /security-review, report findings P0 to P4 with evidence, change nothing.`

**Each finding**
1. Check it before believing it: a test that shows it, or the code read line by line; production only read, and only when needed.
2. P0 and P1 are fixed before any release. P2 to P4: fixed, or answered with the reason.
3. A fix comes with a test that fails without it.
4. Answer in the pull request: right or wrong, what changed, which test. Fixes are new commits, never a rewritten history.
5. Then the reviewer looks again, until no P0 or P1 is left.

**Afterwards:** the counts by rank go into the slice's line in `docs/HARNESS-LOG.md`. Look at the pull request once more after the release: a review once came a minute after it, and was right.

Never give a reviewer `.env`, a secret or an account number.
