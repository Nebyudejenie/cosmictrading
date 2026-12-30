# 14 — Observability, Backup and Recovery

## 1. Logs

structlog JSON to stdout: `ts` (UTC), `level`, `event`, `logger`, `process`, `correlation_id` (from `X-Request-ID` or generated; propagated into jobs and audit events), plus context. A redaction processor removes values under sensitive keys (`password`, `secret`, `token`, `api_key`, `authorization`, `cookie`, `totp`, `otp`, `csrf`, `dsn`) and scrubs any configured secret value and known key patterns anywhere in the event. Docker `json-file` driver with `max-size=10m`, `max-file=5` per service (set in `compose.prod.yaml` and as the daemon default by `deploy/vm/bootstrap.sh`); journald capped at 1 GB. No stack traces reach HTTP responses; they are logged server-side with the correlation ID shown to the user.

## 2. Metrics and health

- `/healthz` (liveness), `/readyz` (DB + migration head).
- `worker_heartbeats` every 15 s; the command center, `/api/v1/status` and `/internal/metrics` show heartbeat age, and the command center lists a heartbeat older than 60 s under "needs attention". No incident row is written for it (a dead worker cannot write one). Recovery is automatic instead: the container healthcheck fails when the heartbeat file is older than 60 s, and a watchdog thread exits the worker when its loop makes no progress for 120 s, so `restart: unless-stopped` starts a fresh worker whose startup recovery resolves uncertain orders (Docker alone only *marks* an unhealthy container).
- `/internal/metrics` (token-protected, blocked at the tunnel): process uptime, HTTP request counts by status class, job queue depth and oldest age by kind, job failures, source freshness age per source, AI calls/errors/rate-limited state per provider, AI reported cost (must be 0), orders by status, unknown orders, last reconciliation age and status per account, open incidents by severity, disk free %, DB size.
- A full Prometheus/Grafana stack is not deployed initially (resource budget); the endpoint makes it possible later.
- **The System health page** (S141e, ADR-057, `/health`): GREEN or RED for each part, with the time of its last good signal: the website, the database, the worker, Telegram, the morning report, the backups, the restore drill, terminals 1–3, Exness gold prices, each robot and its books against Exness, the disk, the domain, certificate and access token, the AI approval, the outside watchdog and the alarms. Gold's weekend, its daily break and the US holidays it closes for (`market/gold_holidays`, SH-1) are no fault: the page says until when it is closed. No new price at any other time is red.
- **The outside watchdog** (S141e): the worker tells the owner's own Healthchecks.io check "alive" every minute, or "failed" and why when Telegram's own sending stops. The check tells the owner by email when the signal stops for its grace time (10 minutes): the one alarm that needs nothing of this system (runbook §16).

## 3. Incidents and alerts

`incidents` with `dedup_key` (one open incident per key, occurrences counted), severity (`INFO`, `WARNING`, `CRITICAL`), category (`ACCOUNTING`, `SECURITY`, `DATA`, `AI`, `OPS`, `TRADING`) and resolution.

**Alerts (S11, `notify/alerts.py`).** Every alert is an `Alert` with six required answers — what happened, what is verified, what is uncertain, the risk now, what the system already did, and what the owner must do; an empty answer is rejected. `raise_incident` *requires* an `Alert` (the type checker enforces it at all 15 call sites), stores it with the incident, and notifies the owners only when the incident opens or escalates — repeats are counted, not re-sent. Alerts that are not incidents (emergency stop, blocked execution, escalated task) use the same type. Informational messages (approval requested, fills, trade closed, proposal expired) keep their own short format. `test_every_alert_answers_the_six_questions` drives a lost venue answer, a failed protective stop and the kill switch and checks every alert.

**Where alerts appear.** The portal **Alerts** page (unread first, mark as read; the command center shows the unread count) — available whether or not Telegram is configured — and Telegram for owners who linked an account. Incident sources: reconciliation failed; unknown order state; protective order degraded or blocked; unprotected remainder; illegal venue transition; overfill/oversell; kill switch activated; AI billing signal; AI outbound block; audit chain broken; source stale > 3× limit; disk < 15 % / < 10 %; configuration cap breach; orders in flight at restart. Since S141e, well before a limit (`ops.long_run`):
- the disk's 14-day trend, 60 and 21 days before 85 % is used;
- the domain's, the site certificate's and the Cloudflare access token's expiry dates (45/14 days; the certificate's 14/5);
- the AI approvals, 7 days before the last one in use ends;
- Telegram's own sending stopped (CRITICAL; the outside watchdog emails the owner too);
- the outside watchdog unreachable for 10 minutes;
- the off-site copy (S141e2): two failed tries in a row, a read-back that fails or differs, no set of the last 48 h in B2 (CRITICAL), the bucket at 8 GB.

**What the owner may switch off in Telegram** (T8, `/alerts`): news of trades, reports, the race and the lessons, for good or in quiet hours. An alarm never: `notify/categories` names the few kinds that can be held back, and every other one is sent, also one it does not know. A message held back is recorded `SKIPPED` ("switched off by the owner", "quiet hours") at once, so it never waits and never counts as a failure; the portal keeps it. The health page's morning report is then green once it was written to the portal, and says so.

Telegram's own sending counts as stopped (S141e2) only when two messages failed after all their tries (six over about 12 minutes) with none sent since, a message waited 15 minutes, or the bot is silent; one message sent ends it.

## 4. Backups (implemented in S9; `deploy/backup/`)

| Item | Method | Frequency | Retention |
|---|---|---|---|
| Database | `pg_dump -Fc` as `cosmic_owner` from a backup container built on the **same** `postgres:17-alpine` digest as the server, streamed straight into `age` public-key encryption (recipient in `/srv/cosmic/config/backup-recipients.txt`; the private key never lives on the VM). No plaintext dump is ever written to disk. | daily 02:30 UTC (`cosmic-backup.timer`) + before each deploy (`deploy.sh`) | 14 daily, 8 weekly, 6 monthly, and always the 3 newest sets (so a pre-deploy backup survives a later backup the same day) — `cosmic backup prune`, unit-tested |
| Configuration | `/srv/cosmic/config` (non-secret `cosmic.env`, `compose.env`, recipients, deploy history) as an encrypted tar. Compose files and code are in git. | with each DB backup | same |
| Off-site copy (S141e2, ADR-060) | The newest complete set, as it is (encrypted), to the owner's Backblaze B2 bucket under `backups/<stem>/`, only while gold is closed (the home internet line is the trading computer's); read back monthly (SHA256). A second copy on the owner's workstation over the home network (`scripts/copy-backups-home.sh`). | B2 once a day; the workstation daily | B2: locked 14 days, deleted after about 15 (bucket lifecycle); workstation: 7 daily, 4 weekly, 3 monthly |
| Secrets | **not** included. The owner keeps them in a password manager; docs/15 lists which secrets to re-create. | — | — |

Each backup set is four files sharing a stem `cosmic-<UTC>`: `.dump.age`, `.config.tar.age`, `.sha256` (verifiable with `sha256sum -c`) and `.manifest.json` (schema revision, `pg_dump` and `age` versions, the audit head sequence and hash taken before the dump, row counts of every table taken before the dump, file sizes and SHA-256). Counts and audit head are recorded *before* the dump starts, so they are lower bounds for the consistent snapshot that follows. VM snapshots (if the owner enables them in Proxmox) are an extra layer, not a substitute.

## 5. Restore and drills

`deploy/backup/restore-drill.sh <dir> <stem> <identity|->` starts a throwaway container from the backup image with `--network none` (no network at all), streams the identity into a tmpfs inside it (`-` reads it from stdin, so the key never has to be stored on the VM), restores, checks, and removes the container and its volume. Checks: checksums; `pg_restore --exit-on-error`; configuration archive decrypts; schema revision equals the manifest; `audit_verify()` passes; the pre-dump audit head is present with the identical hash; append-only tables hold at least their pre-dump row counts; every ledger transaction balances per asset; every order's event sequence is contiguous and no order lacks events; `UPDATE` and `TRUNCATE` on `audit_events` are refused (triggers survived the restore). Negative cases verified: a tampered dump fails on checksum, a wrong key fails to decrypt.

Production restore (`deploy/backup/restore.sh <dir> <stem> <new-db> <identity|->`) restores into a **new** database on the production server; it refuses a name that already exists and never drops or overwrites anything. The operator runs the drill checks against it, then switches `COSMIC_DB_NAME` and restarts web and worker; the old database is kept until the owner removes it.

## 6. Recovery objectives (initial, single VM)

- **RPO:** 24 h for routine data (daily dump); 0 for broker-side truth because reconciliation re-imports broker-confirmed orders/fills. Lower RPO needs WAL archiving to off-VM storage (not configured). If the server's disk is lost too (S141e2): the newest copy outside is at most about 2 days old in B2 (copied in gold's next break) and about a day on the workstation when it is on.
- **RTO:** ~1 h to rebuild a VM from the documented steps and restore the latest backup, given the secrets.

## 7. Migrations

Every migration runs after a pre-migration backup. `downgrade()` is tested in CI for each revision (`tests/integration/test_migrations.py`). Destructive changes use expand → migrate → contract across releases.
