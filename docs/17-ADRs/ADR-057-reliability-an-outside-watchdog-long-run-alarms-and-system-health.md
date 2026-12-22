# ADR-057: Reliability: an outside watchdog, long-run alarms and the System health page

- **Status:** proposed, 2026-12-13 (S141e). The owner asked for it on 2026-12-11 as "safety work, allowed under my 10 Dec stop": "Tests and Qodo review, then my deploy."
- **Context:** the owner asked for four things:
  1. every alarm that exists, with what triggers it, how fast it reaches them on Telegram, and whether it was tested (sent to them as the reliability report of 2026-12-13);
  2. a gap check, plus an outside watchdog that tells them by Telegram or email when the system's "alive" signal stops for 10 minutes;
  3. long-run health (disk space, the database's size, backups, log growth, certificate and token expiry dates), with an alarm well before any of them runs out;
  4. one dashboard page, "System health", green or red for each part, with the time of its last good signal.

  The gap check found five gaps:
  - **Every alarm is sent by the system itself.** When the server, its worker, the database, the home internet or the power is down, nothing tells the owner.
  - **Telegram cannot report its own failure.** When its sending stops (a message that failed 5 times is never sent again; the bot can fall silent), the owner hears nothing on Telegram. The portal still shows the alarm, but only if they look.
  - **The disk fills with no early warning.** It went from 11 % to 49 % used in eight weeks, mostly old release programs (168 images, about 30 GB) and the build cache (about 19 GB). It grows about 0.7 GB a day and would reach 85 % around early February 2027. Nothing warned before only 15 % was left free.
  - **No expiry date was watched:** not the domain's, not the site certificate's, not the Cloudflare access token's.
  - **The AI approvals end without a word.** They last 30 days at most.

## Decision

1. **The outside watchdog is the owner's own free check at Healthchecks.io** (a "dead man's switch"; the free plan has 20 checks and email alerts).
   - **The signal:** every minute the worker sends the check "alive". When Telegram's own sending has stopped, it sends "failed" with the reason instead, and the owner hears it by email. Telegram counts as stopped when a message has waited over 10 minutes, a message failed in the last hour, or the bot's heartbeat is over 5 minutes old. Telegram is judged only where an owner is linked to it: staging runs no bot, and no one there is linked.
   - **The owner's settings at Healthchecks.io:** a period of 1 minute and a grace time of 10 minutes (the owner's 10 minutes).
   - **When the check cannot be reached** for 10 minutes, a WARNING here.
   - **The ping address is a secret,** since anyone who has it can silence the check or trigger it. The owner types it on the System health page with their code. It is then:
     - sealed at once (`core.sealing`, bound to its row, as the AI keys and the MT5 passwords are);
     - shown afterwards, and audited, only by its last four characters;
     - opened only by the worker.

     Only an address at `https://hc-ping.com/` is accepted (`notify.watchdog.problem`). That is the module's only outbound host.
   - **Why outside, and why this service:** it needs nothing of this system. It is free and open source, and email is in its free plan. A second machine at home, or a timer on the bridge computer, would share the home internet and power, so it would fall silent at the same moment.
2. **Long-run alarms** (`ops.long_run`): checked every 5 minutes, with samples taken once an hour into `ops_samples` (migration 0043; the app can never change a sample).
   - **The disk:**
     - the trend: the growth of its used bytes over 14 days (a least-squares line), and the days until 85 % is used, the point where a release is refused. A WARNING under 60 days, CRITICAL under 21;
     - the existing alarms at 15 % and 10 % free stay;
     - each release now removes the old programs' images, and the build cache older than 7 days (`deploy.sh`, once the release is healthy). It keeps the newest three, and every program production or staging ran in its last three releases: they share one Docker, so a rollback of either always finds its program.
   - **The database's size:** sampled beside the disk and shown. It lives on the same disk, so the disk's trend covers it.
   - **Expiry dates, each warned twice:**

     | Date | How it is read | WARNING | CRITICAL |
     |---|---|---|---|
     | The domain | its registry's public RDAP record (rdap.org), once a day | 45 days before | 14 days before |
     | The site's certificate | a TLS handshake, once a day | 14 days before | 5 days before |
     | The Cloudflare access token | typed by the owner (it cannot be read without its secret) | 45 days before | 14 days before |

     A date that cannot be read is never guessed: it shows "not known yet".
   - **The AI second opinions:** a WARNING 7 days before the last approval of a provider whose key is in use ends.
   - **Telegram's own sending stopped:** a CRITICAL alarm here, for the portal. The outside watchdog tells the owner by email at the same moment.
   - **Backups and log growth** already had their alarms: the nightly backup check, Docker's logs capped at 10 MB × 5, and journald's cap. They are shown on the page.
3. **The System health page** (`/health`):
   - **Access:** any signed-in user can read it. Its two settings need ADMINISTER_SYSTEM and the owner's code.
   - **What it shows:** one row per part, GREEN or RED, the time of the part's last good signal, and why it is red.

     | Part | Green when |
     |---|---|
     | Website, database | they answer (the database's size is shown) |
     | Worker | its heartbeat is within 60 s |
     | Telegram messages | its sending has not stopped (the same test the watchdog uses) |
     | Morning report | the last one is within 26 h |
     | Backups | the newest is within 26 h |
     | Restore drill | it passed within 35 days |
     | Terminals 1, 2 and 3 | MT5 would take an order sent now: the terminal's report is within 15 s, MT5 is linked to the broker with Algo Trading on, and its fast lane (a bridge from 8) asked within 60 s, as its alarm judges it (the independent review, 2026-12-22); a lane over 2 s is shown beside it |
     | Exness gold prices | a price is fresh, or the market is closed (a silent bridge is red) |
     | Robot A, Robot B | the robot decided within 17 min (A) or 3 min (B) while the market is open, and its money is enough for its smallest trade (§5); a paused robot is green and says so |
     | Each robot's books against Exness | they matched within 10 minutes |
     | Disk space | it will not reach 85 % within 60 days |
     | Domain, certificate, access token | the warning is not yet due |
     | AI approval | the warning is not yet due |
     | Outside watchdog | its last "alive" is within 3 minutes |
     | Alarms | no critical alarm is open |
   - **The menu:** "System health" now opens this page. The page that had that name is "Operations", under More.

4. **The independent review (2026-12-13), ten findings, all fixed before the PR:**
   - **(P1) The AI second opinions** stop when the last approved model's review ends, or its provider's free-plan attestation where one is needed. OpenRouter needs none. The warning and the page read both, not the attestation alone.
   - **The watchdog:**
     - a "failed" it took counts as reaching it;
     - removing or replacing the address ends its "cannot be reached" alarm;
     - a port that is not a number is refused in words, never logged.
   - **The clean-up** keeps the access token's date the owner typed, however old.
   - **The disk** is measured as `df` counts it (used over used and available; it rounds up), where a release is refused.
   - **The page:**
     - a feed that stalls in market hours is red, not "market closed" (gold's own calendar tells them apart);
     - a failed match with Exness is red at once;
     - the morning report is green only once it was sent.

5. **A robot that stands still says so (2026-12-19).** Robot B's own size rule (ADR-049) lets the broker's smallest trade risk at most 3 % of its money, so it needs 66.67 USD. From 2026-12-18 12:25 UTC it had 65.29, and it refused every setup. It went on deciding, so every check was green, and the owner only read "17× the robot's own size". `hfm_demo.stands_still` asks `adaptive_risk.choose` as the decision does, with nothing open:
   - the morning report: BLOCKED, what it has and what it needs;
   - System health: the robot is red; its card says it too;
   - one message a day, sent as it refuses a setup.

   The rule itself stays: what the robot does next (rest, or more money) is the owner's decision.

6. **Every alarm has a test (2026-12-19).** The report of 2026-12-13 marked 12 alarms NOT TESTED, or tested only in part. Each now has a test that raises it as it happens and reads what the owner gets. Writing them found four faults in alarms; no trade was affected:
   - **A robot's silent fast lane was told by nobody.** The watch went by source, and since the move to Exness (S125) the three Exness terminals share one, named after the owner's. So the lanes of the robots' own terminals were not watched at all (S96 exists because a lane was silent for 40 minutes on 2026-11-17). And when the owner closed terminal 3, they were told that it "still sends its report, but its fast lane" is silent (2026-11-29, 12-03, 12-12 and 12-19). Now each bridge is judged by its own report and its own lane (`market.jobs._lanes`). A bridge silent altogether is its terminal's own alarm, never a lane's.
   - **The audit alarm** said that trading is not stopped. R15 refuses new trades on every account while it is open, and it says so now.
   - **The "unprotected remainder" alarm** stayed open after a stop covered the remainder. It ends with that stop now.
   - **A failed safety check** told the owner "DEGRADED". It says why now ("Algo Trading is off in MT5").

7. **Bridge 18 (2026-12-19), installed on the Windows computer while gold is closed:**
   - **`bridge.log` is capped:** at 10 MB it becomes `bridge.log.1`, and the older ones move up to `.5`: 60 MB at most, as the server's own logs. `bridge.log` is moved first: when Windows refuses (another program holds the file open), nothing moves, every line still goes to `bridge.log`, and the move is tried again a minute later. Python's own rotation moves the older files first, so each refused try would have dropped one.
   - **An order's time limit is looked at again at the very moment MT5 is asked** (Qodo's review of PR #10, 2026-12-15). Looking the order up in the account's history took up to 0.2 s after the first look. Past the limit nothing is sent, as before.
   - Nothing on the server needs it: bridge 17 keeps working until it is installed.

## Consequences

- The one alarm that needs nothing of this system now lives outside it. After the release the owner has three steps, given one at a time:
  1. create the check (period 1 minute, grace 10 minutes);
  2. paste its ping address with their code;
  3. type the access token's date.
- Healthchecks.io learns only that the system is alive or failed, and the reason in words. No secret and no trading data is sent.
- The disk: the first release removes the old programs (about 30 GB today), so the trend falls. The alarm stays.
- Nothing here changes a trade, a size or a risk limit.
- **Known limits:**
  - Whether the hosted free plan also alerts by Telegram is not confirmed; email is.
  - The certificate's date is the one Cloudflare's edge shows (Cloudflare renews it by itself).
  - The registered domain is taken as the host's last two labels, which is right for `.bond`.
