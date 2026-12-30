---
name: full-check
description: Run CosmicTrading's full check (make check - lint, types, secret scan, test guard, every test) on GitHub or on this computer, and read its result honestly. Use before a commit is called ready and before every request to deploy.
---

# The full check

**First the quick part (about two minutes), in the slice's own folder:** ruff check and format, mypy, `python scripts/secret_scan.py`, `python scripts/guard_tests.py`, and the tests of what changed. A new test is run against the old code first and must fail there.

**On GitHub** (about an hour, and this computer stays free): push the branch, open its pull request on the branch below it, then
```bash
(setsid nohup ~/.cache/cosmic-checks/ci_watch_pr.sh <PR> ~/.cache/cosmic-checks/<name>-ci.log >/dev/null 2>&1 &)
```

**Here:** only when nothing else runs (`pgrep -af pytest`), in a folder with its own `.venv` (`uv sync`):
```bash
setsid nohup python3 ~/.cache/cosmic-checks/split/split_check.py <folder> <name> >/dev/null 2>&1 &
```
A few files at a time: `~/.cache/cosmic-checks/tools/run_group.sh <folder> <log> <pytest arguments>`, started 5 to 7 seconds apart, at most four together. A new log name for each run.

**Reading it**
- Only the log's last line counts: `exit 0`. No `exit` line means it was cut off, not passed: `--resume` goes on after a restart.
- Write down how many passed and failed, the commit and the time (UTC): in the pull request, NOW.md and `docs/HARNESS-LOG.md`.
- Red: read the failure first. A test that measures time may fail because the computer is busy: run that file alone, with nothing beside it. Passing alone is worth saying, not hiding.
- **Three tries for one gate, then stop:** the log into NOW.md, and tell the owner.
- Never make a test weaker to get past it. The test guard names it, and only the owner can allow it (a NOTE in `docs/HARNESS-LOG.md`, their words).
- Change nothing in the folder while the check runs: the result would be for neither version.
