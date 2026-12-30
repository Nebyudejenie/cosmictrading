---
name: release-and-check
description: Release a tested commit of CosmicTrading to production and prove that it runs. Use only after the owner's own typed "deploy <slice>".
---

# Release, and the production check

Only on the owner's own word for exactly this slice ("continue" is not that word). Never on a red or unfinished check, and never with a trade open that has no stop at the broker.

**Before**
1. The commit is the one that was tested: compare the full sha with its check's log, whose last line starts with `exit 0`.
2. It stands on `origin/main`. The slices under it are released with it: name them all to the owner.
3. Its pull request's base goes to `main`: `gh api -X PATCH repos/Nebyudejenie/cosmictrading/pulls/<n> -f base=main`. (`gh pr edit` fails without a word.)
4. Write a read-only probe of what must be the same afterwards: schema, risk policy hash, daily limits, robots, terminals, alarms, System health. `SET TRANSACTION READ ONLY`, then a rollback; no secret or account number in its output.

**Release** (it starts itself just after a 15-minute close, when it is safe)
```bash
setsid nohup ~/.cache/cosmic-checks/release_when_safe_open_ok.sh <full sha> <check log> <name> <probe> \
  > ~/.cache/cosmic-checks/<name>-wrapper.log 2>&1 &
```
It pushes the commit to `main` and runs `scripts/release.sh --production` from a clean worktree: staging first, then production (docs/15 §8). It stops by itself when staging fails. Do not repair anything on the server by hand: tell the owner; the way back is docs/15 §6.

**After**
1. `VM VERIFIED` twice and `/readyz` in the log; then the probe again: each line that should not change is the same, the new schema is there, the robots decide at the next close.
2. Look at the new pages and messages with production's data, read only.
3. Look at the pull request once more: a late review counts too.
4. NOW.md, the memory notes, `docs/HARNESS-LOG.md` (with the next slice; a fault that production shows belongs to its own slice's line), and two plain sentences to the owner.
