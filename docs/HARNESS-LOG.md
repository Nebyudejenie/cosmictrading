# Harness log

How well the slices are built (the owner's request of 2026-12-13): one line per slice, written with its pull request. How its own check ended is not known then ("running"): that goes in with the next slice's line. Once a week, one sentence on what to improve. At the end, what the owner allowed the test guard (`scripts/guard_tests.py`).

This file is public: never a secret, an account number or a private detail in it.

- **Hours:** from the first work on its branch to its last commit, by git's own times; pauses and nights count too.
- **Red checks:** how often a full check, here or on GitHub, ended red, and why. **Tries again:** the runs after that until it was green. After three for one gate: stop, write it into NOW.md and tell the owner.
- **Review:** the findings of the independent review, P0 (worst) to P4. "None asked" is the owner's rule for changes that only touch the demos (2026-12-21).
- **Found later:** a fault the slice brought that a later slice, or production, showed.

## Slices

| Date | Slice | Hours | Red checks | Tries again | Review | Found later |
|---|---|---|---|---|---|---|
| 2026-12-22 | S141e, reliability | not recorded | 0 | 0 | 1 P1, 13 P2 | one failed Telegram message raised a critical alarm (fixed in S141e2) |
| 2026-12-23 | S141e2, off-site copy | 2 | 0 | 0 | 1 P1, 3 P2, 8 P3 | its home-copy script could not be started: no executable mode (fixed in S151a) |
| 2026-12-25 | S151a, terminals 4 and 5 | 7 | 1: two timing tests, computer busy | 3 | fixed, not counted | |
| 2026-12-25 | S151b, Robot D's ceilings | 9 | 1: a test that counts questions to the database, computer busy | 1 | 2 P3 | |
| 2026-12-25 | T1, Telegram menu | 10 | 0 | 0 | none asked | |
| 2026-12-28 | S151c, Robots C and D: rules | 62, two days away | 1: cause not recorded | 1 | 3 P2; P3s not counted | |
| 2026-12-28 | S151d, Robots C and D: setups | 2 | 1: a timing test, computer busy | 1 | 1 P3 | in a bridge's first five minutes its safety check took a closed market's last price for a new one (1 Jan; harmless, not fixed yet) |
| 2026-12-29 | S151e1, Robots C and D: their step | 17 | 0 | 0 | 5 P3 | |
| 2026-12-29 | S151e2, Robots C and D: START | 19 | 1: a timing test, computer busy | 1 | no P0 or P1 left; others not counted | |
| 2026-12-30 | S151f, Robot race | 23 | 1: its own test lacked a new figure | 1 | no P0 or P1; others not counted | |
| 2026-12-30 | T2, T3: Telegram steps 2 and 3 | 17 | 0 | 0 | none asked | |
| 2026-12-30 | T4, Telegram step 4 | 16 | 0 | 0 | 1 P1, 8 P2, 18 P3 | |
| 2026-12-30 | T5, Telegram step 5 | 15 | 0 | 0 | none asked | |
| 2026-12-30 | TA-1, trade autopsy | 16 | 0 | 0 | none asked | |
| 2026-12-30 | TA-2, refused and missed signals | 1 | 0 | 0 | none asked | |
| 2026-12-30 | TA-3, the week by cause | 0.5 | 0 | 0 | none asked | |
| 2026-12-30 | RQ-1, requoted closes | 0.2 | 0 | 0 | none asked | |
| 2026-12-30 | CE-1, combined exposure | 0.6 | 0 | 0 | none asked | |
| 2026-12-30 | TM-1, Trade Monitor part 1 | 0.9 | 0 | 0 | none asked | |
| 2026-12-30 | SH-1, gold's holidays | 0.3 | 0 | 0 | none asked | |
| 2026-12-30 | HN-1, this harness | 0.4 | 0 | 0 | none asked | |
| 2026-12-31 | MR-1, added money in the reports | 0.5 | 0 | 0 | none asked | |
| 2027-01-02 | GC-1, Gold's Clock: the rule | 1 | 2: the new count was asked of every account (same answer), which the story of Robots A and B (S151e) noticed; then the stand-in account of Robots C's and D's limits test had no kind | running | none asked | |
| 2027-01-02 | GC-2, Gold's Clock: its step | 1.8 | 1: GC-1's second | running | none asked | |
| 2027-01-02 | GC-3, Gold's Clock: the switch and the pages | 4 | 1: GC-1's second | running | none asked | |

## Each week: what to improve

- **2026-12-30:** four of the six red checks came from tests that measure time while this computer was busy, not from a fault: the full run goes to GitHub's computer, and here those files run alone.
- **2027-01-02:** every unit test runs here (three minutes) before a push, which would have saved an hour on GitHub three times; and a robot's first day is rehearsed on a copy of production's data before its release: it showed a page that added two rules' results together, which no test had.

## What the owner allowed

The guard accepts a change it names only when a line like these was added with it. Their own words, never ours: `- NOTE <date> <each name>: <why>; the owner: "<their words>"`.

- NOTE 2026-12-30 scripts/guard_tests.py, .githooks/pre-commit, .github/workflows/ci.yml, Makefile: the guard itself, and the hook and the CI that run it (HN-1); the owner: "A check (git hook and CI) that fails if: an existing test is deleted or its assertion weakened without an owner note; the test count drops; skip markers are added; gate configs or hook scripts are changed. Keep the secret scan."
