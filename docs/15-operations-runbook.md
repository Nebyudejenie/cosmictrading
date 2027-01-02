# 15 — Operations Runbook

> Sections state how far they have been verified. Nothing has run on the production VM yet (B-02).

## 1. Local development

```bash
make setup          # uv sync (dev dependencies), generate .env with random local secrets
make db-up          # start dev PostgreSQL on 127.0.0.1:55442 (compose project cosmictrading-dev)
make migrate        # bootstrap roles + alembic upgrade head
uv run cosmic admin create-owner   # prompts for username and password (never as arguments)
make run-web        # http://127.0.0.1:8742
make run-worker
make check          # format, lint, types, secret scan, test guard, tests
make hooks          # once per clone: the commit hook (secret scan and test guard)
```

## 2. Daily operation

- Open the command center: mode banner, proposals awaiting approval, incidents, health vs account health.
- Review proposals in plain language, then details; approve only the exact terms you want executed.
- Watch reconciliation status; anything other than `OK` blocks new exposure by design.
- **Daily report** (Telegram and the portal's alerts) at the first check after 05:00 UTC (08:00 in Addis Ababa; `COSMIC_DAILY_REPORT_HOUR_UTC`), in two messages since S151d: first the robots, then:
  - mode, worker, incidents, failed jobs, backups, waiting proposals;
  - each account on its own line, in its own currency and environment: equity, cash, realised and unrealised P&L, limit use, reconciliation, open positions with their stop;
  - trades closed in the last 24 h;
  - strategy status.
- **`/status` in Telegram** gives the same health lines at any time.
- **Weekly report** (Mondays) and **monthly report** (the 1st), at the same hour, for the last complete ISO week or calendar month in UTC:
  - each account's equity change against the period before, and its largest drawdown in the period, both without money added or taken out (named on a line of its own, MR-1);
  - trades closed (won and lost), realised P&L and fees per currency;
  - incidents (the longest named);
  - backups and strategies;
  - the definitions used.

**Scheduled jobs.** **Operations → Workers → Scheduled jobs** lists every scheduled job with its interval, last success, run time and state. Incidents:
- a job with no success for three intervals: `ops.job_overdue:<job>`;
- three failures in a row: `ops.job_failing:<job>`.

Both are CRITICAL for `trading.*` jobs and WARNING otherwise, and both close after the next success. After a worker restart, the last successes are read back from the job history; run times show again after the next run.

**Protective order ended at the venue.** `trading.protection_ended_at_venue:<order>` (WARNING) means a stop was cancelled or expired at the venue although COSMICTRADING did not ask. A replacement at the same level is placed on the next cycle.
- Check the venue's own order history.
- If nobody you know did it, treat the account's access as compromised: rotate its API keys or password, and consider the emergency stop.

**Cancel not confirmed.** `trading.cancel_unconfirmed:<order>` (CRITICAL for an entry, WARNING otherwise) means a cancel was sent five times, a minute apart, and the venue still shows the order open, or could not be reached. The cancel keeps being sent every 5 minutes until the venue confirms it.
- If you can, cancel the order in the venue's own app (HFM: MetaTrader 5). During HFM's closed hours that is not possible either; the next send after the market opens cancels it.
- Then press **Reconcile** on Portfolio. The incident closes by itself once the venue reports the order finished.
- An entry that fills first becomes a position, protected by its plan.

**Execution step failing.** `trading.cycle_step_failing:<step>` (CRITICAL) means one step of the execution cycle failed in three cycles in a row: `executed`, `released`, `synced`, `managed`, `stopped` or `cancels_resent`. The other steps keep running every cycle, and the incident closes by itself when the step works again.
- The worker log names the error (`execution_step_failed`).
- Common causes: a risk policy that fails its integrity check, or a venue adapter missing in the worker (for example the test-network keys).

**Order missing at the venue.** `trading.order_missing_at_venue:<order>` (WARNING) means the venue has answered "no such order" for more than a minute for an order it had acknowledged. The Binance test network does this to every order when it resets, about once a month. The order is recorded as ended (`CANCELLED` if a cancel was pending, `EXPIRED` otherwise), and a protective order is replaced under its plan.
- Check the venue's order and trade history.
- The next reconciliation compares balances and positions. A fill the venue lost with the order shows there as a mismatch; none is invented.

## 3. Kill switch

Portal → Operations → **Emergency stop** (or Telegram: ☰ Menu → 🛑, or `/stop <reason>`; then CONFIRM). Effect: no new exposure, approvals revoked, unfilled entry orders cancelled (default policy), protective orders and positions kept, reconciliation queued. Stopping new entries does **not** close positions.

**One robot only** (T6): Telegram `/pause A` (B, C, D), then CONFIRM, or PAUSE on its card in the portal. An entry not sent yet is withdrawn; an open trade keeps the stop and target Exness holds; the other robots go on. `/resume A` with the owner's code ends a pause the owner made, nothing else. The audit log has each as `robot.paused` and `robot.running` with the channel, and each code tried as `telegram.code_ok` or `telegram.code_failed` (never the code).

**"I did not get a message"** (T8): look at the owner's `/alerts` first, then at the message on the portal's Alerts page. In `notifications`, the Telegram copy is `SKIPPED` with "switched off by the owner" or "quiet hours" when it was their choice; every change of it is in the audit log as `telegram.alerts_changed`.

Resume: complete the recovery checklist (reconciliation passed after the stop, no unknown orders, incidents acknowledged, positions reviewed, reason), confirm with MFA, choose a mode no more permissive than before the stop.

## 4. Incidents

| Incident | First actions |
|---|---|
| Reconciliation failed | Do not resume. Open the run, compare broker vs internal items, check fills imported, contact venue if needed. |
| Unknown order state | Wait for reconciliation; never resubmit manually; if unresolved, query the venue directly and record the outcome. |
| AI billing signal | Provider is auto-disabled. Check the provider account for billing/credits; remove the payment method; re-attest only when free status is confirmed. |
| Audit chain broken | Treat as a security incident: stop, preserve the database (backup now), do not "fix" rows, investigate access logs. While the alarm is open, check R15 refuses new trades on every account; open trades keep their stops. |
| Secret leak suspected | Revoke/rotate the secret at the provider, replace the secret file, restart services, revoke all sessions, review audit. |
| Disk critical | Background work pauses automatically; prune old backups per retention, check log sizes, extend the disk. |
| Memory short | The worker measures its own container's memory against its limit every 5 minutes (S115): from 85 % in use background work pauses and an incident opens (critical from 95 %), resolved once it falls back. At the limit Docker kills and restarts the container; work in hand is retried and reconciliation runs before trading resumes. If it repeats, find the job that grows (`docker stats`, the worker log) before raising the limit in the compose file. |

### Postmortem template

Summary · Impact (financial, data, availability) · Timeline (UTC) · Detection · Root cause · What went well · What went wrong · Actions (owner, due date) · Evidence references (audit seq range, incident IDs, backups).

## 5. Backup and restore *(on the production VM since 2026-10-19)*

**Routine.** `cosmic-backup.timer` runs daily at 02:30 UTC; `deploy.sh` also backs up before each deploy. Check: `ls -l /srv/cosmic/backups` (four files per backup) and `journalctl -u cosmic-backup.service`. Verify integrity at any time: `cd /srv/cosmic/backups && sha256sum -c cosmic-<UTC>.sha256`.

**Keys.** Backups are encrypted to the owner's `age` public key (`/srv/cosmic/config/backup-recipients.txt`). Generate the pair on the owner's own machine (`age-keygen -o cosmic-backup.key`; the public key is printed) and keep the private key in a password manager or offline media — never on the VM. Without it no backup can be restored.

**Alerts.** The worker checks the backup directory every 30 minutes; **Operations → Workers → Backups** shows the newest set and the last drill. Incidents open when the newest set is over 26 h old or incomplete, or the monthly drill is due or failed (ADR-019 addendum). Each one resolves by itself once fixed.

**Monthly drill from the workstation (production's backups).** The private key stays on the owner's machine:
```bash
scripts/drill-backups.sh            # newest set; the age identity is the script's default file
```
It copies the newest encrypted set from `/srv/cosmic/backups` on the VM (`COSMIC_SSH`, default `cosmictrading`). If the workstation lacks the backup image of the release production runs, it builds it from that commit's `deploy/backup` (the VM builds the release images). It runs the drill locally in a network-less container, appends the result to `restore-drills.jsonl` next to the backups (the worker reads it), and deletes the local copy. It must end with `PASS`. Add `--negative` (at least once a quarter) to also prove that the drill can fail: a copy with one flipped byte in the dump and a freshly generated wrong key must both be refused (the result line records `"refused":"tampered,wrong-key"`).

**Off-site copies (S141e2, ADR-060).** Two copies leave the server, both of the encrypted sets as they are (no key opens them there):
- **Backblaze B2, daily.** The owner types the B2 key once on **System health** with their code (the portal checks it with B2, makes a small test upload under `backups/`, and keeps it sealed). The worker copies the newest complete set under `backups/<stem>/` once a day, only while gold is closed (its daily break or the weekend), and reads the copy back once a month. **System health → Off-site copy** shows the newest copy and the bucket's size. Alarms: two failed tries in a row (the next try then waits 2 hours, a read-back a day); no set of the last 48 h in B2 (CRITICAL); 8 GB stored. To stop it: **Stop the off-site copy** (the copies in B2 stay until B2's lifecycle deletes them, about 15 days).
- **The workstation, daily** (cron on the workstation, over the home network):
```bash
scripts/copy-backups-home.sh          # newest set to ~/cosmic-backups; 7 daily + 4 weekly + 3 monthly
scripts/copy-backups-home.sh --drill  # then the restore drill on that copy (monthly)
```
  It checks each copy with the set's `.sha256`, never keeps one that does not match, and appends one line to `home-copies.jsonl` next to the backups (**System health → Copy on your computer**). It uses `COSMIC_SSH=cosmictrading-lan` by default: never the Cloudflare path, which would send the set over the internet line the trading computer uses. `scripts/drill-backups.sh --from-home <dir>` drills that copy alone.

**Monthly drill (AT-19).** On the VM (the key is streamed in and never stored):
```bash
cd /srv/cosmic/src
COSMIC_IMAGE_TAG=<running tag> deploy/backup/restore-drill.sh /srv/cosmic/backups cosmic-<UTC> - < /path/to/cosmic-backup.key
```
(or copy the backup set to the owner's machine and run the same script there). It must end with `DRILL PASS`. Record the date and result.

**Disaster recovery.**
1. Stop new exposure first: Operations → Emergency stop (if the portal still works).
2. Restore into a **new** database: `deploy/backup/restore.sh /srv/cosmic/backups cosmic-<UTC> cosmic_restored_<date> - < key`.
3. Check it: `docker compose -f deploy/compose.prod.yaml exec -T postgres psql -U postgres -d cosmic_restored_<date> -c "SELECT * FROM audit_verify()"`.
4. Set `COSMIC_DB_NAME=cosmic_restored_<date>` in `/srv/cosmic/config/cosmic.env`, then `systemctl restart cosmictrading`.
5. Reconcile every account before resuming; broker/venue truth wins over restored rows. Keep the old database until the owner decides to drop it.

**Total loss of the VM.** Recreate it (doc 12 §2–3), re-create the secrets (database passwords — the restored roles get new passwords from `migrate`'s bootstrap; app secret key — **MFA enrolments are encrypted with it, so a new key means re-enrolling authenticators**; metrics token; tunnel token; Telegram token; AI keys; broker keys when they exist), restore the latest backup, reconcile.

## 6. Deployment and updates *(on the production VM since 2026-10-19; routine releases: §8)*

```bash
cd /srv/cosmic/src && git fetch && git checkout <sha>
sudo deploy/deploy.sh --dry-run --build <sha>   # read the plan
sudo deploy/deploy.sh --build <sha>             # backup → build → migrate → start → smoke tests
```
Production refuses a tag that has not run on staging (CF-10): staging's `deploy.sh` records a tag only after its smoke tests passed, and a tag production ran before is accepted (a rollback). Only when there is no staging, for example the first deployment on a new VM, pass `--untested`; production's `deploy-history.log` then marks that line `UNTESTED`.

Rollback: the script prints the exact commands (previous tag in `compose.env`). If the new release added a migration the old one cannot run against, restore the pre-deploy backup into a new database (§5).

First deployment on a new VM: `create-vm.sh` (on the Proxmox host) → clone the repo to `/srv/cosmic/src` → `sudo deploy/vm/bootstrap.sh --mgmt-cidr <LAN>/24 --apply` → edit `cosmic.env`/`compose.env`, place the backup recipient → `sudo deploy/vm/staging-init.sh --apply`, then `scripts/release.sh --production` (staging first; without staging: `sudo deploy/deploy.sh --build --untested <sha>`) → create the owner: `docker compose -f deploy/compose.prod.yaml run --rm --no-deps --entrypoint cosmic migrate admin create-owner` → sign in and enrol MFA through the break-glass relay (`deploy/compose.admin-access.yaml`: portal on the VM's 127.0.0.1:8743 only, reached with `ssh -L 8743:127.0.0.1:8743 cosmicadmin@<vm>`; not while the tunnel profile is up; remove it afterwards). The same relay design is what the local verification uses.

**Never** publish the portal port on the LAN, and never use `docker compose down -v` on the production project (it deletes the database volume).

## 7. Configuration reference *(completed in S1)*

See `.env.example` for every variable with its meaning and safe default.


## 8. The production VM: access and routine commands (2026-10-19)

Production and staging run on one dedicated VM (Ubuntu, Docker Compose). The shared test server that held staging from 2026-10-12 is retired: its stack is stopped with restart disabled, its backup cron line is commented out, and its volumes are kept until the owner decommissions it. Production took over the public name `staging.cosmictrading.bond` without a DNS change.

| | Production | Staging |
|---|---|---|
| Root on the VM | `/srv/cosmic/{src,config,secrets,backups}` | `/srv/cosmic-staging/{src,config,secrets,backups}` (`deploy/vm/staging-init.sh`) |
| Compose | project `cosmictrading`, `deploy/compose.prod.yaml` | project `cosmictrading-staging`, plus `deploy/compose.staging.yaml` (named in its `compose.env`) |
| Reached at | `https://staging.cosmictrading.bond` (Cloudflare Access, then app login and MFA) | only the VM's `127.0.0.1:8744`: `ssh -L 8744:127.0.0.1:8744 cosmictrading-lan`, then http://127.0.0.1:8744 |
| Tunnel, Telegram bot, HFM bridge | yes | never (`deploy.sh` refuses those profiles for staging) |
| Data | moved from the old server on 2026-10-19 (audit chain identical: 4,637 events, same head hash) | its own, empty at the start; its own secrets, live tokens empty |
| Backups | `cosmic-backup.timer`, daily 02:30 UTC | `cosmic-staging-backup.timer`, daily 03:30 UTC |
| At boot | `cosmictrading.service`, and Docker's restart policy | Docker's restart policy |

**SSH.** From the workstation: `ssh cosmictrading` (internet path: Cloudflare Access with the service token from the owner's secret files → jump container → the VM's sshd) or `ssh cosmictrading-lan` (home network). SSH accepts keys only.
- The jump container and its own tunnel connector run on the VM: `deploy/cloudflared/compose.ssh-access.yaml`, project `cosmictrading-ssh`. The firewall lets only its network (`br-cosmic-jump`, 10.203.65.0/29) reach sshd, besides the LAN.
- Start or update it:
  ```bash
  cd /srv/cosmic/src && COSMIC_SECRETS_DIR=/srv/cosmic/secrets COSMIC_CONFIG_DIR=/srv/cosmic/config \
    COSMIC_BASTION_TAG=<tag> COSMIC_HOST_UID=10001 COSMIC_HOST_GID=10001 \
    docker compose -f deploy/cloudflared/compose.ssh-access.yaml up -d
  ```
- From another computer: install `cloudflared`, and add that computer's public key in two places: `/srv/cosmic/config/bastion_authorized_keys` for the jump container (root-owned: `sudoedit`), and `~cosmic/.ssh/authorized_keys` on the VM, since its sshd checks the key again. Then restart the `bastion` service the same way, and use:
  ```
  Host cosmictrading-jump
      HostName ssh.cosmictrading.bond
      User jump
      ProxyCommand cloudflared access ssh --hostname %h     # opens the browser login (owner e-mail)
  Host cosmictrading
      HostName host.docker.internal
      User cosmic
      ProxyJump cosmictrading-jump
  ```

**Release a new version.** Commit and push, then, in a terminal:
```bash
scripts/release.sh                 # build on the VM, deploy to staging, check staging
scripts/release.sh --production    # the same, then the same images to production and its checks
```
- It refuses an uncommitted or unpushed checkout, and a second run while one is going.
- It moves each checkout on the VM to exactly that commit. `deploy.sh --build` refuses any other.
- The VM builds the images, so nothing large crosses the owner's line.
- Each root runs `deploy.sh` (pre-deploy backup, migrations, smoke tests) and then `verify.sh`. Any failure stops the run before production.
- With `--production`, it also checks `/readyz` through Cloudflare Access.
- **When, while a robot runs** (a release takes 5 to 10 minutes, staging first; the worker is away for about a minute):
  1. Robot B (Gold's Clock, since GC-3) decides only in the minute after 11:00 New York and closes at 02:00 New York: no release from a quarter of an hour before either of them until a quarter after (New York's hours are 16:00 and 07:00 UTC in winter, 15:00 and 06:00 in summer). No PAUSE is needed.
  2. Wait until nothing is open on any terminal and no order is on its way.
  3. Start 40 seconds to 3 minutes after a 15-minute close (UTC), and only if step 2 still holds then: Robot A has just decided and may have opened a trade (wait for a later close). The restart ends before it decides again.
  4. Check the robots' pages and the terminals' reports.

  The same before a rollback (ADR-054: two trades open at once must be reviewed by one version). **A rollback to a version before GC-3** needs Robot B's OFF first, and its open trade closed by hand in MT5 on terminal 1, or left to the stop and target Exness holds: that version does not know Gold's Clock, never closes its trade at 02:00, and offers the old 1-minute rule's START again.
- `sudo` runs `deploy.sh` and `verify.sh` without a password: `/etc/sudoers.d/cosmic-deploy`, which `bootstrap.sh` installs and which the owner chose on 2026-10-20, allows those two scripts and nothing else. Without the rule, run the script in a terminal and type the password. Add `COSMIC_VM_SSH=cosmictrading-lan` at home.

Manual equivalent for one root:
```bash
ssh -t cosmictrading 'cd /srv/cosmic-staging/src && git fetch -q && git checkout --detach <sha> && sudo /srv/cosmic-staging/src/deploy/deploy.sh --build <tag>'
```
Production uses `/srv/cosmic` and no `--build`: the images are already on the VM. It refuses a tag staging has not run (§6).

**Check:** `ssh -t cosmictrading 'sudo /srv/cosmic/src/deploy/vm/verify.sh'` (production, 15 checks) and the same with `/srv/cosmic-staging/src` (staging, 11 checks). Both must end with `VM VERIFIED`.

**Restore drill:** `scripts/drill-backups.sh` (§5).

**Staging owner account** (once; the owner chooses the password and enrols MFA through the loopback address above):
```bash
ssh -t cosmictrading-lan 'cd /srv/cosmic-staging/src && set -a && . ../config/compose.env && set +a && docker compose -f deploy/compose.prod.yaml -f deploy/compose.staging.yaml run --rm --no-deps --entrypoint cosmic migrate admin create-owner'
```

**Telegram link without the portal:** `ssh cosmictrading 'cd /srv/cosmic/src && set -a && . ../config/compose.env && set +a && docker compose -f deploy/compose.prod.yaml run --rm -T --no-deps --entrypoint cosmic migrate admin telegram-link-code nebyu --minutes 30'` prints `/link CODE` (single use, 1–60 minutes, audited as CLI); send it to @cosmictradingBot from the owner's Telegram. The bot leaves any group or channel it is added to.

**GitHub.** Fetch over HTTPS; push over SSH with the repository's deploy key (SSH alias `github-cosmictrading`). CI (`.github/workflows/ci.yml`) runs `make check` against a throwaway database, shellcheck and the image builds on every pull request and every push to `main`.

**Files and permissions.**
- `config/` and `secrets/` belong to root, group 10001 (the containers' user), mode 0750. Secret files are 0440. Changing one needs `sudo`.
- `backups/` belongs to 10001, mode 0750, with files 0640. The backup container writes them; the `cosmic` account reads them through group 10001.
- `restore-drills.jsonl` is group-writable (0660), so the drill can append its result line.
- Docker's group gives root on the VM, so only the admin account belongs to it.

**Server account.** The `cosmic` password is needed only for `sudo` (deploys, checks, root-owned files). Password login over SSH is off. Keep the password in the owner's password manager.

**Rollback to the old server** (only if the VM cannot serve; data written on the VM since the move would need its backups):
1. On the VM, stop production and keep it from starting at boot. `systemctl stop` alone is not enough: the stack keeps running if the unit is not active, for example after `deploy.sh` started it. Run this over the home network, because step 2 stops the internet path:
   ```bash
   ssh -t cosmictrading-lan 'sudo systemctl disable cosmictrading && cd /srv/cosmic/src && set -a && . ../config/compose.env && set +a && docker compose -f deploy/compose.prod.yaml stop'
   ```
   Then check that `docker ps --filter label=com.docker.compose.project=cosmictrading` lists nothing. Sourcing `compose.env` sets the profiles, so the bot and the tunnel connector stop too.
2. On the VM, stop the `cosmictrading-ssh` project (the old server's SSH connector uses the same tunnel).
3. On the old server: put the live tokens back (steps with the owner), set the containers' restart policy back to `unless-stopped`, and start the stack with its test-server overlay. Start its SSH project last.

## 9. Binance Spot Test Network: keys, contract check, test-network account (B-07, ADR-026)

Virtual funds only. The test network has its own order book, which Binance resets about once a month.

**Keys.** The worker reads two Docker secrets, files in `/srv/cosmic/secrets/` on the VM (root, group 10001, 0440, like the other secrets). An empty file means "not configured". The web and bot containers never receive them.

| File | Content |
|---|---|
| `binance_testnet_api_key` | the API key Binance shows after the public key is registered on testnet.binance.vision |
| `binance_testnet_private_key` | the Ed25519 private key (PEM); generated on the old server, moved to the VM on 2026-10-19 without being stored anywhere else |

The public key to register is the one in `docs/BLOCKERS.md` (B-07); it is public. To save a new API key without echoing it, then make the worker read it:

```sh
ssh -t cosmictrading 'read -rs -p "Testnet API key: " k; echo; printf %s "$k" | sudo tee /srv/cosmic/secrets/binance_testnet_api_key >/dev/null; unset k'
ssh cosmictrading 'docker restart cosmictrading-worker-1'
```

**Contract check.** It runs the broker contract against the real test network. It places one tiny limit order far below the market and cancels it. Every run is recorded (append-only `broker_contract_runs`, audited) with a fingerprint of the API key, never the key itself:

```sh
ssh cosmictrading 'docker exec cosmictrading-worker-1 cosmic broker binance-testnet-check --from-secrets'
```

It prints `PASS`/`FAIL` per step, the run ID and key fingerprint, and then `CONTRACT PASSED` or `CONTRACT FAILED`. Error `-2015` means Binance does not recognise the API key (wrong key, or a different public key registered). The latest run shows on **Operations → Binance test network**. Keys can also be passed as JSON on stdin (`{"api_key": …, "private_key_pem": …}`) instead of `--from-secrets`.

**Opening the account.** On **Operations → Binance test network**, give an alias and the USDT to manage (a fresh code is needed). The worker then:

1. Checks that a PASSED run exists for the key it holds.
2. Reads the test account's balances.
3. Books the chosen USDT as the account's capital and everything else in USDT, BTC and PAXG as `UNMANAGED`.
4. Reconciles.

If any step refuses, nothing is created and an incident explains why. Only one test-network account can be open per key.

**Trading it.**
- **Risk policy → What may be traded:** add `SPOT:BTC/USDT@BINANCE_TESTNET` (and/or `SPOT:PAXG/USDT@BINANCE_TESTNET`), venue `BINANCE_TESTNET` and currency `USDT`. This is a new policy version and needs a fresh code. Added entries must exist and be tradable, with their venue and currency allowed.
- **Proposals:** use the manual proposal form with the account's alias and that instrument.
- **Price check:** the risk checks compare the test network's price with the real Binance price for the same pair.

**After a Binance reset.**
- The account's reconciliation fails (balances and trades no longer match) and an incident is raised. New exposure on it stays blocked.
- Retiring that account and opening a new one is not built yet (follow-up). Until then the account stays blocked, which is safe.

## 10. Retiring a venue (ADR-027: Coinbase and Bitstamp)

A retired venue's sources are no longer polled and its instruments are no longer tradable. Everything stored stays: prices, bars, orders, fills and the audit trail. Retirement is a setting, so it can be undone.

1. **Close what is open there first.**
   - On **Portfolio**, propose closing each position on that venue and approve it. For Coinbase this is `paper-main` (0.0024196 BTC on 2026-10-15).
   - Wait until the exit is filled and the stop is cancelled.
2. **Set the retirement** in `/srv/cosmic/config/cosmic.env` on the VM (root-owned: `sudoedit`):
   ```
   COSMIC_RETIRED_VENUES=["COINBASE","BITSTAMP"]
   ```
3. **Recreate the web and worker containers** so they read it (`docker restart` does not reread the environment file):
   ```sh
   ssh cosmictrading 'cd /srv/cosmic/src && set -a && . ../config/compose.env && set +a && docker compose -f deploy/compose.prod.yaml up -d --no-deps --force-recreate web worker'
   ```
4. **Check:**
   - **Sources** shows the retired sources disabled, and no stale-data incident appears for them.
   - The paper form offers only Binance.
   - If anything is still held or working on a retired venue, the worker raises *"Positions or orders remain on retired venue …"* within 10 minutes. To fix it, remove the venue from the setting, close the position, and retire the venue again.

To undo, remove the venue from `COSMIC_RETIRED_VENUES` and recreate the containers again. Its sources are polled again and its instruments become tradable.

## 11. HFM MetaTrader 5 bridge (ADR-028, B-10)

The bridge runs on a dedicated Windows VM on the owner's Proxmox host, next to MT5 (since 2026-10-22; setup in `bridge/README.md`). It calls `POST /bridge/v1/sync` about once a second. Until 2026-10-22 it ran on the owner's PC, which is retired: its MT5 is uninstalled and its startup entry renamed `COSMICTRADING MT5 bridge.cmd.disabled-20261022`.

- **Server token:** `/srv/cosmic/secrets/hfm_bridge_token` on the VM (root, group 10001, 0440; an empty file means no bridge endpoint). Production only: staging's is empty. The web container reads it; the worker and the bot never do.
- **Windows token:** the same value, in `bridge_token.txt` in the bridge folder on the Windows VM (`C:\Users\cosmic\cosmic-bridge`, readable only by that user, SYSTEM and administrators).
- **Changing the token:** write a new value in both places, then recreate the web container (`up -d --no-deps --force-recreate web`, as in §10).
- **Health:**
  - **Market** shows `CFD:XAU/USD@HFM` and `CFD:BTC/USD@HFM` prices (stored every 15 s).
  - **Sources** shows `hfm_mt5_bridge` and `hfm_mt5_status`. HFM's venue status is OPERATIONAL only while the terminal is connected, trading is allowed and the account is a demo account.
  - A non-demo account, or any account but the one opened on the bridge, raises a CRITICAL incident, which stops every account (R15); no command is sent. Its text says what is wrong with the account.
  - MT5 reconnecting on the bridge's own demo is not that alarm (S141a). MT5 moves to a better access point by itself and may then "perform full synchronization" (its journal, 2 to 59 s), during which its account is reported without its currency. No command is sent meanwhile. It is noted in the portal (`trading.bridge_reconnecting:<bridge>`), and is a WARNING on Telegram once 2 minutes have passed without a complete report, also when the terminal has gone silent meanwhile (the message says which): then check on the bridge computer that MT5 is open and connected. Gold's candles come from the first Exness terminal that reports (terminal 1), so while that one reconnects your robots wait.
- **Robots C and D (S151d):** until terminals 4 and 5 report their demos, the owner gets one "ROBOT C/D SETUP" message a day for each. Set each demo's balance to 10,000 USD first, then bind its bridge to it (`only_account`): its account opens by itself, once, with the whole balance, at the next open market; it trades nothing until START on its own card on My Gold Auto-Trader, with a code typed then (the card says why when START is refused; it is always refused from second 57 to 5 of a minute). OFF ends its run and leaves an open trade to the stop-loss and target Exness holds. After a START, never roll back to a release before S151b while C's and D's limits are in the risk policy (addendum S151c). Their step logs `gold_cd_step` (robot, action, times), `gold_cd_failed` and `gold_cd_send_failed`. To replace a demo later, disable its account before binding the bridge to another one, or the other login raises the security alarm that stops every account (ADR-061, addendum S151d).
- **Robot B's Gold's Clock (GC-3, ADR-065), on terminal 1:** the demo experiment of January 2027.
  - **Before its first START** the owner sets the demo's balance to 50,000 USD in the Exness Personal Area; the card says when it is too small. The books are compared with Exness every 5 minutes: until the next comparison the card says that START waits for it. That comparison raises one critical alarm, "Reconciliation failed" (the books hold the old balance); START takes the new balance over, and the alarm ends with the check that follows. START, PAUSE, RESUME and OFF are on its card on My Gold Auto-Trader, as Robot C's and D's, the code typed each time for START and RESUME.
  - **Each day gold trades:** a BUY in the minute after 11:00 New York, or a message why there was none; its close at 02:00 New York, tried once a minute until it works.
  - **The alarm "Robot B's trade is still open past its time"** comes after ten minutes of tries: close the trade by hand in MT5 on terminal 1, or wait; its stop and target stand at Exness, and the tries go on.
  - **After OFF** its trade is not closed at 02:00 any more: close it in MT5, or leave it to its stop and target.
  - **It logs** `gold_clock_step` (action, times), `gold_clock_failed`, `gold_clock_send_failed` and `gold_clock_alarm_failed`. System health shows Robot B red when a day's decision is missing three minutes after 11:00 New York.
  - **Its stop needs gold's stored hours** (`1h` candles of `CFD:XAU/USD@EXNESS`): a past trading day with fewer than 18 of them is a day without a BUY, with that reason.
- **When it stops:** prices become STALE after 60 s, and every check that needs them blocks. On the Windows VM (Proxmox console), check that MT5 is logged in (the bottom-right corner shows a ping) and that **Algo Trading** is green. The scheduled task "COSMICTRADING MT5 bridge" starts the bridge again within 5 minutes; to restart it now, run that task from Task Scheduler.
- **At boot (Windows VM, 2026-10-22):**
  - **Sign-in:** Windows signs in as `cosmic` by itself (`netplwiz`; the password is stored encrypted, not in the registry).
  - **The bridge task:** "COSMICTRADING MT5 bridge" runs `start-bridge.bat` at that sign-in, and every 5 minutes if it is not running. It has no time limit, and the bridge's own lock prevents a second copy. The bridge starts MT5 if it is not running.
  - **MT5:** it logs in with its saved password.
  - **Its options** (*Tools → Options → Expert Advisors*): Algo Trading on; "disable when the account/profile has changed" off; "Disable algorithmic trading via external Python API" off. MT5 turns Algo Trading off after an account change unless that box is off.
  - **Windows:** High performance, never sleeps or hibernates, and no automatic restart for updates while signed in. SSH is allowed only from the home network.
  - **Proxmox:** the VM must have *Start at boot* set.
  - **A Windows password change** must be repeated in `netplwiz`, or the next boot stops at the sign-in screen.
- **The direct link (S91, bridge 10; docs/12 §10):**
  - **What it is:** the bridge sends its requests over one SSH connection on the home network, a few milliseconds a round trip, and over the internet path whenever that connection is down. The home page's *Speed* line says which path is in use.
  - **In the bridge's `config.json`:** a `"direct"` block (the server's home-network address, the link's sign-in name, and the two files beside it: the link's own key and the server's pinned key). Without it the bridge uses the internet path only.
  - **On the server:** set up and removed by a release (docs/12 §10); nothing is done by hand.
  - **`verify.sh` with the link on:** the relay runs; it is on the loopback only; through it the sign-in page and the health check are not there and the bridge's address asks for its token; the link's sign-in can forward to the relay and do nothing else. With the link off: nothing of it is left.
  - **"Bridge hfm-demo: the fast lane is silent" (S96):** the bridge reports, but its fast lane has not asked for a minute; the robot opens nothing meanwhile. Click into the bridge's window on the Windows VM and press Esc (a selection in the window held bridges before version 12); if it stays, restart the bridge.
  - **When the link is down:** nothing stops. `bridge.log` says "the direct link failed … the internet path carries on" and later "the direct link is back". If the round trip over the internet is long that day, the robot may say that the way to the bridge is slow and open nothing until the link is back.
  - **A new address for the bridge computer:** hand in `var/bridge-link.pub` and `var/bridge-link.from` again with the new address, then release.
  - **A new host key on the server** (the VM rebuilt): the bridge refuses the link until the pinned key beside its config is replaced; it uses the internet path meanwhile.
- **The second bridge (S74, the daily robot's demo):**
  - **Where:** its own MT5 terminal (a portable copy) and its own bridge folder `C:\Users\cosmic\cosmic-bridge-2` on the same Windows VM. Its `config.json` has `"bridge": "hfm-demo-2"`, that terminal's path, and `"token_file": "bridge_token.txt"`.
  - **Its token:** `/srv/cosmic/secrets/hfm_bridge2_token` on the server (same owner and mode as the first; `deploy.sh` creates it empty once).
  - **Only the first bridge** feeds HFM's prices, candles and status. The second only trades its own account.
  - **Its account is opened** after `cosmic broker hfm-check --bridge hfm-demo-2` PASSES. That check refuses the first robot's MT5 account.
  - **When it stops:** its account shows "venue unreachable, account not reconciled". There is no heartbeat incident of its own.
- **The "Robot race" message (S151f):** once a day after the 05:00 UTC report, from the day Robot C or D first started. None came: look for that day's report first (it waits for it), then at the worker's job `notify.robot_race`. It only reads. On Mondays a picture follows it, from the race's second week on; words without a picture: the bot's log says `race_chart_not_drawn`.
- **Terminals 4 and 5 (S151a, ADR-061): Robot C's and Robot D's own Exness demos.**
  - **Where:** their own portable MT5 copies (`C:\Users\cosmic\mt5-terminal4`, `-5`) and bridge folders (`cosmic-bridge-4`, `-5`) on the same Windows VM; bridges `exness-demo-4` and `exness-demo-5`, each bound to its demo (`only_account`) before its first start.
  - **Their tokens:** `/srv/cosmic/secrets/exness_demo4_token` and `exness_demo5_token`, made once by `deploy.sh` (never shown); each syncs only as its own bridge.
  - **They never feed Exness's prices, symbol rules, status or candles:** those come from terminals 1 to 3, as before.
  - **Until C's and D's setups run** nothing uses them; Broker Connections shows them as not installed (never reported) until they report. Their demos are opened only by those setups, never from the Operations page.
  - **An MT5 reconnect there** (only the currency missing for a moment) is a note, not the CRITICAL non-demo alarm.
- **Alerts during an outage** (from 2026-10-16):
  - One WARNING, "Bridge hfm-demo not reporting", once its heartbeat is over 180 s old. It covers the price feed too.
  - "hfm-demo: venue unreachable, account not reconciled": WARNING while the account holds nothing, CRITICAL with a position or an active order.
  - Both close by themselves when the bridge reports again.
  - While the heartbeat is fresh but prices are not (for example gold's daily break or the weekend), only the price feed's own stale alert opens.
  - A real disagreement found by reconciliation is still the CRITICAL "Reconciliation failed".
- **Contract check (gate for opening the HFM account):** with the bridge running, run:
  ```sh
  ssh cosmictrading 'docker exec cosmictrading-worker-1 cosmic broker hfm-check'
  ```
  It places one buy limit for 1 oz of gold far below the market on the demo account, with a stop-loss below it in the same request (contract version 2). It finds the order again (also by re-sending it), checks that HFM holds the stop on it, lists it, cancels it and reads the balances. Nothing can fill. Each run is recorded with the account's fingerprint (a hash; never the account number).
- **Trade check (since S56): a real trade cycle on a demo, before an account is opened on it.**
  - **When:** on a demo where no HFM account is open here, for example a new Cent demo before its account is opened. It refuses to run while one is: its deals would be unknown to that account's books, and its reconciliation would fail for good, blocking every account (R15). Evidence on an open account comes from that account's own trades. With the bridge reporting the new demo, run:
    ```sh
    ssh cosmictrading 'docker exec cosmictrading-worker-1 cosmic broker hfm-trade-check'
    ```
  - **It also refuses** within half an hour of gold's daily break (17:00 New York) or the weekend close, in the first hour after the Sunday reopening, and while an earlier check's position is open.
  - **The steps, on the DEMO account only:**
    1. a buy below HFM's minimum volume, which HFM must reject with 10014, with nothing bought;
    2. a market buy of the smallest volume (0.01 lot) carrying a stop-loss 3 % below, which must fill with HFM holding the stop;
    3. once HFM's history shows the buy, the same order sent again, which must buy nothing more;
    4. the fill read back from HFM's deals;
    5. a sell naming the trade, which must close it, with HFM's closing deal read back as that sell's (proving how HFM tags an exit);
    6. HFM's balance moving by exactly what the check's deals booked, with nothing left open.
  - **Cleanup:** whatever fails, it closes what HFM holds under the check's own order IDs, retrying with fresh IDs and a wide price. Its last step names any position it could not close: close it in MT5 on the Windows VM (comment starting `ct-hfm`).
  - **Record:** each run is recorded as `hfm-mt5-trade-1` with the account's fingerprint. It never counts as the broker contract that lets an account be opened.
- **Bridge version 3 (2026-10-22):** it also reports the swap mode, the triple-swap day and the point size, so the tests count the overnight swap. Update it as in `bridge/README.md` → Updating; an older bridge keeps working, and the pages then say the swap is "not reported yet".
- **Stops:** each HFM entry carries its approved stop-loss, so HFM holds the stop from the fill even if the bridge is offline. The server refuses an entry with a stop while a bridge older than version 2 is connected; update it as in `bridge/README.md` → Updating.
- **Opening the account:** on **Operations → HFM demo**, choose an alias and the USD to manage. This needs a PASSED check for the account the bridge reports.
- **Trading it:** under **Risk policy → What may be traded**, add `CFD:XAU/USD@HFM` (and/or `CFD:BTC/USD@HFM`), venue `HFM` and currency `USD`. Raise `max_order_notional`, `max_position_notional` and `max_gross_exposure` above about USD 4,200 (the smallest gold trade is 1 oz). The cross-venue price check compares HFM gold with PAXG/USDT and HFM BTC with BTC/USDT.


## 12. Demo auto-trader (ADR-030)

**Since 2026-10-22 the auto-trader has its own page: Auto-trader (`/trader`, first in the menu).** It shows the money, the limits and today's use; the total and today's result, wins and losses, best and worst; open trades with their result now and the loss if the stop is hit; trades waiting for you; how far each market is from its breakout; a result curve and a bar per trade; and the history. It refreshes itself every minute. On Telegram, `/trader` sends the same in a few lines.

- **Start or change it:**
  - Press **Change money or settings** (or **Start**).
  - Enter **how much money** it may use, choose **Careful / Normal / Bold** (0.5 / 1 / 2 % of that money per trade) and **Automatic** or **Ask me first**, then **Show my plan**.
  - The plan shows the most one trade can lose, the daily stop, and for each market what one trade ties up and risks today, and the least money each care level needs.
  - Tick the markets and press **Start** (with your authenticator code if asked). New settings replace the old ones at once.
- **Daily rules and one auto-trader per account (since 2026-10-24, ADR-030 addendum 5):**
  - On the setup page choose the **account**, the **bars** (1-hour, or daily) and the **rule**. Daily bars offer Turtle 20/10, Turtle 55/20, the 200-day average and the trend ensemble; 1-hour bars offer Turtle 20/10.
  - A daily rule decides once a day, usually within the hour after 00:00 UTC (about 03:00 in Addis Ababa). It is automatic only, and lasts 90 days unless you choose otherwise.
  - Without a fresh price, a daily signal waits and Telegram says so once; a daily exit that did not happen is tried again the next hour.
  - Each account can run its own auto-trader. `/trader` switches between them; **Stop this auto-trader** stops one, and **Stop all** every one. Starting changes only the chosen account.
  - Telegram tells you 7 days and 1 day before an auto-trader ends; renew it from the setup page with your code.
- **The real fee (since 2026-10-24):** once HFM (or the Binance test network) has filled a trade, Risk policy → Fee per venue shows the commission it charged, in bps a side, and the value to set if it differs from the policy. The Gold page and the morning briefing repeat it.
- **Telegram `/trader` and `/gold`** answer only a linked user with the right to read accounts (since 2026-10-23).
- **Morning briefing (since 2026-10-23):** the daily Telegram report's second message (05:00 UTC) ends with "Auto-trader and research":
  - the auto-trader's state, money and result;
  - the rule competition's verdict and the forward race leader;
  - gold's price, move and trend.
  If a part cannot be built it says so, and the report still goes out.
- **Decision guide (since 2026-10-23, ADR-033):** every proposal to buy carries "Should I take this trade?" on the approval page and under the Telegram card. It shows six signs: evidence, trend, time, cost now, cost of this trade and size. Each is ✅ fine, ⚠️ care, ❌ against or ❔ unknown. It is a guide, not advice.
- **Ask me first:** Telegram says **⏰ TIME TO TRADE** with the proposal card. Approve it there or in the portal, as any proposal. Nothing trades until you do.
- **Heads-up:** when a market is within half an hour's typical move of its breakout level, Telegram says a trade may come with the next hourly close (at most once per market every six hours).
- **Results:** each closed trade is reported as "✅ WIN +… USD" or "❌ LOSS −… USD" after fees.
- **Never more than your money:** open trades are never worth more than the money you gave (no leverage). A trade that does not fit is skipped and reported, never made bigger.
- **Half size after a bad run (since 2026-10-23, addendum 4):** five losing trades' worth below its best result, it sizes every trade to half your limit. It goes back to full size once the drop is under two and a half. Telegram tells you each switch, and the page shows "Trade size".
- **Stops for good (since 2026-10-22, addendum 3):** after losing ten trades' worth in total (5 / 10 / 20 % of the money at Careful / Normal / Bold), it switches itself off.
  - It starts a trade only if a full loss on it and on the open trades stays within that total.
  - When it stops, the page shows STOPPED ITSELF and Telegram says why. Open trades keep their stop.
  - To go on, start it again; a new total begins then.
- **What to expect (since 2026-10-22, addendum 2):** **Show my plan** also replays the auto-trader's own rule on the last 12 months of hourly prices with that plan. It shows:
  - the result, and its share of your money;
  - trades a week and the win rate;
  - the typical win and loss, the worst losing streak and the deepest drop;
  - each half, each month and each market;
  - the signals it would have skipped and why.
  The auto-trader page shows a short version for the settings in force, and Telegram `/trader` gives it in one line. It is a HISTORICAL SIMULATION with assumed costs (open "How this was tested"), not a promise. Right after a deploy the hourly history is still being fetched, and the page says how many days are stored.
- **Ideas and the forward race (since 2026-10-23):** the competition page also shows ideas from the system's own research (with the daily trend, in London and New York hours). They are judged on new prices only, and the race ranks every rule and idea by its result since 23 Oct 2026.
- **The rule competition (ADR-031):** **Auto-trader → See the leaderboard** (`/trader/competition`) shows whether any published rule has earned the auto-trader. Each rule is chosen on the earlier part of the prices, checked on the later part, then proven forward from 23 Oct 2026. It runs once a day by itself; the first run comes within hours of a deploy. "EARNED" means eligible for review: a rule is added only by a reviewed code change, and used only when you start the auto-trader with it.
- **Gold (since 2026-10-22, ADR-032):** **Gold** in the menu shows:
  - gold now: price, change, trend, volatility and the session;
  - a one-year chart, and whether one ounce fits your money;
  - why the auto-trader lost on gold (costs, stops, sessions, trend), how to win, gold in the rule competition, the long-run benchmark, and your gold trades.
  Telegram `/gold` gives the summary. Costs decide the hourly gold result: confirm HFM's commission (MT5 History) and set Risk policy → Fee per venue.
- **The market radar:** each market card draws the last 48 hours of the price the rule watches.
  - **Out of a trade:** the dashed orange line is where it buys.
  - **In a trade:** the green dashed line is where it sells, the dotted line is the stop, and a dot marks the purchase.
  Hover an hour to see its close.

The Operations card below still works for the original limits-only mandate.

The auto-trader trades by itself on a **paper or demo account only**, under a mandate the owner grants on **Operations → Demo auto-trader**. Live accounts cannot have a mandate: the database refuses one.

- **Start:**
  - Choose the account, for example `hfm-demo [SIMULATED · DEMO]`, the rule (Turtle 20/10) and the instruments.
  - Set the limits. The defaults are a $30 loss at the stop per trade, 5 trades a day, 2 open positions, no new trades after a $60 loss in a day, and 30 days.
  - Enter an authenticator code if the last one is older than 10 minutes.
  - Telegram confirms: "Auto-trader ON for …".
- **What it does:**
  - **When:** every 5 minutes it checks the newest completed 1-hour bar. HFM bitcoin follows Binance BTC/USDT, and HFM gold follows Binance PAXG/USDT.
  - **Buying:** on a close above the prior 20-bar high it buys, sized so the loss at the stop (3×ATR(20) of the hourly bars below entry) is at most the limit.
  - **Selling:** on a close below the prior 10-bar low it sells what it bought.
  - **Reports:** each trade arrives as "AUTO TRADE … on hfm-demo [SIMULATED · DEMO]", followed by the usual order and fill messages.
  - **Skips:** a skipped trade says why, for example "the smallest trade (1) would risk about 44.10", "today's 5 auto trades are used", or "mode EMERGENCY_STOP".
- **What still applies:** every risk check, the protective stop on every entry, the emergency stop, and reconciliation. A trade the risk checks refuse is recorded NON_EXECUTABLE with the reason.
- **Stop:** press "Stop the auto-trader" on Operations; no code is needed. Open positions keep their stop. Close them from Portfolio with an approved exit if you want.
- **Watch for:**
  - With the PC asleep, the HFM bridge stops, prices go STALE and nothing is proposed.
  - Gold trades only while its hourly range is small enough for one ounce to fit the limit.
  - The rule was tested on daily bars; on hourly bars the results are a forward test, not evidence of an edge.

## 13. Go-live readiness: recording gate evidence (S34)

`/golive` and `cosmic golive status` evaluate gates A–I from recorded evidence. Each gate says why it has not passed and what passes it. Recording evidence never enables live trading:
- C, F and I stay BLOCKED while no live adapter exists; G needs its paper period and the paper fills compared with Binance's real order book (S41), which the worker does by itself after each paper fill on Binance prices;
- gate I is the owner's own activation with a fresh code, and no command can record it;
- live modes require every gate PASSED as evaluated, not merely recorded.

A record is permanent (append-only; the latest record of a gate counts), so record PASSED only on evidence that covers the whole gate. Write the evidence as JSON, check every value, then record it:
```bash
# gate H: the restore drill of 2026-10-19 (IMPLEMENTATION-STATUS S18) and the rest of H
cat > h.json <<'JSON'
{"restore_drill": "2026-10-19, scripts/drill-backups.sh on the newest production set: DRILL PASS, 10 checks; --negative refused a tampered copy and a wrong key",
 "backups": "cosmic-backup.timer daily 02:30 UTC; verify.sh checks a backup from the last 26 h",
 "monitoring": "<what you checked, and when>", "alerts": "<what you checked, and when>",
 "runbook": "docs/15-operations-runbook.md at the deployed commit"}
JSON
ssh cosmictrading 'docker exec -i cosmictrading-worker-1 sh -c "cat > /tmp/gate.json && cosmic golive record H --status PASSED --evidence /tmp/gate.json"' < h.json
```
Replace every `<…>` with what you actually checked before you record; a placeholder is not evidence. What each gate takes:
- **A:** `deploy/vm/verify.sh` on the VM (13/13 and 10/10 on 2026-10-19), the VM's size and use (3 vCPU, 10 GB RAM, 98 GB disk; about 1.5 GB RAM and 11 % of the disk in use, docs/12 §9; the size against the plan's 4 vCPU and 200 GB is still open), and a backup taken before changes.
- **B:** `make check` for the deployed commit.
- **D:** the adversarial tests (`tests/trading/test_acceptance.py` AT-04 to AT-08 and AT-14; the scenarios in `docs/reports/2026-10-16-acceptance-scenarios.md`) and `tests/security`.
- **E:** the failure and chaos tests (AT-09, AT-11, AT-20, `tests/integration/test_database_outage.py`; the chaos and restart phases of `scripts/local-verify.sh`) and the VM restart of 2026-10-20 (15/15 and 11/11, IMPLEMENTATION-STATUS S20).
- **H:** monitoring, alerts, backups with a restore drill, and this runbook.
- **G:** 20 closed simulated trades over 30 days, and 20 paper fills compared with Binance's real order book that are realistic (Risk policy shows them). Record G once both hold.
- **C, F and I** need the live adapter in the reviewed code (ADR-034 lock 1) before they can pass.

### 13.1 Real money: the locks you open, in order (ADR-034)

The real-money link to Binance is built and kept off. `/golive` lists the seven locks with their state now. Nothing below happens by itself; each step is yours.

The **road to real money** card at the top of `/golive` (and Telegram `/golive`) says how far gate G's paper period and fill comparison have come, when they could hold at the recent pace (an estimate, never a promise; no date while nothing happens or while the fill comparison fails), and your next steps from the locks still locked.
1. **Gates A–H:** record their evidence (above).
2. **Your internet address:** ask your provider whether the server's outgoing address is static (B-11). The key must be locked to it.
3. **At Binance:** create a self-generated Ed25519 key with **reading and spot trading only**, an **IP restriction** to that address, and **withdrawals, transfers, margin, futures, options, portfolio margin and FIX trading off**.
4. **The server's env file:** `COSMIC_LIVE_VENUES=["BINANCE"]` and `COSMIC_MAX_AUTHORITY_MODE=APPROVAL_REQUIRED`. Mount the live key files for the worker the same way as the test-network keys (§9), then restart.
5. **The contract run:** run the test-network contract again (§9) on the deployed code. Real money counts only a PASSED run of the code as it is.
6. **The key check:** `cosmic broker binance-live-check --from-secrets` in the worker. It places no order. It must end with `KEY CHECK PASSED`. From then on, the worker checks the key every 6 hours; a failure, or no passing check for 26 hours, ends real money.
7. **The reviewed code change** that registers `binance_spot_live` in `LIVE_ADAPTERS`, released like any other version.
8. **The account:** on `/golive`, "Open the real-money account" with the USDT it may manage (at most 1,000), with your code. The worker opens it from Binance's balances and reconciles it. The rest of the USDT, BTC, PAXG and XAUT on the Binance account is recorded as unmanaged; other coins are yours and not counted. The account trades only with the key it was opened with: a new key needs a new account.
9. **Your activation:** on `/golive`, "Activate real money" with a cap (at most 1,000), a number of days (at most 90), your reason and your code.
10. **The mode:** switch the mode to `APPROVAL_REQUIRED` under Operations with your code.
11. **The auto-trader, asking:** on `/golive`, "Let the auto-trader ask me" with a daily rule, the money it may use (at most the activation's cap) and how careful. Each signal on daily gold comes just after 00:00 UTC (03:00 in Addis Ababa) as a proposal on Telegram and in the portal, priced by Binance's own book. It waits up to 18 hours for your approval with a code; nothing is sent until you approve it. It goes out only while the price is within about 0.5 % of the proposal's: approve it soon after it arrives. How soon matters: on Binance gold from 29 Sep 2025 to 2 Nov 2026 (HISTORICAL), the order would still have bought as proposed 1 hour after the signal on 66 % of days, after 3 hours on 51 %, 6 hours 47 %, 12 hours 38 % and 18 hours 28 % (less after a busy day); otherwise it is asked again at the new price, with your code again. The road card on `/golive` and Telegram `/golive` show these figures from the latest prices (S51). If the price has moved further by the time you approve, it is refused and the proposal ends. The auto-trader then asks again at the new price, at most twice that day and at most once an hour; reject any of them and it stops for that day. A proposal never lasts past the next daily decision, and none is made in the last hour before it.

To end real money at any time, press "End real money now" on `/golive` or the emergency stop; either way the mode falls back by itself.

## 14. The $100 rehearsal (S37, ADR-035)

**Start with $100** in the menu (`/rehearsal`). It shows where $100 can trade gold, what each daily rule did in the past with $100 at Bold, the range of possible years, how money grows with a monthly addition, and what must be ready first.

- **Before you start** (one step since S46): under **5. Before they start**, "Get them ready in one step" lists what the risk policy lacks for both rehearsals: each venue's fee and HFM Cent's market in the lists.
  - Enter your Binance fee: 10 (0.1 %), or 7.5 if you pay fees in BNB. It applies to every Binance account, a real-money one included.
  - Tick any advised limit you agree with (the loss streak, the drop from the best, the open risk). Each applies to every account; leave it unticked to keep yours.
  - Apply with your code. It is one risk-policy change, recorded with the list as its reason. Editing Risk policy by hand still works.
- **Start:** choose a daily rule and press **Start the $100 rehearsal** with your code. It opens the paper account `rehearsal-binance-100` with 100 USDT and starts its auto-trader for 90 days: daily bars, automatic, Bold, stop for good at 80.
- **Every day:** it decides once, usually within the hour after 00:00 UTC. Telegram `/rehearsal` shows the money now; `/trader?account=rehearsal-binance-100` shows everything.
- **If it parts from its replay** (since S45): one alert, "did not follow its replay", names the days; a later day comes as a notice on it. Look at its skipped signals on Start with $100 and the auto-trader page, then acknowledge it under Alerts. It ends by itself when the run ends or is renewed.
- **If its rule does worse than its history** (since S48): one alert, "is doing worse than nearly all of its history", with the numbers since the rules were chosen; it stays ("still watched") until the rule's record is usual again. Telegram `/rehearsal` shows each rule in use against its history. Read "How far to trust it" on Start with $100; consider another rule at the next renewal, and do not start real money on that rule while the alert stands. Acknowledge it under Alerts. A few trades say little: the alert means "look", not "it is broken".
- **Renewing by itself** (since S49): when you start a rehearsal you may tick "Renew it by itself". Each run then continues when it ends, on the same rule, from the money it holds then, never with a lower floor; a trade still open is taken over by the new run, so its rule goes on managing its exit. It never renews after a run that stopped itself or that you ended, and not while new trades are paused (the emergency stop among them). If it cannot renew (at its floor, the fee removed), you are told once and Start with $100 says why. "Stop renewing" on Start with $100 stops that (no code needed); the run itself goes on to its end. Simulated money only. Without it, a trade still open at the end keeps its stop, and when its rule says sell you are told once (S50); close it on Portfolio with your code if you agree.
- **After 90 days:** renew from `/rehearsal`. It starts from the money it holds then, still stopping for good at 80. A rehearsal that stopped itself is not restarted.
- **The HFM Cent side (since 2026-10-27, S38):** a second rehearsal, `rehearsal-hfm-cent-100` (100 USD), on HFM's own gold prices with the Cent account's 0.01-oz lots and HFM's swap. Before starting it, under Risk policy:
  - set `venue_fees` `HFM_CENT=0` (a Cent account charges no commission);
  - add `CFD:XAU/USD@HFM_CENT`, `HFM_CENT` and `USD` to the lists.
  The one-step form above does both. It needs the HFM bridge running; without fresh HFM prices it waits. A Friday signal on gold is acted on at Monday 00:00 UTC.

### The HFM gold account first (since S55)

The home page opens with "Your HFM gold account" (`reporting/hfm_home.py`), for whoever may read the account.

- **The five answers:**
  - **system working:** the worker's heartbeat, and a reconciliation with HFM that passed in the last 15 minutes;
  - **broker connected:** the bridge reported in the last 15 s, MT5 is connected, the account is DEMO, and its money is USD;
  - **automatic trading running:** an active HFM mandate, a mode that allows it, and a smallest gold trade that fits its money and loss per trade;
  - **money protected:** every open HFM position holds a stop-loss at HFM;
  - **needs attention:** open warning and critical incidents, and each "no" above.
- **Where the figures come from:**
  - HFM's own report: balance, equity, open positions with their stop-loss, and today's and the total result, from HFM's deals with commission, swap and fees;
  - our records: decisions and the last check;
  - HFM's XAUUSD quote: the gold price.
- **Status:** PROBLEM when the system or the broker answer no, or a position has no stop-loss; NEEDS YOU for any other no.
- **The money and identity checks** (`mt5_bridge._state`, and the server's command hand-out in `bridge_sync`):
  - An account whose money is not USD (a Cent account's US cents) is refused for orders and reconciliation, until Cent accounts are handled.
  - So is any MT5 account other than the one the open HFM account was opened on (the fingerprint of the broker contract that let it open).
  - Each shows here as a problem, and reconciliation opens its own incident with its own advice (`…venue_unreachable:<alias>:money` or `:other-account`).
- **Current facts only:**
  - HFM's figures and the protection answer count only from a fresh report of a connected MT5 with an account. Otherwise protection is "unknown", and the figures are marked "last known, not current".
  - Trades HFM holds that the bridge does not follow (other symbols, opened by hand) show in HFM's equity or margin. They make protection a no, and the status PROBLEM.

- **A slow report (since S57):** a read of the bridge's report that finds it 15–30 s old waits up to 10 s for the next one (`mt5_bridge.SLOW`, `SLOW_WAIT`). An older report is refused at once. In the week to 2026-11-04, 18 of 2,016 checks had failed on a report 15–17 s old.
- **The test trade (since S57)** (`trading/hfm_test_trade.py`, POST `/hfm/test-trade`, PROPOSE_TRADE):
  - **What:** on the open demo account, the evidence that orders reach HFM, fill, keep HFM's stop-loss and reconcile. It is the one trade cycle the trade check (S56) cannot do there.
  - **The steps:**
    1. it proposes the smallest gold buy (0.01 lot = 1 oz) at the ask + 0.1 %, IOC (filled at once or not at all), with a stop-loss 3 % below; the proposal lasts 15 minutes;
    2. the owner approves it with their code, and only then is it sent;
    3. the panel's **Close the gold trade** proposes the exit (`/portfolio/hfm-demo/exit`), which the owner approves the same way. It is offered only for gold our records hold and HFM reports, while the broker answer is yes and no sale already waits;
    4. the five-minute reconciliation then compares the ledger with HFM's balance to the cent.
  - **Offered only when it is safe** (`refusal`, asked again by the action under an advisory lock):
    - the account is active and its last check passed;
    - the bridge's report is fresh, DEMO, in USD and from the account it was opened on (`mt5_bridge.report_problem`, the adapter's own rule);
    - MT5 is connected with Algo Trading on (`trading_off`);
    - gold trades for the next hour (at least 45 minutes to close it once approved);
    - nothing is open at HFM or here;
    - no trade on the account waits for a decision or is being sent.
  - **What it changes:** its result counts in the account's results, in the day's loss of the HFM auto-trader (whose stop for good counts only its own trades), and in the risk policy's run of losses.
  - **The evidence it leaves:**
    - the intent, its approval and the order;
    - the bridge commands and HFM's deals (by the order's magic number);
    - the fills and the ledger;
    - the reconciliation run after the close.
    Read them read-only on the server (runbook §11).

### HFM gold only (since S61–S62, ADR-037)

- **Candles** (`market/hfm_candles.py`, source `hfm_mt5_bridge`, instrument `CFD:XAU/USD@HFM`):
  - **live:** from `bridge_sync` each second; skipped when the tick is over 10 s old;
  - **rebuilt:** by `gold.candles_backfill` daily from stored quotes;
  - **the broker's own:** `gold.hfm_history` hourly, through bridge version 4's `RATES` (it logs "cannot send candles; update the bridge program to version 4" until then).
- **Installing bridge version 4 on the Windows VM** (an owner step):
  1. copy `bridge/cosmic_mt5_bridge.py` from the repository over `C:\Users\cosmic\cosmic-bridge\cosmic_mt5_bridge.py`;
  2. end the "COSMICTRADING MT5 bridge" task in Task Scheduler and run it again (or sign out and in).

  The home page's System health shows `v4` once it reports.
- **The simulation** (`gold/sim.py`):
  - job `gold.sim_tick` every 5 s, five checks a second apart: stops, targets, swap, a decision on each new 1-minute candle;
  - its tables are `gold_sim_*` (migration 0020); a decision is unique per account and candle.
  - To see why it waits: the Simulation page's decisions, or `SELECT bar, decision, action, reasons FROM gold_sim_decisions ORDER BY bar DESC LIMIT 20`.
- **Binance paused:** `mandates.PAUSED_VENUES`. The auto-trader skips any market on Binance, or whose signal is Binance's. To resume, empty it in a reviewed change.
- **My Gold Auto-Trader** (since S63, `/gold/sim`):
  - POST `/gold/sim/review` shows the calculated figures and starts nothing;
  - `/gold/sim/start`, `/gold/sim/settings` and Automation ON need APPROVE_TRADE with a fresh code;
  - Automation OFF (`/gold/sim/automation`), `/gold/sim/stop` and rejecting (`/gold/sim/answer`) need MANAGE_APPROVED_POSITION and no code.
  - Account states: RUNNING, PAUSED (automation off; positions still watched), STOPPED.
  - Unanswered asks: `SELECT at, decision, reasons FROM gold_sim_decisions WHERE action = 'ASKED' ORDER BY at DESC LIMIT 5`.
- **HFM Demo mode** (since S64):
  - A mandate with rule `gold_reading` on `hfm-demo` (granted from My Gold Auto-Trader; POST `/gold/hfm/off` ends it, MANAGE_APPROVED_POSITION, no code).
  - Its decisions: `SELECT bar, decision, action, reasons FROM gold_hfm_decisions ORDER BY bar DESC LIMIT 20`.
  - Its trades are ordinary intents with `details->>'mandate_id'`, through the usual execution, protection and reconciliation.
  - A failure in its decision is logged as `gold_hfm_failed` and never stops the simulation's checks.
  - **The fee (since S65):** HFM's own deal records give the commission (`gold/hfm_costs.py`). The owner's HFM Demo START records it as a risk-policy version when the policy has no HFM entry of its own; the reason holds the evidence.
- **Bridge version 5** (since S66): needed for HFM shorts. To install it on the Windows VM:
  1. Copy `bridge/cosmic_mt5_bridge.py` to `C:\Users\cosmic\cosmic-bridge\` (back up the old one first).
  2. End the running `python.exe`; `start-bridge.bat` starts it again within 10 s.

  With an older bridge, a SELL waits ("the HFM bridge … must be version 5") and nothing is sent.
- **Bridge version 6** (since S73): reads HFM's older candles from MT5 (RATES with `before`, HFM's server time), read-only, installed the same way. With it the background job `gold.hfm_deep_history` (every 20 s) stores one page of 2,000 older candles per timeframe until `DEEP_FROM` (2022-11-01) or the oldest MT5 holds; its log line `hfm_deep_history` shows the pages and the timeframes done. The answers of RATES commands are kept as candles only (`bridge_commands.result` shrinks to `{"kept_as": "candles", "rates": n}`).
- **The self-test** (since S67):
  - It writes `gold_hfm_selftests`, one row per run: phase, the two intents, the outcome and the evidence. Read it on My Gold Auto-Trader, or with `SELECT phase, outcome, evidence FROM gold_hfm_selftests ORDER BY requested_at DESC LIMIT 1`.
  - Its trades carry `details->>'self_test'`.
- **The AI's second opinion** (since S68): job `ai.gold_opinion`, every minute, at most one opinion per 5 minutes, into `ai_gold_opinions`. Switching it on:
  1. Put a free key (Groq, Gemini or OpenRouter, an account with no payment method) in the server's secrets.
  2. The owner attests the free tier and approves a model on AI.

  With no key it logs `gold_opinion_unavailable` and nothing is sent.
- **Telegram approvals** are off (`COSMIC_TELEGRAM_APPROVALS`, default false): the bot points to the portal, and `approvals.decide` refuses a Telegram approval. Turning it on is a reviewed decision of the owner.
- **HFM exits** (since S63): an approved exit on the HFM demo is sent with the position's stop-loss still on; MT5 removes the stop when it closes the position. The stop order then reads CANCELLED with no "protection ended at the venue" incident. That incident still opens when a position is closed in MT5 by hand.

### The gold auto-trader settings (since S60)

- **The page:** `/hfm/settings` (READ_ACCOUNT to see, APPROVE_TRADE with a code to start; opening the simulated account needs ADMINISTER_SYSTEM). `reporting/hfm_settings.py` holds `preview`, `current` and `start`.
- **The modes:**
  - `SIMULATION` uses the PAPER account `hfm-sim` (venue `HFM_CENT`, virtual 10,000 USD, opened on first start) trading `CFD:XAU/USD@HFM_CENT`. The risk policy must allow that instrument and venue, with an `HFM_CENT` fee (0).
  - `HFM_DEMO` uses `hfm-demo` and `CFD:XAU/USD@HFM`.
  - Starting one ends the other's mandate (REVOKED, with the reason). Rule `turtle_20_10` on hourly bars.
- **The sizing:**
  - `auto.size_entry`, the auto-trader's own. A CFD mandate's open trades may be worth up to `CFD_EXPOSURE` (10) × its money (ADR-028 addendum).
  - The fully-paid books are unchanged. The account's cash check (R07) reads their cash, but on a demo with CFDs on margin it reads the free margin (ADR-054).
- **The preview's figures:**
  - The balance and free margin are HFM's report (demo) or the simulated cash.
  - The leverage is HFM's report; the margin is value ÷ leverage, shown only (HFM checks it).
  - Commission comes from the policy's venue fee; the swap from the bridge's swap terms.

### Trades the owner makes by hand (since S59)

- **What counts as by hand:** a trade with MT5's magic number 0, made from the desktop, phone or web. It is the owner's own; the system's orders always carry a magic number.
- **Decided by position** (`mt5_bridge.by_hand`): a deal belongs to the owner when its position was opened by hand. HFM tags stop-out deals with magic 0 (seen on the owner's own stop-outs, 2026-11-04), so a stop-out of the system's position stays the system's. A hand close of the system's own position also stays the system's, so the check with HFM shows it as a disagreement, and it fails closed.
- **The adapter leaves them out** of the open orders, the fills and the balances it reports. A position by hand is in HFM's balance only once it closes.
- **Booked once:** each such deal's profit, commission, swap and fee is booked by the reconciliation as UNMANAGED against CAPITAL (`ADJUSTMENT_RECONCILE`, ref_type `venue_own_trade`, ref_id `<account>:<deal>`), outside the system's money. The comparison with HFM's balance stays exact to the cent.
- **The home page:**
  - marks them "(yours, by hand)" (and "sell" for a short);
  - gives their count and result;
  - counts them in "Is my money protected?". One without a stop-loss is a PROBLEM, with "set one in MT5, or close it".
- **Why (2026-11-04):**
  - The owner traded gold by hand from the MT5 app between 06:53 and 06:59 UTC.
  - The check with HFM failed, with 4 fills unknown to the account, a cash gap and a position.
  - That raised a CRITICAL incident, which blocks every account's trades (R15).
  - The owner chose to keep their trades apart.

### The HFM real-account checklist (since S58)

`trading/hfm_ready.py`, on `/golive` for whoever may read the account (its evidence is the account's own trades), and as one line on the home page. Eleven checks, each PASSED, NOT MET or BLOCKED from recorded evidence:

1. **Connected:** the bridge's report passes `report_problem` and `trading_off`.
2. **Reliable:** at least 99 % of the last 7 days' checks with `hfm-demo` passed, with at least a day of them, the latest PASSED, and none that found our records and HFM's apart (a failed check is either "could not reach HFM" or a disagreement).
3. **Prices:** HFM's XAUUSD prices in the last 24 hours, the latest within 60 s while gold is open.
4. **Filled:** an ENTRY on `hfm-demo` filled, with its STOP_LOSS acknowledged by HFM.
5. **Closed:** an EXIT, stop or take-profit filled, with a PASSED check with HFM started after its fill.
6. **Recovers:** in 30 days, warnings of HFM unreachable (`data.bridge_offline:hfm-demo`, `accounting.venue_unreachable:hfm-demo`), each closed by itself, and none open. No outage yet is NOT MET: recovery is not shown.
7. **Cent demo**, 8. **30 days on it**, 9. **the real account's own bridge**, 10. **sizes from its own rules:** BLOCKED in this build. A USC account is refused (S55), and no real-account bridge exists.
11. **Authorization:** BLOCKED while no HFM adapter is in `LIVE_ADAPTERS` (ADR-034 lock 1).

**The switch of MT5 to a real account** is refused by three layers on their own (`test_switching_to_a_real_account_sends_nothing`), with no order sent, even for a trade approved before the switch:
- the adapter (`report_problem`): no command is made;
- the server's command hand-out (`bridge_sync`): nothing is handed to a non-demo account;
- the bridge program: "the bridge trades demo accounts only".

### The paper rehearsals on the home page (since S52)

Folded below the HFM panel since S55, marked SIMULATED. Unfolded, it reads "Paper rehearsals", for the owner (whoever may approve trades and open accounts):

- **Its state:**
  - **RUNNING:** nothing to do.
  - **READY TO START:** start a rehearsal not started yet, or renew one whose run has ended.
  - **NEEDS YOU:** a step only you can take, usually with your code. Examples:
    - the emergency stop, or a mode that allows no simulated trades;
    - an open critical incident;
    - a missing risk policy, fee or market;
    - a run the risk policy refuses (for example after a drop from the account's best);
    - a run that could not renew itself.
  - **PROBLEM:** the worker, the prices or the HFM bridge. The auto-trader waits until they are fixed.
  - **ENDED:** each rehearsal stopped for good at its floor. That is their result.
- **A checklist:** the system, each side's prices, fee and market, and how each run stands. Below it, each running side's money, rule and end date.
- **One button:** it takes you to the next step.

**HFM's gold hours:**

- **Weekdays:** HFM's gold pauses for a daily break from 17:00 in New York. With the bridge connected, that pause shows as waiting, not as a problem. So do the first hour after the Sunday reopening and a quiet market of up to ten minutes.
- **Weekends:** the market shows as closed, but the bridge must still report.
- **Problems:** a bridge that does not report, its terminal cut off from HFM, prices that reach the bridge but are not stored, or a weekday with no new HFM price for longer. On a US holiday it closes for, the panel says which one, and it is no problem.

The panel reads its daily-bar rules from the auto-trader itself. The newest daily bar must be fresh, and it needs 400 days of history.

## 15. The news guard's calendar (S141d, ADR-056)

The robots open no new trade 15 minutes before and after the US jobs report, the CPI and GDP with PCE, nor from 15 minutes before to 90 minutes after the Fed's decision (13:45 to 15:30 New York, its whole press conference). The dates live in `src/cosmic/trading/news.py`, read from the official calendars (its `SOURCES`), and are known to `KNOWN_UNTIL` (1 January 2028).
- **From 30 days before that day** the morning report says the calendar ends. Add next year's dates then: the BLS publishes its schedules for the next year in the autumn (the jobs report and the CPI pages), the BEA its next year's on its schedule's "next year" page, and the Federal Reserve its meetings earlier (the statement on the second day, at 2:00 p.m. New York time). Copy them as published; never estimate one.
- **After that day** every new trade waits (R13 is UNKNOWN): no news is never assumed. Exits, stop-losses and take-profits are never held back.
- **A date the BLS moves** (its pages say a date can change, usually at least a week before): correct it in `news.py` and release.
- **Where the owner sees it:** the robot cockpit on the dashboard (the window now, or the next one) and the morning report (the next window, and the last that held a signal).

## 16. The outside watchdog and System health (S141e, ADR-057)

Every alarm of this system is sent by the system itself. The outside watchdog is the one that is not: the owner's own free check at Healthchecks.io, told "alive" by the worker every minute.

**Setting it up (the owner, once):**
1. Sign up at healthchecks.io (free) and add a check: period 1 minute, grace time 10 minutes. Its email alerts go to the address you signed up with.
2. Copy the check's ping address. It starts with `https://hc-ping.com/`. Treat it as a secret: whoever has it can silence the check.
3. On the dashboard, open System health, then Outside watchdog: paste the address, type your authenticator code, then "Start the signal". Within a minute the "Outside watchdog" row turns green, and the check shows "up" at healthchecks.io.

**What its emails mean:**
- **"down":** no signal for over 10 minutes. The server, its worker, the database, the home internet or the power is down. Open the dashboard: if it does not open, the server or the internet is down; if it opens, the System health page shows which part is red.
- **"failed", with a reason:** the system runs, but Telegram's own sending has stopped. The reason says which: messages waiting, messages failed, or the bot silent. Telegram alarms do not reach you until it is fixed. The portal's Alerts page still has them all.

**Changing or stopping it:** the same form replaces the address. "Stop the signal" stops it; the check at healthchecks.io then reports "down", as it should. Each change needs your code.

**The access token's date:** the Cloudflare access token (used by the bridge's internet way and by releases) lasts a year, and its date cannot be read without its secret. Copy its expiry date from Cloudflare into System health, then "Cloudflare access token", with your code. The page warns 45 and 14 days before.

**The disk:**
- The worker samples it every hour. It warns 60 days, then 21 days, before 85 % is used; a release is refused from 85 %.
- Each healthy release removes the old programs' images, and the build cache older than 7 days (`deploy/deploy.sh`). It keeps the newest three, and every program production or staging ran in its last three releases, so a rollback of either stays possible. A listing that fails removes nothing and never fails the release.
- `docker system df` on the server shows what is left.

**The System health page:** one row per part, GREEN or RED, with the time of its last good signal and why it is red. A red row is acted on as its words say. Its other alarms reach you as before: the Alerts page, and Telegram if linked.
