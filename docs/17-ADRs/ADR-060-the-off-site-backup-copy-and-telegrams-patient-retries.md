# ADR-060: The off-site backup copy, and Telegram's patient retries

- **Status:** proposed, 2026-12-23 (S141e2, the second part of S141e).
- **Context:**
  - **The backups never left the server.** They are made every night at 02:30 UTC and before each deploy, encrypted before they touch the disk (ADR-019), and kept 14 daily, 8 weekly and 6 monthly. A broken disk, a fire or a theft would take the database and every backup together.
  - **The owner's decisions (2026-12-22):**
    - the copy goes to Backblaze B2 and to their workstation;
    - they type B2's key only into the portal;
    - S141e was released first without the copy, which follows as this small second part.
  - **Telegram's alarm was too quick (2026-12-23).** At 06:29 UTC a home internet drop of a few minutes made two messages fail after five tries in 25 seconds. S141e's rule ("any message failed in the last hour") then kept the CRITICAL alarm "Telegram messages are not being sent" open for an hour, and kept the outside watchdog told "failed", while 25 later messages went out. The owner's decision the same day: "A single failed Telegram message should retry, and only repeated failures should raise CRITICAL and the Healthchecks 'down' email."
  - **Two small findings of the independent review of S141e (P3):**
    - a watchdog address with a space or a hidden character inside passed the address check, then failed every ping without the "cannot be reached" alarm;
    - the app could rewrite the sealed watchdog address.

## Decision

1. **The B2 key is typed by the owner on the System health page, with their code, and checked with B2 before it is kept.**
   - The check uses B2's native API, version 4 (Backblaze's current version, which a new client should use):
     - the key must be for exactly one bucket;
     - it must be allowed to write, list and read files;
     - it must not be limited to a folder other than `backups/`;
     - a small test file is uploaded under `backups/`.
   - What the key may do beyond a copy (change the bucket's or a file's lock, make or delete keys, change or delete buckets) is said to the owner on the page and recorded, but not refused. The console's "Read and Write" key may carry some of it, and the bucket's 14-day lock is in Compliance mode, which no key can shorten.
   - The key is then sealed (`core.sealing`, bound to its row) and only the last four characters of its key ID are shown again. Only the worker opens it, to make a copy. A replaced or removed key keeps its record; the app may only mark it removed.
   - Errors say B2's HTTP status and its short error code, never its answer's body, the key or a token.

2. **The newest complete set goes to B2 once a day, and only while gold is closed.**
   - Production and the trading computer share the home internet line. A copy of about 0.3 GB must never slow an order to Exness.
   - So a copy starts only in gold's daily break (17:00–18:00 New York) or at the weekend, and only with at least 20 minutes of it left.
   - A copy still running 3 minutes before gold reopens stops. Nothing half-stored is kept: B2 keeps a file only once its upload is complete. It starts again at the next break.
   - The worker looks every 5 minutes, at background priority. The upload runs in a thread, so the robots' decisions keep the event loop.
   - The set goes under `backups/<stem>/`, the folder B2's lifecycle rule covers (hide after 14 days, delete a day later; about 15–17 days kept, about 5 GB).
   - Each file is sent whole, with its size and SHA1. B2 checks it, and B2 must report the same size and checksum back.
   - A refused upload takes a new upload address, up to five times, as B2's guide says.
   - One copy at a time. A new job comes every 5 minutes and an upload may take longer; a job that finds a copy still running says so and does nothing.
   - A try after a failure first lists what B2 already holds of the set, and never sends again a file held with the same size and SHA1: each stored file is locked for 14 days, so a second send would be kept twice.
   - After two failed tries in a row, the next upload waits 2 hours and the next read-back a day, so a lasting fault never sends 0.3 GB every 5 minutes all weekend.
   - Each try is one line in `ops_offsite_copies` (migration 0044). The table is append-only: a trigger refuses any change.

3. **Once a month the copy is read back:** each file is downloaded from B2 and its SHA256 compared with the set here.

4. **The workstation keeps the second copy** (`scripts/copy-backups-home.sh`, run daily by its cron).
   - It copies over the home network (`cosmictrading-lan`), never the internet line the trading computer uses.
   - It checks the copy with the set's own `.sha256`, and a copy that does not match is never kept.
   - It never trusts the server: it refuses a set dated in the future (it would never be pruned), unpacks only the set's own four files, refuses anything that is not a plain file, and moves the manifest last, so a set is only complete here once all of it is.
   - A step that writes to the server is tried once; only the listing is tried again.
   - It keeps 7 daily, 4 weekly and 3 monthly sets.
   - It appends one line to `home-copies.jsonl` next to the backups on the server. The worker reads that line and System health shows it.
   - The worker reads only the last 64 KB of that log and of `restore-drills.jsonl`, and skips any line it cannot read. A backup report that fails anyway is shown as an error; it never stops the heartbeat (which would stop every job, the robots included).
   - `scripts/drill-backups.sh --from-home` runs the restore drill on that copy, which proves that the copy outside the server restores. The private key lives only on the workstation.

5. **Alarms:**
   - **The copy to B2 failed two tries in a row: WARNING.** One failed try is tried again five minutes later, as Telegram's messages are.
   - **The monthly read-back failed two tries in a row, or the copy differs from the set here: WARNING.**
   - **No set made in the last 48 hours is in B2: CRITICAL.** A set made on Monday at 02:30 UTC waits about 44 hours for the next break that is not a weekend, so 26 hours would ring every week.
   - **The bucket holds 8 GB or more: WARNING.** B2 is free up to 10 GB, and what happens past that without a card is not documented.
   - Each alarm ends by itself once fixed. Removing the key ends them all.

6. **System health** gains two lines: "Off-site copy (Backblaze B2)" and "Copy on your computer" (green while the newest copy there is at most 3 days old).

7. **Telegram's patient retries:**
   - A message that cannot be sent is tried after 30 seconds, then after 1, 2, 4 and 5 more minutes: six tries over about 12 minutes. Only then is it FAILED.
   - `notifications.tried_at` records each try. Waiting messages never crowd the due ones out of a batch.
   - "Telegram is not well" (the CRITICAL alarm, and the watchdog told "failed") now means one of three things:
     - two messages failed after all their tries, and none was sent after the newest failure (however long ago: a time limit would clear the alarm, and tell the watchdog "alive", while Telegram is still down);
     - a message has waited 15 minutes, past its tries;
     - the bot has been silent for 5 minutes.
   - One message sent ends the alarm. One message that failed alone is no alarm; it stays recorded as FAILED.
   - Each send waits at most 15 seconds, and a batch stops after 60 seconds, leaving the rest untried. A hanging Telegram never keeps the bot from its heartbeat, so it is never taken for silent.

8. **The review's two findings:**
   - the watchdog address refuses spaces and hidden characters inside it, and a ping to an address the HTTP library cannot read is said, not raised;
   - the app may change only the watchdog columns that `remove` and `tick` write (column-level grant, migration 0044).

9. **The independent review of this part (two reviewers, 2026-12-23; no P0).** Its findings are all fixed and tested:
   - P1: two copies could run at once (one copy at a time, decision 2);
   - P2: an odd line in a record log stopped the worker's heartbeat (decision 4); the Telegram alarm cleared itself after an hour while Telegram was still down (decision 7); a set dated in the future (decision 4);
   - P3:
     - only Backblaze's own addresses are followed, checked whole (a line break after one no longer passes);
     - any error from B2's side (an odd answer, an unreadable address) is said as a failed try, never raised;
     - a removed key or watchdog address stays removed, by a trigger (migration 0044);
     - a session never shows its token;
     - a copy breaks off in the middle of a file when gold's reopening nears, not only between files;
     - held files are not sent again, and failed tries back off (decision 2);
     - each Telegram send has a time limit (decision 7);
     - the workstation's drill uses the home network too, and System health no longer names the winter hours of gold's break.

## Consequences

- After the release the owner has one step, once they have opened the B2 account and bucket (the steps of 2026-12-22, part 1): make the key and type it on the System health page (part 2). The workstation's daily copy is set up here.
- If the server's disk is lost, the newest copy outside is at most about two days old (B2), or a day old (the workstation, when it is on).
- A short internet drop no longer loses a Telegram message, and no longer raises the CRITICAL alarm or the watchdog's "down" email.
- Nothing here changes a trade, a size or a risk limit.
- **Known limits:**
  - The workstation shares the house with the server: it protects against a broken disk, not against fire or theft. B2 covers those.
  - The 48-hour alarm is late by design, and the failed-try alarm covers the first missed break.
  - Which capabilities B2's console gives a one-bucket "Read and Write" key is not documented, so they are read at save and shown.
