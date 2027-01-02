# Architecture Decision Records

| ADR | Decision | Status |
|---|---|---|
| [001](ADR-001-standalone-repository.md) | Standalone Git repository | Accepted |
| [002](ADR-002-missing-baseline.md) | Requirements only from master prompt; baseline missing | Accepted |
| [003](ADR-003-modular-monolith.md) | Modular monolith, three processes | Accepted |
| [004](ADR-004-backend-stack.md) | Python/FastAPI/SQLAlchemy Core/Alembic stack | Accepted |
| [005](ADR-005-postgres-only.md) | PostgreSQL only; queue in Postgres | Accepted |
| [006](ADR-006-server-rendered-portal.md) | Server-rendered portal | Accepted |
| [007](ADR-007-decimal-money.md) | Decimal / NUMERIC(38,18) | Accepted |
| [008](ADR-008-uuidv7.md) | UUIDv7 + human trade codes | Accepted |
| [009](ADR-009-hash-chained-audit.md) | Hash-chained append-only audit | Accepted |
| [010](ADR-010-authority-modes.md) | Authority modes and env cap | Accepted |
| [011](ADR-011-approval-binding.md) | Approval binding and consumption | Accepted |
| [012](ADR-012-execution-authority.md) | Single execution authority | Accepted |
| [013](ADR-013-deterministic-risk.md) | Deterministic risk engine | Accepted |
| [014](ADR-014-free-only-ai-gateway.md) | Free-only AI gateway | Accepted |
| [015](ADR-015-initial-market-data-sources.md) | Coinbase + Bitstamp keyless data | Accepted |
| [016](ADR-016-telegram-long-polling.md) | Telegram long polling | Accepted |
| [017](ADR-017-compose-on-proxmox-vm.md) | Compose on Ubuntu VM under Proxmox | Accepted (deploy blocked) |
| [018](ADR-018-tunnel-access-and-app-auth.md) | Tunnel + Access + app auth | Accepted (blocked) |
| [019](ADR-019-encrypted-backups.md) | Encrypted backups + drills | Accepted |
| [020](ADR-020-observability-scope.md) | Observability scope | Accepted |
| [021](ADR-021-mini-app-deferred.md) | Mini App deferred | Accepted |
| [022](ADR-022-paper-broker-simulator.md) | Independent PaperBroker | Accepted |
| [023](ADR-023-gold-through-spot-tokens.md) | Gold via spot tokens; Binance data; Exness blocked | Accepted |
| [024](ADR-024-strategy-library.md) | 100-rule library with deflated Sharpe | Accepted |
| [025](ADR-025-binance-testnet-adapter.md) | Binance Spot adapter, testnet only, unregistered | Accepted |
| [026](ADR-026-binance-testnet-accounts.md) | Test-network (SANDBOX) accounts on the Binance Spot Test Network | Accepted |
| [027](ADR-027-hfm-primary-binance-second.md) | HFM (MetaTrader 5) primary, Binance second; Coinbase and Bitstamp retired; Exness dropped | Accepted |
| [028](ADR-028-hfm-mt5-bridge.md) | The HFM link: MetaTrader 5 bridge, CFDs held like fully paid spot | Accepted |
| [029](ADR-029-environment-labels-and-venue-terms.md) | One environment label per account; approval terms that match the venue | Accepted |
| [030](ADR-030-demo-auto-trader.md) | The demo auto-trader: a bounded mandate instead of a click per trade, demo money only | Accepted |
| [031](ADR-031-rule-competition.md) | The rule competition: a rule earns the auto-trader on unseen data, then forward | Accepted |
| [032](ADR-032-gold-page.md) | The Gold page: gold trading made visible, explained and benchmarked | Accepted |
| [033](ADR-033-decision-guide.md) | A decision guide on every proposal to buy: "Should I take this trade?" | Accepted |
| [034](ADR-034-real-money-link-kept-off.md) | The real-money link for Binance, built and kept off: seven locks, each opened only by the owner | Accepted |
| [036](ADR-036-the-gap-guard.md) | The gap guard: a stop-limit the price fell through is told once, with an exit for the owner to approve | Accepted |
| [035](ADR-035-the-100-rehearsal.md) | The $100 rehearsal: simulated money treated like the real $100, and what $100 can do in gold | Accepted |
| [037](ADR-037-hfm-gold-engine-and-simulation.md) | HFM gold only: HFM's own candles, a multi-timeframe reading, an internal simulation with the owner's own money, Binance paused | Accepted |
| [038](ADR-038-manual-portal-execution.md) | The portal's own BUY/SELL for the owner's real HFM account: designed now, built behind its locks, enabled only by the owner | Accepted (design) |
| [039](ADR-039-exness-read-only-real-account.md) | The owner's real account for Manual Trading may be at Exness, read-only | Accepted |
| [040](ADR-040-the-owners-pdf-plan-for-manual-trading.md) | The owner's PDF plan sets the rules for Manual Trading, with an honest recommendation | Accepted |
| [041](ADR-041-the-real-account-read-with-its-trading-password.md) | The owner's real account may be read with its trading password (reading only) | Accepted |
| [042](ADR-042-the-portals-orders-tested-on-the-owners-exness-demo.md) | The portal's orders are tested on the owner's Exness demo, on terminal 3 (its own bound bridge) | Accepted |
| [043](ADR-043-an-accounting-alarm-stops-its-own-account.md) | An accounting alarm stops its own account; a security alarm stops every account (R15) | Accepted |
| [044](ADR-044-pending-orders-on-the-owners-exness-demo.md) | Pending orders on the owner's Exness demo, held by Exness until gold reaches their price (bridge 17) | Accepted |
| [045](ADR-045-learning-mode-on-the-robots-demos.md) | Learning mode on the robots' demos: every signal by itself, stopped for the day, and a learning card | Accepted; its stop for the day after 3 losses in a row removed 2026-12-14 (ADR-053) |
| [046](ADR-046-both-robots-on-their-own-exness-demos.md) | Both robots on their own Exness demos (terminals 1 and 2); gold's market data from Exness | Accepted |
| [047](ADR-047-robot-b-at-ten-percent-of-its-balance.md) | Robot B at 10 % of its balance a trade, on its own Exness demo, with that demo's own limits | Accepted |
| [048](ADR-048-a-reference-price-compared-after-its-usual-gap.md) | A reference market's price is compared after its usual gap (R10: Binance's PAXG for Exness's gold) | Accepted |
| [049](ADR-049-each-robot-sizes-itself-from-its-measured-edge.md) | Each robot sizes itself from its measured edge (AdaptiveRisk, Directive v3 §3): Robot B enforced at its probe size, Robot A in shadow | Accepted |
| [050](ADR-050-the-100-usd-real-account-simulated-and-robot-a-s-learning-run.md) | The 100 USD real account simulated (a SIMULATED Cent book of both robots' demo trades), the governor of v3 §4, Robot A's learning run at 10,000 (one START with the owner's code), multi-outcome Kelly, the reviewer's oracle in CI | Accepted |
| [051](ADR-051-exness-only-hfm-dormant-behind-one-switch.md) | Exness only: HFM's code dormant behind one switch (`exness_only.HFM`, off); nothing the owner sees says HFM; no HFM bridge served and no HFM job run; HFM accounts stay disabled | Accepted |
| [052](ADR-052-robot-a-s-learning-run-stops-30-percent-below-its-best-two-locks.md) | Robot A's learning run stops for good 30 % below its best since START: two locks, its own decision step (R08's measure, `LOSS_LIMIT`, told) and its demo account's own stop in the risk policy (30 %, the owner's code) | Accepted |
| [053](ADR-053-robot-b-s-daily-cap-counts-its-filled-trades.md) | Robot B's daily cap of 5 trades counts only its entries that filled or may still fill; a requoted, expired or refused entry never uses it up; its daily loss limit and every other rule's cap unchanged | Superseded 2026-12-14: both robots, no daily trade cap; the daily loss (A 100 USD, B 30 USD) their only daily stop; losses in a row never stop them |
| [054](ADR-054-a-trades-own-result-and-a-demos-free-margin.md) | A trade's result is its own fills' (not the account's average entry price); on a demo with CFDs on margin R07 judges the free margin, the same for a BUY and a SELL; a SELL's review is right; a short counts against the real-money cap | Accepted; live since 2026-12-15 |
| [055](ADR-055-a-trade-the-owner-closes-by-hand-is-the-owners.md) | A trade the owner closes by hand in MT5 is marked as theirs: it counts in the money and every limit, not in the robot's record, win rate, R, chance of a win, learning card or measured edge; told once in the owner's words | Accepted; live since 2026-12-16 |
| [056](ADR-056-the-news-guard.md) | The news guard: no new trade 15 minutes before and after the US jobs report, the CPI and GDP with PCE, and from 15 minutes before to 90 minutes after the Fed's decision (13:45 to 15:30 New York) (official calendars, New York time to UTC); both robots wait and say so; R13 refuses any new trade in a window; exits never held back; no news never assumed after the calendar's end | Accepted; live since 2026-12-17 |
| [057](ADR-057-reliability-an-outside-watchdog-long-run-alarms-and-system-health.md) | Reliability: the owner's free outside watchdog (Healthchecks.io) told "alive" every minute, or "failed" and why when Telegram's own sending stops, its address sealed; long-run alarms well before a limit (the disk's trend, the domain's, certificate's and access token's expiry, the AI approvals); releases remove old programs but the newest three and both roots' recent ones; the System health page, green or red with each part's last good signal | Proposed |
| [058](ADR-058-robot-b-s-order-step-stays-fast-as-its-trades-add-up.md) | Robot B's order step stays fast as its trades add up: what its past trades hold and its own results each in one read, its edge measured by a job of its own; a gate holds the step's statements to a fixed number and their reads to the size of their tables; no rule, limit or check weakened, the 1-second rule unchanged. Addendum (S141g): the robots' step on its own database connections, and a read-only warm-up before the worker's first job | Accepted; the addendum live since 2026-12-18 |
| [059](ADR-059-a-brokers-cent-rounding-is-booked-deal-by-deal.md) | A broker's cent rounding is booked deal by deal, as Exness reports it, open trades or not: only a difference under a cent from a profit in whole cents, only for the system's own fills recorded after the books last equalled the broker's balance; the S121 sum stays for the rest | Proposed |
| [060](ADR-060-the-off-site-backup-copy-and-telegrams-patient-retries.md) | The off-site backup copy and Telegram's patient retries: the newest encrypted set to the owner's Backblaze B2 bucket once a day, only while gold is closed (the home line is the trading computer's), read back monthly, the key checked with B2 and sealed; a second copy on the workstation over the home network; a Telegram message tried six times over about 12 minutes, and only repeated failures alarm | Proposed |
| [061](ADR-061-robots-c-and-d.md) | Robots C and D, each on its own Exness demo; part 1 (S151a): terminals 4 and 5 known to the server and dormant (bridges `exness-demo-4` and `-5`, each bound to its demo with its own token, never a market bridge), migration 0045 (the two demo adapters, C's and D's STARTs, Robot D's rule up to 10 %), the web process's database pool 10 (+10) | Proposed; addendum S151b (a demo's own daily loss %, Robot D's ceilings); addendum S151c (C's and D's rules, sizing and limits, only Robot D's demo past the demo limits); addendum S151d (their setups: each demo opens by itself with its whole balance, no START yet; the 05:00 report in two messages); addendum S151e1 (their step after Robot A's, still no START); addendum S151e2 (START, PAUSE, RESUME and OFF on their own cards); addendum S151f (the daily "Robot race" and its weekly picture) |
| [062](ADR-062-the-telegram-bot-step-1-a-button-menu-for-the-owner-only.md) | The Telegram bot, step 1: a button menu for the owner only: screens open in the pressed message ("Up to date" when unchanged), each read-only with a 3-second limit per statement, cut to Telegram's size and told in fixed words when it fails; `/news` in the owner's time; every message masked (stored MT5 logins and long numbers, last four digits only); link codes for the owner only; `/trader`, `/rehearsal` and `/golive` back to the portal | Proposed; addendum T2 (the screens to see and understand); addendum T5, T7 and T9 (gold as the robots see it, words and lessons as fixed texts, the race on demand); addendum T6 (`/pause` by one button, `/resume` with a code that is deleted at once, only for the owner's own pause); addendum T8 (`/alerts`: four kinds of news and quiet hours by choice, safety messages always, the daily lesson) |
| [063](ADR-063-trade-autopsy-one-card-and-one-cause-for-every-closed-trade.md) | Trade autopsy: one card and one cause label for every closed trade of the robots, by the owner's fixed order and limits, from stored facts only; the other causes listed, never counted; no AI, no change to trading. TA-2: a card for every refused and missed signal, with what the price did after (SIMULATED). TA-3: each robot's week by cause, and the whole card in the bot's `/lasttrade` | Proposed |
| [064](ADR-064-the-trade-monitor-an-open-trade-minute-by-minute.md) | The Trade Monitor, part 1: each open trade of the robots minute by minute, on a page and in the bot's `/trades`: result, distances, best and worst, price gap, the chance that its target comes before its stop from the rule's own 2,096 past trades ("not calibrated" where nothing was measured), and why it is that big; three messages, each once for a signal (+1 R, near its stop, a news window); it only watches | Proposed |
| [065](ADR-065-robot-b-golds-clock.md) | Robot B's new rule, Gold's Clock: BUY at 11:00 and out at 02:00 New York, one trade a day, on its own demo only, a labelled experiment (the lab found no evidence); limits as shares of its balance (0.5 % a trade, 1 % a day, for good 15 % below its best); the 1-minute rule closed for good with its record kept; the lock's count afresh with its first START | Proposed |
