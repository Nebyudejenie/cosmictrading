# Implementation Status (living log)

Each entry records what was actually done and verified. Test counts come from real runs; anything not run is marked NOT_TESTED.

## Deployment state

Updated 2026-10-19; earlier sections keep the state as it was then.

| Layer | State |
|---|---|
| Local development | VERIFIED |
| Local production-like stack | VERIFIED (S9–S11 runs, 13/13 steps) |
| Production VM | RUNNING since 2026-10-19 at `staging.cosmictrading.bond` behind Cloudflare Tunnel and Access (S18); VM restart test passed 2026-10-20 |
| Staging | RUNNING on the same VM, loopback only (S18) |
| Shared test server | RETIRED 2026-10-19 (stopped; volumes kept) |
| AI providers | NOT CONFIGURED (B-04) |
| Telegram bot | RUNNING on production, linked to the owner |
| Binance market data | CONNECTED (keyless public data, real network and test network) |
| Binance test-network trading | READY (ADR-026): contract PASSED on the real test network (2026-10-15); account opening, the risk-policy change and trades are the owner's steps |
| Exness | BLOCKED (B-06) |
| Live trading | DISABLED: no live adapter exists, live modes are unreachable |

---

## Gate A — Design package (2026-10-10)

- **Requirements addressed:** GOV-01…11, GOV-13, GOV-14, GOV-20, PRIN-09/10, ARC-01/06, DATA-01, SEC-01 (draft), COST-02, REPO-07.
- **Files:** `docs/00`–`16`, `docs/17-ADRs/` (22 ADRs), `docs/diagrams/` (5 diagram files), `docs/BLOCKERS.md`, this file, `.gitignore`, `README.md`, `AGENTS.md`.
- **Verification performed:** read-only environment inventory; reachability of external endpoints; official documentation checks for Groq, OpenRouter, Cerebras, Coinbase Exchange, Bitstamp (Gemini pages unreachable — recorded as not verified); sample responses captured for fixtures.
- **Tests run:** none (no code yet).
- **Security impact:** threat model drafted; no secrets read or stored. `~/.cloudflared` and other projects' credentials were listed by name only and not used.
- **Next:** S1 Foundation.

## S1 — Foundation (2026-10-11)

- **Implemented:** uv project with locked dependencies; `Makefile` (`make check` = format, lint, mypy strict, secret scan, tests); `compose.dev.yaml` (Postgres 17 on 127.0.0.1:55442); `.env` generator with random local secrets; validated configuration with environment tiers, `*_FILE` secrets, fail-early non-secret errors, LIVE tiers refused; structured JSON logging with correlation IDs and key/value/pattern redaction; database bootstrap (roles `cosmic_owner`/`cosmic_app`), Alembic migration `0001_foundation` with explicit SQL; hash-chained append-only audit (DB trigger, `audit_verify()`, UPDATE/DELETE/TRUNCATE blocked for every role); identity (argon2id, lockout after 5 failures, server-side sessions with hashed tokens, absolute + idle expiry, revocation, TOTP MFA with AES-GCM-encrypted secrets and replay protection, step-up for privileged capabilities); capability model (12 directive capabilities + VIEW + ACTIVATE_EMERGENCY_STOP; roles in code); web app (CSP and security headers, trusted hosts, CSRF synchronizer token + Origin check, login double-submit CSRF, per-IP/per-user rate limits, safe error pages with correlation IDs, `/healthz`, `/readyz`); worker framework (Postgres SKIP LOCKED queue, idempotent periodic scheduling, lease recovery, full-jitter backoff, priority shedding under disk pressure, heartbeats); incidents with dedup/escalation; periodic audit-chain verification and disk checks; owner bootstrap CLI (interactive prompts only).
- **Migrations:** `0001_foundation` (tested up → down → up; metadata drift test passes).
- **Tests run:** `make check` → ruff format/check clean, mypy strict clean (54 files), secret scan passed (144 files), **83 passed** (43 unit, 28 integration, 12 security) in 33.6 s.
- **Manual verification:** `cosmic web` against the dev database: `/healthz` 200, `/readyz` ready (database + schema), `/login` 200, `/` → 303 `/login`, static CSS 200.
- **Bug found and fixed during the slice:** login/MFA failures were raised inside the transaction, which would have rolled back the failed-attempt counter, lockout and the audit record; both now return an outcome and the caller reports after commit (covered by `test_failed_logins_lock_account_and_are_audited`).
- **Security impact:** authentication, sessions, CSRF, headers, rate limits, audit immutability and secret redaction in place and tested.
- **Known limitations:** in-process rate limiting resets on restart (lockout is persistent); TOTP secret shown as text (no QR code library, by choice); uvicorn's own startup lines are plain text, not JSON.
- **Next:** S2 market data and provenance.

## S2 — Market data and provenance (2026-10-11)

- **Implemented:** migration `0002_market_data` (sources with full §6 provenance metadata, fetch runs, data-quality results, venues, assets, instruments with tick/lot/min-notional rules and provenance, instrument listings, bars, quotes, venue status, market events, documents, claims, evidence links, contradictions); code-defined registry (Coinbase Exchange public, Bitstamp public, Coinbase status; BTC/USD and ETH/USD on both venues, Bitstamp reference-only); connectors as pure parsers + rate-limited fetchers (exact `Decimal` JSON parsing, 429/5xx/timeout mapping); ingestion with fetch-run vintage on every row, validation with recorded reasons, idempotent upserts, batched bar upserts, completed-bar revision tracking, still-open bar flagged and excluded from analytics, instrument-rule change events; freshness labels (DELAYED/STALE/UNKNOWN/UNAVAILABLE/NOT_CONFIGURED; LIVE reserved for licensed streams); cross-venue deviation; source-stale incidents; SSRF guard; deterministic indicators (SMA, EMA, Wilder RSI/ATR, Bollinger, MACD, log returns, realised volatility, max drawdown, correlation); worker jobs for quotes (60 s), bars (300 s), rules (6 h), venue status (300 s), freshness (120 s); portal pages `/sources` (provenance, fetch runs, coverage gaps), `/market` (watchlist with labels, cross-venue check, venue status), `/market/{instrument}` (rules, SVG chart of completed bars, indicator estimates).
- **Migrations:** `0002_market_data` (drift test passes; up/down/up passes).
- **Tests run:** `make check` → 137 passed, 1 deselected (live), mypy strict clean, secret scan passed (191 files); `tests/integration/test_ingestion.py` 11 passed; `tests/e2e/test_market_pages.py` 3 passed; opt-in `make smoke-live-data` **1 passed against the real public endpoints** (2026-10-10 21:1x UTC).
- **Manual verification:** `cosmic worker` run for 45 s against the dev database with real network: 9 jobs DONE, 5 fetch runs SUCCESS, 4 quotes, 700 hourly bars (2 open bars flagged), 2 instruments' rules synced, Coinbase venue status OPERATIONAL, heartbeat recorded, graceful stop on SIGTERM.
- **Bugs found and fixed:** registry "inserted" detection miscounted repeated upserts at the same instant (now `xmax = 0`); bar ingestion was N+1 (one SELECT per bar) — batched, cutting related test time from ~69 s to 28 s; httpx request logging lowered to WARNING.
- **Known limitations:** Bitstamp has no status source (shown as NOT_CONFIGURED); terms of both venues recorded as UNVERIFIED pending owner confirmation; quotes are polled every 60 s, so data is DELAYED by design; Coinbase returned 350 candles although its docs state 300 max — the parser accepts any count.
- **Next:** S3 ledger, authority and deterministic risk.

## S3 — Ledger, authority and deterministic risk (2026-10-11)

- **Implemented:** migration `0003_trading_core` (single-row `authority_state` seeded RESEARCH_ONLY and protected from INSERT/DELETE; immutable `authority_transitions`; accounts constrained to PAPER unless a live adapter is used; versioned immutable `risk_policies` with exactly one active version; immutable `risk_check_runs`; double-entry `ledger_txns`/`ledger_entries` with a **deferred constraint trigger rejecting any per-asset imbalance at commit** and immutability triggers; positions; equity snapshots; immutable `golive_gates`; `live_activations`). Modules: `trading.modes` (mode → permitted operations), `trading.authority` (persisted state, audited transitions; permissive changes need ADMINISTER_SYSTEM + fresh MFA + reason; live modes refused with the full list of unmet preconditions — no live adapter registered, gates A–I not passed, no live account; strategy authority disabled; EMERGENCY_STOP cannot be entered or left via a mode change; leaving PROTECTION_ONLY requires reconciled accounts; `COSMIC_MAX_AUTHORITY_MODE` cap enforced at startup with a CRITICAL incident), `trading.policy` (typed policy with `extra="forbid"`, no leverage/shorting/market orders, documented limit semantics, hash-verified on load, MFA-gated non-retroactive changes), `trading.precision` (conservative lot/tick rounding with tolerance), `trading.sizing` (risk budget with caps and uncertainty haircut), `trading.ledger`, `trading.accounts` (paper accounts with simulated capital), `trading.risk` (immutable context; checks R01–R17; any non-PASS blocks; a crashing check fails closed).
- **Tests run:** `make check` → **228 passed**, 1 deselected (live data); mypy strict clean; secret scan passed. New: 74 unit (every check's FAIL/UNKNOWN path, reduce-only path, broken-check fail-closed, stale-data blocking, live account rejected in paper/research modes, Hypothesis: limit monotonicity, rounding never increases exposure, sizing never exceeds caps) and 17 integration (authority rules, cap breach, table protections, policy workflow and immutability, tamper detection, ledger idempotency and DB-enforced balance).
- **Bugs found and fixed:** an invalid stored policy raised a raw validation error instead of failing closed (now a clear `ConflictError`); a missing authority row would have raised an unhandled error (now fails closed); test harness truncation removed the seeded authority row (harness re-seeds).
- **Next:** S4/S5 orders, paper broker, execution authority, reconciliation, kill switch, proposals and approvals.

## S4/S5 (engine) — Orders, paper venue, execution, reconciliation, kill switch, proposals, approvals (2026-10-11)

- **Implemented:** migration `0004_execution` (trade intents with material terms frozen by trigger; immutable approval packets; single-use approval challenges; approvals with one decision per packet; orders with the 14-state machine, one entry per intent, reduce-only enforced for exits; immutable order events and fills; reconciliation runs/items; recovery checklists; paper venue books and fault table; post-trade reviews; Telegram link codes). Modules: `trading.orders` (legal transitions only; broker-grounded states require BROKER/RECONCILE evidence; optimistic concurrency), `trading.brokers` (adapter contract; PaperBroker as an independent simulated venue with holds, fees/slippage ASSUMPTION, partial fills, stop-limit orders that may not fill in a gap, no network access, fault injection only in TEST/LOCAL; registry fails closed for LIVE accounts), `trading.proposals` (typed `Candidate` → precision normalisation → pre-approval risk → immutable intent + hashed packet, or NON_EXECUTABLE with reasons; re-proposal creates packet v+1), `trading.approvals` (challenge → decide with packet-hash binding, user/channel binding, fresh MFA or TOTP-in-chat, nonce, expiry, policy-version check; revoke; expiry sweep), `trading.execution` (single advisory-lock leader; Tx A consume + revalidate + AUTHORIZED; Tx B authority re-read + SUBMITTING persisted before sending; request rebuilt only from the order row; ambiguous → UNKNOWN_ORDER_STATE + reconciliation, never resubmitted; venue sync with idempotent fills; approved management: stop-loss sized to filled quantity, monitored take-profit that cancels the stop first, cancel-unfilled-after; protective failures → DEGRADED + CRITICAL incident + bounded identical retries; restart recovery), `trading.fills` (average-cost positions, realised P&L after fees, ledger posting, overfill/oversell anomalies never auto-repaired), `trading.reconcile` (orders → fills → positions → balances → ledger → account state), `trading.killswitch` (atomic stop, revoke approvals, block queued intents, cancel unfilled entries, keep stops and positions, recovery checklist, resume ≤ pre-stop mode), `trading.review` (planned vs actual, never rewriting the original packet), worker jobs.
- **Tests run:** `make check` → **267 passed**, 1 deselected; mypy strict clean; secret scan passed. New: 25 acceptance tests (V6 §1831 AT-01…AT-12, AT-14, AT-15, AT-17, AT-18, AT-20 and an end-to-end paper trade), 6 management tests, 8 broker-contract tests.
- **Bugs found and fixed:** UNKNOWN orders resolved from venue evidence did not record the venue order ID; paper fault counters were rolled back when the fault raised inside the same transaction; SQLAlchemy 2.1 `ARRAY.any()` deprecation; a `mypy`-caught attribute error in reconciliation; recovery checklist timestamp comparison.
- **Behaviour confirmed by tests (not bugs):** the duplicate guard refuses a second proposal for an instrument/side while one awaits re-approval; re-proposal is refused when the last reconciliation is older than 900 s; a take-profit 0.36 % above entry is a net loss with 60 bps fees per side and the review labels it LOSS.
- **Known limitations:** AT-13/AT-16 belong to S6; AT-19 to S9; take-profit is monitored (not resting) because the paper venue has no OCO — documented in packets; `execution.py` is large (≈1,150 lines after formatting) and is a candidate for splitting the management code out.
- **Next:** approval UI (portal + JSON API), Telegram handlers.

## S5 (interfaces) — Approval UI, JSON API, Telegram (2026-10-11)

- **Implemented:** read models (`trading.queries`); portal pages `/approvals` (queue + recent), `/approvals/{id}` (plain language first, order and costs, approved management only, prohibited actions, evidence/counterarguments/scenarios, every risk-check run, decisions with revoke, orders, audit link), confirmation screen with the exact terms and an authenticator-code field when step-up is stale, `/proposals/new` (manual long limit proposals with automatic quote evidence), `/portfolio` (cash, equity or UNKNOWN, positions with mark labels and protection state, limits, reconciliation items, post-trade reviews, all SIMULATED-labelled), `/orders` and `/orders/{id}` (broker-confirmed vs local transitions, fills, cancel request), `/ops` (emergency stop, mode change with unmet live preconditions listed, recovery checklist and resume, incidents with acknowledge, worker heartbeats and queue, paper account opening, integration status), `/audit`, `/settings/telegram` (one-time link codes); authority banner on every page; broker-touching follow-ups (`trading.emergency_followup`, `trading.cancel_order`, `trading.reconcile`) queued for the worker. JSON API `/api/v1` (status, sources, instruments, intents, challenge, decision, orders, accounts, reconcile, emergency stop). Telegram: pure handlers (private chats only, immutable user-ID binding, one-time linking, proposal message with REVIEW DETAILS / EVIDENCE / COUNTERARGUMENTS / RISK / PORTFOLIO IMPACT / APPROVE EXACT TRADE / REJECT / REQUEST CHANGES, confirmation screen, TOTP in chat by default, callback data = opaque references, free text never approves, `/stop` with confirmation), aiogram 3.31 long-polling runner with outbox delivery that records failures; `cosmic bot` refuses to start without a token.
- **Tests run:** `make check` → **284 passed**, 1 deselected; mypy strict clean. New: 8 portal E2E tests (full approval flow over HTTP, XSS escaping, missing CSRF, stale MFA without code, viewer refusals, login required), 7 Telegram handler tests, 1 API security test, 1 kill-switch regression test.
- **Bug found and fixed:** the emergency stop failed (HTTP 409) when no valid risk policy existed because it read the emergency policy fail-closed; the stop now falls back to the safe default emergency behaviour and always engages.
- **Not verified:** live Telegram delivery (B-05) — only handler logic is tested; aiogram wiring is exercised up to the token check.
- **Dependency note:** adding aiogram 3.31.0 resolved pydantic to 2.13.5 / pydantic-core 2.46.5; the full suite passes on these versions.

## S6 — Free-only AI gateway (2026-10-11)

- **Implemented:** `config/ai_registry.toml` (Groq, Gemini, OpenRouter `:free`, Cerebras disabled as a credit trial; endpoints, policies and key *setting names* only); migration `0005_ai` (attestations, model approvals, provider state, immutable usage ledger, cache); `cosmic.ai` (registry loader; eligibility policy — policy must be FREE_CLOUD_AI_ONLY, provider enabled, key present, owner attestation valid where required, model approved/unexpired/pattern-allowed, OpenRouter live price check = 0 for every field within 24 h, breaker closed, not rate limited, not disabled; OpenAI-compatible adapter with explicit billing-signal detection (402, credit/billing errors, reported cost > 0), 429 + `retry-after`, timeouts, OpenRouter `provider.allow_fallbacks=false` and no model fallback list; prompt safety — fixed system policy, `<untrusted_data>` wrapping, data classification (CONFIDENTIAL never sent), outbound scanner for secrets/credential patterns/e-mail/forbidden identifiers; per-provider breaker; local per-minute/per-day budgets; usage ledger; cache with explicit expiry; schema-validated output with `extra="forbid"`; WAITING_FOR_AI degradation); MFA-gated attestation and model approval; `/ai` provider health page (status, reasons, attestation, approved models, last success/error, breaker, rate-limit window, calls and reported cost today — never keys); worker price-check job.
- **Tests run:** `make check` → **303 passed**, 1 deselected; mypy strict clean. New: 15 gateway tests against a fake provider through the real adapter (no live AI calls), AT-13 (AI outage leaves risk, execution and reconciliation working), AT-16 (13 pages, API, headers, static assets and logs contain no configured credential).
- **Bugs found and fixed:** provider-state upsert passed a column twice; the gateway reported WAITING_FOR_AI instead of INVALID_OUTPUT when every route returned schema-invalid output; log sinks were bound to the stdout object at configuration time (now resolved at write time).
- **Not verified:** any live AI provider call (B-04: no keys). Gemini free-tier terms and quotas remain unverified (official pages unreachable on 2026-10-10).

## S7 — Workforce and research (2026-10-11)

- **Implemented:** migration `0006_research` (strategies, hash-addressed versions, stored backtests with data vintage, missions, opportunities + immutable transitions, tasks with dependencies/depth/attempts/budgets, attempts, reviews, immutable artefacts, escalations; FKs from claims and trade intents). `market.regime` (documented trend × volatility method), `research.strategy` (`trend_sma_atr`, completed bars only, explicitly not a claim of edge), `research.backtest` (decide at close, fill next open with half spread + slippage + fees, stop before take-profit intrabar, gaps fill at the open, Sharpe/drawdown/exposure/fees, weak-sample notes, disclaimer; walk-forward with chosen params per window and disclosed trial count), `research.registry`, `research.events` (return/volume spikes, regime change, strategy signal, cross-venue divergence; idempotent per bar), `research.opportunities` (lifecycle with legal-path sync from trade intents), `evidence.service` (claims; numbers verified by code; AI statements INFERRED or CONTRADICTED), historical backfill via paged keyless candle requests, `workforce` (7 declared roles with every §7 attribute, allowlisted toolboxes, task engine with verification before DONE, reopen/escalate, WAITING_FOR_AI without consuming attempts, expiry), research mission pipeline (data check → quant → AI narrative for entry signals only → typed proposal by the research worker → review → change-first report → archive), worker jobs, portal `/research`, `/research/{id}`, `/strategies`.
- **Tests run:** `make check` → **324 passed**, 1 deselected; mypy strict clean. New: 8 research unit tests (no look-ahead under future perturbation, costs, gap fills, reproducibility, walk-forward honesty, opportunity paths), 7 role/toolbox tests, 3 mission end-to-end tests — **WF-08: one complete mission from detection to an archived report and an operator-approved paper execution**, AI-22 (no AI → mission waits, expires, NO_TRADE, no proposal), deterministic event-review missions without AI.
- **Bugs found and fixed:** analytics content hashed with the strict financial hash (rejects floats) — added a lenient hash for analytics only; opportunity sync could not move from APPROVAL_REQUIRED to EXECUTION when it ran after execution — sync now walks the legal path; the detector was placed in `market` (layering violation) — moved to `research` and a layering rule was added to the architecture test.
- **Known limitations:** the strategy is a transparent pipeline exerciser with no claimed edge; walk-forward needs ≥ 240 hourly bars (backfill job provides 90 days); performance decomposition (QNT-11) is partial (slippage vs limit, costs, outcome); no live AI narrative has been produced (B-04).

## S8 — Portal completion (2026-10-11)

- **Implemented:** command center at `/` (`reporting.command_center`: authority banner, what needs attention, recent market events, source freshness labels, pending approvals, claim counts and open contradictions, open incidents, task counts, overdue tasks and escalations, system health (database, schema revision, worker heartbeat age, AI), per-account reconciliation state, orders in UNKNOWN state, degraded protection, open recovery checklist); go-live readiness (`trading.golive`: gates A–I from the directive, append-only evidence records, gates that depend on a VM or a broker are reported BLOCKED whatever evidence is recorded, gate G compares the paper period against 20 trades / 30 days); `/golive` page and `cosmic golive status|record` CLI; risk policy page `/settings/risk` (limit semantics table, editable limits through the existing MFA-gated `change_policy`, fail-closed notice when the policy is missing, invalid or tampered); Prometheus text metrics at `/internal/metrics` (bearer token, answers 404 without it so the route is not discoverable); navigation entries for go-live and risk policy.
- **Tests run:** `make check` → **331 passed**, 1 deselected; ruff, mypy strict (154 files) and the secret scan clean. New: `tests/e2e/test_command_center.py` (every POST route in the app is reachable from a form or documented as API-only — "every button real"; command center headings; go-live never passes without a broker; metrics need the token; a risk change with stale MFA is refused) and `tests/security/test_authz_matrix.py` (every GET route × anonymous/viewer/analyst; an unclassified new route fails the test; 12 privileged POSTs refused for a viewer).
- **Bugs found and fixed:** the route inventory missed routes wrapped by FastAPI's included-router objects — the inventory now flattens them; `GET /settings/risk` returned 409 when no policy existed — it now renders the fail-closed state.
- **Known limitations:** no JavaScript, so tables do not sort or refresh live (reload to refresh); accessibility checked by structure (labels, headings, `role="alert"`, keyboard-only forms) and not with an automated screen-reader audit; metrics are not scraped by anything until a monitoring stack exists (none in the VM budget).

## S9 — Deployment artefacts, verified locally (2026-10-11)

- **Implemented:** `deploy/Dockerfile` (multi-stage, base images pinned by digest, `uv.lock --frozen --no-dev`, app + standard-library bytecode precompiled, UID 10001, 380 MB); `deploy/compose.prod.yaml` (postgres, one-shot migrate, web, worker, bot/`telegram`, cloudflared/`tunnel` with `--token-file`, backup/`backup`; no published ports; `data`/`edge` internal networks, web without internet access; read-only root, `cap_drop: ALL`, `no-new-privileges`, memory/CPU/PID limits, healthchecks, json-file rotation; secrets as files mounted per service); backup image (same `postgres:17-alpine` digest + `age`), `cosmic-backup` (pg_dump streamed into age; manifest with pre-dump audit head and row counts; `.sha256`), `restore-drill.sh` (`--network none`, identity streamed into a tmpfs, 10 checks), `restore.sh` (into a new database only), retention `cosmic backup prune` (14/8/6 + newest 3); Cloudflare tunnel template (catch-all 404, `/internal/*` 404), `dns-inventory.sh` (GET-only), `verify-public.sh`; `proxmox/create-vm.sh` (dry run by default); `vm/cloud-init.yaml`, `vm/bootstrap.sh` (dry run by default; Docker from the Ubuntu archive, SSH/journald/unattended-upgrades hardening, ufw with mandatory management CIDR, secrets generated only if absent), systemd units, `vm/verify.sh`; `deploy/deploy.sh` (preflight, build at a clean tag, pre-deploy backup, `up --wait`, smoke tests, printed rollback); break-glass `compose.admin-access.yaml`; `cosmic probe web|worker`, trusted-proxy setting, optional secret files, heartbeat file for healthchecks; local verification harness (`scripts/local-verify.sh`, `verify-compose.sh`, `local_verify.py`, `compose.local-verify.yaml`).
- **Verified (real runs, this workstation):** final production-like run `var/verify/run-20261011T175651Z.log` — 13/13 steps PASS: portal flow 22/22 on real delayed Coinbase + Bitstamp data (login, TOTP enrolment, paper account, mode change, proposal passing R01–R17, bound approval, FILLED by the paper venue, protective stop, approval re-use refused, kill switch with stop kept, R01 refusal, stop-triggered reconciliation, checklist resume); AT-20 at container level 17/17 (worker SIGKILLed 4× at 0.24–2.97 s after approval; no uncertain or duplicate orders); `docker compose restart` 10/10; audit chain ok (67 events); encrypted backup with no plaintext; restore drill PASS (negative cases — tampered dump, wrong key — fail as they must). `cloudflared tunnel ingress validate` OK. Resources idle: postgres 75 MiB, worker 68 MiB, web 75 MiB (doc 12 §7). `make check` → **356 passed**, 1 deselected; ruff (now including `scripts/`), mypy strict (156 files) and the secret scan clean. All shell scripts pass shellcheck.
- **Not verified (blocked):** nothing ran on a Proxmox host or a Cloudflare zone. `create-vm.sh`, `bootstrap.sh`, `deploy.sh` and `vm/verify.sh` were dry-run and linted only (B-02, B-03). VM reboot (AT-20 VM part) BLOCKED.
- **Bugs found and fixed:** periodic jobs of the same kind were deduplicated by kind only, so Bitstamp was never polled and R10 failed closed in every real deployment (regression test proves the old key fails); every non-dev process demanded the database owner password (least privilege restored); uvicorn trusted `X-Forwarded-For` from anyone outside dev (now only cloudflared's address; `*` rejected); `GET /settings/risk` → 409 without a policy (S8 carry-over); the restore drill used `su-exec`, absent from the current postgres image; retention could prune a same-day pre-deploy backup; healthchecks cost ~1.6 s CPU each (stdlib recompiled on every start) — idle web CPU 25.6 % → 0.2 %; a loopback probe in `cli.py` violated the HTTP-client layering rule (moved to an explicitly allowlisted `ops/probe.py`). New tests: deployment-artefact guards (digests, no ports, segmentation, hardening, per-service secrets, tunnel template), disk thresholds and background shedding under pressure, heartbeat file, probe, resume refused until a post-stop reconciliation, backup retention, config (wildcard proxy, optional secrets, owner password).
- **Known limitations:** the random kills never landed inside the millisecond SUBMITTING window (covered deterministically in-process); measurements are from a 4-CPU workstation, not the VM; web holds AI/Telegram secret files only to show "configured" (threat model residual risk 6).

## S10 — Hardening and handover (2026-10-11 → 2026-10-12)

- **IMPLEMENTED:** worker watchdog (exits when the loop makes no progress for 120 s so the restart policy recovers a hung worker; Docker only marks unhealthy containers); safety-relevant `assert`s replaced by explicit fail-closed checks (execution approval, R08 inputs, approval decision session, paper capital, AI key); `make scan` audits the exact locked dependency set; bandit configured with reviewed per-line exceptions; `make lint` fails on TODO/FIXME/XXX/HACK and now covers `scripts/`; `restore.sh` verifies checksums inside the backup container. New tests: order state-machine table (9), schema rules (no float columns, UTC timestamps, NUMERIC(38,18) money), approval-packet completeness (every V6 §1807 term, warning and cost texts, stored hash), audit trail of a whole trade, cancel/fill race, resume refused until a post-stop reconciliation, watchdog, backtest disclaimer. Docs: traceability matrix fully re-assessed (301 rows: 237 IMPLEMENTED, 26 DONE, 25 PARTIAL, 4 DEFERRED, 8 BLOCKED, 1 N/A, none PLANNED), invariant table (doc 08 §12) and failure-mode matrix (doc 13 §3) rewritten with test names that exist (checked mechanically), API contract marks built vs portal-only endpoints, user guide (doc 18), executive summary, session report.
- **NOT_IMPLEMENTED:** live broker adapters and anything live (B-06/B-07); VM, tunnel, DNS (B-02/B-03); real AI and Telegram use (B-04/B-05); JSON endpoints for bars, go-live, AI providers, tasks, audit (portal only); free-text search; performance decomposition beyond costs/slippage (QNT-11); strategy mandates (disabled by design); automated accessibility audit; splitting the 1,150-line `execution.py`.
- **TESTS_RUN / TEST_RESULTS:** `make check` → **373 passed**, 1 deselected (`live_data`), ruff + TODO scan + mypy strict (156 files) + secret scan (347 files) clean. `make scan` → pip-audit: no known vulnerabilities in 88 locked packages (47 runtime); bandit: no issues. Local production-like run on the S10 image (`var/verify/run-20261011T225224Z.log`) → 13/13 steps PASS (portal 22/22, chaos 17/17, restart 10/10, audit 68 events, drill PASS). `deploy.sh --build` run for real twice against a simulated `/srv/cosmic` (first deploy; idempotent second deploy with pre-deploy backup); `restore.sh` into a new database, stack switched to it and healthy; same-name restore refused; the simulated project was then removed.
- **Bugs found and fixed:** `restore.sh` needed host read access to backup files owned by UID 10001 (checksum check moved into the container); doc 14 claimed a heartbeat incident that did not exist (doc corrected and a watchdog added); docs cited test names that did not exist.
- **KNOWN_LIMITATIONS:** see the session report §9; the random SIGKILLs never hit the millisecond SUBMITTING window (covered in-process); measurements are from a 4-CPU workstation.
- **RESOURCE_USAGE:** idle after the run: postgres 75 MiB / 2.6 % CPU, worker 63 MiB / 9.0 %, web 74 MiB / 0.2 %; DB 12 MB; images 380 MB + 443 MB.
- **SECURITY_IMPACT:** least-privilege secrets per container, web without internet, trusted-proxy fix, no safety logic depending on `assert`, dependency and static scans clean.
- **BACKUP/ROLLBACK_STATUS:** encrypted backups, retention and restore drill verified locally; DR restore into a new database verified; rollback commands printed by `deploy.sh`; none of it run on the VM (B-02).
- **NEXT_ACCEPTANCE_GATE:** owner access to a Proxmox host (B-02) → `create-vm.sh --apply`, `bootstrap.sh --apply`, `deploy.sh --build`, `vm/verify.sh`, VM reboot test; then domain + tunnel (B-03) → `dns-inventory.sh`, tunnel, Access, `verify-public.sh`.

## S11 — Post-handover engineering backlog (2026-10-12)

- **IMPLEMENTED:** `trading/execution` split into a package (common, base, entry, sync, protection, recovery, service; all 25 methods AST-identical to the original); JSON API for market bars, go-live readiness, AI providers, missions, audit, mode change, approval revoke and search (doc 10 now fully built); actionable alerts — `Alert` with six required answers, `raise_incident` requires one (15 call sites), notification only on open/escalation, portal **Alerts** inbox with unread count (alerts were previously only delivered to Telegram, which is not configured); post-trade attribution (market move, delay, entry/exit execution, fees — parts sum exactly; sizing vs plan) shown on the trade page; AI tier-routing test, fair and marked context budget (the old budget could silently drop items), decision-value ordering of waiting AI work; structural accessibility checks over every page; full-text research search (migration 0007, GIN indexes); per-process secrets — the web process no longer holds AI keys or the Telegram token (worker and bot report presence in heartbeats).
- **NOT_IMPLEMENTED:** everything that needs the VM, domain, AI keys, Telegram token or a broker (B-02…B-07); screen-reader audit; Mini App (ADR-021).
- **TESTS_RUN / TEST_RESULTS:** `make check` → **396 passed**, 1 deselected; ruff, TODO gate, mypy strict (171 files), secret scan clean; bandit clean. Production-like run on the S11 image (`var/verify/run-20261012T063130Z.log`) → 13/13 PASS (portal 22/22, chaos 17/17, restart 10/10, audit 68 events, drill PASS); in that stack web holds only `db_app_password`, `metrics_token`, `secret_key`.
- **Bugs found and fixed:** portal notifications were never displayed anywhere; AI context truncation could drop whole items silently; per-attempt duplicate alerts for protective-order failures; doc 10 listed endpoints that did not exist (built now).
- **KNOWN_LIMITATIONS:** Alembic cannot compare the expression indexes, so the drift test ignores those three by name and a separate test asserts they exist; attribution needs point-in-time quotes ≤ 5 min old, otherwise those parts are reported unknown.
- **RESOURCE_USAGE:** idle: postgres 71 MiB / 1.0 % CPU, worker 63 MiB / 2.4 %, web 74 MiB / 0.2 %.
- **SECURITY_IMPACT:** smaller secret footprint on the internet-facing process; search queries are bound parameters only; alerts never include secrets (payloads redacted).
- **BACKUP/ROLLBACK_STATUS:** migration 0007 has a tested downgrade; backup/drill re-verified on the new schema.
- **NEXT_ACCEPTANCE_GATE:** unchanged — owner access to a Proxmox host (B-02), then domain/tunnel (B-03).

## Staging deployment — test server and Cloudflare (2026-10-12)

- **Done:** repository pushed to GitHub (`main`, public; full history scanned first — no secrets). Shared test server: stack deployed with `deploy.sh` under `~/apps/cosmictrading` (no sudo, no host changes, no published ports); images built locally and streamed; secrets generated on the server; owner account `nebyu` created (password only in the owner's secret files; MFA enrolled by the owner at first sign-in). Cloudflare (`cosmictrading.bond`): read-only inventory (0 records) → tunnels `cosmictrading-staging` and `cosmictrading-ssh`, proxied CNAMEs `staging.` and `ssh.`, Access apps (owner e-mail + service token). Remote SSH via a key-only jump container (no shell; forwards only to the host's sshd); the host's sshd is never exposed. HTTPS enforced (edge 301 and app 308). Daily encrypted backups via user crontab; restore drill on the server: DRILL PASS.
- **Verified:** `verify-public.sh staging.cosmictrading.bond` → ALL CHECKS PASSED; `vm/verify.sh` (shared-host mode) → 12/12; remote SSH through Cloudflare reaches the server with the host key pinned from the LAN; `make check` → **398 passed**.
- **Found and fixed:** **every real browser login was rejected** (`cross-origin request rejected`): `Referrer-Policy: no-referrer` makes browsers send `Origin: null` on form posts, which the origin check refuses; tests and the verification driver never sent an `Origin` header, so they could not see it. Now `same-origin`, with a browser-realistic regression test; the owner then signed in and enrolled MFA (2026-10-12 09:04/09:07). Bot OOM at 256 MiB (measured peak 241 MiB → limit 384 MiB); plain HTTP was served; `restore.sh`-style permission assumptions adapted for a host without sudo (closed secrets directory).
- **Not done / owner actions:** dedicated production VM (B-02) and `app.cosmictrading.bond`; disable group joins for the bot; keep the backup age key off the server; credential housekeeping (given to the owner directly).

- **Follow-up (2026-10-12, later):** CI on GitHub Actions — first run found that the runner's shellcheck (0.9) rejected the BusyBox directive and four `A && B || C` lines; scripts made portable (verified with 0.11 and 0.9), CI green (check + images). Admin Telegram link code (`cosmic admin telegram-link-code`, audited as CLI); the bot leaves groups automatically (replaces BotFather's group setting). Stale heartbeat pruning; guarded `scripts/deploy-staging.sh`; verification driver sends browser `Origin`. Server account password rotated (key logins unaffected). `make check` → 401 passed.
- **Follow-up (2026-10-12, owner feedback on staging):** two portal defects found by the owner in a real browser. (1) Privileged forms failed with `step_up_required` and no way to enter a code once the sign-in code was more than 10 minutes old; they now show an authenticator-code field inline in that case (`web.deps.authorize_form`), and the error page links to `/mfa?next=` the form. (2) The mode control was a dropdown offering two live modes this build always refuses; it is now a labelled choice of only the reachable modes (`trading.modes.selectable_targets`: not the current mode, not EMERGENCY_STOP, nothing above `COSMIC_MAX_AUTHORITY_MODE`, no live mode while live preconditions are unmet), each with a one-line description, PAPER_TRADING preselected when offered; the rest are listed as not offered. Server-side checks are unchanged.
- **Follow-up (2026-10-12):** after that release the owner saw the new form with the old stylesheet: the origin sent no `Cache-Control` for `/static/`, so Cloudflare applied its default 4-hour TTL at the edge and in the browser (`cf-cache-status: HIT`, `max-age=14400`). The stylesheet URL now carries a content hash (`?v=`, `web.state.static_version`); that exact URL is `immutable`, any other static request is `no-cache`. Rendered and checked in headless Chromium. `make check` → 405 passed.
- **First owner paper trade on staging (2026-10-12):** `T-20261012-08Q2`, BUY 0.0024196 BTC limit 82,657.98 on `paper-main`. R01–R17 passed at proposal; approved in the portal 15:23:28 UTC; entry order created 15:23:31 and FILLED at the limit (ask 82,624.42 + 5 bps assumed slippage exceeded it), fee 1.20 USD (ASSUMPTION), all SIMULATED; protective STOP_LIMIT (80,058.14 / 79,893.07) acknowledged 15:23:46, position protection ACTIVE; next reconciliation PASSED; audit chain verifies (44 events); four Telegram messages delivered in 3–5 s. Display fix from the owner's screenshot: the plain-language sentence carried the instrument grid's 18 decimal places and money estimates were unrounded; new packets use the canonical form, the portal and Telegram show money to the cent and times as UTC. Existing packets are immutable and keep their text. `make check` → 407 passed.

## S12 — Binance, gold, the 100-rule strategy library, approved exits (2026-10-14)

- **Owner request:** "consider Exness and Binance … gold and crypto BTC … top 100 strategies … make and apply them".
- **IMPLEMENTED:**
  - **Binance data:** keyless public market data (BTC/USDT, PAXG/USDT, XAUT/USDT, system status). Gold is held as spot tokens (PAXG/XAUT); Coinbase PAXG/USD is used for paper trading; daily bars for every listing (ADR-023).
  - **Strategy library:** 100 published rules with sources, one honest engine, development and validation periods, timing Sharpe against an exposure-matched holding, and the deflated Sharpe ratio over all trials. QUALIFIED/WATCH/REJECTED tiers; a look-ahead proof for every rule; append-only results (migration 0008); portal pages and the owner's paper switch (ADMINISTER_SYSTEM + fresh MFA, at most 10, WATCH needs an acknowledgement); CLI `cosmic research history|library|library-status` (ADR-024).
  - **Applying rules:** switched-on rules turn daily entries and exits into ordinary proposals. Entries carry a labelled 3×ATR disaster stop.
  - **Approved exits:** a sell names the entries it closes (bound into the packet hash). Execution cancels their protective orders first, sends a reduce-only IOC exit only once those are confirmed gone, and never sends it if a stop filled meanwhile. An unfilled exit expires and the stop is placed again. Two exits can't oversell one entry. A plain sell beside open entries is refused. A flat rule re-proposes its exit daily while it still holds something.
  - **Binance Spot Test Network adapter** (unregistered, ADR-025): built from 80 independently verified documentation facts (`docs/integrations/binance-spot-api.md`), tested against an emulator; `make sandbox-binance` is ready for the owner's testnet keys.
- **NOT DONE / BLOCKED:**
  - Exness: its API documentation is not reachable for automated review, and its gold is a leveraged CFD (B-06).
  - The real Binance testnet run needs keys (B-07).
  - Live trading stays disabled.
- **Results (real data):** Library evaluated on Bitstamp BTC/USD daily 2011-08-18…2026-10-13 (5,536 bars) and Binance PAXG/USDT daily 2020-08-28…2026-10-13 (2,238 bars), 195 trials per scenario.
  - **Coinbase-like costs (0.66% one way):** BTC 0 QUALIFIED / 21 WATCH / 74 REJECTED.
  - **Binance-like costs (0.16%):** the best deflated probability is about 0.3 (Keltner breakout). No rule reaches 0.95.
  - Timing edges were consistently weaker in the validation years than in the development years. Gold results are statistically weaker (about six years, mostly one rising market).
- **Staging (2026-10-14, `19d356a`):**
  - The first real backfill exposed a defect: validation rejected bars older than 400 days, a limit meant for intraday data, so 27,509 Bitstamp and 4,842 Binance daily bars arrived but only 200 were stored. The limit is now per timeframe, with a regression test.
  - After the fix, `cosmic research history` stored BTC 5,537 and PAXG 2,239 daily bars in 41 s.
  - `cosmic research library` evaluated both scenarios in 34 s, recorded as runs at 18:17 UTC, code `41b0989251dbdea0`, 195 trials each.
  - **BTC, Binance-like costs:** 40 WATCH / 55 REJECTED. Best deflated probabilities: Keltner breakout 0.33, halving cycle 0.31 (only 4 trades), OBV trend 0.28, Ichimoku 0.26.
  - **BTC, Coinbase-like costs:** 21 WATCH / 74 REJECTED, best 0.04.
  - **Gold:** 13 WATCH / 82 REJECTED (Binance-like) and 6 / 89 (Coinbase-like); best golden cross 50/200 at 0.13 (3 trades).
  - **Rotation:** 2 WATCH / 3 REJECTED.
  - No rule qualifies. No rule is switched on: that is the owner's decision. Audit chain verifies (718 events).
- **Follow-up (2026-10-15):**
  - **Close a position from the portal:** Portfolio → *Propose closing* builds an approved exit (IOC, closes the position's entries, replaces their stops). It is tested end to end through the portal: buy, fill, stop, close, approve, stop cancelled, sale filled, flat, and a second close refused.
  - **Testnet check from the worker container:** `cosmic broker binance-testnet-check` runs the broker contract on the real Spot Test Network, with keys as JSON on stdin; it is tested against the emulator.
  - **Testnet key pair:** an Ed25519 pair was generated on the server; the private key stays on the server.
  - **Bot healthcheck:** the Telegram bot touches a heartbeat file after each delivery-loop heartbeat, and compose checks it, like the worker.
  - `make check` → 571 passed.

## S13 — Binance test-network (SANDBOX) accounts (2026-10-15)

- **Owner request:** "try now and continue" (retry the Binance testnet key, keep building).
- **Testnet key, retried after the server came back (about 06:58 UTC):** still `-2015` (Invalid API-key, IP, or permissions) on the Spot Test Network. The three key files on the server are all different (checked by comparison, no values printed). Owner step in B-07.
- **Server outage:** the staging server was unreachable from about 05:00 EAT until it rebooted at about 06:46 UTC (09:46 EAT). All seven containers then came back healthy on their own; Docker took about 100 s to start under heavy disk I/O.
- **IMPLEMENTED (ADR-026):**
  - **Stage 1 (`e2c6d11`):** the test network as its own source and venue (`BINANCE_TESTNET`, kind SIMULATED) with BTC/USDT and PAXG/USDT quotes, so orders are checked against the book they meet. Research uses EXCHANGE venues only. Verified on staging: quotes every 30 s; tick 0.01, lot 0.00001 BTC / 0.0001 PAXG, minimum 5 USDT.
  - **Account kind SANDBOX** (migration 0009, tested downgrade that refuses while SANDBOX accounts or UNMANAGED entries exist): only with the `binance_spot_testnet` adapter; one active per adapter. It is authorised and labelled like paper (`SIMULATED_ACCOUNT_KINDS`); live modes are unchanged and unreachable.
  - **Keys:** two optional Docker secrets for the worker only. The adapter is built only when both are present and the private key is a valid Ed25519 key (otherwise SANDBOX fails closed and paper is unaffected). The worker reports presence in its heartbeat.
  - **Contract runs:** `cosmic broker binance-testnet-check [--from-secrets]` records every run (append-only `broker_contract_runs`, audited) with a 16-hex key fingerprint.
  - **Opening:** from the portal (Operations → Binance test network) through a worker job. It needs a PASSED run for the worker's key, reads the venue's balances, and books the chosen USDT as capital and the rest of USDT/BTC/PAXG as `UNMANAGED`, then reconciles. A refusal is an incident.
  - **Fees in the received asset:** positions are net of base-asset fees with cost basis quantity × price; a third-asset fee (BNB) is booked against UNMANAGED, left out of P&L and reported.
  - **Dust:** stops, exits, open entries and the closed-trade review use whole lot steps only.
  - **Reconciliation:** a SANDBOX account compares only its tracked assets, as CASH/POSITION + UNMANAGED, and ignores venue trades from before its opening (5-minute clock margin).
  - **Web and bot:** they cannot reach the test network. An emergency stop from Telegram queues the cancels and reconciliation for the worker in the same transaction; reconcile-all skips accounts a process cannot reach.
- **Bugs found and fixed:**
  - **Binance trade lookup used our clock.** The adapter searched `myTrades` in a window ending at our clock's "now". A fill stamped at or after that instant, or before the order's local creation time when the venue clock is behind, was missed, and the order stuck as "venue FILLED, no fills". The window now uses venue time with a one-minute margin (regression test for venue clocks 20 s ahead, equal and 20 s behind).
  - **Telegram emergency stop and test-network orders.** The bot process would have crashed cancelling them, because it holds no keys. The cancels are now queued for the worker.
  - **Status table out of date.** The deployment table at the top of this file predated staging; it is updated.
- **NOT DONE / BLOCKED:**
  - The real contract run needs a key Binance accepts (B-07).
  - Retiring a test-network account after Binance's monthly reset is not built: the account stays blocked, which is safe.
  - The strategy library and AI missions still propose for paper only.
- **Staging (`4812ea0`, 07:48 UTC):** deployed with `scripts/deploy-staging.sh`:
  - Backup taken first; audit chain verified (900 events); live trading DISABLED; server checks VERIFIED; public readiness OK.
  - Migration `0009_sandbox_accounts` applied. The worker reports `binance_testnet: CONFIGURED` (presence only); web and bot hold no testnet keys. Worker logs show no errors.
  - `cosmic broker binance-testnet-check --from-secrets`: ping PASS, then `-2015`, CONTRACT FAILED. It is recorded as contract run `01a13e88-df30-7382-afbc-e32a839fd2ea` with key fingerprint `d0f350dca9add161`, so no test-network account can be opened (gate verified on the real system).
- **The owner's new key (08:49 UTC):**
  - Saved with the hidden-input command: 64 characters, different from both earlier keys, fingerprint `40ad1a36e4c400a2`.
  - After a worker restart the contract check **PASSED** on the real Spot Test Network: all 8 steps, run `01a13ec1-8887-732b-a76d-7dc5c713e8db` at 08:50:33 UTC.
  - Test account balances (virtual): 10,000 USDT, 1 BTC, 1 PAXG, plus 514 other assets; no open orders.
- **Owner decision (A):** a value the owner provided (probably the real account's Secret Key) is kept outside the application. It is read by no code and mounted nowhere, and it was not tested against the real account.
- **Found and fixed after that:** the risk-policy page edited only numeric limits, so the owner could not allow the test-network instrument, venue or currency. It now edits the three lists (pre-filled). Added entries must exist and be tradable, with their venue and currency allowed (`check_new_allowlist_entries`); a clear refusal names what is missing.
- **TESTS:** `make check` → **589 passed** at `4812ea0`; **590 passed**, 3 deselected (opt-in live-data and sandbox tests) with the risk-page change; ruff, mypy strict (189 files) and secret scan (445 files) clean.

## S14 — Venue change: HFM primary, Binance second; Coinbase and Bitstamp retired (2026-10-15)

- **Owner decisions** (ADR-027):
  - Exness is dropped. Its API is available only in Vietnam and Thailand and not to MetaTrader accounts (Exness help centre).
  - HFM (`my.hfm.com`) becomes the primary venue: demo only, buy only, no leverage. It connects through MetaTrader 5 on the owner's Windows PC now, and a Windows VM on Proxmox in production.
  - Binance becomes the second venue.
  - Coinbase and Bitstamp stop being used; their data is kept.
- **IMPLEMENTED (Binance part):**
  - **Retired venues:** a setting, `COSMIC_RETIRED_VENUES`. Their sources are disabled at the registry sync and skipped by the scheduler, so no stale-data alarms. Their instruments are no longer tradable; nothing stored is deleted.
  - **Registry decides tradability:** it now applies to existing rows too, not only new ones.
  - **Safety check:** every 10 minutes the worker looks for positions or unfinished orders left on a retired venue, and raises an incident that explains how to recover.
  - **Paper trading on Binance prices:** BTC/USDT and PAXG/USDT are tradable for paper; the Operations form offers Binance (USDT) first and refuses retired venues.
  - **Paper simulator:** its venue status now follows its accounts' venues instead of a hard-coded Coinbase.
  - **Default risk policy for new installations:** includes the Binance paper pairs and USDT.
  - **Automatic proposals:** the strategy library and the AI missions now pick the paper account on the instrument's own venue (before: the oldest paper account, which was Coinbase).
  - **Strategy library:** rules keep their evaluations on the stored Bitstamp BTC history. Live signals read Binance BTC/USDT daily bars, whose history is backfilled since 2017. Retired sources are never backfilled, and the rule pages hide switches on retired instruments unless already on.
- **NOT DONE:**
  - HFM (B-10): the official MT5 Python documentation must be reviewed first (the research agent stopped at the account's usage limit before writing anything), then the bridge, adapter, emulator, CFD accounting and risk rules.
  - Retiring Coinbase on staging waits for the owner to close `paper-main`'s 0.0024196 BTC paper position (runbook §10).
- **TESTS:** `make check` → **595 passed**, 3 deselected; ruff, mypy strict, secret scan clean. New: `tests/trading/test_binance_paper.py` (Binance paper trade, retirement, exposure incident, account per venue), `tests/e2e/test_paper_venues.py`.

## S15 — HFM through MetaTrader 5: milestone 1, the connection (2026-10-15)

- **On the owner's PC:**
  - MT5 build 6264 is logged in to the HFM demo account (server `HFMarketsGlobal-Demo`, hedging, USD, demo balance 100,000).
  - The official `MetaTrader5` 5.0.6231 package was installed in Windows Python 3.11, and a read-only probe connected.
  - Two setup problems were found and fixed with the owner: the terminal was not logged in (`IPC timeout`), then logged in to the wrong server `…-Demo3` (`Authorization failed`).
  - Facts read from the terminal: `docs/integrations/hfm-mt5-demo.md`. The package's constant names and values were verified on the PC.
- **IMPLEMENTED:**
  - ADR-028.
  - Migration 0010 (broker venues, CFD instruments, metal assets, the `hfm_mt5_demo` SANDBOX adapter value, `bridge_state`, `bridge_commands`; tested downgrade).
  - HFM venue and instruments `CFD:XAU/USD@HFM` and `CFD:BTC/USD@HFM`.
  - `POST /bridge/v1/sync`: bearer token in constant time; 404 without a token. Prices, status and contract rules pass through the normal ingestion, throttled. A non-demo account gets no commands and raises a CRITICAL incident. Commands go out once and their results are recorded.
  - The bridge program (`bridge/cosmic_mt5_bridge.py`): demo only, buy only, stops on positions, magic-number idempotency, journal, deadlines.
  - The MT5 emulator.
  - Tests: `tests/unit/test_mt5_bridge.py` (11), `tests/e2e/test_bridge_sync.py` (4).
- **NOT DONE (milestone 2):** the worker's HFM adapter (commands from orders, the CFD→spot view, fills from deals), the HFM contract check, HFM account opening, and the risk limits the owner must raise (1 oz of gold is about USD 4,100).
- **TESTS:** `make check` → **610 passed**, 3 deselected; ruff (with `bridge/`), mypy strict (194 files + the bridge), secret scan (462 files) clean.

## S16 — HFM through MetaTrader 5: milestone 2, trading (2026-10-15)

- **IMPLEMENTED:**
  - **`HfmBridgeAdapter` in the worker:**
    - Order operations become bridge commands; a send that times out is "outcome unknown" and is reconciled, never resent.
    - Orders, fills and balances are answered from the bridge's latest report: at most 15 s old, demo only, broker time converted to UTC.
    - The hedging CFD account is shown as fully paid spot (USD = balance − open cost; holdings in oz/BTC; fees = commission, fee and swap), so the standard reconciliation works unchanged.
  - **Exits:** the entry an exit order closes is read from the order record. The first end-to-end run found that exit orders carry the exit's trade code: the bridge refused the sale safely and the stop was put back.
  - **Contract check:** `cosmic broker hfm-check`: a 1 oz buy limit far below the market, re-sent, listed, cancelled; balances read. Recorded with the account fingerprint, which the bridge now sends (a hash of login@server).
  - **Test venues generalised:** opening and the contract-run gate work per adapter (Binance test network, HFM demo); Operations shows both cards.
  - **Price cross-check:** a pair quoted by one fresh venue is compared with its reference pairs (HFM gold with PAXG/USDT, BTC/USD with BTC/USDT).
  - **Bridge history:** 120 days of deals by default.
- **Tests:** `tests/trading/test_hfm.py`. The real bridge code runs on the MT5 emulator (broker clock UTC+3) through the real sync into the execution engine:
  - contract check and account opening;
  - buy → stop on the position → owner exit → reconciliation exact;
  - a stop-out with a night's swap booked and reconciled;
  - a real account never traded.
- **Owner's paper account:** `paper-main`'s 0.0024196 BTC was sold by its protective stop at 80,014.66 (13:31 UTC). `paper-binance` (10,000 USDT) is open. Coinbase and Bitstamp are retired on staging (`COSMIC_RETIRED_VENUES`, applied with this deploy).
- **TESTS:** `make check` → **616 passed**, 3 deselected; ruff, mypy strict (195 files + the bridge), secret scan (464 files) clean.
- **Real HFM contract check (staging, the owner's demo account):**
  1. 14:44 UTC, FAILED: HFM answered a placed buy limit with 10009 (DONE), deal 0, and the bridge read it as a fill. The resting order was cancelled through the bridge at once (confirmed by HFM; nothing filled). Fixed in `f788ec1`.
  2. 15:07 UTC, FAILED: two bridge processes were running, and the old one took the command. The check's new clean-up removed its order. The bridge now has a single-instance lock.
  3. 15:09 UTC, **PASSED**, all 8 steps. The account was clean afterwards.
- **AI providers connected by the owner (keys in server secret files, hidden input):**
  - **Groq:** key works; 11 models listed; suggested `openai/gpt-oss-20b` (SMALL) and `openai/gpt-oss-120b` (LARGE).
  - **OpenRouter:** free tier, usage 0, 14 `:free` models at live price 0; suggested `google/gemma-4-31b-it:free` (LARGE) and `google/gemma-4-26b-a4b-it:free` (SMALL).
  - Its spending limit is checked by the owner.
  - Attestation and model approval are the owner's steps on the AI page.


## S17 — Owner's directive of 2026-10-15: audit, then the verified gaps (2026-10-15 → 2026-10-17)

- **Phase 1 audit:** `docs/reports/2026-10-15-audit.md`.
  - Checked again: staging health, audit chain, incidents, reconciliation, bridge freshness, contract runs, strategy results, secrets per container, backups.
  - Restore drill on the newest staging backup `cosmic-20261015T150626Z`: **DRILL PASS**, 10/10 checks. It ran on the workstation from a copy of the encrypted set, because running it on the shared server was not permitted in this session; the copy was deleted afterwards.
  - Baseline `make check`: 618 passed, 1 failed. The failure was a timing flake under load in the HFM contract check's clean-up; it passes 3/3 alone and is fixed below.
- **Environment labels and venue-true approval terms (ADR-029):**
  - `environment_of(kind, adapter)` gives PAPER, TESTNET, DEMO or LIVE. An unknown account is never read as safer than it is.
  - New packets record the account's adapter and environment and the instrument's asset class.
  - Terms that depend on the venue come from `trading/venue_terms.py`:
    - HFM's stop is described as a broker stop-loss on the position, filled at the market price;
    - CFD hours are the broker's (gold closes at weekends);
    - funding is the overnight swap, with HFM's rates from the instrument rules.
  - Telegram (`SIMULATED · DEMO — HFM MetaTrader 5 demo account, virtual funds`), the confirmation screens and Portfolio use the same label. The HFM demo account is no longer called "Binance test network".
  - The HFM contract check cancels a second time only when the cancel step did not confirm.
- **TESTS (environment labels and venue terms):** `make check` → **622 passed**, 3 deselected; ruff, mypy strict (196 files + the bridge), secret scan clean. New: `test_every_proposal_names_its_environment`, `test_environments_never_read_safer_than_they_are`, `test_venue_terms_describe_cfds_and_broker_stops`; the HFM packet terms are asserted in `test_buy_stop_and_exit_through_the_bridge`; a passing contract check sends exactly one cancel.
- **HFM stop-loss sent with the entry (ADR-028, bridge version 2):**
  - The approved stop price travels in the buy request (`sl` on the `BUY` deal or the `BUY_LIMIT` order). HFM holds the stop on its server from the fill, even when the bridge, the PC or the worker is offline. Before, the stop followed the fill as a separate request; the bridge was away about 4 h on 2026-10-15.
  - Adapters declare `attached_stop`; the execution engine reads the plan's stop only for those, and only for entries.
  - The HFM adapter refuses an entry with a stop while a bridge older than version 2 is connected. Nothing is sent.
  - Until the protection step sends the stop order (seconds after the fill), the entry's own stop is not listed as an unknown open order.
  - If the stop closes the position first, the bridge reports the stop order as filled from the stop-out deal, and the books stay exact.
  - Contract version 2: the resting buy limit carries a stop below it, and the check confirms that HFM holds it.
- **TESTS (attached stop):** `make check` → **628 passed**, 3 deselected; ruff, mypy strict, secret scan clean. New bridge tests:
  - the stop travels with a market entry and with a resting one;
  - a stop at or above the entry is refused before sending;
  - a stop order after a stop-out reports the fill.

  New end-to-end tests:
  - the entry is protected before its stop order exists (stop-out in that window; reconciliation exact);
  - an old bridge is refused the entry, and nothing reaches MT5.

  Both new end-to-end checks were mutation-tested: removing either rule makes its test fail.
- **Real HFM contract check, version 2 (staging, the owner's demo account, 2026-10-15):**
  - 21:50 UTC FAILED at the first order with 10018 "Market closed" (gold's daily break); nothing was placed.
  - 22:06 UTC **PASSED**, 9/9: the `BUY_LIMIT` carried its stop-loss, HFM held it on the order, the re-send found the same order, and one cancel removed it.
  - The packet's session text now names the daily break as well as weekends.
  - A market buy with a stop-loss has not been sent to HFM yet; the first demo trade will show it.
- **Backups watched by the worker (ADR-019 addendum):**
  - The newest set (complete: four files, sizes as in its manifest) and the last restore drill are shown on **Operations → Workers → Backups**, in the heartbeat and in the daily report.
  - Incidents: newest over 26 h old (WARNING; CRITICAL after 50 h), incomplete (CRITICAL), drill due after 35 days or failed. Each resolves by itself.
  - `scripts/drill-staging.sh` drills the newest staging set on the workstation (the key never reaches the server) and appends the result to `restore-drills.jsonl` on the server.
- **Daily report and `/status`:**
  - `notify.daily_report` sends once per UTC day after 05:00 UTC (`COSMIC_DAILY_REPORT_HOUR_UTC`): mode and health, each account on its own line in its own currency and environment (equity, cash, P&L, limit use, reconciliation, positions and their stops), trades closed in 24 h, strategy status ("NO QUALIFIED STRATEGY" when none).
  - Telegram `/status` answers with the same health lines.
- **Job history retention (ADR-005 addendum):** DONE jobs are kept 14 days and DEAD jobs 90 days; at most 5,000 rows are deleted per hourly run, oldest first.
- **TESTS (operations):** `make check` → **640 passed**, 3 deselected; ruff, mypy strict (198 files + the bridge), secret scan (474 files), shellcheck clean. New:
  - `tests/unit/test_backup_check.py` (6);
  - `tests/integration/test_backup_job.py` (2; incidents open and resolve; the heartbeat and Operations show the report);
  - `tests/trading/test_daily_report.py` (3);
  - `test_finished_jobs_are_pruned_after_retention`.
- **First run on staging found a permission gap (fixed the same evening):**
  - On the test server, backups are written as the host user (mode 0600 in a 0700 directory), so the worker (UID 10001) could not list them.
  - It opened a false CRITICAL "No backup found" incident, and the first daily report (22:12 UTC) said "Backups: NONE FOUND".
  - Fix: sets are written group-readable (`umask 027`); the worker joins the host user's group in `compose.test-server.yaml`; the directory was made 0750 and its files 0640 (runbook §8).
  - An unreadable directory now reads "Backups cannot be checked" (WARNING), not "No backup found".
  - The restore drill was then run with `scripts/drill-staging.sh` on the newest set `cosmic-20261015T221240Z`: **DRILL PASS**, 10 checks, recorded on the server. `make check` → 640 passed.
- **Telegram proposal card (directive Phase 3; ADR-029 addendum):**
  - New packets record the strategy (rule and version, or "manual proposal by the operator") and the estimated loss at the stop as a % of equity.
  - The card lists the approved terms itself: instrument and venue, order and band, quote and time, stop and target, notional, loss at the stop and its share of equity, assumed fee, strategy, and risk checks passed. Buttons are unchanged (details, evidence, counterarguments, risk, impact, approve with confirmation and authenticator code, reject, request changes).
  - **Seen in the test:** the fee assumption is policy-wide (`fee_bps_assumption`), so a 1 oz HFM gold card shows an assumed fee of about USD 24. That overstates HFM, which charges a spread and an overnight swap. A per-venue fee assumption is a follow-up.
- **TESTS (card):** `make check` → **641 passed**, 3 deselected.
- **Fees per venue (B-08):**
  - The risk policy gains `venue_fees` (Risk policy → Fee per venue). The owner's fee for a venue drives the packet's fee estimate and basis, R07 (cash incl. fees), R11 (cost), sizing and paper fills. Other venues keep `fee_bps_assumption`.
  - Unknown venues, duplicates and values outside 0–500 bps are refused.
  - **Tests:** `make check` → **647 passed**, 3 deselected.
  - **Hash safety:** `active_policy` re-checks every stored policy's hash and fails closed. A field added naively would have changed every stored hash and blocked all trading. `venue_fees` is therefore hashed only when set, and a test pins the old hash.
- **Overview (directive Phase 2, first step):**
  - New cards on the Overview: **Accounts** (each in its own currency and environment, with equity, cash, P&L, drawdown, positions with their stop state and reconciliation; never added together), **Prices** (every instrument the policy allows, with quote time and freshness) and **Connections** (worker, Telegram bot and HFM bridge heartbeats, last backup, restore drill, strategy status).
  - The attention rules now live in one place (`command_center.attention_items`) for the Overview, the daily report and `/status`.
  - The daily report moved next to it (`reporting/daily.py`) and gains an HFM bridge line and a "Needs attention" line.
- **Alerts for a silent bridge (ADR-028 addendum):**
  - Overnight 15–16 October the bridge was away 00:06–06:10 UTC. Each outage raised three alerts for one cause, one of them a CRITICAL "our records and the venue disagree" although nothing had been compared.
  - Now: one "Bridge not reporting" WARNING, keyed on the heartbeat. An unreachable venue gets "venue unreachable, account not reconciled": WARNING when flat, CRITICAL with positions or orders.
- **TESTS (Overview and alerts):** `make check` → **648 passed**, 3 deselected. New:
  - `test_a_silent_bridge_is_one_incident_and_never_a_disagreement`: flat → two WARNINGs; back → both resolve; with a position → CRITICAL;
  - Overview assertions in `test_command_center_answers_the_questions`.
- **Weekly and monthly reports (directive Phase 10):** `reporting/periodic.py`, job `notify.period_reports`.
  - Sent on Mondays and on the 1st at the report hour, for the last complete ISO week or calendar month (UTC).
  - Each account is reported apart, in its currency and environment: equity change against the period before, largest drawdown from the 5-minute equity samples, trades closed with wins and losses, realised P&L, and fees per currency (cents for dollar-like currencies).
  - Also: incidents with the longest one named, backups, strategies, and the definitions used.
- **TESTS (periodic reports):** `make check` → **651 passed**, 3 deselected; new `tests/trading/test_period_reports.py`:
  - whole ISO weeks and months in UTC, due on their day after the hour;
  - each account compared with the period before, drawdown, trades, fees in cents;
  - sent once.
- **Dark dashboard and equity curves (directive Phase 2):**
  - The portal is dark by default; the light palette is kept for printing. Buttons get dark text on the light accent (white on light blue failed contrast).
  - Cards are spaced consistently.
  - **Portfolio** draws each account's equity over the last 7 days from the 5-minute samples (server-side SVG, no scripts), thinned to 240 points with both ends kept. With too few samples it says so.
  - **TESTS:** `make check` → **652 passed**, 3 deselected (new `tests/e2e/test_equity_curve.py`).
- **Risk limits R18 and R19 (directive Phase 5; ADR-013 addendum):**
  - **Concurrent positions** (default 3; dust excluded, resting buys counted).
  - **Total open risk** (default 3 % of equity): the loss if every stop is hit, with unstopped holdings and stop-less trades at their full value; resting entries count at their own stops.
  - The context builder now carries lot sizes and the stops of resting entries; requests carry the plan's stop-limit.
  - Both limits can be changed on the risk page. They are hashed only when changed from their default, and staging's stored v2 keeps its hash (test).
  - Two tests that proposed stop-less trades above 3 % of equity were given stops; a dedicated test covers the refusal.
- **TESTS (R18, R19):** `make check` → **657 passed**, 3 deselected; staging's stored policy v2 re-hashed with this code: identical.
- **Deploy:** the staging deploy reuses the server's backup image when `deploy/backup` is unchanged. Two deploys on 2026-10-16 failed while uploading over a slow (about 130 KB/s) and unstable line; nothing changed on the server.
- **Scheduled-job health (directive Phase 8):**
  - The worker records every run (last success, run time, failures in a row, scrubbed last error) in `ops/job_health.JobBook` and publishes it in its heartbeat. After a restart it reads the last successes back from the job history.
  - **Operations → Workers → Scheduled jobs** shows each job.
  - `ops.job_watch` (every 5 min) raises `ops.job_overdue:<job>` after three intervals without a success, and `ops.job_failing:<job>` after three failures in a row. Both are CRITICAL for `trading.*` jobs, and both resolve after a success.
- **TESTS (job health):** `make check` → **662 passed**, 3 deselected. New:
  - `tests/unit/test_job_health.py` (4);
  - `tests/integration/test_job_watch.py`: three failures, then the incident; a success, then resolved; three intervals without a success, then overdue; shown on Operations.

  The risk check table in doc 08 now lists R17–R19.
- **TESTS (scenario batch):** `make check` → **668 passed**, 3 deselected.
- **Mandatory scenarios (directive Phase 11):** `docs/reports/2026-10-16-acceptance-scenarios.md` maps all 19 scenarios to their tests: 17 covered, 2 partial, with the gaps named. New tests close five gaps:
  - malformed Telegram callbacks;
  - the database unavailable (web and worker);
  - a venue rejecting an approved entry;
  - the emergency stop with an approved trade not yet sent;
  - a stop ended at the venue.

  The reconciliation incident is now asserted too.
- **Fixed on the way:**
  - A malformed callback raised an unhandled `ValueError` in the bot. It is now "Unknown action.".
  - The worker's new job-history read at start was outside its error handling. It is now best-effort.
  - A stop ended at the venue without our asking was replaced silently. It now also raises `trading.protection_ended_at_venue:<order>` (WARNING).
- **More scenario tests, and one more fix:**
  - New: a partial fill whose remainder is cancelled (the stop covers exactly what filled); a linked Telegram viewer can neither stop nor approve; cash (R07) and minimum size (R16) refuse a real proposal.
  - Fixed: an approved trade that could not reach the venue failed without telling the owner. It now sends `order_rejected` with the reason, and Telegram shows the reason for every rejection.
  - The report now counts 17 scenarios covered and 2 partial: the MT5 terminal's own disconnect, and the drill's failure cases outside pytest.
  - **TESTS:** `make check` → **672 passed**, 3 deselected.
- **Two more scenarios covered, one defect fixed:**
  - MT5 disconnected from HFM: R10 refuses new HFM trades until it reconnects (test).
  - Fixed: a Binance order request answered with HTTP 200 and a non-JSON body was read as "not accepted", so the order would have been marked never sent although it may exist. It is now "outcome unknown" and reconciled by client order ID.
  - The scenario report counts 18 covered and 1 partial: the restore drill's own failure cases run outside pytest.
- **TESTS:** `make check` → **675 passed**, 3 deselected.
- **Restore drill with negative checks** (`scripts/drill-staging.sh --negative`, staging's newest set `cosmic-20261016T162244Z`): **DRILL PASS**, 10 checks. A copy with one flipped byte in the dump and a freshly generated wrong key were both refused. Recorded in the server's `restore-drills.jsonl`. All 19 scenarios now have evidence.
- **Strategy library (directive Phase 7):** each series where no rule qualifies now says **NO QUALIFIED STRATEGY**, notes that the thresholds are fixed in the code version and never lowered, and lists how many rules failed each test (significance after deflation, the validation period, double costs, too few trades, drawdown).
  - **TESTS:** `make check` → **676 passed**, 3 deselected.
- **2026-10-17: the last three scenario gaps closed, and the defects behind them fixed:**
  - REQUEST CHANGES ends an approval already in progress. A rejected or changed proposal cannot be approved from Telegram or the portal (`test_a_decided_trade_can_never_be_approved_afterwards`).
  - The portal decision form sent twice at once, then resent, gives one approval and one order; the other requests answer 409 "already used" (`test_a_decision_form_sent_twice_approves_once`).
  - **Fixed:** an entry being sent when the emergency stop was pressed stayed open at the venue once acknowledged, and filled during the stop. ADR-012 had named this window, but nothing handled it. Now every execution cycle during the stop cancels any entry open at a venue (`cancel_entries_under_stop`, after the steps that record venue answers and place protective orders). The stop's alert counts the entries in flight. The test failed before the fix (FILLED) and passes after (CANCELLED, no fill). What fills before the venue acknowledges stays a position, protected by its plan (now tested too).
  - **Fixed:** a cancel request that never reached the venue (venue unreachable, or no clear answer) was not sent again, so the order stayed open at the venue. Now `follow_up_cancels` sends it again while the order stays cancel pending: a minute apart for the first five sends, then every 5 minutes. After the fifth send `trading.cancel_unconfirmed:<order>` (CRITICAL for an entry, WARNING otherwise) tells the owner, and it closes once the venue reports the order finished.
- **Three reviews of these changes (2026-10-17 → 2026-10-18).** Reviewer agents read the code, ran experiments in their own test databases and tried to refute their own findings. Several stopped at session limits, so not every area had a separate verifier. Findings not verified by an agent were checked against the code here before fixing.
  - **Round 1.** Five areas: the stop sweep, the cancel follow-up, the tests, the deploy script, and docs. Only the cancel follow-up had its verifier finish (all four confirmed, with experiments), and the docs check did not run.
  - **Round 2.** Four areas. The execution-logic and system-interactions reviewers finished; the deploy-script and docs reviewers did not.
  - **Round 3** (the deploy script and docs again, plus a verifier for the round-2 fixes). The deploy-script and docs reviewers finished; the verifier did not. Their findings are fixed below.
  - **Mutation check on the final code:** 21 mutations, one per fix or part of a fix, each make its test fail. The runner applied each change in turn and restored the file; it is not committed. Not covered by a mutation: the per-intent isolation inside the execute step and the per-order isolation inside the stop's cancel step (same `StepErrors` pattern as the tested ones).
  - **Fixed from round 1:**
    - The stop's cancels no longer depend on the earlier steps of the cycle. Each step, order, exit and position runs on its own (`StepErrors`), and the first failure is raised at the end. Before: a corrupt policy or one account's missing adapter stopped every cycle before the cancels.
    - Cancels are no longer given up after five sends. A venue outage of about four minutes would have ended them for good, which brought the original defect back.
    - The cancel alert re-checks the order under its row lock, so a just-settled order never gets an alert that cannot close.
    - **An order the venue no longer has is ended.** A venue-acknowledged order that has been "not found" for more than a minute (the Binance test network deletes every order when it resets) is recorded as CANCELLED if a cancel was pending, EXPIRED otherwise. This happens on reconciliation evidence, with `trading.order_missing_at_venue:<order>` (WARNING), and a protective order is replaced under its plan. Before: such an order stayed open in our books forever, and reconciliation counted it as a match, including a wiped stop believed to protect a position.
      - The minute is counted from the first "not found" this process sees, and any sighting resets it. One stray answer after a long silence ends nothing, and neither do two stray answers with a sighting between them. A restart only makes it wait longer.
    - A venue answer read just before a concurrent change is dropped (`status_version` check). Before: a false CRITICAL "illegal transition" that never closed.
    - An HFM cancel fails at once while the bridge is silent, instead of holding the cycle 25 s.
    - The stop's alert no longer promises to cancel in-flight entries under a policy that keeps them.
    - The Telegram bot checks the trade's status before asking for, or using up, an authenticator code.
  - **Fixed from round 2:**
    - **HFM shared stop-loss.** MT5 keeps one stop-loss per position. Re-sending an older stop's cancel cleared the stop-loss a newer stop of the same entry held (a partial fill, a lost cancel, then the rest filled). The follow-up no longer re-sends it while another stop of the trade holds the stop-loss (`stops_per_position`, `_newer_stop_holds_it`; an emulator test runs the real bridge code).
    - **A failing step is reported by the cycle itself.** Job health counts a run that is not the leader as a success, so a step failing on every slow cycle could look healthy. After three failures in a row the cycle raises `trading.cycle_step_failing:<step>` (CRITICAL), and closes it when the step succeeds.
    - **No cancel recorded without an adapter.** `request_cancel` resolves the venue adapter before anything is written, and positions of an account this process cannot reach are not managed here.
    - **Reconciliation asks again.** An order the venue listed as open while our record shows it final is asked about again. Only a venue that still reports it open, or cannot be asked again, is a mismatch.
  - **Fixed from round 3:**
    - The deploy script refuses when a probe of the server fails, instead of silently choosing a different set of images, which made a rerun start the upload from zero.
    - It validates `COSMIC_UPLOAD_ATTEMPTS`, and retries a transfer the server's end stopped (rsync code 20) instead of calling it an interruption.
    - Four tests were made exact:
      - the HFM shared stop-loss test counts SL1's cancels at MT5, waits for the bridge's report, and queries incidents directly;
      - the stop test's entry rests until the stop cancels it, at a venue that matches on arrival;
      - new tests cover "a sighting resets the minute" and the adapter-less account's positions being left alone;
      - the exit-isolation test now releases two exits in one pass.
    - Docs corrected: counts, an unqualified "harmless at every venue" in ADR-012, the reconciliation wording, and this section.
  - **Deploy script tests** (outside pytest, in scratch harnesses):
    - the retry loop with scripted rsync exit codes and attempt values;
    - one SIGINT sent to its process group from a new session, so SIGINT is at its default as in a terminal (an earlier attempt from a background job had SIGINT ignored and showed nothing);
    - the server probes with a stub ssh for each case.
  - **Known and left as is:**
    - On HFM, cancelling one of two stop orders of an entry by hand clears the entry's stop-loss until the next cycle places a replacement (ADR-028 addendum).
- **TESTS (2026-10-18, final code):** `make check` → **701 passed**, 3 deselected; ruff, mypy strict (200 files + the bridge), secret scan (483 files) and shellcheck clean.
- **Staging (`28e269e`, 2026-10-18 16:38 UTC):** deployed with the new `scripts/deploy-staging.sh` at about 104 KB/s. Results:
  - pre-deploy backup `cosmic-20261018T163748Z`; audit chain ok (3,837 events); live trading DISABLED; VM VERIFIED; public `/readyz` ready through Cloudflare Access;
  - the worker's heartbeat shows all 30 scheduled jobs OK, and `trading.cycle` completed 34 times in the first 3 minutes with no `execution_step_failed`;
  - the HFM bridge had been silent since 2026-10-17, when the PC restarted after three hours without reaching the server. It was restarted with `start-bridge.bat`. `data.bridge_offline` and `accounting.venue_unreachable` closed by themselves within 4 minutes, and `hfm-demo` reconciles OK.
  - At the owner's request it now starts at Windows logon: `COSMICTRADING MT5 bridge.cmd` in the Startup folder runs `start-bridge.bat`. This is not yet seen working; the next logon shows it.
- **2026-10-18: HFM stop-out after a partial fill fixed** (an older defect found by the last review). After a partial fill an HFM entry had two stop orders, each sized to its part, while MT5 keeps one stop-loss per position and the adapter gives every stop-loss deal to the newest stop. A stop-out's second deal was refused as an overfill, and the books kept a position MT5 had closed (detected as a CRITICAL overfill and a failed reconciliation).
  - Now, on a venue with `stops_per_position`, the new stop covers the whole holding and replaces the older stop orders in our books. They end CANCELLED, "superseded", and nothing is sent for them.
  - They end inside a savepoint with the new stop's risk checks, so R17 counts the new stop alone, and a failed check keeps them as they were. While an older stop is still on its way, the new one waits.
  - Test: partial fill, SL1, the rest fills, SL2 for 2 oz, then an MT5 stop-out of both positions. The books end flat, SL2 is FILLED for 2 oz, and there is no overfill; reconciliation passes. It fails with the change switched off.
- **2026-10-18: no false "Reconciliation failed" for an order being sent.** The stop reconciles every account at once, often while an entry is on its way, and that raised a CRITICAL "our records and the venue disagree". Now an order created or sent less than a minute ago is reported as "being sent now". A run whose only mismatches are such orders does not pass: the account stays REQUIRED and new exposure stays blocked. But it raises no disagreement alert, and the next run passes once the order is settled (`test_the_stops_reconciliation_does_not_call_an_entry_being_sent_a_mismatch`; it fails with the change switched off). An order stuck longer than a minute keeps the CRITICAL path.
- **TESTS (2026-10-18, after the HFM stop and in-flight reconciliation fixes):** `make check` → **703 passed**, 3 deselected; ruff, mypy strict (200 files + the bridge) and secret scan clean. The first run had failed one HFM test: a misplaced branch in the new reconciliation case had stopped a passing run from closing its incidents. It was fixed before this commit.
- **Staging (`f6f8b7a`, 2026-10-18 19:22 UTC):** deployed and checked.
  - pre-deploy backup `cosmic-20261018T192204Z`; audit chain ok (3,942 events); live trading DISABLED; VM VERIFIED; `/readyz` ready;
  - after the restart: 0 open incidents, 0 worker errors, all 30 scheduled jobs OK, `trading.cycle` 34 runs in 3 minutes, and all three accounts reconciled OK.
- **Monday checks (2026-10-19, 05:35 UTC):**
  - **Weekly report:** the first one, for week 42, was sent at 05:00 UTC. It shows each account in its own currency (paper-main: one closed trade, -8.76 USD after 2.36 USD of fees), incidents, backups, NO QUALIFIED STRATEGY and the definitions. The daily report was sent too.
  - **Jobs:** all 30 OK, with no false overdue alerts.
  - **Bridge at logon:** the bridge stopped reporting at 23:03 UTC, which matches the PC going to sleep or shutting down; its log has no error. At the owner's logon (05:25 UTC) it started by itself in the new Windows session. `data.bridge_offline` and `accounting.venue_unreachable` (WARNING, flat account) closed by themselves. While the PC is off, HFM pauses safely; overnight coverage needs the PC awake, or the planned Windows VM.
- **Deploy over the slow line:**
  - `scripts/deploy-staging.sh` sends one zstd file through `rsync --partial --append-verify`. Dropped connections are retried and resume where they stopped, and the server checks the SHA-256 before loading.
  - A resume was tested against the server with a cut-off upload: only the missing 2.7 MB of 3 MB were sent, and the checksum matched.
  - `COSMIC_BUILD_NETWORK=host` lets the build run when Docker's default network cannot resolve names, as on the workstation's native engine on 2026-10-17.
- **Workstation:** two Docker engines ran at once on 2026-10-17. Docker Desktop restarted at 15:08 UTC, while a native engine in WSL had been serving the shell since 14:25 UTC. The dev Postgres created in the native engine at 14:45 UTC holds 127.0.0.1:55442, so Docker Desktop's own dev Postgres runs without its port. Tests create their own databases either way.
- **Public repository hygiene:** the tracked docs and scripts no longer give credential file locations on the owner's machines in prose, the owner's earlier e-mail, the server's public IP address, or which credentials still need rotating or limits. They keep the server deployment's secret directory and file names, which the tracked deploy files show anyway, and scripts keep the paths they read. At the owner's choice (2026-10-18), `scripts/cloudflare_setup.py` names the owner's Access login as its default allow-list; `COSMIC_ACCESS_EMAILS` overrides it. The older text is still in git history; the specifics went to the owner directly.

## S18 — Production VM: production and staging leave the shared server (2026-10-19)

The owner gave a dedicated VM and asked that it hold both production and staging, and that the shared test server no longer be used. Their choices: remove MicroK8s; move the current data to production (staging starts empty); production takes `staging.cosmictrading.bond` with no DNS change, and staging has no public address; the Telegram bot and the HFM bridge go to production only.

- **Tooling** (`e482b3f`, `f9d2b2a`):
  - `deploy/compose.staging.yaml`: its own project and database volume, a smaller database, a loopback relay on 127.0.0.1:8744, and no tunnel or bot. `deploy.sh` refuses a non-production root without an overlay, and staging with the tunnel or Telegram profiles.
  - `deploy/vm/staging-init.sh` creates the staging root with fresh secrets and empty live tokens.
  - `bootstrap.sh` was fixed for Ubuntu 26.04 (buildx, rsync, zstd, the guest agent only when Proxmox gives its port, sshd checked before reload). `restore.sh` no longer lets compose read the key from stdin.
  - `verify.sh` knows production, staging and the shared host.
- **Setup on the VM:**
  - `bootstrap.sh --apply`. The installer's CD-ROM apt source was disabled (renamed), since apt failed on it.
  - MicroK8s was removed.
  - Staging was created with `staging-init.sh --apply` and runs `f9d2b2a`; its images were built on the VM.
- **Data move:**
  - The old stack was drained (bot, worker, then the tunnel and web). Its final backup `cosmic-20261019T124751Z` was copied to the VM and restored into the empty production database; its live tokens were withdrawn.
  - Checked against the old server: row counts in 73 tables, schema revision `0010_hfm_bridge`, 23 triggers, sequences, database grants, and the audit head (seq 4,637, same hash). `audit_verify` is OK on both, and an UPDATE on `audit_events` is refused on the VM.
- **Cut-over (12:47:37–12:52:55 UTC, about 5 minutes without service):**
  - Seven live tokens were moved into the VM's secret files; each SHA-256 matches the old copy, and none was printed or stored on the workstation. Then `COMPOSE_PROFILES=telegram,tunnel` and `deploy.sh f9d2b2a`: pre-deploy backup, smoke tests, audit chain OK (4,649 events), live trading DISABLED.
  - The bot polls without conflict, and the tunnel has 4 edge connections.
  - The HFM bridge reconnected by itself: snapshot under a second old, all 12 commands DONE.
  - All three accounts reconcile with 0 mismatches. The 9 incidents the gap opened (overdue jobs, bridge offline, HFM unreachable) closed by themselves on the next 5-minute runs, and their Telegram alerts were delivered.
  - `cosmic-backup.timer` is enabled; one run through the systemd unit wrote `cosmic-20261019T125414Z`.
  - On the old server, only the cosmictrading backup cron line was commented out; the other five lines are byte-identical. Its containers are stopped with restart disabled, and its volumes are kept.
- **SSH from anywhere moved too:**
  - The jump image, its host keys (same fingerprint), the authorised keys and the SSH tunnel token were copied to the VM; the old connector was stopped first, since two connectors on one tunnel share its traffic.
  - The firewall now lets the jump network (`br-cosmic-jump`, 10.203.65.0/29) reach sshd; `bootstrap.sh` adds that rule.
  - `ssh cosmictrading` reaches the VM through Cloudflare Access.
- **Checks:**
  - `verify.sh`: production 13/13, staging 10/10, VM VERIFIED. This was run from the working copy, which already had the loopback fix below, copied to the VM for the run. The VM's checkouts were still at `f9d2b2a`, whose `verify.sh` reports a false FAIL for "no application port listening on the LAN".
  - `verify-public.sh staging.cosmictrading.bond`: ALL CHECKS PASSED.
  - `scripts/drill-backups.sh` on the newest set, from the workstation over the internet path: DRILL PASS, 10 checks; with `--negative`, the tampered copy and the wrong key were refused. The workstation lacked that release's backup image, so the script built it from the commit.
- **Measured (idle):** about 815 MiB for production, staging and the SSH stack together; 1.5 of 10 GB RAM; disk 11 % of 98 GB (docs/12 §9).
- **Release scripts:**
  - `scripts/release.sh` replaces `scripts/deploy-staging.sh`: the VM builds the images, staging is deployed and checked, and `--production` sends the same images to production.
  - `scripts/drill-staging.sh` is now `scripts/drill-backups.sh`, for production's backups.
  - `release.sh` was checked with shellcheck and its guard-rail tests. Its `sudo` steps need a terminal (they ask for the password) and have not yet been run through the script.
- **Not done (owner's call):**
  - **Rebooting the VM** to finish AT-20 (VM part) and DEP-09. The tool's permission check blocked it in this session.
  - **A password-less `sudo` rule** for `deploy.sh` and `verify.sh`, which would let releases run without a terminal. It was also blocked, and it was left out of `bootstrap.sh`.
- **Fixed after the cut-over, in the commit after `f9d2b2a`:**
  - `verify.sh` treats all of 127.0.0.0/8 as loopback. systemd-resolved listens on 127.0.0.53 and .54, which gave a false FAIL.
  - `verify.sh` also fails when `cosmictrading.service` has failed; "enabled" was not enough. On the VM the unit had failed at first boot, at 12:24, because `compose.env` still held the example image tag. Since then the stack had been running only through `deploy.sh`. The unit was started with the finished configuration and became active; a dry run showed first that no container would be recreated. The VM restart itself is still to be done.
  - `bootstrap.sh` adds the firewall rule for the jump network, and it and `staging-init.sh` create `restore-drills.jsonl` group-writable (0660). On the VM that file had been made by hand; on a rebuilt VM the drill would have failed to record its result.
  - `deploy.sh --build` accepts a tag of any length that names HEAD. `release.sh` uses a fixed 7-character tag and compares full commit IDs on the VM. Git picks the default abbreviation length from the packed objects, so the workstation and the VM could have chosen different lengths.
- **Review of these changes** (three reviewers, each finding checked by a skeptic): 8 findings confirmed and fixed, the four above and four in the docs:
  - the rollback did not really stop production on the VM;
  - the docs credited `release.sh` with the running images;
  - DEP-11 was marked done while the Proxmox side is unconfirmed;
  - a second computer's key must also go in the VM's own `authorized_keys`.
  6 findings were refuted.
- **Release `ebe52b0` (2026-10-19, 14:25–14:30 UTC)**, using the same steps on the VM as `scripts/release.sh`. `sudo` read the password from a file, because the session had no terminal, so the script itself has still not been run end to end. CI passed on GitHub.
  - **Staging:** images built on the VM (`deploy.sh --build`), pre-deploy backup, smoke tests, audit chain OK, live trading DISABLED. The VM's own `verify.sh` gave 10/10, VM VERIFIED.
  - **Production:** checked first that no order was working and no bridge command was waiting. `deploy.sh ebe52b0` reused staging's images, so the switch took 33 s, including the pre-deploy backup `cosmic-20261019T142718Z`. Audit chain OK (4,715 events), live trading DISABLED.
  - **Checks after the switch:**
    - `verify.sh` 14/14, including the new boot-unit check;
    - `verify-public.sh`: ALL CHECKS PASSED;
    - all three accounts reconciled with 0 mismatches at 14:30, with no incident opened;
    - the HFM bridge kept reporting, and the bot is polling.
  - The temporary copy of the VM password used for `sudo` was deleted.

## S19 — The staging gate, backup timers that run, environment labels everywhere (2026-10-19 → 2026-10-20)

- **CF-10 (`c41fda4`):** production's `deploy.sh` refuses a tag that has not run on staging. Staging's `deploy.sh` records a tag in its `deploy-history.log` only after its smoke tests pass; a tag production ran before is accepted, as a rollback. `--untested` overrides, with a warning and `UNTESTED` on production's history line. The check is `deploy/tested-on-staging.sh`, which is read-only and matches a fixed string, so a prefix or a dotted tag never matches another tag. `make check`: 711 passed.
- **Backup timers that never ran (found 2026-10-20 at 05:30 UTC):** staging had no backup from the night. `staging-init.sh` had enabled `cosmic-staging-backup.timer` without starting it, and an enabled timer starts only at the next boot; the VM had not rebooted since setup. Production's timer had the same gap on a new VM. It ran only because it was started by hand on 2026-10-19.
  - Now `deploy.sh` starts the root's backup timer after a successful deploy when the timer is enabled but not running, and `staging-init.sh` uses `enable --now`.
  - `verify.sh` checks that the timer is active, not only enabled: production now has 15 checks, staging 11.
  - On the VM, staging's timer starts with the next release. Its worker reports the late backup as an incident in the meantime.
- **DIR-02, environment labels:** a read-only sweep (three surfaces and a completeness critic) found about 70 places where an account, order or alert reached the owner without its environment. The worst were urgent alerts, such as "protective order failed", "order in UNKNOWN state" or "cancel not confirmed", that named neither the account nor whether the money was real.
  - **One shared name:** `cosmic.trading.modes.account_ref` gives `hfm-demo [SIMULATED · DEMO]`, `paper-main [SIMULATED · PAPER]`, or `<alias> [LIVE · real money]` for anything not simulated; it never reads safer than the money is. `account_fields` gives the same as record fields.
  - **Alerts:** `Alert.account` puts the account before the title. The incident title, Telegram and the portal inbox show it, so the incident tables and reports get it too.
    - Every alert about one account passes it: order unknown, execution blocked, protection failed or blocked, below the venue minimum, the illegal venue transition, an order missing at the venue (the test-network reset is mentioned only for TESTNET), protection ended at the venue, cancel unconfirmed, overfill and oversell, fee anomalies, the reconciliation failures, and a test-venue account not opened (named by its own venue: HFM DEMO is not the Binance test network).
    - Alerts covering several accounts (restart, retired venue) and the recovery checklist list each account. Dedup keys are unchanged.
  - **Messages:** order acknowledged, rejected and filled, trade closed, proposal expired and approval requested carry the account; older stored rows keep their `[SIMULATED]` tag.
    - The Telegram REVIEW DETAILS, RISK and PORTFOLIO IMPACT replies, the reject and request-changes replies and the final APPROVED reply name the trade, the account and its environment.
    - The confirmation screen says SIMULATED first.
    - The reports' account lines say `SIMULATED · PAPER`.
  - **Portal and API:**
    - The approval queue (its SIMULATED/LIVE "Money" column became the account), recent proposals, the approval page heading, the confirmation page, the orders list and the order page show the account.
    - So do the home page's waiting trades and account health, and portfolio reviews.
    - The manual proposal form offers the active accounts by name and environment instead of a typed alias.
    - "Needs your attention", shared with `/status` and the daily report, names accounts, and counts UNKNOWN orders and unprotected positions per account.
    - The API returns `account_ref` and `environment` for accounts, intents and orders.
  - **Records:**
    - The order and trade audit events carry the account and its environment: authorised, sent or not, acknowledged or rejected, unknown, final, protective, cancel requested or resent, execution blocked, exit, review created, proposed, re-proposed, challenge, decision, revoke and reconciliation results.
    - `account.created` records the adapter and environment.
    - The per-account reconciliation metric has an `environment` label, and the mission's sizing output names it.
  - **Left:** structured log lines carry order and intent IDs but not the environment. They are for the operator, and adding it means re-wrapping the hot execution paths. Search hits and the mission page show none yet. Proposal packets from before 2026-10-15 lack the adapter; they are all long expired, and they read as "virtual funds", which is true.
  - **How it was done:** an implementation workflow failed on network errors after its first agent had changed the alert producers. Those changes were reviewed by hand and kept; the rest was done directly.
  - **Tests:** new or extended tests for the helpers, the alert headline, the Telegram texts, the incident title, the acceptance flows, the portal flow (detail, queue, home, orders and API), the reports and the metric.

## S20 — The demo auto-trader under a mandate (2026-10-20, ADR-030)

- **Owner's request (2026-10-20):** a simulated trader that trades by itself on the demo balance, risking at most $30 per trade.
  - **Choices:** the HFM demo account; "$30" as the loss at the stop; library rules on 1-hour bars; only Turtle 20/10; password-free deploys.
  - **Measured first:** on daily bars no HFM trade fits $30. The smallest trade risks about $62 (BTC) or $144 (gold) with the library's 3×ATR stop. On 1-hour bars it risks about $12 or $28. No library rule was switched on.
- **Built:**
  - **Migration `0011_demo_mandates`:**
    - the `trading_mandates` table, with one active mandate per account and immutable terms; an ended mandate stays ended and rows are never deleted;
    - a trigger that refuses any account that is not PAPER or SANDBOX;
    - `approvals.mandate_id` and the channel `MANDATE`, with a trigger requiring an active, unexpired mandate for the trade's account.
    - The downgrade refuses while mandates exist.
  - **`cosmic.trading.mandates`:**
    - grant, with a fresh code and checks of the account, rule and instruments; revoke, without a code; expiry;
    - today's usage, and `entry_refusal`, a pure function of every limit;
    - `approve`, which binds an approval to the exact packet like the owner's and is audited and reported.
  - **`research.auto_trader`**, every 5 minutes:
    - computes the rule on the completed 1-hour bars of each instrument's signal series, and handles each bar once;
    - never uses a stale series or a stale price;
    - sizes to the mandate's loss limit with the packet's own estimate, and skips with the reason when even one lot is too much;
    - proposes through the normal risk checks; the mandate then decides.
  - **No approval requests:** mandated proposals are not sent to the owner for approval. Telegram and the inbox show "AUTO TRADE …", "Auto-trader skipped …" and "Auto-trader ON/OFF …".
  - **Operations card:** status, today's use, the grant form and the stop button.
- **Tests:**
  - `tests/trading/test_auto_trader.py` (10): sizing never exceeds the limit; each limit refuses; granting needs a fresh code and a known rule; the database refuses a mandate for a LIVE account and refuses changed terms or a revived mandate.
    - A breakout trades under the mandate: approval on channel MANDATE, no approval request, the entry filled, then the breakdown sells.
    - Revoking or the emergency stop prevents trades, and a MANDATE approval without an active mandate is refused by the database.
  - `tests/e2e/test_auto_trader_portal.py` (2): grant and stop through the portal, and the message texts.
- **Found while testing:** a price below the protective stop makes the stop sell first. The rule's exit then finds nothing to sell and is rejected without overselling, as designed.
- **Release `9c891e5` (2026-10-20, 09:45–09:50 UTC):** the first run of `scripts/release.sh --production` end to end. The owner installed the deploy rule (`/etc/sudoers.d/cosmic-deploy`, checked by `visudo`), so it needed no password. CI passed.
  - **Staging:** built on the VM, pre-deploy backup, migration `0011_demo_mandates`, smoke tests and audit chain OK, live trading DISABLED. `verify.sh` 11/11, including the backup timer that is now running.
  - **Production:** the staging gate (CF-10) passed ("9c891e5 passed staging's smoke tests"); there was a pre-deploy backup and smoke tests passed. Audit chain OK (5,429 events); live trading DISABLED. `verify.sh` 15/15, and `/readyz` is ready through Cloudflare Access.
  - **After the switch:** `research.auto_trader` runs and does nothing without a mandate. No incident is open, and the HFM bridge reports every second.
  - **Mandate:** granting it needs the owner's authenticator code on Operations, so it is the owner's step.
  - `bootstrap.sh` now installs the same deploy rule, checked with `visudo` before it is put in place, so a rebuilt VM has it too.
- **VM restart test (2026-10-20, 10:14 UTC):** the owner rebooted the VM, with the demo mandate active and no order working. This closes AT-20's VM part, DEP-09, TST-06 and B-02.
  - The VM was back about a minute later: booted at 10:14:25, and all 11 containers were healthy at about 10:15.
  - `cosmictrading.service` started at boot and is active (success); it had failed at the first boot on 2026-10-19, before setup. The backup timers and `ssh.socket` are active.
  - `verify.sh`: production 15/15 and staging 11/11. Public `/readyz` is ready through Cloudflare Access, and `ssh cosmictrading` works from the internet path.
  - **Trading:** the execution loop paused 37 s (last cycle 10:14:12, first after 10:14:49). The HFM bridge reconnected on its own, and all three accounts reconciled (PASSED at 10:15:05). No incident opened, and no startup recovery was needed, with 0 orders working, so nothing could be resubmitted.
  - The demo mandate is still active, and `research.auto_trader` runs again.


## S21 — The HFM bridge moves to a dedicated Windows VM (2026-10-21 → 2026-10-22)

- **Why:** the owner asked that MT5 and the bridge run permanently on a Windows VM on their Proxmox host, not on their PC.
  - The PC had already cost two auto-trades: the auto-trader's first two signals were skipped, because the HFM price was stale while the PC slept or MT5 was closed.
    - BTC breakout, 2026-10-20 15:05 UTC;
    - gold breakout, 2026-10-21 12:05 UTC.
  - The PC's MT5 was closed on 2026-10-21 at 11:22 UTC and uninstalled later. Each time, the server raised "bridge reports a non-demo account" (CRITICAL; the terminal reported no account at all), then the bridge went offline and the venue unreachable, and no command was sent.
- **The VM:** Windows 10 Pro (1909) under QEMU/KVM, 6 GB RAM, with OpenSSH and MetaQuotes MT5 build 6274 already installed by the owner.
- **Done:**
  - **Software:** Python 3.11.9 (installer Authenticode-signed by the Python Software Foundation; SHA-256 equal from two downloads) with `MetaTrader5==5.0.6231` and `numpy==2.4.6`, as on the PC.
  - **Bridge folder** (`C:\Users\cosmic\cosmic-bridge`): the program and `config.json` byte-equal to the PC's, start scripts for the VM, and the bridge token and Access token readable only by the user, SYSTEM and administrators. The PC's command journal was copied at the switch.
  - **Windows:** High performance, never sleeps or hibernates, and no automatic update restart while signed in. East Africa time. SSH allowed from the home network only.
  - **Scheduled task** "COSMICTRADING MT5 bridge": runs `start-bridge.bat` in the signed-in session at sign-in and every 5 minutes if not running. It has no time limit, ignores a second start, and the bridge's own lock prevents two copies.
  - **MT5 options:** MT5 refuses a saved login copied from another computer ("Accounts deleted due security reason"), and turns Algo Trading off after an account change. So it was closed gracefully and its Expert options were set: Algo Trading on; no disabling on account or profile change; the Python API allowed. The settings file was backed up first.
- **Owner's steps:** typed the demo password once in MT5 and saved it; set automatic sign-in with `netplwiz`, which stores the password encrypted. Two steps were refused by the tool's permission checks and left to the owner: installing an SSH key for the Proxmox host, and setting up automatic sign-in by the agent.
- **Switch (2026-10-22, 07:11 UTC):** the PC's startup entry was renamed (`… .cmd.disabled-20261022`), and the VM's task was enabled and started.
  - The server saw the bridge connected, DEMO, trading allowed; HFM was OPERATIONAL and both prices fresh.
  - The open incidents closed by themselves, and hfm-demo reconciled (PASSED 07:15:03).
- **Restart test (07:15 UTC):** Windows restarted. It booted at 10:15:52 EAT, signed in by itself, and the task started the bridge at 10:16:16, which started MT5. MT5 logged in at 10:17:40 and the bridge connected at 10:17:42, with trading still allowed and prices fresh. No incident opened, and the auto-trader's mandate is still active.
- **Open, for the owner:** set *Start at boot* for the VM in Proxmox (not visible from inside the VM), and upgrade Windows 10 1909, which receives no security updates. Credential follow-ups were given to the owner directly.

## S22 — The auto-trader from money, ask first, and its own page (2026-10-22)

- **Owner's request:**
  - one easy view of the trading: what each trade won or lost;
  - "just put money in";
  - "the system notifies me when it is time to trade, and handles the risk based on the amount".
- **Built** (ADR-030 addendum):
  - **Migration `0012_mandate_money`:** a mandate's money, care level and mode (AUTO or ASK). They are immutable like its other terms, and the downgrade refuses while they are used.
  - **`terms_from_money`:** Careful, Normal or Bold is 0.5, 1 or 2 % of the money per trade, with a daily stop of three such losses, 5 trades a day and 2 open. The money may not exceed the account's equity.
  - **Never more than the money:** open positions held fully paid may never be worth more than the money. The auto-trader sizes within what is free and skips with the reason otherwise.
  - **New settings** replace the old mandate in one transaction.
  - **ASK mode:** the same checks, then the normal proposal card with "⏰ TIME TO TRADE". The owner approves with the authenticator code; the mandate approves nothing itself.
  - **Heads-up:** when a market comes within half an hourly ATR of the breakout level, at most once per market every six hours.
  - **The `/trader` page,** first in the menu:
    - status, money and limits;
    - total and today, wins and losses, win rate, best and worst;
    - open trades with their result now and the loss if the stop is hit;
    - trades waiting for the owner;
    - each market's distance to its breakout, with a meter, and whether a trade fits;
    - a result curve and a bar per trade, drawn as SVG on the server;
    - the history, with how each trade ended.
    It refreshes itself every minute, uses a new look (gradients, glow, big numbers), and works with no JavaScript under the strict CSP.
  - **The `/trader/setup` plan** shows, for an amount and care level, each market's smallest trade value and risk at today's volatility, and the least money for each care level.
  - **Home page:** an auto-trader card.
  - **Telegram:** `/trader` gives the same in a few lines, and closed trades say "✅ WIN +… USD" or "❌ LOSS …" with the market's plain name.
- **Tests:**
  - `tests/trading/test_auto_trader_money.py` (7):
    - the limits from money, the money limit and the watch level;
    - a money trade from open to closed on the page's read model and the Telegram lines;
    - ASK mode waiting for the owner, then trading after approval;
    - a single heads-up;
    - settings replaced at once, and money above the equity refused.
  - The portal flow: off, then a plan, ASK started, then stopped.
  - The message texts, the bar chart and the TIME TO TRADE card.
  - Both new pages added to the accessibility audit.

## S23 — What to expect, and the market radar (2026-10-22)

- **Owner's request:** "continue with your idea and amaze me".
- **Built** (ADR-030 addendum 2):
  - **`research/library/expect.py`:** the auto-trader's own rule replayed on past hourly bars. It follows the live path:
    - the rule's state, with decisions at the close filled at the next open, at the ask and the bid;
    - the 3×ATR(20) stop, with gaps filled at the open;
    - whole-lot sizing, identical to `auto.size_for_max_loss`;
    - the per-trade limit, trades a day, open positions, the daily stop and the money.
    It sums up the result, trades a week, the win rate, the typical win and loss, the worst losing streak, the deepest drop, the time in a trade, the halves, each month, each market and the skipped signals. Two markets and a year of hours replay in about 0.1 s.
  - **Costs:**
    - the policy's fee for the venue (ASSUMPTION);
    - the venue's own median spread over the last day, from stored quotes (0.1 % ASSUMPTION when none);
    - 0.05 % slippage a fill (ASSUMPTION).
    Swap, delays and requotes are not modelled, and the page says so.
  - **`research.auto_history`** (every 6 hours): backfills the signal series to 390 days of hourly bars once, in pages of 1,000 (one backfill for the source they share).
  - **`/trader/setup`:** a full "What to expect" section with the plan: a result line with its zero line, a bar per month, each market, and "How this was tested". **`/trader`:** a short version for the mandate in force, with a link to the full one.
  - **Telegram `/trader`:** one more line, the past test of the settings in force ("HISTORICAL SIMULATION, not a promise").
  - **The market radar:** each market card on `/trader` draws the last 48 hours of the signal series as SVG on the server. Out of a trade it shows where the rule buys; in a trade, where it sells, the stop and the purchase. Each line has a legend entry and a direct label, and each hour a tooltip. In a trade the card says where it sells and where the stop is.
  - **Charts:**
    - three categorical colour slots, checked for colour-blind readers on both themes;
    - text in text colours, never the series colour;
    - 2 px lines, bars rounded at the data end and square at the baseline;
    - big figures without tabular digits.
- **Tests:**
  - `tests/unit/test_auto_expect.py` (50):
    - next-open fills and the rule exit;
    - the stop, and a gap through it;
    - costs on both sides;
    - waiting for a fresh breakout after a stop;
    - too big is skipped, never resized;
    - the money cap and what is left for another market;
    - trades a day, open trades, the daily stop;
    - 40 random cases where sizing equals the live auto-trader's;
    - nothing before an hour depends on later hours (three cut points);
    - the summary's every number.
  - `tests/trading/test_auto_expect_board.py` (4): the replay from the database with the plan and the measured spread; the Telegram line; too little history said plainly; the radar before and during a trade.
  - `tests/unit/test_charts.py` (3): legend, labels, escaping, the zero line and the rounded bars.
  - The portal flow with history: the plan's test, then the radar and the short test on the page.
  - The backfill job: 30 pages for the three Binance listings, and none once there is enough.
- **`make check`:** format, lint, mypy (207 files), secret scan, 799 tests passed (3 live/sandbox deselected).
- **Seen when rendering the pages** (headless Chromium, desktop and phone widths), and fixed before release:
  - the radar was too large in a single wide card;
  - the streak tile wrapped;
  - the intro said "12 months" while less history was stored.

## S24 — The total loss stop, and the plan to seek profit honestly (2026-10-22)

- **Owner's request:** "I agree, continue with that; help me with automated trading to get profit… do your job with planning".
- **Built** (ADR-030 addendum 3, migration `0013_mandate_total_stop`):
  - Mandates carry `total_loss_limit`: ten trades' worth from money, and the same for older mandates without one. It is immutable, and the status `STOPPED` is new.
  - **Entry check:** the auto-trader's losses so far under the mandate, plus a full loss on this trade and every open one, must stay within the limit.
  - **`stop_due`:** at the start of each cycle it ends a mandate STOPPED, with the amount in the reason and a Telegram message, once the losses leave no room for another trade and nothing is open. Open trades are never cut.
  - **The past-year replay** applies the same rule and ends where the auto-trader would have stopped itself.
  - **Shown on:** `/trader` (a "Stops for good after losing … · lost so far …" tile, and STOPPED ITSELF with the reason), the plan, Operations, and Telegram `/trader`.
- **The plan** (docs/03 §5): a fair competition of the library's rules, with out-of-sample checks and a multiple-testing correction; then a forward record before any switch of rule; then sizing to the evidence; real money only after gate G.
- **Tests:**
  - the limit counts the worst case of open trades, older mandates get ten trades' worth, and profits give room;
  - a full flow where a losing auto-trade leaves no room and the next cycle ends the mandate STOPPED, shown and reported;
  - the replay ends at the stop and skips an entry whose worst case could pass the limit;
  - the database keeps the limit immutable, accepts STOPPED, and refuses the downgrade while either is used;
  - the plan and Operations show the limit.
- **Checked by rendering** the page running and after it stopped itself. The reason was reworded so it says why it stopped: one more full loss would pass the limit.
- **`make check`:** format, lint, mypy (208 files), secret scan, 804 tests passed (3 live/sandbox deselected).

## S25 — The rule competition: a rule earns the auto-trader on unseen data, then forward (2026-10-22)

- **Owner's request:** "GO with mega idea" (the plan's step 3).
- **Built** (ADR-031, migration `0014_auto_competitions`):
  - **`research/library/compete.py`:** all 95 single-market rules of the library are replayed with the auto-trader's mechanics. They run on each auto-trader market, on hourly and daily bars, with the costs it would pay, and results are in R.
  - **The protocol:**
    1. Chosen on the earlier 60 %: at least 30 hourly or 16 daily trades, a positive mean and t ≥ 2.
    2. Checked on the unseen 40 %: positive, at double costs too, with a t-statistic above the Bonferroni threshold for the number of candidates.
    3. Forward from 2026-10-23, fixed before those bars existed. EARNED needs 30 hourly or 10 daily forward trades in profit.
  - Rules that cannot run on the bars are shown as N/A with the reason. Daily rules see calendar dates.
  - **The replay** (`expect.py`) takes a window end and precomputed signals, so each rule's indicators are computed once per series.
  - **`research.auto_competition`:** daily, or at once after a code change. It runs in a thread and appends to `auto_competitions` (append-only) with the code version, data end, trials, costs and the whole leaderboard.
  - **`/trader/competition`:**
    - the verdict and counts;
    - the auto-trader's own rule;
    - the top 25 and all results, each with its earlier, unseen, double-cost and forward numbers;
    - an R line with the start of the unseen part;
    - how it works, and the costs used.
    `/trader` and Telegram `/trader` add one verdict line.
  - **`md.median_spread`** is shared by the past-year test and the competition.
- **First results** (local check on public Binance prices):
  - **Hourly, the last year:** no candidate. Rules positive on the earlier part turned negative later.
  - **Daily bitcoin, 2018–2026:** 10 candidates. 9 stayed positive on the unseen 2023–2026 part and at double costs, but none reached t ≥ 2.58 (best 1.53): PROMISING.
  - **Daily gold:** none.
  - **Run times:** about 20 s for 190 hourly pairs and 6 s for 190 daily pairs.
- **Tests:**
  - `tests/unit/test_auto_compete.py` (8):
    - a real edge qualifies and noise does not;
    - the Bonferroni bar, and the split after the warm-up;
    - a broken rule is N/A and not a trial;
    - only a forward record earns the auto-trader;
    - the report is plain data;
    - the forward date is fixed.
  - `tests/trading/test_auto_competition_store.py` (2):
    - one append-only run a day, rerun after 20 hours as a new row;
    - costs from the venue's quotes, and daily calendar rules;
    - the page, `/trader` and the Telegram line.
  - Migration 0014 append-only and the downgrade refusal; the authz matrix and accessibility audit include `/trader/competition`.
- **Seen when rendering** with real prices: the number columns wrapped, so the headers were shortened and the cells kept on one line.
- **`make check`:** format, lint, mypy (211 files), secret scan, 815 tests passed (3 live/sandbox deselected).

## S26 — Gold: visible, explained, benchmarked (2026-10-22)

- **Owner's request:** "focus on gold trading … research why I lost and how I win … make it easy and visible".
- **Built** (ADR-032):
  - **`research/library/insight.py`:**
    - `diagnose` splits a replayed rule's result into what costs took (a second replay without costs), stop versus rule exits, the UTC session of entry, the daily trend at entry (causal), and the holding times of winners and losers, and writes plain findings;
    - `accumulate` is the benchmark: buy a fixed amount at the first price of each month and hold;
    - also `session_of` and `change_pct`.
  - **`reporting/gold.py` and `/gold`** (menu, READ_ACCOUNT):
    - price and moves, trend and volatility (regime), the session;
    - a one-year chart with the 50- and 200-day averages (smooth guide lines in `price_chart`);
    - one ounce's value and risk, and the least money for each care level;
    - the radar;
    - why the rule lost: tiles, findings, a session chart and table;
    - how to win (levers), gold's competition rows, the 1/3/5-year benchmark with a chart, and your gold trades.
    Telegram `/gold` gives the summary. Money axes no longer go below zero.
- **Seen with real gold prices** (local check, public Binance PAXG): before costs the hourly rule made about +21 R in a year. After costs it was −81 R at the general 0.6 % fee assumption and about +19 R at a 0.02 % spread with no fee: costs decide. Holding for the same year: +2.6 %. Buying 500 a month for 5 years: +73.6 %.
- **Tests:**
  - `tests/unit/test_gold_insight.py` (5): sessions, the split with findings, costs that turn a gain into a loss, the monthly benchmark, changes.
  - `tests/trading/test_gold_page.py` (3): the board from the database, the page's sections and charts, Telegram lines.
  - `/gold` is in the authz matrix and the accessibility audit.
- **`make check`:** format, lint, mypy (214 files), secret scan, 823 tests passed (3 live/sandbox deselected).

## S27 — The overnight swap is counted (2026-10-22)

- **Owner's request:** "yes continue with your mega idea": count the swap HFM charges for holding a CFD overnight.
- **Built** (ADR-032 addendum):
  - **Bridge version 3:** the symbol snapshot adds `swap_mode`, `swap_rollover3days` and `point`. They are additive, so an older bridge still works. The bridge connector keeps every symbol field, so they reach `instruments.metadata` without server changes.
  - **`venue_terms.swap_per_night`:** MT5's swap as a share of the price per night (points, money per lot, yearly rates), with the triple day. `funding_text` names the unit.
  - **`expect.nights` and the replay:** each rollover held over (about 21:00 UTC) is charged. Gold pays nothing at weekends and three nights on the triple day; bitcoin pays every night. `Trade.swap` keeps it.
  - **Where it counts:** the past-year test, the Gold research (`swap_r`, the "of which overnight swap" tile, and a finding when it amounts to 0.05 R or more), and the rule competition (doubled in its double-cost check).
  - **Every cost line** shows the swap, or "not reported yet".
- **Tests:**
  - `tests/unit/test_venue_swap.py` (4):
    - every MT5 mode;
    - an unknown mode is never guessed;
    - the nights charged (rollover, triple day, weekends, every night for crypto);
    - the replay's swap.
  - The bridge snapshot reports version 3 with the swap fields.
  - The Gold page counts and shows the swap, without a triple day for bitcoin.
  - The HFM health lines expect bridge v3.
- **`make check`:** format, lint, mypy (214 files), secret scan, 828 tests passed (3 live/sandbox deselected).
- **Released and deployed:**
  - **Server:** 5fb2ee1, with staging and production checks passed.
  - **Bridge version 3 on the Windows VM (2026-10-22 15:43 UTC):**
    - The version 2 file is kept as `cosmic_mt5_bridge.py.v2-20261022` for rollback.
    - The log shows "bridge hfm-demo 3 starting … demo account: True", and no warning after the start. The 502 warnings just before were production's restart during the release.
  - **First use:** the swap fields reach the instrument data at the next instrument sync, and the tests use them from then on.

## S28 — Size to the evidence: half size after a deep drop (2026-10-23)

- **Owner's request:** "continue", the plan's step 5.
- **Built** (ADR-030 addendum 4):
  - **`mandates.sizing`:** the auto-trader's closed results under the mandate, in order. It switches to half size from a drop of `HALVE_AFTER` (5) trades' worth below the best running result, and back to full below `RESTORE_BELOW` (2.5). The hysteresis means it does not flip with each trade.
  - **`sizing_now` and `results`** come from `post_trade_reviews` of the mandate's own trades; nothing new is stored.
  - **`auto._entry`** sizes to the per-trade limit × the factor, and the thesis, the summary and any skip reason say so. Every limit stays at the full amount.
  - **`tell_size_changes`** runs each cycle and sends one Telegram message per switch (dedup on the trade it happened after).
  - **Shown:** the "Trade size" tile and a "How it works" line on `/trader`, a Telegram `/trader` line while at half, and the rule in "What to expect".
  - **The replay** (`expect.Limits.halve_after` / `restore_below`) applies the same rule.
- **Tests:**
  - the rule with its hysteresis;
  - entries sized to half when the rule says so;
  - the switch told once and shown;
  - the replay sizing the next trade at half after a loss.
- **`make check`:** format, lint, mypy (214 files), secret scan, 832 tests passed (3 live/sandbox deselected).

## S29 — Ideas from the research, judged forward only; the forward race (2026-10-23)

- **Owner's request:** "add all your advanced idea and make me wealthy … continue".
- **Built** (ADR-031 addendum):
  - **`research/library/hypotheses.py`:** four ideas registered 2026-10-23, each a published rule with a causal entry filter:
    - Turtle with the daily trend up;
    - Turtle in London and New York hours;
    - Turtle with both;
    - Keltner with the trend.
    `filtered` enters only on a fresh flat → long change the filter allows; exits are the rule's.
  - **`compete.compete(..., ideas=)`:** tier IDEA, not counted as trials. An idea earns the auto-trader only with a forward record of 30 hourly or 10 daily trades, positive, with t ≥ 2. Hourly-only ideas are skipped on daily bars, and each entry keeps its forward R line.
  - **`compete_store.IDEA_POOL`** is part of the daily run; the code version includes `hypotheses.py`.
  - **`/trader/competition`:** "The forward test: the race on new prices" (everything with forward trades, best first, with forward lines) and "Ideas from the research" (forward numbers, plus the earlier ones marked "seen before it was registered"). Ideas are kept out of the main leaderboard.
- **Tests:**
  - `tests/unit/test_research_ideas.py` (4):
    - filtered entries, with exits as the rule's;
    - every idea causal at two cut points;
    - the trend filter on hourly and daily bars, and the hourly-only refusal;
    - forward-only judging.
  - The stored run and the page include the ideas and the race.
- **`make check`:** format, lint, mypy (215 files), secret scan, 836 tests passed (3 live/sandbox deselected).
- **Honesty:** no idea or rule has earned the auto-trader yet. The race needs weeks of new prices before any result means anything.

## S30 — "Should I take this trade?": a decision guide on every proposal to buy (2026-10-23)

- **Owner's request:** "if he gets information, in which way he can decide to trade … easy to trade small amounts many times by recommendation and automated trading".
- **Built** (ADR-033):
  - **`reporting/decision.py`:** six signs, each FINE, CARE, AGAINST or UNKNOWN:
    - evidence (the competition's verdict on the rule and market);
    - trend (close against its 50-day average);
    - time (the session);
    - cost now (spread against its median over the last day);
    - cost of this trade in R (spread, two fees and two slippages against the stop's risk);
    - size (loss at the stop as a share of equity).
    The summary counts them, and says "a demo test, not a bet" while the rule has no proven edge.
  - **Shown:** on the approval page ("Should I take this trade?") and under the Telegram card, for proposals still to be decided. An exit has none. It is read-only.
- **Tests:**
  - `tests/trading/test_decision_guide.py` (5):
    - six signs on an ask-first proposal;
    - a rejected rule is evidence against;
    - the cost and size thresholds;
    - no guide for an exit;
    - the approval page.
  - The Telegram card carries the guide.
- **`make check`:** format, lint, mypy (216 files), secret scan, 841 tests passed (3 live/sandbox deselected).

## S31 — The morning briefing in the daily report (2026-10-23)

- **Owner's request:** "continue".
- **Built:**
  - **`daily.briefing_lines`** closes the daily Telegram report with "Auto-trader and research":
    - the `/trader` head, money and result lines;
    - the rule competition's verdict line;
    - the forward race leader;
    - gold's first `/gold` lines.
    A part that fails is logged and replaced by a note, and the report still goes out.
- **Checked:**
  - the total loss stop and the half-size rule count each auto-trade once: only intents with a filled entry get a post-trade review, so exits are never counted twice.
- **Tests:** the briefing is in the report, and a failing part leaves the rest of it intact.
- **`make check`:** format, lint, mypy (216 files), secret scan, 842 tests passed (3 live/sandbox deselected).

## S32 — Code review of the session's work, and the fixes (2026-10-23)

- **Owner's request:** "continue" (ultracode). The goal: make the new trading code "perfect" before more is built on it.
- **Review** (a workflow over `git diff 3fe6f46..HEAD`): four reviewers covered trading safety, the replay and research engines, the pages and security, and the database, worker and bridge. One skeptic per area then re-checked every finding against the code. 22 findings were reported; 13 were confirmed and 9 rejected (dust that cannot occur on these venues, a definitional session choice, a page-time efficiency note, a pre-existing Telegram gap, run times far below the job lease, and others).
- **Fixed:**
  1. **Entries not filled yet count as open** in `mandates.usage()`, for the open limit, the total stop's worst case and the money cap; `stop_due` waits for them. Two markets breaking out together can no longer overshoot the total loss limit.
  2. **The grant's audit** records the stored total loss limit.
  3. **The rule competition's backtest** uses only bars before the forward date, with a fixed split. Forward trades are never counted twice, and the hourly forward record always starts at 2026-10-23.
  4. **Gold's weekend close** is respected by every replay; a stop crossed over the weekend fills at the reopening.
  5. **The trend at entry** in the Gold research is off by one day no more.
  6. **The double-cost stress** never doubles a swap credit.
  7. **Weekend spread:** the last stored quotes are used, not the 0.1 % assumption.
  8. **The competition's code version** covers all the code it depends on.
  9. **The decision guide's evidence** is for the proposal's own market and bars, never another market's.
  10. **A stale price** is never the decision guide's "cost now".
  11. **"See the whole test"** replays the mandate's own markets.
  12. **Telegram `/trader` and `/gold`** need READ_ACCOUNT.
- **Tests:**
  - `tests/unit/test_review_fixes_replay.py` (4): the backtest never sees forward bars; a credit is not doubled; the weekend close and the reopening gap; the trend at entry without the day's bar.
  - `tests/trading/test_review_fixes_trading.py` (6): entries not filled count as open; the audit's limit; evidence for this market and these bars only; a stale price; a closed market keeps its spread; the whole-test link.
  - The Telegram permission check is in `test_a_linked_user_without_the_capability_is_refused`.
- **Second check of the fixes** (a workflow: one reviewer per question). It confirmed 10 of the 12 fixes, and found 2 incomplete and 5 small regressions. All are fixed:
  - **A waiting entry** counts by its unfilled part, so a manual position in the same market cannot hide it from the money cap.
  - **The decision guide** never borrows a verdict, not even from a market on the same prices.
  - **The spread fallback** uses only the past week's quotes and is called "recent", not "the last day".
  - **The weekend close and the swap rollover** follow New York time, so they are right in winter too. The pinned image has the time-zone data.
  - **Refusals and pages** say "open or waiting to fill".
  - **The competition's pre-forward history** is loaded by date.
- **More tests:**
  - a waiting entry beside a manual position;
  - New York time in summer and winter;
  - quotes older than a week are not used.
- **`make check`:** format, lint, mypy (216 files), secret scan, 854 tests passed (3 live/sandbox deselected).

## S33 — The real fee, measured from the owner's own fills (2026-10-24)

- **Owner's request:** "continue". The owner's pending step is to confirm the HFM commission (B-08); until then every test assumes 0.6 % a side.
- **Built:**
  - **`trading/measured.py`:** the commission per side that each real venue charged on the owner's entry fills. It skips exit fills (they carry the CFD swap) and the paper simulator (it echoes the policy), and values a base-asset fee at the fill price. `advice` gives the value to set when the measured fee is 5 bps or more from the policy's.
  - **Shown on:** Risk policy → Fee per venue ("Measured from your own trades"), the Gold page's first lever, and the morning briefing.
  - **Read-only:** changing the fee stays the owner's decision, with a fresh code.
- **Tests:**
  - the MT5 emulator's 0.03 USD on 4,100.30 measures 0.07 bps;
  - paper fills are never measured;
  - the advice and its 5 bps threshold;
  - the Risk page in both cases.
- **`make check`:** format, lint, mypy (217 files), secret scan, 858 tests passed (3 live/sandbox deselected).


## S34 — Truthful readiness: gates as evaluated, gate I the owner's own (2026-10-24)

- **Owner's request (2026-10-24):** start real money with $100 on gold one day, rehearsed exactly as real first; the real-money link may be built but stays off (the $100 Gold Plan, S34–S40).
- **Found by the review of that plan:**
  - `live_preconditions` read the latest *recorded* gate rows, so a PASSED record counted even where the build blocks the gate;
  - `cosmic golive record` could record gate I, the owner's activation, as a CLI actor;
  - gates A and E were forced BLOCKED with the B-02 reason, although the VM has been verified since 2026-10-19 and the restart test passed on 2026-10-20;
  - gate C never showed the sandbox contract runs.
- **Built (ADR-010 addendum, 2026-10-24):**
  - live modes require every gate PASSED **as `golive.readiness` evaluates it** (with the given time, or the database clock for the banner);
  - `record_gate` refuses gate I; the CLI offers A–H only;
  - A and E pass on recorded evidence like B, D and H;
  - gate C lists each sandbox adapter's latest contract run, and the last PASSED one when a later run failed; it stays BLOCKED while no live adapter exists;
  - `/golive` shows for each gate what passes it; the runbook (docs/15 §13) gives the commands and the evidence for A, B, D, E and H.
- **Tests:** `tests/e2e/test_command_center.py`:
  - recording A–H PASSED passes A, B, D, E and H, while C, F, G and I stay BLOCKED and appear in the unmet preconditions;
  - recording gate I is refused;
  - gate C shows a FAILED latest run and the last PASSED one.
- **`make check`:** format, lint, mypy (217 files), secret scan, 859 tests passed (3 live/sandbox deselected).
- **Not done:** no gate evidence is recorded on production yet; that is an operator step (runbook §13). Live trading stays DISABLED.

## S35 — Daily rules, and one auto-trader per account (2026-10-24)

- **Why (the $100 Gold Plan):** at $100, hourly rules lose to costs (Turtle 20/10 on Binance gold: −16.5 R over 400 days at the published 0.1 % fee), while several daily trend rules were positive on 2021–2026 gold after costs. A $100 rehearsal needs its own account beside the HFM demo trader, but every page assumed one auto-trader.
- **Built (ADR-030 addendum 5; ADR-031 addendum):**
  - **Migration `0015_mandate_timeframe`:** `trading_mandates.timeframe` may be `1d`; the downgrade refuses while a daily mandate exists.
  - **Rules per timeframe** (`RULES_BY_TIMEFRAME`): hourly Turtle 20/10; daily Turtle 20/10, Turtle 55/20, the 200-day average and the trend ensemble. These are forward tests on simulated money, not EARNED.
  - **The daily auto-trader:**
    - decides once a day on the bar completed at 00:00 UTC, with the whole daily history loaded (400 bars needed; a bar closed more than 26 h ago is ignored);
    - is automatic only, and lasts 90 days by default;
    - without a fresh price, waits rather than lose the day's signal (the owner is told once);
    - retries an exit that did not happen each hour, with one notice per bar;
    - acts on a buy signal once per account, whatever the mandate, so a renewal never trades it twice;
    - is refused on gold CFDs, which close at weekends, until weekend handling (S38).
  - **Reminders:** 7 days and 1 day before a mandate ends; a failed reminder never stops a trading cycle.
  - **One auto-trader per account:**
    - `/trader?account=…` with a switcher, also shown when the page's own auto-trader is off;
    - setup chooses the account, the bars and the rule;
    - start replaces only that account's mandate;
    - stop names the account, with "Stop all";
    - Telegram `/trader`, the morning briefing and the home card show each one;
    - an off board shows and prefills what it last ran.
  - **Timeframe-aware text and figures:**
    - the radar and the heads-up appear for breakout rules only;
    - "what one trade risks" uses the ATR of the mandate's bars and the 0.5 % stop-limit gap where the venue has no market stop;
    - "what to expect" replays a daily rule over up to five years;
    - proposals, the decision guide and the competition verdict name the bars.
- **Reviews:**
  - the plan review's corrections were applied;
  - a page review found 7 problems (the leaderboard and back links lost the account, the off page hid the running trader, the gold page mixed daily and hourly risk, the home card showed one trader, a wrong daily note), all fixed;
  - a trading-logic review found 2 (a Friday gold signal lost at weekends; a renewal could trade the same signal again), both fixed with tests.
- **Visual check:** headless Chromium screenshots of the trader page with two auto-traders, the setup page and the phone layout.
- **Tests:** `tests/trading/test_auto_trader_daily.py` (12):
  - rules per timeframe and the immutable timeframe;
  - a daily breakout handled once; a stale series ignored; waiting for a fresh price;
  - the exit retry key; the daily ATR and the stop gap; the multi-year replay; the reminders;
  - the renewal guard; the weekend refusal;
  - two auto-traders on two accounts through the portal.

  Also a migration test for 0015, and updated portal tests.
- **`make check`:** format, lint, mypy (218 files), secret scan, 872 tests passed (3 live/sandbox deselected).
- **Not done:**
  - The rule exit of a trade still open when its mandate ends is not taken over (the stop stays; the reminders ask for renewal first). Since S49 a renewal takes it over; since S50 the owner is told when the rule of a run not renewed says sell.
  - The weekend handling for gold CFDs on daily bars (S38).
  - The release: deploying needs the owner's permission (the classifier blocks production deploys from this session).

## S36 — Sized within every risk limit, and the policy in the replay (2026-10-24)

- **Why (the $100 Gold Plan review):** the auto-trader sized a trade by the mandate alone. At $100 a Bold trade was sized and then refused by R06 (50 % of equity in one market) and R07 (cash). R08's loss streak counts the account's latest losses with no reset, so after four losses in a row every new trade is refused until the owner changes the policy. The replay showed none of this.
- **Built (ADR-030 addendum 6):**
  - **`trading/risk/rooms.py`:** the room R05, R06, R07 and R19 leave for a new buy, with the checks' own arithmetic; R19 now uses the shared `open_risk`.
  - **Sizing:** the auto-trader sizes within the smallest room. A skip names the binding limit, or R19 ("the loss if every stop is hit").
  - **The replay applies the account's policy:**
    - the share of equity in one market;
    - the loss if every stop is hit;
    - R08's loss streak, drawdown from the equity's high and daily loss.
    It works on the account's equity, marks open trades at the fill moment (never at a close still to come), and skips with `RISK_ROOM` or `RISK_LOSS_LIMITS`. Without the account's equity or money, the equity-based limits are not applied.
  - **The setup page** says where the risk policy binds before the auto-trader's own limits at that money, and which value lets its own limits decide. Its own stop for good needs at least 14 full losses in a row: 5 full, then half size.
- **Review:**
  - Rooms and R19 were confirmed against the checks term by term.
  - 3 findings were fixed with tests: the replay's look-ahead at a fill; equity-based limits applied to an unknown equity; over-optimistic advice for the loss streak and the drawdown.
  - Found by the access tests while building S37: the setup page's notes needed a valid risk policy (409 without one); without one there are no notes, and every check still fails closed.
- **Tests:**
  - `tests/unit/test_risk_rooms.py` (4) and `tests/unit/test_policy_notes.py` (3);
  - in `tests/unit/test_auto_expect.py`: the loss-streak freeze, the share-of-equity cap, marking at the open, no equity limits without equity, and sizing parity with the R19 cap;
  - `test_a_100_dollar_account_is_sized_within_every_risk_limit` (a $100 Bold trade approved within 50.00).
- **Owner's decision (Risk policy, with a code; it applies to the whole account).** At $100 and Bold with the default policy:

  | Setting | Now | Effect | Value that lets the auto-trader decide |
  |---|---|---|---|
  | max_concentration_pct | 50 % | caps a trade at 50.00 | — |
  | max_open_risk_pct | 3 % | one trade at a time | 4 % for two |
  | max_loss_streak | 4 | freezes the account after 4 losses in a row | 14 or more |
  | max_drawdown_pct | 10 % | stops before the 20 % stop for good | 25 % |

## S37 — Start with $100: the rehearsal, treated like the real $100 (2026-10-24)

- **Owner's request (2026-10-24):** "I start with $100 … consider the demo balance like real". The owner chose Bold ($2 a trade), a stop for good after losing $20, and both venues compared.
- **Built (ADR-035):**
  - **`/rehearsal`, "Start with $100" in the menu:**
    1. where $100 can trade gold: each venue's smallest trade and its loss at a daily stop (Binance PAXG and HFM from their own rules; HFM Cent from published terms, said so);
    2. each daily rule replayed with $100 at Bold on Binance gold, with costs and the risk policy;
    3. possible years from 4,000 resamples of the replayed trades;
    4. how money grows with a monthly addition, beside gold bought and held;
    5. what must be ready (the Binance fee, the market in the policy, where the policy binds first);
    6. the start form.
  - **`POST /rehearsal/start`** (owner's fresh code, APPROVE_TRADE and ADMINISTER_SYSTEM):
    - opens the PAPER account `rehearsal-binance-100` with 100 USDT, funded on the paper venue too and reconciled at once;
    - grants a daily, automatic, Bold mandate on PAXG for 90 days, with the stop for good fixed at $80;
    - renews from the money now; a rehearsal that stopped itself is not restarted;
    - refuses until a Binance fee is set.
  - **Telegram `/rehearsal`;** library proposals skip rehearsal accounts.
- **Review (one reviewer, all fixed with tests):**
  - the Operations form and `/ops/paper-account` could bypass the floor; now one guard in `mandates.grant` covers every path;
  - renewal could fail on rounding;
  - renewal with a trade still open could fall below $80; it now waits;
  - the possible years were skewed by a stopped replay;
  - the gold column bought one extra month;
  - the reminder pointed to the wrong page;
  - without a valid policy, the page hid a running rehearsal.
  - The access tests also found that the page needed a valid risk policy; it now says to set one.
- **Visual check:** headless Chromium screenshot of the full page with a gold history.
- **Tests:** `tests/trading/test_rehearsal.py`:
  - starting needs the fee and a fresh code;
  - the terms (daily, Bold, 2.00, floor 80, 90 days);
  - a second start refused;
  - renewal from the money now; renewal rounding down, and waiting for an open trade;
  - a STOPPED rehearsal not restarted;
  - only the rehearsal may grant on its account;
  - the reminder path; the resample and growth arithmetic;
  - the page end to end.

  The page is also in the access matrix, the viewer-refused posts and the accessibility audit.
- **Not done:** the 55-year World Bank series in the system (licence and documented URL first); the HFM Cent side (S38).
- **Owner steps:**
  1. Risk policy → venue_fees → `BINANCE=10`, with your code.
  2. Optionally, the policy values the page suggests.
  3. Start with $100 → choose a rule → Start, with your code.

## S38 — The HFM Cent side of the comparison, and weekend handling (2026-10-27)

- **Why:** the owner chose to compare Binance gold with an HFM Cent account. No public source confirms an HFM Cent demo, and daily rules on gold CFDs lost Friday's signals, so they were refused (S35).
- **Built (ADR-035 addendum; ADR-031 addendum):**
  - **Weekend handling**, the same in the live auto-trader and the replay:
    - a daily rule on a market closed at weekends decides on the last bar in session, against the one before it;
    - it acts at the next bar in session (Monday 00:00 UTC for Friday's bar), and the signal waits unconsumed until then;
    - daily rules on gold CFDs are allowed again.
  - **"HFM Cent terms" market:** the paper-only venue `HFM_CENT` and instrument `CFD:XAU/USD@HFM_CENT`.
    - Prices are HFM's own XAUUSD quotes, stored by the bridge sync under the derived source `hfm_cent_terms`.
    - Lots come from `CentTermsConnector`: volumes ÷ 100, so 0.01 oz.
    - The cross-venue check excludes the mirror (`MIRROR_VENUES`) and compares HFM's gold with PAXG instead.
  - **Swap on paper:** the paper venue charges a CFD's overnight swap at the exit, as HFM books it, with nights from `venue_terms.nights` (now shared with the replay). Only a swap paid is simulated, never a credit.
  - **Two rehearsals:** `rehearsal-hfm-cent-100` (100 USD) beside `rehearsal-binance-100`, from the same page. Each needs its venue's fee set and its market allowed by the policy. The page shows both rehearsals and the chosen rule on both venues, with their costs; Telegram `/rehearsal` lists both.
- **Tests:**
  - `test_a_friday_signal_on_gold_waits_for_monday_as_the_replay_fills_it` and `test_the_replay_keeps_a_flip_that_happens_at_the_weekend`;
  - `tests/trading/test_paper_cfd_swap.py` (the swap at a paper exit; none without terms, for a credit or on spot);
  - the bridge sync test (the Cent price mirrored, lots 0.01, never a second price);
  - `test_the_hfm_cent_rehearsal_needs_its_fee_and_its_market_allowed`.
- **Review (one reviewer, all fixed with tests):**
  - the replay's session rule had reached hourly gold replays; it is now daily only;
  - a step-3 test was deleted by mistake and is restored;
  - a window's first decision could compare across the weekend;
  - a failing mirror could stop HFM's own sync; it now runs after, guarded;
  - a swap test passed for the wrong reason.
- **Owner steps (Risk policy, with your code):**
  1. `venue_fees` `HFM_CENT=0`.
  2. Add `CFD:XAU/USD@HFM_CENT`, `HFM_CENT` and `USD` to the lists.
  3. Start with $100 → HFM Cent terms → Start.
- **Not done:**
  - **A real Cent demo (path A):** a second MT5 terminal and bridge, and the USC currency handling. It waits for the owner to check whether a Cent demo can be opened.
  - **The spread:** the Cent line uses the standard account's prices, so its spread may be narrower than a real Cent account's.

## S39 — The two side by side, and fill prices measured (2026-10-28)

- **Why:** the owner chose "both, then compare". Every replay assumed 5 bps of slippage a fill, and nothing checked that the auto-trader does what its replay says.
- **Built (ADR-035 addendum, 2026-10-28):**
  - **Fill prices** (`trading/measured.py`):
    - Each filled entry is compared with the ask, and each exit with the bid, when it was sent:
      - the quote its pre-submission check recorded, when it went out within 60 s;
      - otherwise the stored quote at the time it was sent.
      A stop is compared with its stop price.
    - Results are in bps by venue and environment: the typical (median) and the worst fill of orders sent at the market price, with stops apart against their stop price. Paper, demo or test network, and real money are kept apart; virtual money is labelled SIMULATED.
    - A sentence appears when the median is 5 bps or more from the replays' assumption: from real money, or from a demo only when it is worse. It covers the last 90 days and is shown on Risk policy and in the morning briefing.
  - **Costs paid:** the commission and swap of an account's fills, in its quote currency (`measured.costs_paid`).
  - **Start with $100 → "The two side by side":** for each started rehearsal:
    - money now, trades, the result;
    - fees and swap paid, its fill prices;
    - signals it could not act on, with the latest reason;
    - its replay over the same days, trade by trade (the day each opened, how and when it closed), with a plain verdict. The replay starts R08 from the account's history then.
  - **The replay of a mandate's own days:** `autotrader.expectation(since=, until=)`, starting at the open of the last bar completed at the grant (`rehearsal.replay_from`). It keeps the replay's trades (`Expectation.trades`).
- **Tests:**
  - `tests/trading/test_fill_quality.py`:
    - the bps arithmetic;
    - paper apart from a real venue;
    - advice only from 3 or more real fills;
    - a paper entry measured against the ask its check recorded;
    - an order sent late measured against the stored price when it went out, and left out without one;
    - the Risk page and the briefing, with demo fills labelled SIMULATED;
    - the replays' 5 bps equal to `expect.SLIPPAGE`.
  - `tests/trading/test_rehearsal.py`:
    - where the replay of a mandate's days starts (daily, hourly, weekends);
    - trades matched by day, and the verdicts;
    - the page.
  - `test_a_live_daily_trade_and_its_replay_open_on_the_same_day`: the live auto-trader and its replay on the same bars. The live trade is "waiting" until the next bar, then matched.
  - `test_a_trade_made_just_before_a_renewal_still_matches_its_replay`;
  - `test_a_replay_of_a_renewed_mandate_starts_from_the_accounts_r08_history` and `test_r08_history_is_read_as_it_stood_when_a_mandate_began`;
  - `test_a_stop_that_gaps_is_shown_apart_and_never_judges_the_replays`, `test_the_rehearsal_and_its_replay_are_matched_by_day_and_exit`, `test_what_the_replay_cannot_have_yet_is_waiting_not_a_difference`.
- **Review (one reviewer; seven findings, all fixed):**
  - demo and test-network fills were shown as real: they are now SIMULATED, with advice only when worse;
  - an exit held while its stop was cancelled was measured from its approval: it is now measured from when it was sent;
  - the paper wording was wrong (the simulator's own 5 bps);
  - the verdict overclaimed: sizes differ too;
  - the table mixed time windows: each is now labelled;
  - a renewal on the day of a buy showed a false mismatch;
  - the Risk page and briefing read every order ever made: now the last 90 days, and only the market part of each check.
- **Review workflow (four reviewers, each finding checked by a second agent):** nine findings, all fixed with tests:
  - a stop that gaps through its level counted as slippage, though the replays already allow for the gap: stops are now shown apart and never set the advice;
  - after a renewal the replay started R08 from nothing: it now starts from the account's high and losing streak when the mandate began (`context_builder.loss_history`, shared with the live checks);
  - the verdict compared only the days trades opened: exits are compared too, and a renewal that changed the rule no longer counts the old rule's trade;
  - paper trades were called "Live" on the page: now "the rehearsal";
  - rows that differ were not highlighted (the style applied to another table only);
  - the 90-day window used the send time: it now uses the fill time;
  - the briefing's demo line lacked its SIMULATED label;
  - the paper-entry test passed whichever price it used: it now proves the check's price is used.
- **Owner steps:** none new. The S38 steps still apply, then start both rehearsals.
- **Not done:** the real-money link for Binance, built and kept off (S40).


## S40a — The real-money locks, built and kept off (2026-10-30)

- **Why:** the owner chose to have the real-money link built now and kept off until every gate passes and they switch it on (the $100 Gold Plan). Until now, only the empty `LIVE_ADAPTERS` and the server's mode cap stood in the way.
- **Built (ADR-034):**
  - **Seven locks, each opened only by the owner:**
    1. `LIVE_ADAPTERS` (a reviewed code constant, still empty);
    2. `COSMIC_MAX_AUTHORITY_MODE`;
    3. the new `COSMIC_LIVE_VENUES` (empty by default; only `BINANCE` is accepted);
    4. gates A–H;
    5. a passing key check under 24 hours old;
    6. the owner's live activation;
    7. each trade approved with a code.
    The go-live page lists each lock with its state now.
  - **Migration 0016 (`live_locks`):**
    - `live_activations` gets its terms: one LIVE account, a cap, an expiry within 90 days, a reason. It accepts only an active owner, and rows are immutable;
    - revocations are kept in their own append-only table;
    - `live_key_checks` is append-only;
    - a LIVE account is accepted only with the adapter `binance_spot_live`;
    - `orders_live_guard`: no real-money order without the account's activation, active by the later of the order's time and the database's clock, and within its cap. Only a reduce-only SELL exit or stop goes without one. A real-money order's account, purpose, side, size and price never change;
    - `trading_mandates_guard` is extended: a real-money mandate only asks, within the activation;
    - the downgrade refuses while any of them exists.
  - **`trading/live.py`:**
    - the key judge: spot trading and reading on, IP-restricted, every other permission off; a missing flag fails;
    - its record: a failure ends every activation and opens a security incident. It is CRITICAL when real money was active, and a WARNING while setting up, so the rehearsals go on;
    - activate: portal only, a fresh code, refused by each lock on its own, the cap at most 1,000;
    - revoke (the owner's needs no fresh code), revoke all, and `enforce`, which also ends an activation whose key check is more than 26 hours overdue;
    - every change takes the authority row's lock first.
  - **Authority:**
    - a live mode needs `COSMIC_LIVE_VENUES` and records its activation;
    - when the last activation ends (revoke, expiry at the worker's sweep, emergency stop, failed key check), the mode falls back to `PAPER_TRADING`;
    - the emergency stop ends every activation.
  - **At startup** a live mode without `COSMIC_LIVE_VENUES` is forced to PROTECTION_ONLY, like a cap breach.
  - **Gate I** passes only while an activation is active and A–H pass; it stays BLOCKED without a live adapter.
  - **R20 "Real-money activation":** on a LIVE account, the activation, and holdings plus resting entries plus the order within its cap. It passes for paper and demo.
  - **Facts checked on 2026-10-30** in `docs/integrations/binance-spot-api.md` §12: `apiRestrictions`, the account and book-ticker responses, and Binance's key rules.
- **Tests:**
  - `tests/trading/test_live_locks.py`, 17 tests: each lock refuses on its own; the database guards on orders, mandates and activations; append-only records; every way an activation ends takes the live mode with it; R20; the page.
  - `test_live_locks_hold_in_the_database_and_block_downgrade`.
  - Existing tests updated for R20 and for the live adapter's name.
- **Review (one reviewer; six findings, all fixed with tests):**
  - **The worst:** the order guard trusted the reduce-only flag, so a BUY marked reduce-only (allowed by the orders CHECK for non-entries) went through without an activation. The test of "an exit is never blocked" cloned a BUY and passed for that wrong reason. Now only a reduce-only SELL exit or stop is exempt, and the test proves both sides.
  - an activation could slip past a concurrent emergency stop, and the stop skipped one stamped a little ahead: activation now takes the authority lock and is refused while stopped, and the stop ends every unrevoked activation;
  - a revoke racing a mode change could leave a live mode on until the next sweep: a revoke now takes the authority lock first;
  - the guards trusted the application's timestamps: they now use the later of those and the database's clock;
  - the banner would have shown live trading as DISABLED during a live mode: the venue lock is now also held at startup;
  - a real-money order could be moved to another account: the guard checks the old account too.
  - **Accepted limits (ADR-034):** the database cap is per order (R20 holds the total), and the key check is per adapter until S40b ties it to the key's fingerprint.
  - **From the same review:** an overdue key check now ends an activation.
- **Unchanged at runtime:** live trading stays DISABLED, gate I stays BLOCKED, and `LIVE_ADAPTERS` is empty.
- **New blocker B-11:** a fixed outgoing address for an IP-restricted key, to check with the owner's internet provider.
- **Next (S40b):**
  - the live adapter (production base through a separate constructor);
  - the key check read from the venue and `cosmic broker binance-live-check`;
  - the R09 live-quote path;
  - LIVE accounts with managed capital;
  - ASK mandates on a LIVE account with day-long proposals;
  - the contract version hashing the adapter code;
  - the activation and revoke forms on the go-live page.

## S40b — The real-money link itself, built and kept off (2026-10-30)

- **Why:** the second part of ADR-034: the adapter that would trade real money, the key check read from Binance, and real-money checks priced by the venue's own book.
- **Built:**
  - **The live link** (`BinanceSpotAdapter.live_link`): the same code as the test network on `https://api.binance.com/api`, which the ordinary constructor still refuses; named `binance_spot_live`, `is_live=True`.
  - **`binance_live.build`** (worker only): None unless locks 1 and 3 are open and both live key files are mounted. No deployment mounts them, and a test checks every compose file.
  - **The registry** serves a LIVE account only through the link, while `LIVE_ADAPTERS` registers it at the moment of the lookup.
  - **The contract version** hashes every file that shapes what is sent (`binance-spot-contract-1+<hash>`). An activation needs a PASSED test-network run of the code as it is. A release that changes it ends real money until the contract is run again.
  - **The key read from Binance:**
    - `key_restrictions` reads `/sapi/v1/account/apiRestrictions`, on the real host only;
    - the worker's `live.key_check` records it every 6 hours, and an unreadable key raises a WARNING;
    - `cosmic broker binance-live-check` does it by hand: read-only, recorded, and only while `COSMIC_LIVE_VENUES` names BINANCE.
  - **R09 for real money:**
    - the execution reads the venue's book through the link just before the pre-submission check, outside any transaction;
    - it is the check's bid and ask: LIVE within a 2-second round trip, at most 5 seconds old after the check's locks, and never stamped in the future;
    - just before sending, an entry whose price is now older than 5 seconds is not sent;
    - it is kept in the check's record and not stored as a quote (a change from the plan, ADR-034);
    - stored public quotes never count for real money (holdings keep their stored marks, as for every account).
  - **Docs:** ADR-034's three parts, the ADR-025 addendum, the LIVE label's definition, the config message, the go-live banner, and the owner's path in the runbook (§13.1).
- **Tests:**
  - `tests/trading/test_live_link.py`, 9 tests: the live link only through its constructor; the build only with locks 1 and 3 open and a usable key; the contract hash over each file; the key read on the real host only, with no order placed; the book, its round trip and unusable answers; R09 priced only by the book just read (5 s, 2 s, the future, UNAVAILABLE); the price age at sending; the registry; the worker's key check and its warning.
  - `test_a_release_that_changes_the_adapter_ends_real_money`, `test_a_failed_step_of_the_live_check_fails_the_record`.
  - `test_no_service_holds_a_real_money_key_or_names_a_live_venue`.
  - The lock tests now open lock 1 with a PASSED contract run of this code, and prove that a run of other code does not count.
- **Review (one reviewer):** nothing let the link be built or used, or a real order be sent, with a lock shut. Two medium and several small findings, all fixed with tests:
  - the contract counted only at activation, so a release that changed the adapter kept trading on code without a run: R20 now refuses at once and the sweep ends every activation;
  - the 5-second limit could never trip, because the age was measured before the check's locks and nothing measured the wait before sending: the age is now taken after the locks, and the price is checked again just before sending;
  - the manual check could record a pass while printing FAILED: a failed step now fails the record;
  - the hash covered only the adapter: it now covers the contract, the broker types and the number formatting too;
  - a NaN or infinite price, or a garbled answer, raised instead of refusing: refused now, and exits no longer read the book;
  - negative ages and round trips passed: refused now, and the round trip is timed by a monotonic clock;
  - docs that overstated (the book as the only price; every service), and an unreadable-key warning that never cleared.
  - **Left for S40c:** an end-to-end test of a real-money entry through `execute_intent`. It needs a LIVE proposal, which the S40c auto-trader creates.
- **Unchanged at runtime:** `LIVE_ADAPTERS` is empty, so the link is never built, the key check does nothing, and live trading stays DISABLED.
- **Owner step when the contract matters:** the test-network contract run of 2026-10-15 was for older code. Real money will need a new run of the deployed code (runbook §13.1, step 5). Nothing else changes for the test-network account.
- **Next (S40c):**
  - LIVE accounts with managed capital and their key's fingerprint;
  - the activation and revoke forms;
  - ASK mandates on a LIVE account, ended with the activation, with day-long proposals priced by the venue's book.

## S40c-1 — The real-money account and the owner's controls, kept off (2026-10-30)

- **Why:** the third part of ADR-034: the account real money would use, and the owner's own buttons to activate and end it.
- **Built:**
  - **Opening the account** (`live.open_live_account`, worker job `trading.open_live_account`):
    - it opens from Binance's balances through the live link, after a PASSED contract run of this code and a passing check, under 24 hours old, of the very key the worker holds;
    - it manages at most 1,000 USDT, chosen by the owner, and books the rest of the assets it trades as unmanaged; reconciliation compares only those and ignores trades from before the opening, as on the test network;
    - its alias starts with `real-`;
    - a refusal becomes an incident, and nothing is created.
  - **Migration 0017:**
    - `accounts.key_fingerprint`, required for a LIVE account and fixed for its life;
    - at most one active LIVE account;
    - a LIVE account stays LIVE;
    - the downgrade refuses while one exists.
  - **Lock 5 per account:** an activation counts only a check of the account's own key, and a failed check ends only the activations of the account whose key failed. The worker trades an account only with that key; a rotated key ends its activation at the next check.
  - **The go-live page controls:**
    - "Open the real-money account" (owner, fresh code), shown and accepted only once locks 1 and 3 are open;
    - "Activate real money" (owner, fresh code), refused with every reason unless each lock before it is open;
    - "End real money now" (owner or emergency-stop holder, no fresh code).
- **Tests:**
  - `tests/trading/test_live_account.py`, 6 tests:
    - the account opens only after every check before it, with all of the Binance account accounted for and its key fixed;
    - lock 5 counts only the account's own key, and only that key may trade it;
    - the worker opens it only through the live link;
    - the owner activates and ends real money on the page;
    - a viewer can do none of it.
  - The authz matrix covers the three new forms.
- **Review (one reviewer; eight findings, all fixed with tests):**
  - **The worst two:**
    - the worker could trade an account with a rotated key whose failed check then ended nothing: the registry now refuses any key but the account's, and the worker's check ends such an activation;
    - a real Binance account holding any other coin, or an earlier trade, could never reconcile, which would have raised a CRITICAL incident every 5 minutes and blocked every account (R15): LIVE now reconciles like SANDBOX, and a test with BNB proves it.
  - a lock-5 test that passed for the wrong reason;
  - migration tests that no longer reached 0016's refusal, and none for 0017;
  - an account could become LIVE by an update (AT-02 did): refused now, and the fingerprint must be 16 hex characters;
  - refused activations were not audited;
  - NaN amounts gave a server error;
  - the revoke form was shown to viewers, was looked up among the newest 500 only, and lock 5 ignored the account's key.
- **Unchanged at runtime:** `LIVE_ADAPTERS` is empty, so the page says the account can open only once locks 1 and 3 are open, and live trading stays DISABLED.
- **Next (S40c-2):** ASK mandates on a LIVE account, ended with the activation, with day-long proposals priced by the venue's book, and an end-to-end real-money trade test.

## S40c-2 — Real-money proposals that ask first, kept off (2026-10-30)

- **Why:** the last part of ADR-034. Real money starts with the owner approving each trade, and a daily gold signal lands at 03:00 in Addis Ababa.
- **Built:**
  - **The grant:** on a LIVE account the auto-trader only asks, on daily bars, within an active activation and its cap, and ends by the activation's expiry. The database refuses the same.
  - **Proposals last through the owner's day:** 18 hours for a real-money daily proposal (`mandates.LIVE_ASK_TTL`); simulated ones keep the policy's lifetime.
  - **Priced by the venue's book:**
    - the worker reads Binance's book for a LIVE account outside any transaction and times the decision after it;
    - the proposal's check uses only that book;
    - without the worker's registry a real-money mandate is skipped.
  - **Ending real money revokes its auto-trader** in the same transaction, audited and told; its waiting proposals end with it and their approvals are revoked.
  - **A late approval past the price band** (0.5 % around the proposal's book) is refused when sent, and the proposal ends: it is never left waiting for a re-approval no one can price. The page and the runbook say so.
  - **`/golive`:** "Let the auto-trader ask me" (owner, fresh code; daily gold, an allowlisted daily rule, money within the cap, care) and "Stop it asking".
- **Tests:**
  - `tests/trading/test_live_trade.py`, end to end on the emulator in real time:
    - the auto-trader asks, priced LIVE by the venue's book, with an 18-hour proposal;
    - the owner approves with a code;
    - the order goes out as real money (`is_simulated` false, the PRE_SUBMISSION price LIVE, within the cap);
    - ending the activation revokes the auto-trader and returns the mode to PAPER_TRADING;
    - stopping the auto-trader ends its waiting proposal;
    - a proposal approved after the price left its band ends, and nothing is sent.
  - The grant rules (no activation, AUTO, hourly, money above the cap, the clamped expiry) and the proposal lifetime.
  - The page form and its stop, and the authz matrix for both.
- **Review (one reviewer; no path to a real-money trade without the owner's approval; nine findings, all fixed):**
  - two tests would have failed from 21:06 UTC that same day (an activation from the frozen test clock checked against the database's real clock): the real-money account tests now run in real time;
  - a late approval left the proposal stuck: it now ends;
  - waiting proposals outlived their stopped auto-trader: they now end with it;
  - a grant racing a revoke: the grant now takes the authority lock;
  - real-money proposals said "demo": they now say real money;
  - the end-to-end test now proves the book is read again at sending;
  - bad form input gave a server error: refused with a message now;
  - ending real money revoked its auto-trader without an audit row or a notice: now through `mandates.end`;
  - the docs overstated what the database refuses and when expiry acts.
- **Unchanged at runtime:** `LIVE_ADAPTERS` is empty, so no LIVE account can open, and live trading stays DISABLED. The real-money link of ADR-034 is complete and kept off.
- **What real money needs from the owner** (runbook §13.1):
  - gates A–H;
  - a static address (B-11);
  - the Binance key;
  - the env file;
  - a new contract run;
  - the key check;
  - the reviewed commit registering the adapter;
  - then the account, the activation, the mode and the auto-trader, each with a code.

## S41 — Paper fills against Binance's real order book; gate G from evidence (2026-10-30)

- **Why:** gate G ("paper period with realistic fill comparison") could not move before real money: it was blocked for want of a live venue to compare against. Binance's order book is public.
- **Built (ADR-034 addendum):**
  - **The keyless read:** `BinanceConnector.fetch_depth` reads Binance's public order book (`GET /api/v3/depth`, 20 levels, weight 5). `parse_depth` refuses a crossed, unordered or malformed book.
  - **The comparison** (`trading/real_book.py`, migration 0018 `fill_book_checks`, append-only):
    - the worker's own job (`paper.book_check`, every 10 s, through the market-data connector) compares every new paper fill on a Binance-priced paper account with the book, read once per symbol outside any transaction;
    - it records what the same quantity would have cost there, through as many levels as it takes;
    - the book must be read after the fill and within a minute of it; a fill not compared in time stays uncompared and is counted as missed;
    - three runs in a row that cannot read the book raise a warning, resolved by the next good read;
    - a venue that does not answer never stops the paper venue.
  - **Gate G** counts it: 20 compared fills, none on a book too thin, at most one in five missed, and their median between −5 bps (the simulator no kinder than the real venue) and +25 bps, with its paper period (20 closed trades over 30 days) and a recorded PASSED. It is no longer BLOCKED without a live adapter; C, F and I still are.
  - **Shown:** on Risk policy (compared fills, typical, kindest, harshest, read delay, gate G state), in the rehearsal side-by-side, and in gate G's reason.
  - **Small fixes carried with it:**
    - the header banner names the mode when every lock is open but the mode is not live, instead of a bare dash;
    - the go-live controls have headings;
    - a failure reading a real-money book cannot stop the auto-trader's other accounts.
- **Tests:**
  - `tests/trading/test_real_book.py`:
    - the depth answer read exactly and refused when wrong;
    - a size priced through the levels;
    - the sign;
    - gate G's limits;
    - a real paper fill on Binance prices compared once, append-only, uncompared after a minute, and shown on Risk policy.
  - `test_the_banner_names_the_mode_when_every_lock_is_open_but_it_is_not_live`.
  - The command-center test now expects G NOT_MET, with C, F and I BLOCKED.
- **Review (one reviewer; no defect in the arithmetic or the choice of fills; eight findings, all fixed):**
  - tests that passed for the wrong reason: a second fill left uncompared now proves the minute and the missed count, and gate G's rule is a tested function;
  - the missed count was wrong both ways: now only fills past their minute, and an unreadable book raises a warning;
  - every page load read all checks: now counted in the database;
  - the timestamp check allowed a read before the fill and any delay: now after it and within a minute, checked before the insert too;
  - the hook sat in the paper tick with its own client: now its own job on the shared connector, inserting in one fixed order;
  - the page showed "realistic" under a gate G heading while G was not met, and ignored thin and missed fills: both now count, and the column says it is part of G;
  - the docs and wording.
- **Owner step:** none. It runs by itself on the rehearsal's fills once deployed; record gate G when Risk policy says the fill comparison holds and the paper period holds.

## S42 — The gap guard (2026-10-30)

- **Why:** a stop-limit sells only at its limit or better. If the price gaps below that limit, the stop cannot fill, and the loss is no longer capped by it, yet the stop still counted as protection and nobody was told. For real money this is the case that matters.
- **Built (ADR-036):**
  - **Each execution cycle** the protection manager checks every open stop against a fresh stored quote. When the bid is below a stop's limit:
    - the protection is marked DEGRADED;
    - an incident tells the owner once, CRITICAL for real money and WARNING otherwise, in plain words;
    - an exit is proposed for the owner to approve: cancel the stop, then sell immediately or not at all, 0.1 % under the bid.
  - **The stop is never widened** by the system (V6 §1822).
  - **Standing down:**
    - a position that closes (its stop filled when the price came back, or the exit sold it) resolves the alert and ends the exit nobody needs;
    - if the price comes back while the stop is open, the protection is ACTIVE again;
    - a later gap is told again.
  - **Venues whose stop sells at market** (HFM's MT5 stop-loss, `AdapterCapabilities.stop_fills_at_market`) are left alone.
- **Tests:**
  - `tests/trading/test_gap_guard.py`:
    - told once, with an exit that sells when approved;
    - the stop fills when the price comes back, and the alert and the exit end;
    - a market-stop venue is left alone.
  - In `tests/trading/test_live_trade.py`: on a real-money position the alert is CRITICAL and the exit waits for the owner's code.
  - From the review: an exit already waiting is reused; cancelling a gapped stop is not the price coming back; a rejected exit is proposed again only after an hour.
- **Review (one reviewer; seven findings, all fixed):**
  - the guard could propose a second exit (after a recovery and a new dip, for two entries at once, or beside the owner's own): it now reuses any exit waiting for the position;
  - the stand-down could end the owner's own exits: it ends only the guard's, and only once nothing they would sell is held, audited;
  - a stop being cancelled was taken for the price coming back: it is not;
  - after the first exit ended unsold, no other was proposed while the gap lasted: now at most once an hour;
  - the guard's exit said "owner-requested": it now says the gap guard proposed it;
  - an error in the guard skipped the position's other protection: now caught apart;
  - the bid in the alert had no label: it now carries its label, source and age.

## S43 — The road to real money (2026-11-01)

- **Why:** seven locks, nine gates and a paper period stand between the rehearsals and real money. The owner should see in one place how far each has come, what is left and what to do next, without reading every gate.
- **Built (`reporting/road.py`):**
  - **A card at the top of `/golive`, and Telegram `/golive`** (the right to read accounts):
    - the gates passed and still to pass, and the locks open;
    - the closed simulated trades and the fills compared with Binance's real book, each against its target of 20, with its recent pace;
    - when gate G's evidence could hold at that pace: both counts, the 30 days since the first closed trade, and a fill comparison with nothing else wrong.
  - **Honest estimates:** the pace is the last 90 days, or the series' own life if it is younger (a week at least). No pace gives no date, and so does any fill-comparison problem other than its count (a thin book, missed fills, a typical fill outside the band). Dates are rounded up to the whole day, in UTC, and called estimates.
  - **The owner's next steps,** in order: let the rehearsals run, or wait out the 30 days; what the fill comparison still needs; record the evidence for the gates that pass on it (G once its evidence holds); then each lock still locked with who opens it, and the static address (B-11) only while the key lock is locked.
  - The paper period is read by one helper (`golive.paper_period`) for both gate G and the card, so they cannot disagree. Gate G now counts its 30 days from the first closed **simulated** trade; before, any closed trade started them.
- **Tests (`tests/trading/test_road.py`):** the estimate and the pace window; the date rounding; a fill-comparison problem gives no date and says why; the steps from waiting to recording G; the steps from the locks; the page and Telegram, and Telegram refuses a viewer.
- **Review (one reviewer; seven findings, all fixed):**
  - the date ignored the fill comparison's other shortfalls: now no date, and the reasons are steps;
  - a young series was paced over 90 days, so far too slowly: now over its own life, a week at least;
  - the steps dropped the 30-day wait and never said to record G: both are steps now;
  - the steps assumed the order of the locks: they now come from the locks still locked and who opens each;
  - B-11 was shown even once the key lock is open: now only while it is locked;
  - the page read the gates and locks twice: the card reuses the page's;
  - the wording: "holds now" once met, dates rounded up and in UTC, "none" when nothing is left.
- **Owner step:** none.

## S44 — A real-money signal lost only to the price is asked again (2026-11-01)

- **Why:** a real-money proposal goes out only while the price is within 0.5 % of the one the owner approved. On a fast day it was refused and the day's signal was lost, and a daily rule signals about twice a month. A proposal also outlived the next daily decision when made late in the day.
- **Built (ADR-034 addendum, `research/library/auto.py`):**
  - **Asked again only when the price was the reason:** every check that refused the send failed on the price (R09's age or R10's band, marked on the check's result), or the price aged past 5 s before sending.
  - **Bounded:**
    - at most twice for a bar, counting attempts that found no trade;
    - at most once in each clock hour;
    - never after the owner rejected one, nor after one expired unanswered;
    - real money only.
  - **Each new proposal is priced afresh** on the venue's book and needs the owner's code.
  - **A proposal never outlives the bar:** 18 hours, or until the next daily decision if sooner. None is made with less than an hour left.
  - **One decision at a time per mandate and market** (an advisory lock); a non-positive proposal lifetime is refused.
- **Tests (`tests/trading/test_live_trade.py`):**
  - asked again twice at each new price, never twice within the hour, never a fourth time, never past the next decision;
  - stopped by the owner's rejection;
  - none in the last hour (and, without that rule, one lasting only 50 minutes);
  - which check results count as "the price moved".
  - The real-money tests run on real time, or from 01:00 UTC the next day when run late in the evening.
  - Not tested on its own: a simulated account. Its refused sends end REQUIRES_REAPPROVAL, not BLOCKED, and the code asks again for real money only.
- **Review (one reviewer; five findings, all fixed):**
  - a proposal could be made already expired, or with seconds to live, around midnight: none is made with less than an hour left, and a non-positive lifetime is refused;
  - a halt, a wide spread, an unreadable quote or a clock that moved counted as "the price moved": now only the checks' own price marks count;
  - the reason text was parsed: the checks' results are read instead;
  - the cap counted proposals, not attempts: attempts that found no trade count too;
  - two overlapping runs could both ask: a lock per mandate and market.
- **Owner step:** none.

## S45 — Told when a rehearsal parts from its replay (2026-11-01)

- **Why:** the rehearsal page shows each rehearsal against its own replay (S39), but nobody was told when they part. Gate G's evidence assumes the system does what its simulation says; a parting is a skipped signal, a limit or a fault to explain while the money is still simulated.
- **Built (ADR-035 addendum, `reporting/replay_watch.py`):**
  - **A worker job, `rehearsal.replay_watch`, every 6 hours,** compares each started rehearsal with its replay exactly as the page does. One rehearsal that cannot be compared never hides the other.
  - **Told once per run:** the first parting opens one WARNING alert naming the days (a day the replay traded and it did not, one it traded and the replay did not, or a trade that closed another way), the account's environment, what is known and what to look at. Each later parting day is told once more, as a notice.
  - **Never twice for a day:** the alert stays until the owner acknowledges it or the run ends or is renewed, so a borderline day that comes and goes in the replay is not told again.
  - **The road to real money** shows an alert not yet acknowledged as a step, and gives no date for gate G's evidence while it stands. Its lock steps now read "Lock 6: … Who opens it: …", and lock 4 (the gates) is left to the steps before it.
  - It changes nothing: no trade, limit or gate is touched.
- **Fixed on the rehearsal page too:**
  - an exit made by the rule was named "exit" live and "rule exit" in the replay, so every rule exit showed as a difference;
  - on HFM Cent, a stop hit at Sunday evening's reopening counts for Monday, where the replay makes it.
- **Tests (`tests/trading/test_replay_watch.py`, `tests/trading/test_road.py`):**
  - told once; not again six hours later; not again for a day that comes and goes; a later day told once; kept while the replay cannot run; ended on renewal and when the run ends;
  - the worker's job on two started rehearsals, one of which cannot be compared; the road's step; acknowledged, it leaves the road and is not told again;
  - a rule exit is the same exit on both sides; closes compared by session on a venue closed at weekends;
  - a parting holds back gate G's estimate; the reworded lock steps.
- **Review (one reviewer; six findings, all fixed):**
  - every rule exit would have been told as a parting (the two sides named it differently);
  - on HFM Cent, a stop hit at Sunday's reopening differed from the replay's Monday by date alone;
  - a day that came and went in the replay would have opened, ended and told again;
  - an alert of a run that ended stayed for ever: it ends with the run, and the road shows only alerts not yet acknowledged;
  - one rehearsal that could not be compared stopped the job for both;
  - the road could ask to find why and say gate G's evidence holds at once.
- **Owner step:** none.

## S46 — Both rehearsals ready in one step (2026-11-01)

- **Why:** before the rehearsals can start, the risk policy needs each venue's fee and HFM Cent's market in its lists, and the page advised three limits at $100. The owner had to type all of it under Risk policy.
- **Built (ADR-035 addendum):**
  - **On Start with $100 → 5. Before they start,** one form lists what the policy lacks for both rehearsals (the fees and the list entries) and the advised limits as checkboxes, unticked. Each item says it applies to every account, a real-money one included.
  - **One risk-policy change with the owner's code,** through the usual workflow, with the list as its reason. The Binance fee is entered (10, or 7.5 with BNB) and checked; the advised limits apply only when ticked, at the values the page's notes give.
  - **Worked out from the policy the page showed:** a change made meanwhile (a second tab, a double click) is refused, also under the policy's lock (`change_policy(expected_version=)`).
  - A rehearsal whose market cannot be traded here is left out and named, never blocking the other.
- **Tests (`tests/trading/test_rehearsal_ready.py`):** what is lacking and advised, and the same values as the notes; only ticked advice applies, unlisted keys are ignored, a set fee is left alone; the portal flow with the fee required, the old page refused, the advice-only form after, nothing left to change, a stale code refused; wrong fees change nothing; an analyst sees no form; a rehearsal that cannot trade here never blocks the other; a change from an older version refused under the lock.
- **Review (one reviewer; six findings, all fixed):**
  - the form was not tied to the policy it showed, and the Binance fee defaulted when absent: it carries the version and the fee is required while needed;
  - the policy was read, then locked later: the version is checked again under the lock;
  - HFM Cent, when its market cannot trade here, blocked Binance's change: it is left out and named;
  - the fee did not say it applies to real money too, nor that the amount is the one entered;
  - the form kept its "get ready" title once only advice was left;
  - the fee accepted -0, 1e-30 and 1_0: it must read like 10 or 7.5.
- **Owner step:** after the deploy, on Start with $100, apply "Get them ready in one step" with your code, then start each rehearsal.

## S47 — How far to trust the history (2026-11-02)

- **Why:** the daily rules were chosen on the same gold history their results come from, a long rise. Before the owner trusts one with real money, the page should say how much of that result is the rule and how much is hindsight.
- **Built (ADR-035 addendum, `reporting/edge.py`):** under Start with $100 → 2. What history says, "How far to trust it":
  - **Nearby settings:** each rule replayed with its numbers a little shorter and longer: how many made money, and their range.
  - **Switching, and restarting:** on each 1 January, the rule that had made the most so far as it stood that day, started afresh, against each rule kept running and each rule restarted every 1 January.
  - **Since the rules were chosen (24 Oct 2026):** each rule's forward record (closed trades, result, an open trade marked), and how often its history did as badly over as many trades, each counted against its own risk.
  - **One bench for the page:** `autotrader.Bench` reads the prices, costs and policy once, works each rule's signals out once, and runs any rule or setting on them; `expectation` is now a bench and one run. The views run off the event loop and are kept for the day.
- **Research (real Binance PAXG, HISTORICAL SIMULATION):** every nearby setting made money; switching each year made −3.18, below all four rules kept running (+16.04 to +59.60); restarted every 1 January, the long-trend rules made −1.96 and −1.78 instead of +59.60 and +54.79. A stop that follows the price up cut the rules' results sharply, so it was not built.
- **Tests (`tests/trading/test_edge.py`):** the nearby settings; switching picks as each rule stood on 1 January, never with a trade that closed later (a table-driven bench), restarting shown apart, nothing picked without a year of results; how usual a record is (seeded), in risk units with half-size history trades; the forward record of closed and open trades; one bench gives the same replay as before (pinned on a seeded series), the views kept for the day, each 1 January value equal to the replay ending that day; the page with and without prices.
- **Review (one reviewer; ten findings, all fixed):**
  - the switching pick saw the future (trades closing later in the year, an open trade valued today), so its first figures and their lesson were wrong: rebuilt as each rule stood on 1 January, with the cost of a restart measured beside it, and the withdrawn figures named in the ADR;
  - the lesson claimed a cause it did not measure, and only one way: the page now shows the rank and the restarted results, and says the sample is small either way;
  - the history mixed full and half-size trades in dollars: it is now in units of each trade's risk;
  - the page ran 31 more replays on every visit: the signals are worked out once, the page's own replays are reused, and the views are kept for the day;
  - the wording for a rule with nothing to vary, the year's "best" with nothing traded, the forward record's real start when the stored prices begin late, and a stop argument ignored without a flag; and tests that compared new code with new code.
- **Owner step:** none. On Start with $100, read "How far to trust it" before choosing the rule.

## S48 — Told when a rule in use does worse than its history (2026-11-02)

- **Why:** a rule that has stopped working shows first as a forward record its own history rarely produced. S47 shows the record on the page; nothing told the owner.
- **Built (ADR-035 addendum, `reporting/rule_watch.py`):**
  - **A daily worker job, `rehearsal.rule_watch`,** sets the forward record of every daily rule an active auto-trader runs on gold (and every rule still flagged) against its history (S47, in risk units, kept for the day).
  - **One WARNING alert per rule** when the record is rarer than 1 run in 20: the numbers, how rare, the accounts running it. Still watched below 1 in 10 with the latest numbers; ended once usual again, used or not. Persisted as decimals.
  - **Real money named:** a real-money auto-trader running a flagged rule is named in the alert, told once on its own, and reminded that each of its trades still waits for the owner's code.
  - **The road to real money** shows an unacknowledged alert as a step, worded by its band; **Telegram `/rehearsal`** shows each rule in use since it was chosen, usual or not, and still answers when the records cannot be worked out.
  - Nothing changes by itself: each auto-trader keeps its limits and its floor.
- **Tests (`tests/trading/test_rule_watch.py`):** told once; still watched at exactly 1 in 20 with its numbers refreshed; ended at exactly 1 in 10; told again on a new bad patch, never rounded up to 5 %; kept while nobody runs the rule, ended when usual; an acknowledged alert not sent again; a real-money account named and told once; the worker's job on the gold rules in use (an hourly bitcoin auto-trader left out), nothing judged without prices, the road's step, Telegram's lines and its answer when a replay fails; the records on stored gold equal the page's own.
- **Review (one reviewer; seven findings, all fixed):**
  - the alert said "none to money while it is simulated" even when a real-money auto-trader ran the rule, and a real-money account starting on a flagged rule was never told: it is named, worded for real money and told once;
  - an alert ended when a rehearsal stopped using the rule, just when the rule might be picked for real money: it now ends only when the record is usual again;
  - Telegram `/rehearsal` replayed on every command, held a connection while it did, and could fail without an answer: the records are kept for the day, the replays run after the connection, and it always answers;
  - one failing rule stopped every other's check: each rule is judged on its own;
  - a mandate on another market was judged on gold: only gold mandates are;
  - the wording: a stale band while still watched, "this badly" for a strong record, "no closed trade" with no history, 4.99 % shown as 5.0 %, and the statistics' limits now stated;
  - tests that never ran the real replay path.
- **Owner step:** none. If the alert comes, read "How far to trust it" and decide at the next renewal.

## S49 — A rehearsal that renews itself (2026-11-02)

- **Why:** a rehearsal's run ended after 90 days and decided nothing until the owner renewed it with a code, once it held no trade; a trade still open meanwhile kept only its stop, its rule's exit not taken. S47 measured what a fresh start costs these rules (restarted every year, the 200-day average made −1.96 instead of +59.60).
- **Built (ADR-035 addendum, migration 0019):**
  - **"Renew it by itself"** on Start with $100: chosen with the code when a run starts, stored with the run's immutable terms (`auto_renew`).
  - **The renewal:** at the end of a run, the auto-trader's housekeeping renews it on the same rule, from the money it holds then, 90 days, audited and told to the owner (`rehearsal.renew_due`, `mandates.renew`, sharing the grant's storing, recording and telling).
  - **A trade still open is taken over** by the new run (the rule keeps managing its exit), its worst case at its stop kept apart so the floor of $80 holds; the owner's own renewal no longer waits until the rehearsal holds no trade either.
  - **Never** after a run that stopped itself or was ended by the owner, never after "Stop renewing" (append-only, no fresh code; it reaches a run renewed a moment before), not while new paper trades are paused, never on real money. It checks again the fee, the policy's markets, the rule, the market and the owner's right to approve trades.
  - **Told when it needs the owner** (at its floor, the fee removed, an error), once; the page says why an ended run has not renewed itself yet. Each rehearsal renews in its own savepoint; a renewal and a stop of the same run lock its row.
  - **The database checks every renewal** (`trading_mandates_guard`): PAPER only, the account's latest run, expired with renewal chosen and not stopped, the same terms and care, never a lower floor, no longer, at most once. The downgrade refuses while any is used and restores 0016's guard.
  - The reminders say what happens to a trade still open at the end, with or without renewal.
- **Tests:** `tests/trading/test_rehearsal_renewal.py` (renewed once on the same rule and floor, audited and told, and again at the next end; a trade still open taken over with its worst case kept apart; at its floor not renewed and told once, the page saying why; an entry on its way and paused trading waiting quietly; one rehearsal's failure not undoing the other's; never after a stop for good, a revoke, or a stop of renewal, which needs no fresh code and reaches a run just renewed; not unless chosen; the database refusing another rule, timeframe, markets, mode, care, trade counts, no money, a lower floor, a loss per trade above the care level, a looser daily stop, a longer run, a renewal that does not renew, a second renewal, a renewal after a stop, and an older run; only a rehearsal renews itself; the page; the reminder); `tests/trading/test_rehearsal.py` (the owner's renewal takes the open trade over); `tests/integration/test_migrations.py` (PAPER only, the downgrade refused); the authorization matrix.
- **Review (one reviewer; eight findings, all fixed):**
  - a "stop renewing" and a renewal of the same run could both pass: the run's row is locked by both, and a stop after a renewal reaches the new run;
  - one rehearsal's failure undid the other's renewal, with only a log line: each renews in its own savepoint, and the owner is told when a renewal needs them;
  - a trade still open at the end kept only its stop until it closed, while the wording said "nothing to do": the new run takes it over, its worst case kept apart, and the wording says what happens;
  - a run at its floor waited for ever without a word: it is told once, and the page says why;
  - the renewal skipped checks a start makes (the fee, the policy's markets, the rule, the market, the owner's rights): made again;
  - "stop renewing" asked for a fresh code, unlike stopping: no longer;
  - the pause check read only the emergency stop: any mode that pauses new paper trades now waits, under the authority's lock;
  - the database could check more: the account's latest run, the loss per trade within the care level, the daily stop.
- **Owner step:** when starting each rehearsal, tick "Renew it by itself" if you want it to keep running.

## S50 — Told when an ended run's rule says sell (2026-11-02)

- **Why:** when a run ended at its expiry without a renewal, a trade its rule still held kept only its protective stop, and the rule's own exit was never taken: the auto-trader ran only active mandates, and the database refuses a mandate approval without a running mandate.
- **Built (ADR-030 addendum 7):**
  - The auto-trader's run also looks at each run that ended at its expiry on simulated money whose rule still holds a trade nothing takes over (`mandates.ended_runs`: no later run of the same rule on the same market, not a run that renews itself).
  - **When the rule says sell, the owner is told once**, with the rule, what it holds and where to close it (Portfolio, with a code). Nothing is sold or bought by itself; the database guard is unchanged. Once told, the run's bars are not read again.
  - It never opens anything, and leaves alone a run the owner ended, one that stopped itself, and real money.
  - The reminder for a run that does not renew itself says so.
- **Tests (`tests/trading/test_ended_run_exit.py`):** a daily breakout bought, the run ended, the rule's exit told once (not again the next day) and nothing sold; an ended run never buys, even when its rule signals a new breakout while it holds; nothing told while the rule holds; a later run of the same rule takes the trade over, one of another rule does not; runs that stopped themselves, were revoked, or renew themselves are left alone, and a renewal stopped by the owner is watched.
- **Review (one reviewer; the first version, which proposed the exit for approval, was replaced):** the proposal expired an hour after a daily signal, before the owner could answer, and could not come back until the next night; it repeated every five minutes when it could not be made; it was claimed after proposing (two runs could propose twice); it offered to sell holdings that were not the rule's; a later run of another rule hid the trade; it forgot the owner's "no"; it said "without a renewal" while a renewal only waited. Telling the owner once removes all of these; the later-run and renewal cases are fixed in `ended_runs`.
- **Owner step:** none. If a run ends without a renewal while it holds a trade, you may be told its rule says sell; close it on Portfolio if you agree.

## S51 — How long you have to approve a real-money signal, and a gap in asking again (2026-11-02)

- **Why:** a real-money daily proposal is bought only while the price is still where its approved limit can buy, and the owner approves after waking; nothing said how often that holds by then.
- **A gap found and fixed (ADR-034 addendum):** an entry's band reached the ask + 0.5 % while its limit is the ask + 0.1 %. A rise between the two let the order go out, rest unfilled and be cancelled after 15 minutes: an execution failure, so the signal was not asked again (S44) and was lost without a word. The band's top is now the limit itself: such a price is refused before sending and the signal asked again at the new price.
- **Built (`reporting/approval_window.py`):** from the stored hourly bars of Binance gold, the share of days the price was still between 0.5 % below the proposal and its limit 1, 3, 6, 12 and 18 hours after the 00:00 UTC open, over all days and after a busy day; rounded down from the counts; on the go-live page's road card (a table) and in Telegram `/golive`, labelled HISTORICAL; kept until a new bar comes; never stopping the road or spoiling its connection.
- **Measured (HISTORICAL, 399 days to 2 Nov 2026):** 66 % after 1 hour, 51 % after 3, 47 % after 6, 38 % after 12, 28 % after 18; after a busy day 55, 37, 40, 28 and 18 %.
- **Tests:** `tests/trading/test_approval_window.py` (bought only between the band and the limit, not on a rise above the limit; too few days says nothing; a day with a missing hour left out; rounding down from the counts; busy days apart; the road, the page's table and Telegram's line; a failing measure leaves the road and its connection working); `tests/trading/test_live_trade.py` (a rise the bound limit cannot buy at is refused for the price and asked again).
- **Review (one reviewer; nine findings, all fixed):** the measure counted orders sent, not trades bought (the limit is the ask + 0.1 %, the band reached + 0.5 %), which uncovered the gap above; the page and the ADR overstated ("asked again", "keeps most signals") and gave a wrong reason against a wider band; an error in the measure could spoil the page's connection; rounding through floats lost a point; the band printed from a float; the figures mixed quiet and busy days; it read 9,600 bars on every view; Telegram's line lacked its day count and "not a promise"; and tests that could not catch an asymmetric band.
- **Owner step:** none. When real money comes, approve soon after the signal; otherwise expect to be asked again.

## S52 — Is the gold auto-trader ready? The home page says so (2026-11-02)

- **Why:** the owner asked for a clear dashboard, and to know whether it is ready for the simulated auto-trader. Readiness was spread across Start with $100, Operations, Sources and Risk policy.
- **Built (`reporting/ready.py`, the home page's first panel):**
  - **Who sees it:** the owner, meaning whoever may approve trades and open accounts, as on Start with $100's start form.
  - **A status:** RUNNING, READY TO START, NEEDS YOU, PROBLEM or ENDED.
  - **A checklist,** read from the places that decide:
    - the worker's own heartbeat (the Telegram bot beats too);
    - whether the mode lets simulated money trade;
    - an open critical incident (R15);
    - the risk policy, each venue's fee and market, and whether each market is set up and tradable.
  - **Each side's prices,** judged as the auto-trader judges its daily bars: the newest one fresh, and the 400 days it needs. Then its live price, with a short grace for a late poll. For HFM, also the bridge's report.
  - **Each run, sorted as Start with $100 sorts them:**
    - not started;
    - running, with its money, rule, end date and renewal;
    - running but refused by the account-level risk checks (R02, R03, R08, shared with the engine);
    - its last trade before it stops for good;
    - ended and renewing itself (or why not yet);
    - ended, so you may renew it;
    - stopped for good at its floor.
  - **The one next step,** with a button to the page where it is done, and where things are.
  - It changes nothing. If it fails, the home page still works and says so in one line; the error is logged.
- **HFM's hours:**
  - Shown as waiting, not as problems, while the bridge reports and is connected:
    - the daily break from 17:00 in New York;
    - the first hour after the Sunday reopening;
    - a quiet market of up to ten minutes.
  - Shown as closed, with the bridge still reporting: the weekend.
  - Problems:
    - a bridge that does not report (also at the weekend);
    - its terminal cut off from HFM;
    - prices that reach the bridge but are not stored;
    - a longer weekday silence ("a market holiday, or a frozen terminal").
- **Fixed on the way:** the home page's System health counted the Telegram bot's heartbeat as the worker's. It now reads the worker's own.
- **Tests:** `tests/trading/test_ready.py`:
  - from nothing set, to ready to start, to running, with real bars, quotes and heartbeats;
  - a new account waiting for its first reconciliation is not refused;
  - the worker (the bot's heartbeat not counted), the emergency stop and the mode come first;
  - a run refused by R08, and every run by an open critical incident;
  - stopped, revoked, renewing and unrenewable runs, and all ended;
  - HFM's daily break in summer and winter time, the Friday close, the weekend with and without the bridge, and the Sunday reopening;
  - a quiet market, prices not stored, a silent bridge, a terminal cut off, a price that never came;
  - Binance's late poll, too little history, a stale daily bar;
  - the home page for the owner and not for an analyst or a viewer, and a failing panel that leaves the page working.
- **Review (one reviewer; 16 findings, all fixed or answered):**
  - **Truthfulness:**
    - the bot's heartbeat passed for the worker's;
    - a run the risk policy refused showed as running;
    - an ended or stopped run read "not started yet", with a Start step the system refuses;
    - any HFM pause was called the daily break;
    - a weekday holiday read as a bare problem;
    - a dead bridge was hidden at the weekend;
    - a late Binance poll turned the pill red;
    - too little history and a market not tradable were not checked.
  - **Wording:** the analyst saw the owner's steps; the emergency stop said "resume with your code" instead of its recovery checklist; the next-decision date could be wrong, so it is no longer shown; "stops for good at 80" became "before one more full loss could take it below 80".
  - **Code:** the panel's failure was silent; a bridge was picked by its newest report rather than by name.
- **Owner step:** none to build it. On the home page, follow its one next step:
  1. "Get them ready";
  2. "Start them" (tick "Renew it by itself").

## S53 — The audit before the rehearsals start (2026-11-03)

- **Why:** before starting the two simulated rehearsals, the owner asked for an evidence-based technical and trading-safety audit of the whole system, with every critical and high finding fixed first. The full checklist is in `docs/reports/2026-11-03-pre-rehearsal-audit.md`.
- **How:** 134 probe tests (counting each parametrised case) were run against the code as released (3b1718e), 128 of them written by three independent reviewers. Each probe exercises behaviour with real paper fills, crashes injected at each step, broker faults, stale and missing data, and forged database rows. Production was checked through the release's own checks, container status and logs, and a restore drill of today's backup. Its database was not read.
- **Fixed (high):**
  - **The Binance gold cross-check compared Binance with a copy of itself.** For PAXG/USDT the only second price R10 could find was the Binance test network's book, which copies Binance's prices (0.0 bps apart on 2026-11-03). So the check could never catch a bad Binance price.
    - Now independent markets come first: HFM's gold, and PAXG/USD where Coinbase and Bitstamp are still polled (this server retired them, ADR-027).
    - The test network's copy is used only when no independent market is fresh: HFM's weekend and daily break, or a silent bridge. That is the same as before.
    - An order on the test network itself is still compared with the real market.
    - Code: `market/data.py`, `sources/registry.py` (`REFERENCE_PAIRS`), `trading/context_builder.py`. ADR-028 addendum.
    - The first version of this fix dropped the test network altogether. The commit's review found that, with Coinbase and Bitstamp retired, the Binance rehearsal would then never have entered. It was corrected before release.
  - **Authenticator codes typed into forms were not rate-limited.** POST /mfa allowed 10 codes in 5 minutes, but a code sent with a privileged form, the approval form or a Telegram approval was checked without a limit.
    - All of them are now limited the same way.
    - A signed-in session has one budget, shared by POST /mfa and the forms. A session that has not passed MFA (all it takes is the password) has another, so it cannot use up the owner's approvals.
    - The Telegram bot keeps its own budget in its own process.
  - **The worker could stall, and run a job twice.**
    - It claimed a job before a slot was free. With four slow jobs running, its main loop waited: no heartbeat, no scheduling. The watchdog then restarted it.
    - A job's 5-minute lease was never renewed, so a job running longer was handed out again while still running.
    - Now a job is claimed only when it can start at once, and background jobs take at most two of the four slots, so the short jobs (prices, the auto-trader, trading) keep the other two.
    - A running job's lease is renewed every minute, and a handler still running after an hour is stopped and failed.
    - With every slot busy and no job finished for ten minutes, the loop stops feeding the watchdog, which restarts the worker.
    - The database's once-only keys had already made a second run harmless for trading (shown by the crash and concurrency probes).
- **Fixed (medium and low):**
  - A closed trade that lost more than its plan at the stop now says so in the owner's notice, with the amount. The plan leaves out HFM's overnight swap and a price that jumps past the stop. Before, only the result was shown.
  - An auto-trader exit's notice read "Loss at the stop at most None".
- **Verified, unchanged (selection):**
  - **The floor, with real paper fills:**
    - 13 losing trades took the Binance rehearsal from 100 to 81.44, and it stopped for good there. Each loss was 0.99 of its plan, fees and slippage included, and half size came after the 10 drop.
    - After a renewal from 94.11, the new run's total stop was 14.11, so the floor stayed at 80. That run stopped for good at 81.29, on the same single account, with every step audited.
    - The paper venue's books and the ledger agreed to the last digit.
  - **Crashes and duplicates:** a crash at each step of a trade never sent a second order or sold twice. Four concurrent runs on one bar made one entry.
  - **Isolation:** every attempt to reach real money was refused, with each lock refusing on its own. The Binance adapter accepts only the test network, and the HFM adapter only demo terminals.
  - **Data:** stale, missing and invalid data never trades.
- **Left for the owner's decision** (each changes trading behaviour; see the report):
  1. a gap through a stop-limit leaves the trade open until the owner approves the exit or the rule sells;
  2. HFM's swap is not in the plan, so a long-held last trade can end a little below 80;
  3. a daily entry refused for a passing data reason (a reconciliation too old, the cross-check unavailable) loses that day's signal;
  4. the risk policy's defaults freeze a $100 rehearsal after four losses or a 10 drop, unless the advised limits are ticked in "Get them ready".

  Before any real money: the cross-check does not yet require the checked venue's own price among the prices it compares. For simulated accounts R09 refuses a stale own quote; for a live account, the venue's live price would have to be compared.

  Smaller hardening items were reported to the owner directly.
- **Tests:**
  - `tests/trading/test_rehearsal_floor.py` (the walk to the floor, renewal, a gap, HFM's swap, the policy's defaults, the cross-check);
  - `tests/trading/test_cross_check.py`;
  - `tests/integration/test_queue.py` (busy slots, a long job's lease, a hung job, a stuck worker);
  - `tests/security/test_web_auth.py` and `tests/trading/test_telegram.py` (the code limit);
  - `tests/unit/test_display_format.py` (the notices).
- **Production (2026-11-03):**
  - release 3b1718e; 26/26 server checks; live trading DISABLED;
  - no warnings or errors in the logs since the release;
  - restore drill of today's backup: PASS, 10/10, with a tampered copy and a wrong key refused.
  - Not repeated: a VM reboot (last 2026-10-20); it needs the owner.

## S54 — The owner's three choices after the audit (2026-11-03)

- **Why:** the audit left three questions that change how trades are made. The owner chose the recommended answer to each (AskUserQuestion, 2026-11-03). ADR-035 addendum.
- **Built:**
  - **HFM Cent stops at market, as HFM's MT5 does.**
    - It is sized to the stop and filled at the bid less slippage once hit, also in a gap.
    - The gap guard stands down for it, and the replay and the pages use market stops for it.
    - Binance keeps its stop-limit.
  - **The swap is kept aside** (`trading/swap.py`):
    - The stop for good, the entry check, a renewal and the home panel count the open positions' swap so far.
    - They also count what one more full-size trade would pay over 90 nights: about 0.90 on the HFM rehearsal, nothing on Binance.
  - **A daily entry refused only for missing data is tried again each hour that day:**
    - "Missing data" means every refusing check said UNKNOWN.
    - The owner is told once; a real refusal is not retried; a bar is never bought twice.
- **Found on the way, unchanged:** at half size the smallest HFM Cent trade (0.01 oz) can risk more than the 1.00 allowed, so that rehearsal may wait after a 10 drop (told as a skip). It is in the user guide.
- **Review (one reviewer; 2 medium, 4 low and 1 earlier defect, corrected before release):**
  - the retry is for simulated money only: a real-money signal is never re-asked;
  - the swap reserve applies to the $100 rehearsals only, not the HFM demo auto-trader;
  - a retry needs every refusing reason to be a check that said UNKNOWN, not a lot or price-step problem;
  - a renewal needs room for a full loss and the swap it keeps aside;
  - a renewal that takes a trade over keeps that trade's worst case out of the new run's money, so the floor stays exactly 80. Before, the database refused the next renewal after it (from S49).
  - the home panel no longer fails on an invalid risk policy.
  - Known, small, left as is: the replays do not model the reserve; a check that errs is retried hourly; and the panel counts a taken-over trade's swap twice while that trade is open (ADR-035 addendum).
- **Tests** (`tests/trading/test_rehearsal_floor.py`):
  - a gapped HFM Cent stop sells at market, with no gap guard left waiting;
  - Binance keeps its stop-limit;
  - HFM Cent walks down to its stop for good with the swap kept aside, and ends at or above 80, equal in both records;
  - a missed morning is tried again within the day, once an hour, bought once and told once;
  - a real refusal is not tried again;
  - only a rehearsal keeps swap aside.
- **Other tests:**
  - a real-money signal refused for missing data is not asked again (`tests/trading/test_live_trade.py`);
  - a second renewal after one that took a trade over (`tests/trading/test_rehearsal_renewal.py`);
  - an invalid risk policy with a rehearsal running (`tests/trading/test_ready.py`).

## S55 — HFM gold first: the home page answers five questions (2026-11-03)

- **Why:** the owner made HFM gold (XAUUSD) on a real HFM demo the priority (2026-11-03). They chose a Cent demo with $100, SELL as closing a buy, the rule's exit as take profit, and evidence from the server.
- **Found first, from the server's database (read-only, 2026-11-03 14:50 UTC):**
  - **Bridge:** it reports every second; MT5 is connected; the account is DEMO, USD, balance and equity 100,000.00, leverage 1:1000; nothing is open.
  - **Prices:** HFM's XAUUSD quotes arrive about 5,300 a day; the account is reconciled with HFM every 5 minutes (PASSED).
  - **No HFM demo order, ever:** the auto-trader was granted from $100. On this standard account the smallest gold trade is 1 oz (about 3,907), so every signal was skipped as more than its money. A Cent account trades 0.01 oz.
  - **The paper rehearsals:** both running since 2026-11-02, with the risk policy's defaults (4 losses in a row, 10 % drawdown).
- **Built:**
  - **`reporting/hfm_home.py`:** the HFM account panel, first on the home page.
    - It answers five questions: is the system working, is the broker connected, is automatic trading running, is the money protected, does anything need me.
    - It shows the account (DEMO or REAL), balance and equity, today's and the total result, open trades with HFM's stop-loss, closed trades, HFM's gold price and whether the market is open, the latest decision (BUY, SELL or WAIT and why), the last successful check, the next decision, and STOP ALL NEW TRADES.
    - Figures come from HFM's own report; nothing simulated is shown there.
  - **The paper rehearsals** are folded below, marked SIMULATED and "not HFM money". The auto-trader card is not repeated for the HFM account.
  - **Fail-closed money check:** the HFM adapter refuses orders and reconciliation while the account's money is not USD. A Cent account reports US cents, which would be read as dollars, so it is refused until Cent accounts are handled.
- **Tests:**
  - `tests/trading/test_hfm_home.py`, on the in-process Windows bridge loop and the MT5 emulator:
    - the account at a glance;
    - an open trade with HFM's stop-loss;
    - 1 oz too big for its money, as on the owner's demo;
    - a REAL account, an account in cents, and a silent bridge, each a problem;
    - the page itself.
  - `tests/trading/test_hfm.py`: an account in cents is never traded or reconciled.
- **Visual check:** headless Chromium, desktop and phone, rendered locally from a copy of the server's real HFM report of 2026-11-03 15:06 UTC (account number and fingerprint removed).

## S56 — A real trade cycle on the HFM demo (2026-11-03)

- **Why:** the owner asked for evidence that orders really reach HFM's demo and that our records agree with HFM's own history, not a dashboard-only simulation. Until now the contract check only placed a resting buy far below the market and cancelled it; no HFM order had ever filled.
- **Built:** `cosmic broker hfm-trade-check` (`trading/brokers/hfm_trade_check.py`, contract version `hfm-mt5-trade-1`). It runs on a demo where no HFM account is open here, before one is opened (see the review below), on the DEMO account only, with the smallest volume:
  - HFM rejects a buy below its minimum volume, and nothing is bought;
  - a market buy carrying its stop-loss fills, and HFM holds the stop on the position;
  - the same order sent again buys nothing more;
  - the fill is read back from HFM's deals;
  - a sell naming the trade closes it;
  - HFM's balance moves by exactly what the two deals booked (profit, commission, swap, fees), and nothing is left open.
  - Whatever fails, it closes what it bought. Each run is recorded with the account's fingerprint.
- **The MT5 emulator** now rejects a volume below the minimum (retcode 10014), as HFM does.
- **Tests** (`tests/trading/test_hfm.py`): the full cycle passes on the emulator; a real account is never traded.
- **Review (four reviewers on S55 and S56; every finding below reproduced, then fixed):**
  - **The trade check would have broken the open account (high):**
    - Run on the demo `hfm-demo` is open on, as first planned, its deals were unknown to that account's books. Reconciliation would fail for good (2 unknown fills, a 0.36 cash gap): a CRITICAL accounting incident whose R15 refuses every account's trades, the paper rehearsals' too.
    - It now refuses while an HFM account is open on its demo; it is the check for a new demo before an account is opened there.
    - The evidence on `hfm-demo` will come from its own trades, approved by the owner.
  - **It could leave a position open (high):**
    - **The causes:** an ambiguous buy outside the cleanup, a single close attempt with a tight limit, a lost answer, a lagging history buying twice.
    - **Now:**
      - every buy is inside the cleanup;
      - the cleanup closes what HFM holds under the check's IDs, retrying with fresh IDs and a wide price;
      - the re-send waits until HFM's history shows the buy;
      - it does not start near the daily break or the weekend, or while an earlier check position is open;
      - its last step names anything left open, with what to do.
  - **The exit's read-back (medium):** the closing deal must be read back as the sell's. This proves how HFM tags an exit; booked to the entry, it would overfill it in real trading.
  - **The contract gate (low):** a passed trade check no longer counts as the broker contract that lets an account open, nor shows as "the latest contract run".
  - **Another MT5 account (found on the way):** the adapter and the server's command hand-out refuse an MT5 account other than the one the open account was opened on. On the server on 2026-11-03, the reported fingerprint matched the opening contract run.
  - **Commands and causes:** commands also go only to a USD account. Each unreachable cause (silent, money, another account) is its own incident with its own advice.
  - **The panel (second review, 13 findings):**
    - its facts count only from a connected MT5 with an account;
    - trades the bridge does not follow are found from HFM's equity and margin;
    - REAL and the money are named before Algo Trading;
    - "running" is no without the worker, the broker or the check;
    - an hourly skip's reason is found;
    - a buy shows its own entry fill, and a sell its exit;
    - a daily retry is said;
    - a check in progress is not "failed";
    - a mandate not on gold is said;
    - the right limit is named;
    - hourly decisions skip the closed market;
    - every figure has its currency;
    - the footnote follows DEMO or REAL.
- **Tests:**
  - `tests/trading/test_hfm.py` (24): the trade check's full cycle, and its refusal on a demo with an account open (reconciliation stays clean), near the break, at the close, and after the reopening; an ambiguous buy closed; a lost and a late close retried until closed; an exit tagged as the entry failing the check; a passed trade check not opening an account; another MT5 account refused; a new reason as a new incident.
  - `tests/trading/test_hfm_home.py` (22): one test per panel finding.
- **On the real demo:** see the next section.

## S57 — One test trade on the HFM demo, the owner's way (2026-11-04)

- **Why:**
  - The owner's evidence list needs real orders on the HFM demo, reconciled against HFM's history.
  - The trade check (S56) cannot run on `hfm-demo`, because an account is open there.
  - The auto-trader cannot trade it either: its $1,000 is less than the smallest gold trade, 1 oz (about 4,000).
  - On the server (read-only, 2026-11-04 05:19 UTC), `hfm-demo` manages 20,000 USD of the demo's 100,000, and policy v3 allows HFM gold. A 1 oz test with a stop 3 % below (about 120 USD at risk) fits every limit.
  - The manual proposal form asks for twenty fields; the owner asked for simple.
- **Built:**
  - **`trading/hfm_test_trade.py`:** `refusal(conn, now)` says why a test trade is not possible now. It is not possible when:
    - the account is not active, or its last check did not pass;
    - the bridge's report is stale, or not DEMO, USD and the account it was opened on;
    - MT5 is not connected, or Algo Trading is off;
    - gold closes or breaks within the hour;
    - something is open or in flight, or our records still hold a trade HFM has closed.

    `propose` asks again under an advisory lock, then proposes the smallest gold buy at the ask + 0.1 %, with a stop-loss 3 % below and plain texts that say it is a TEST, not a market view. The buy is IOC (filled at once or not at all), and the proposal lasts 15 minutes. So once it is approved, there are at least 45 minutes to close it before a break or the weekend.
  - **The home page:**
    - **Test one demo trade** when it is possible, or the reason in words when it is not.
    - **Close the gold trade** (the existing approved exit), offered only when:
      - our records hold gold;
      - HFM reports it;
      - the broker answer is yes;
      - no sale is already waiting (then that is said instead).
    - Both lead to the approval page; nothing is sent without the owner's code.
  - **`mt5_bridge.report_problem` and `trading_off`:**
    - The adapter (orders, reconciliation, its venue status) and the test trade share these two rules.
    - The home page's "Is my broker connected?" asks the same questions in its own words; its account check is now as strict as the adapter's.
    - `_state` raises exactly what `report_problem` returns, so the reconciliation's cause matching is unchanged.
  - **A slow report is not an outage.**
    - **What the server showed** (read-only, the week to 2026-11-04): 21 of 2,016 checks of `hfm-demo` failed, every one "venue unreachable".
      - 18 found the report 15–17 s old: a slow report, not a silent bridge.
      - 3 were real outages of 4–5 minutes (01 Nov 20:35, 02 Nov 11:30, 03 Nov 06:20 UTC).
      - Each opened a WARNING that closed by itself within 5–10 minutes, and the next check passed.
    - **Now:** a read that finds the report 15–30 s old waits up to 10 s for the next one. An older report is refused at once, as before.
  - **The MT5 emulator** has an Algo Trading switch; off, it answers 10027, as MT5 does.
- **Review** (one reviewer; every finding reproduced in the code, then fixed):
  - **A buy that could rest at HFM (medium):** sent GTC with the ask above its limit, the bridge places a buy limit with no expiry, which could fill hours later. The buy is now IOC.
  - **The trading-hours rule (medium):** it was asked only when proposing, while the proposal lived an hour. The proposal now lasts 15 minutes, and gold must trade for the next hour.
  - **Numbers with 18 decimals (low):** the texts read "1.000000000000000000 oz". They now read as people write them.
  - **The close button (low):** it showed for any gold HFM reported, even another account's, or while a close already waited (a second press made a second exit).
  - **The docs (low):** they claimed more sharing than the code had.
- **Tests** (`tests/trading/test_hfm_test_trade.py`, 5, on the in-process bridge loop and the emulator; 20 of 20 runs passed):
  - **The full way:**
    - offered on a Wednesday;
    - proposed from the page, with nothing sent before approval;
    - 1 oz (0.01 lot) at most 0.1 % above the ask, IOC, lasting 15 minutes, with the stop 3 % below;
    - pressed again: refused (422);
    - approved, filled, HFM holding the stop;
    - the page then offers only the close; while the close waits, it says so and offers nothing;
    - the close is approved, and nothing is left open;
    - reconciliation passes, and the ledger equals HFM's balance to the cent;
    - it is offered again.
  - **Refused:** on a Saturday, within the hour before Friday's close, with Algo Trading off, on another MT5 account, a REAL account, or an account in cents, and when the bridge is silent. The page shows why, and the action itself refuses, with nothing proposed.
  - **The ask past the limit:** nothing bought, nothing left resting at HFM, the order EXPIRED.
  - **A slow report:** a 20 s old report followed by a new one is read; with none following, it is refused after the wait; a minute old, it is refused at once.
  - The viewer is refused (authorization matrix).
- **On the real demo:** after the owner releases it, they press it once, approve, close and approve. The evidence (orders, HFM deals, reconciliation) is read from the server, read-only, and reported.

## S58 — The way to a real HFM account: a checklist from evidence (2026-11-04)

- **Why:** the owner asked for a safe way from the demo to a real account, without rebuilding:
  - separate credentials, and a verified account identity and type;
  - sizes from the real account's own rules;
  - their explicit authorization;
  - a separate real-account readiness checklist;
  - the switch tested without a real-money order;
  - and "do not claim production readiness until the evidence supports it".
- **Built:** `trading/hfm_ready.py`, eleven checks, each PASSED, NOT MET or BLOCKED from what is recorded, never from a setting:
  1. connected;
  2. reliable over a week;
  3. gold prices arriving;
  4. an order filled with HFM holding its stop;
  5. a trade closed with the ledger equal to HFM's balance after it;
  6. recovery from outages;
  7. a Cent demo checked;
  8. 30 days on it;
  9. the real account on its own bridge, identified;
  10. sizes from its own rules;
  11. the owner's authorization.

  Checks 7 to 11 are BLOCKED in this build: a Cent account is refused, and no real-account bridge or HFM real-money adapter exists.
- **Where it shows:**
  - on Go-live readiness, for whoever may read the account (its evidence is the account's own trades);
  - as one line on the home page's HFM panel, "N of 11 checks passed".
- **The switch to a real account, tested without a real order:** MT5 logs into a real account while an approved demo trade waits to be sent. Nothing reaches MT5, and each layer refuses on its own:
  - the adapter makes no command;
  - the server's hand-out has nothing to give;
  - the bridge program refuses with "the bridge trades demo accounts only".

  The home page says PROBLEM ("a REAL account: every order is refused"), and the test trade and the checklist refuse too.
- **On the server now** (computed read-only with the checklist's own rules, 2026-11-04 06:12 UTC, before the release):
  - **connected:** PASSED.
  - **prices:** PASSED: 5,285 HFM gold prices in 24 hours, the latest 3 s old.
  - **reliable:** NOT MET.
    - 2,016 checks in 7 days, 1,995 passed (98.96 %), the latest PASSED.
    - Every one of the 21 failures "could not reach HFM"; none found our records and HFM's apart.
    - The slow-report wait (S57) addresses the 18 failures on a report 15–17 s old.
  - **filled and closed:** NOT MET. No HFM demo order has ever filled; the test trade (S57) gives this evidence.
  - **recovers:** PASSED, on these figures:
    - 103 warnings of HFM unreachable in 30 days, every one closed by itself;
    - the longest in the last 7 days: 10 minutes;
    - the long ones (up to 38 hours) were all before 22 Oct, when the bridge still ran on the owner's PC.
  - **checks 7–11:** BLOCKED.
- **Tests** (`tests/trading/test_hfm_real_ready.py`, 3):
  - the checklist passes only on evidence, before and after a test trade, on the page too;
  - recovery is shown from an outage the test makes and ends;
  - the switch to a real account sends nothing.

## S59 — Your own trades by hand, kept apart (2026-11-04)

- **What happened** (read-only, 2026-11-04):
  - Between 06:53 and 06:59 UTC the owner traded gold by hand from the MT5 app on the demo the system manages: magic 0, deal reason 1 (mobile).
  - The system had sent no order or command. Its check with HFM failed at 06:55 and 07:00, with 4 fills unknown to the account, a cash gap and a position.
  - That raised a CRITICAL incident, which blocks every account's new trades (R15), the paper rehearsals' too. It does not clear by itself: those deals stay in HFM's history.
  - Asked, the owner said the trades were theirs, and chose to keep their trades apart (AskUserQuestion, 2026-11-04).
- **Built:**
  - **`mt5_bridge.by_hand`:** a trade by hand is a position opened without the system's magic number. Its deals are decided by that position, because HFM tagged the owner's stop-outs with magic 0 and may do so for the system's. A deal by hand on the system's own position stays the system's, a disagreement: fail closed.
  - **The adapter** leaves the owner's orders, fills and positions out of what it reports. `own_deals` gives each of their deals with what it did to HFM's balance.
  - **The reconciliation** books each such deal once, as UNMANAGED against CAPITAL (`venue_own_trade`), so the comparison with HFM's balance stays exact to the cent.
  - **The home page:**
    - marks them "(yours, by hand)", and "sell" for a short;
    - gives their count and result after costs;
    - counts them in "Is my money protected?". One without a stop-loss is a PROBLEM, with "set one in MT5, or close it", not "see Portfolio".
  - **The test trade** is offered beside an open trade of the owner's.
- **Tests** (`tests/trading/test_hfm_hand_trades.py`, 5):
  - **Trades by hand:** a buy and a sell, then a buy left open. The check passes and the system's cash is untouched; booked once, checked again, nothing new. The system then trades beside them, and only its own trade is offered to close.
  - **A hand close of the system's trade:** still a disagreement, not booked as the owner's.
  - **The system's stop-out tagged magic 0:** still the system's; the stop is FILLED and the check passes.
  - **HFM's real report of 2026-11-04:** all 9 deals and the open sell are the owner's.
  - **A trade by hand without a stop:** said, with where to fix it.
- **The evidence on the real report** (07:10 UTC):
  - the rule gives all 9 deals and the open sell to the owner;
  - their results: +13.05, +2.40, −3.92 and −12.40 USD, −0.87 in all, which equals HFM's balance of 99,999.13;
  - **Checked after the release (production, read-only, 2026-11-04):** released at 08:53:02 UTC.
    - The first check with HFM on the new code (08:55:03) PASSED with 0 disagreements; the four before, on the old code, had failed with 11.
    - The CRITICAL incident closed by itself at 08:55:03.
    - 4 deals were booked as the owner's (the others had no result), −0.87 USD in all.
    - Ledger cash plus unmanaged was 99,999.13, equal to HFM's balance.
    - The owner's open sell stayed open, untouched.
- **Not covered:** a deposit or withdrawal on the demo (a balance deal) is still a disagreement, as before.

## S60 — You decide the amount; the system sizes the gold (2026-11-04)

- **The owner's correction (2026-11-04):** do not ask for a larger demo balance; let me set the amount; work out the size; show it before a trade; run small amounts in an internal simulation, kept apart from HFM.
- **Why every signal had been skipped** (the investigation):
  - **Fully paid:** the auto-trader's money had to cover the whole value of its open trades (ADR-028), so 1 oz (about 4,100) never fit in $100 or $1,000.
  - **A $1 minimum risk:** `terms_from_money` refused any amount whose risk per trade was under 1.00.
  - **HFM's minimum is real:** its 1 oz (0.01 lot × 100) comes from HFM's own report, not from our code; no amount or balance is hard-coded.
  - **The texts:** said "the smallest trade (1.000000000000000000)"; now "(1)".
- **Built:**
  - **The money is a risk budget for CFDs** (ADR-028 addendum): gold may be held up to 10 × the amount (`mandates.CFD_EXPOSURE`), each trade sized by the loss at its stop. Spot coins stay fully paid.
  - **Your own limits:** risk per trade (0.1–5 %), most trades open (1–5) and most a day may lose; no minimum beyond 0.01.
  - **`auto.size_entry`:** the auto-trader's own sizing, now one function. The preview calls it, so what the owner sees is what it would buy.
  - **The replay** applies the same multiple, so replay and live stay equal.
  - **Gold auto-trader settings** (`/hfm/settings`, first in the menu, linked from the home page):
    - **The choices:** internal simulation or HFM demo; the amount; the risk; the daily loss; the trades open at once; automatic or ask me.
    - **"Calculate"** shows, from today's HFM price and volatility:
      - the account's money; the most a trade and a day may lose;
      - the price and spread; the stop (3 × ATR) and its distance;
      - the smallest trade and the size, in ounces and lots;
      - the value, and HFM's margin at its leverage;
      - spread, commission and swap; the loss at the stop.
    - When nothing fits, it says why, with one amount that fits, a risk that would (if 5 % or less), and the simulation.
    - **Start** needs the owner's code; one gold auto-trader runs at a time.
  - **Internal simulation `hfm-sim`:** a PAPER account on HFM Cent terms (HFM's prices, 0.01 oz steps, measured swap, 0.05 % slippage a fill), with virtual 10,000, opened on first start, labelled SIMULATED. Nothing in it reaches HFM.
- **Tests** (`tests/trading/test_your_amount.py`, 4). Gold at 4,100.00 / 4,100.30, hourly volatility 10, so the stop is 30 an ounce below a buy at 4,104.40:
  - **Simulation at 2 %:**

    | Amount | Size | Loss at the stop |
    |---|---|---|
    | $10 | nothing: 0.01 oz would lose 0.30, more than 0.20 | — |
    | $20 | 0.01 oz | 0.30 |
    | $50 | 0.03 oz | 0.90 |
    | $100 | 0.06 oz | 1.80 |
    | $200 | 0.13 oz | 3.90 |

    $10 says "a risk of 3.00 % per trade, or an amount of 15.00 or more", and at 3 % it trades 0.01 oz.
  - **HFM demo at 2 %:** $10–$200 say that HFM's smallest trade (1 oz = 0.01 lot) would lose 30.00 at the stop, that it fits from 1,500.00, or in the simulation. At $1,500: 1 oz, 30.00 at the stop, value 4,104.40, margin 4.10 at 1:1000.
  - **A full simulated cycle, $50 at 2 %,** started from the page with the owner's code:
    - WAIT on quiet hours;
    - BUY 0.03 oz on a breakout, filled at 4,102.35 (the ask plus 0.05 % slippage), with nothing sent to HFM;
    - SELL by the rule's exit at 4,105.95;
    - result +0.1078755 USD, and the account's cash equals 10,000 plus it.
  - **The rules, pure:** no $1 floor; the bounds; 10 × for gold, 1 × for a coin.
- **Still to come:** the signal still reads Binance's PAXG prices (market data only); HFM's own candles replace it next.

## S61–S62 — HFM gold only: HFM's candles, the reading, and the internal simulation (2026-11-04, ADR-037)

- **Why:** the owner's correction of 2026-11-04:
  - choose their own balance, amount and risk;
  - an internal simulation on HFM's prices with fractional ounces, BUY and SELL, stop-loss and take-profit, correct P/L;
  - HFM's own candles (M1, H1, D1), never Binance's prices;
  - two separate workflows (simulation, HFM demo);
  - honest statuses;
  - Binance out;
  - never a raised risk or balance.
- **The incident and the ten questions:** answered in S59 and S60 with server evidence; summarised in the owner's report.
- **Built:**
  - **HFM's own candles** (`market/hfm_candles.py`):
    - live from each bridge report (1 s), into 1-, 5-, 15-minute, hourly and daily candles;
    - history rebuilt daily from the HFM quotes stored since 2026-10-15;
    - the broker's own through bridge version 4's read-only `RATES` (hourly job; MT5's times converted through New York + 7 h, right in summer and winter);
    - migration 0020 allows the `RATES` command.
  - **The reading** (`gold/analysis.py`), a forward test:
    - per timeframe: EMA 8/21 trend, RSI 14, ATR 14, support and resistance;
    - BUY, SELL or WAIT with the reasons (H1 trend, D1 filter from 21 days, the M1 RSI turn);
    - stop 1.5 × the hourly ATR.
  - **The internal simulation** (`gold/sim.py`, migration 0020, worker job every second):
    - its own accounts, settings, decisions, positions and ledger (append-only where they must be, with database guards);
    - **size:** risk × amount ÷ stop, in 0.01-ounce steps;
    - **too small:** "WAIT — Your selected trading amount is too small for this opportunity at your chosen risk level", with from which amount at that risk;
    - **limits, each a WAIT with its reason:** total open risk, trades open, the day's loss, the drop from the best, selling off, free margin;
    - **fills:** at HFM's ask and bid;
    - **exits:** stop, target or rule, checked each second;
    - **costs:** HFM's swap per night (triple on its day), no commission;
    - **records:** one decision per 1-minute candle, so no duplicate after a restart.
  - **Pages:**
    - **Gold analysis** (`/gold/analysis`): the price, each timeframe and the decision.
    - **Simulation** (`/gold/sim`):
      - start with a starting balance;
      - settings, each checked on its own with a reason;
      - stop (closes everything at HFM's price) and run again;
      - balance, equity, today, total, win rate, drop from best, margin;
      - open and closed trades, and the last 30 decisions.
    - **HFM demo** (`/hfm/settings`):
      - HFM's own account, positions with tickets and deals;
      - whether HFM would take a trade from the amount at the owner's risk;
      - the execution test.
  - **The dashboard:**
    - the eight statuses, each yes only on evidence, under a headline of ALL GOOD or NEEDS ATTENTION;
    - HFM positions with ticket, who opened them, side, size, entry, stop-loss and take-profit;
    - a manual position without a stop-loss named with its ticket.
  - **The menu:** HFM gold first (Dashboard, Gold analysis, Simulation, HFM demo, AI, Risk settings, System health); the rest under "More", Binance's pages marked paused.
  - **Binance paused** (`mandates.PAUSED_VENUES`): no auto-trader acts on Binance, or on a market whose signal is Binance's prices (both paper rehearsals and the earlier HFM auto-trader). Records kept.
- **Tests:**
  - **`tests/trading/test_gold_sim.py` (15):**
    - the size at $10, $20, $50, $100, $200 and $500, with the WAIT text and the amount it would trade from;
    - each setting refused with its reason;
    - BUY, SELL and WAIT readings;
    - a BUY at HFM's ask closed by its take-profit (+3.612);
    - a SELL stopped through a jump (−2.10, more than the 1.80 planned);
    - too small;
    - once per candle across a restart;
    - each limit;
    - the rule's exit;
    - HFM's swap, once a night and three on Wednesday;
    - no price, no action;
    - stopping;
    - the pages;
    - Binance paused as shipped.
  - **`tests/trading/test_hfm_candles.py` (7):**
    - the server clock in summer and winter;
    - the trading day;
    - live candles from reports;
    - a frozen price makes none;
    - history rebuilt, never twice;
    - MT5's own through bridge version 4;
    - an older bridge told to update.
- **Review** (one reviewer; every finding reproduced, then fixed):
  - **Stopping with no current price (medium):** stopping, or starting a new simulation, while HFM had no current price left its trades open and unwatched.
    - Now every open position keeps its stop, target and swap checks, whatever its account's state, and a stopped account's trades close at HFM's next price.
    - Stop, start and resume take the account's lock; a decision re-checks that the account still runs.
  - **The bridge's journal (medium):** version 4 would have journaled every candle answer forever (about 9 MB a day). A read-only answer is now sent once and never kept.
  - **AI ANALYSIS WORKING (medium):** it counted failed AI calls. It now counts only successful ones.
  - **The Binance pause (low):** it also stopped the rule's exit of trades already held. Now only new entries pause; exits and stops run.
  - **Swap at a stop-out (low):** a night held was not paid when the first price after it crossed the stop. It is booked first now.
  - **A limit at once below one trade's risk (low):** it is refused with the reason.
  - **Floats in the swap (low):** the swap is counted in Decimal from HFM's own terms.
  - **A candle still forming when asked for (low):** it could have been stored as complete; the cut-off is now the time of asking.
  - **HFM's clock:** if it is not New York + 7 hours, MT5's candles are refused rather than placed wrongly.
- **Not yet:**
  - automatic HFM demo orders from the reading (next);
  - the AI's second opinion (the AI shows "not switched on");
  - the daily filter until 21 HFM daily candles exist (at once with bridge version 4, an owner step on the VM).

## S63 — My Gold Auto-Trader: one panel, safe HFM exits, portal-only approvals, fewer alerts (2026-11-04, ADR-037 addendum)

- **Why:** the owner's final directive of 2026-11-04:
  - one panel (amount, mode, automation, permission; the system calculates the rest);
  - honest statuses and a clear START confirmation;
  - settings changed without switching the trader off and on;
  - never a protective stop cancelled before a safe close;
  - no authenticator code typed into Telegram;
  - no duplicate or conflicting alerts;
  - a market timing assistant.
- **Built:**
  - **My Gold Auto-Trader** (`/gold/sim`, `gold/board.py`, `gold/sim.py`):
    - **the choice:** the amount (the simulation's starting balance), Simulation or HFM Demo, automation ON or OFF, permission Automatic or Ask me first;
    - **the calculated limits:** the risk per trade (2 %), the day's loss (6 %), the most at risk at once (5 %), the drop that stops opening (20 %), one trade at a time, take-profit 2 × the stop, buy and sell. Each can be changed under Advanced; an empty field is calculated from the amount;
    - **START:** a review page shows every calculated figure first (the risk, the size now or the WAIT text, the stop and target distances, the spread, the swap, and from which amount HFM's 1-ounce minimum would fit), then START with the owner's code;
    - **status:** READY, RUNNING, WAITING, NEEDS ATTENTION, PAUSED or STOPPED, each from evidence only (a trade open; waiting, with the last reason; a trade asked about; the bridge silent; no decision for 3 minutes with the market open; the market closed);
    - **settings:** saved in place, never off and on;
    - **Automation OFF:** pauses (no new trade; open trades keep their stop and target, checked every second). It needs no code; ON needs the code;
    - **stop:** closes everything at HFM's price. It needs no code;
    - **Ask me first:** the trade is shown on the panel with Approve (with the code) and Reject (without), within 5 minutes; the Telegram alert points to the portal. An approval is checked against every limit again (the day's loss, the drop, trades open, selling), since minutes have passed.
  - **HFM Demo mode:** shown as not available yet, with the reason. Automatic HFM demo orders from this reading are the next slice.
    - The old mandate-based HFM auto-trader stays paused. Its signal was Binance's PAXG, so it is not switched to HFM's candles: a mandate still active on the server would otherwise have restarted on deploy without the owner pressing anything.
  - **HFM exits keep the stop on** (`execution/entry.py`, `execution/sync.py`):
    - on a venue whose stop-loss lives on the position (HFM's MT5), an approved exit closes the position by its ticket with the stop still on; MT5 removes the stop with the position.
    - An exit that does not fill leaves the position protected. Before, the stop was cancelled first (11:28:14 to 11:28:17 on 4 Nov: three seconds without a stop).
    - A stop removed with its position by our own exit is recorded, not raised as "protection ended at the venue". A position closed in MT5 by hand still raises it.
    - **The take-profit too:** when the plan's target is reached on HFM, the sell closes the position with the stop on.
      - It names its entry, so the reduce-only check (R17) does not count the stop as a second sell of the same ounce, as for an exit.
      - Without that, the target would have been blocked with a CRITICAL "protective order blocked".
  - **Approvals in the portal only** (`telegram_approvals`, default off):
    - Telegram's button now says APPROVE IN THE PORTAL and answers where to approve; it never asks for a code.
    - `approvals.decide` refuses a Telegram approval as a second guard.
    - Rejecting and the emergency stop work in Telegram as before.
  - **Fewer, clearer alerts:**
    - "order acknowledged" stays in the portal (Telegram showed it after "filled");
    - the reconciliation's "venue unreachable" warning stays in the portal while nothing is held (the bridge's own "offline" alert reaches Telegram); with positions it is critical and goes to Telegram;
    - a fill is labelled "confirmed by HFM: HFM demo, virtual money", "SIMULATED, not sent to a broker" or "broker-confirmed", by the account's environment;
    - the simulation's alerts are named in Telegram (kind `gold_sim`);
    - the daily report says the system's money beside the venue's balance: "that is the system's money; at the venue 99,792.30 in all, of which 79,790.93 is yours, not managed by the system". Before, Telegram showed 20,001 while the portal showed HFM's 99,792, which looked like a mismatch.
  - **Market timing** (`gold/timing.py`, on Gold analysis):
    - the sessions open now (Tokyo, London, New York business hours in their own time zones);
    - whether now suits a trade: closed (weekly break or no new price), too quiet, too wild, too costly (a spread over a tenth of the stop) or suitable;
    - the next London and New York overlap;
    - news: not checked, since no calendar is connected.
  - **Dashboard:** SIMULATION RUNNING names My Gold Auto-Trader, and a paused one.
  - **The reading:** a WAIT keeps the stop distance once the hourly volatility gives it, so the panel shows what a trade would be now; only BUY and SELL act on it.
- **Fixed in tests:** `test_hfm` expected "HFM bridge v3"; S61 made the bridge version 4. That was the one failure of the full check on ff54510: 1 failed, 1,139 passed.
- **Full check on S63 before its last amendment:** 1 failed, 1,149 passed. AT-04 expected a portal challenge replayed through Telegram to be refused by the channel binding; it is now refused earlier (no approval in Telegram at all). The test asserts both.
- **Tests (targeted runs):**
  - **`tests/trading/test_gold_sim.py`:** 25 passed; the timing test was added after that run.
    - the whole panel: review (all figures), START, WAITING then RUNNING, settings in place, refused amount, Automation OFF;
    - Ask me first: asked once per candle, approved, already answered, rejected, too late;
    - Automation OFF keeps the stop watched; every status from its evidence; the calculations at $10 and $1,000; the timing in summer, winter, at night and at the weekend.
  - **`tests/trading/test_hfm.py`:**
    - the exit sends only the closing deal (no stop cleared first);
    - a take-profit on HFM sells with the stop still on: one deal, the stop CANCELLED, no alarm, reconciled;
    - the stop ends CANCELLED with no alarm;
    - the stop and exit tests: 6 passed.
  - **`tests/trading/test_telegram.py`:** by default the approve button points to the portal, approves nothing and asks no code; rejecting works.
  - **`tests/unit/test_display_format.py`:** the fill labels.
- **Not yet:**
  - **HFM demo automation from the reading (S64):**
    - BUY first, through the existing order path (risk checks, the mandate or the owner's approval, the bridge, reconciliation);
    - genuine SELL shorts need the order path's long-only checks extended (R17, positions, protective buy-stops) and their own tests.
  - The AI's second opinion. Backtests on HFM's own candles.

## S64 — My Gold Auto-Trader on the HFM demo, through the existing order path (2026-11-05, ADR-037 addendum)

- **Why:** the owner's directive of 2026-11-04: Mode B, the HFM demo, automatic with HFM's real limits, and the same workflow as the simulation; no new engine.
- **Built:**
  - **The rule `gold_reading`** (`trading/mandates.py`):
    - granted only on HFM's gold on the HFM demo account, on hourly mandates;
    - not offered on the older setup pages;
    - skipped by the research auto-trader, since it is not in the strategy catalog;
    - pages that replay a rule say it has none (`reporting/autotrader.py`).
  - **The decision** (`gold/hfm_demo.py`, job `gold.sim_tick`): once per 1-minute candle and mandate (`gold_hfm_decisions`, migration 0021, append-only).
    - **BUY:** HFM's whole ounces, sized so the loss at the stop with the fee both ways stays within the mandate's loss a trade.
      - A limit at the ask + 0.1 %, immediate or cancel, with the stop-loss (1.5 × hourly ATR) and a take-profit at twice the stop distance.
      - Proposed through every risk check, then approved by the mandate (Automatic) or asked in Approvals (Ask me first).
    - **Too small:** WAIT, with from which amount it would fit; the owner is told once a day.
    - **SELL:** recorded, not sent; the reason is given.
    - **The rule's exit:** an hourly downturn sells what the rule bought, with the stop on until HFM has closed it.
  - **My Gold Auto-Trader:**
    - HFM Demo is a mode. The review shows the trade it would make now in HFM's ounces and lots, or why it waits. START with the code grants the mandate.
    - Its own status block shows RUNNING, WAITING or NEEDS ATTENTION (an approval waiting, the bridge silent, no decision for 3 minutes), its limits, its last decisions, and Automation OFF (no code).
  - **One "Settings changed":** a changed mandate replaces the old one without an "Auto-trader OFF" alert (`mandates.end(replaced=True)`), for every auto-trader.
  - **The day's loss by default:** three trades' worth at the chosen risk (6 % at 2 %), on both modes.
  - **Dashboard:** a new status, HFM DEMO AUTO-TRADER (on, how, with how much; or off).

## S65 — Owner-ready: one-step START, HFM's measured costs, evidence on production (2026-11-05)

- **Why:** the owner's directive of 2026-11-05: verify on production; measure HFM's real costs; START must work; any amount; explain and offer the simulation; one consistent picture; one instruction.
- **Verified on production, read-only** (probe `evidence_probe.py`, one READ ONLY transaction, 2026-11-05 09:28 UTC):
  - **The bridge:** version 4, reporting every second from the HFM **DEMO** account; the terminal is connected.
  - **HFM's own candles:**

    | Candles | Count | From | To |
    |---|---|---|---|
    | 1-minute | 16,411 | 15 Oct | now |
    | Hourly | 2,006 | 7 Jul | now (2,000 written by MT5's history at 09:00) |
    | Daily | 1,000 | 20 Dec 2022 | now |

  - **The reading on them:** BUY (H1 up, D1 sideways from 120 daily candles, M1 turning up); stop distance 29.04.
  - **HFM's costs:**
    - 19 of HFM's own deals show **commission 0.00 and fee 0.00**;
    - spread 0.34;
    - swap long −68.82 points a lot a night, short 0.
    - The risk policy had no HFM entry, so HFM figures counted the general 60 bps each way: HFM Demo needed 4,140 USD at 2 %.
  - **An earlier auto-trader mandate** (rule turtle_20_10, Ask, 100 USD, paused since S61) held the HFM demo's one mandate slot. S64's START would have been refused ("already has an active mandate").
  - **A demo test trade from 4 Nov is still open:** 1 ounce bought at 4,039.99 (deal 1236821632, position 1436434024), its stop-loss 3,921.41 held by HFM. The books match HFM (RECONCILIATION MATCHED, RISK PROTECTION VERIFIED).
- **Built:**
  - **START in one step** (`/gold/sim/start` from the panel): amount, Simulation or HFM Demo, Automatic or Ask me first, the code. The review page is no longer linked.
  - **HFM Demo START** (`_start_hfm`):
    - **First, the size at HFM's rules with HFM's actual commission.** When the amount cannot carry 1 ounce, nothing starts: a page says why, with the exact amount, and offers "START the simulation with the same amount" in one press.
    - **Otherwise, in one transaction:**
      1. HFM's measured commission (`gold/hfm_costs.py`, from at least 5 of HFM's deals) becomes the risk policy's fee for HFM, a new version created by the owner's same authenticated press, its evidence in the reason. Only when the policy has no HFM entry of its own.
      2. Any earlier auto-trader on the HFM demo is replaced.
      3. The gold reading's mandate starts.
  - **The replacement alert:** "Auto-trader ON … replacing the earlier one (rule)", never "OFF".
  - **Dashboard:**
    - one status, GOLD AUTO-TRADER RUNNING (the simulation, the HFM demo, or both; paused; or not started), instead of two that could disagree;
    - Today says "yours by hand" and "the system's".
  - **Telegram's daily report:** the same split of HFM's deals today, word for word the same figures as the dashboard (tested).
  - **HFM's minimum amount on the panel** includes the 0.1 % limit margin a buy is sent with.

## S66–S69 — Genuine HFM shorts, the self-test, the AI second opinion, the owner's page (2026-11-05, ADR-037 addenda)

- **Why:** the owner's directive of 2026-11-05:
  - prove automatic HFM demo trading end to end;
  - genuine BUY and SELL (not the close of a buy);
  - AI as a second opinion on M1, H1 and D1;
  - continuous operation without arbitrary expiry;
  - one simple owner page;
  - evidence, not claims.
- **S66, genuine shorts on HFM's gold (a CFD, the demo only):**
  - **The risk policy:** `short_venues` (empty by default; hashed only when set). R04 allows a short only on a CFD at a listed venue: "short selling is not allowed on spot" otherwise.
  - **Risk checks that see shorts:**
    - R06 by size, either way;
    - R07: a short needs its value in free cash, as a fully-paid buy;
    - R17 reduces either way, never past zero;
    - R18;
    - R19: a short's loss is measured to its stop above.
    - `open_risk` counts a short's buy-stops; the risk context loads short positions.
  - **Proposals:**
    - a short's stop is above its entry, a market stop held by the venue; its target is below;
    - an exit closes entries of the other side;
    - what an entry holds is counted in its own direction.
  - **Fills:** signed positions.
    - A short entry opens or adds at the average sale price.
    - A BUY covers it, with realised P/L of entry less exit.
    - Anything else is a CRITICAL direction anomaly, never applied: a buy past the short, a long entry while short, a short while long, or a short on spot.
  - **Migration 0022:** a position may be below zero only on a CFD of a PAPER or SANDBOX account (a trigger replaces `quantity >= 0`). The downgrade refuses while a short exists.
  - **Execution:**
    - an exit keeps its side;
    - protection takes the other side of the entry;
    - a short's take-profit triggers when the ask reaches it;
    - the gap guard is for longs only.
  - **The HFM adapter:** it can short (`shorts=True`); a SELL entry is refused before bridge version 5; short holdings are signed (its sale brought cash in).
  - **The mandate:** a short entry is an entry, with every limit applied; exits are judged by their effect, not their side. The risk context and the dashboard load short positions.
  - **Bridge version 5:**
    - a SELL entry opens a short at the bid, its stop-loss above;
    - a stop, exit or take-profit acts on the entry's own position (a sell on a long, a buy on a short), refusing the wrong side.
  - **The MT5 emulator** models shorts: opened at the bid, closed at the ask, stops above.
  - **My Gold Auto-Trader:**
    - a SELL reading opens a genuine short at HFM (bid − 0.1 %, stop 1.5 × the hourly ATR above, target twice that below);
    - the rule closes a long when the hourly trend turns down and a short when it turns up, the stop on until HFM has closed it.
    - The owner's "buy and sell" or "buy only" is recorded with START as the policy's `short_venues`, with the same authenticated press as the fee.
- **S67, the HFM demo self-test, and "until you stop it":**
  - **The run:** right after an HFM Demo START (Automatic), under the same authorisation, the system:
    1. buys 1 ounce: its stop-loss is read back from HFM's own position, and it is closed by a near take-profit, or by an exit after 15 minutes;
    2. sells 1 ounce short, the same way;
    3. waits for the next reconciliation with HFM to pass.
  - **The evidence** (`gold_hfm_selftests`, migration 0023): HFM's deal and position numbers, the stop at HFM, how each trade closed and its result, the check. It is on the panel and sent once to Telegram.
  - Normal trading waits while it runs. "Run it again" needs the owner's code.
  - **Until stopped:** the gold reading's mandate on the HFM demo lasts until the owner switches it off (up to 10 years). Every other mandate keeps its 90-day limit; real money is unchanged.
- **S68, the AI's second opinion** (`ai/gold_opinion.py`, migration 0024 `ai_gold_opinions`):
  - **The job:** every 5 minutes while HFM's market is open, through the free-AI gateway only ($0, fail closed).
  - **What the model reads:** the rules' reading of HFM's candles (1 minute to daily: trend, RSI, ATR, support and resistance), HFM's price and spread, and the session. Public market data only.
  - **What it answers:** the direction; BUY, SELL or WAIT; why; the conditions; the expected risk; the timing.
  - **The gold engine** (`gold/second_opinion.py`, which never imports the AI) lets a fresh opinion of WAIT, or of the other direction, stop a new trade with the AI's reason, in both modes. It never starts, sizes or closes one.
  - **Not switched on in production:** no free AI key is configured and nothing is attested (verified read-only on 2026-11-05). Until then the rules trade alone and the page says so.
- **S69, the owner's page:** the top of the command center shows, first:
  - my amount, balance and equity, today (the system's and yours), the total;
  - the gold market now, the AI's opinion, automatic trading ON or OFF;
  - open positions with their stops, protection, and the latest alerts.

  Everything else is folded under one line.
- **Tests (targeted runs):**
  - **`tests/trading/test_gold_hfm_demo.py`:**
    - a short opened with its stop above and closed by the rule;
    - a short's take-profit;
    - a short stopped out by HFM;
    - selling off;
    - the self-test, both directions by take-profit with reconciliation, and by the time limit;
    - the owner's page.
  - **`tests/trading/test_gold_ai.py`:** no AI configured, nothing sent; the AI reads HFM's candles, and a WAIT stops a trade with its reason.
  - **`tests/integration/test_migrations.py`:** 0022, shorts only on a CFD of a simulated account, and the downgrade guard.

## S70 — The self-test's SELL follows by itself on bridge 5 (2026-11-05)

- **Why:** on 2026-11-05 the owner's PC lost its route to the home network, so the approved switch of the Windows VM's bridge to version 5 had to wait. A self-test started meanwhile proves the BUY and must skip the SELL. The owner asked for one press, not two.
- **Built** (`gold/hfm_selftest.py`): when the latest run skipped the SELL only because the bridge was older than 5, and HFM's report now shows bridge 5, a SELL-only run starts by itself. It runs under the same mandate, with the owner's START as its authorisation, once.
- **Test:** `test_a_sell_skipped_for_an_old_bridge_follows_by_itself_on_bridge_5`.
- **Production (14:11 UTC):** 1360eb6 released.
  - The owner's simulation ($100, Automatic, buy and sell) runs since 13:11 UTC: one decision a minute, 61 so far, all WAIT (H1 up, D1 sideways, no M1 upturn yet).
  - HFM's commission is measured at 0.00 over 23 of HFM's deals.
  - The AI job fails closed: no model is approved.

## S71 — The system's trade closed by hand in MT5 is booked from HFM's deal (2026-11-05)

- **Found on production (read-only, 19:46 UTC):** at 16:25 UTC the system's 4-Nov test trade (1 ounce, position 1436434024) was closed from the phone, with the owner's own trades: HFM deal 1237880119, +70.74.
  - By S59's design that was a disagreement: our books still held the ounce.
  - The consequences: reconciliation FAILED every 5 minutes; CRITICAL "protective order failed" (the stop could not be placed on a position HFM no longer had); every new HFM order blocked.
  - No button could clear it.
- **Fixed** (`trading/reconcile.py` `_adopt_hand_close`, `mt5_bridge.HfmBridgeAdapter.hand_closes`):
  - **What counts:** a deal made by a person (MT5 reasons: desktop, phone, web) that closed a position the system opened. Read from HFM's own records only.
  - **How it is booked:** once, as that trade's exit (an EXIT order of the entry filled by HFM's deal: its number, quantity, price and costs). Our books equal HFM's.
  - **The alarms:** the stop alarms it set off are resolved; the owner gets one WARNING ("booked from HFM's deal; trading continues").
  - **Unchanged:** the system's own stop-outs that HFM tags with magic 0 (reason stop-loss) stay the system's stops, and the owner's own trades stay apart (S59).
- **Test:** `test_a_hand_close_of_the_systems_trade_is_booked_from_hfms_deal`. It replaces the S59 test that expected a disagreement: HFM's deal is booked once, the position is 0, our cash and the owner's equal HFM's balance. The emulator now marks a trade by hand as HFM does (reason: phone).

## S72 — START on a closed market: too small an amount refused, a replaced self-test not told as failed (2026-11-07)

- **Found on production (read-only, 08:00 UTC, Saturday, gold closed):** the owner pressed START three times: 07:59:40 with 100 (the form's default), then 08:00:12 and 08:00:45 with 2000. The last one runs: the gold reading, Automatic, 2,000, its self-test waiting for Sunday's open. Two faults:
  - **100 went through.** With the market closed there is no current price, and the reading has no stop distance (the candles are old), so HFM's size check was skipped. A 1-ounce trade cannot fit 2 % of 100.
  - **Two false alarms.** Each newer press replaced the mandate before it, and each replaced self-test was told on Telegram as "HFM DEMO SELF-TEST FAILED: the mandate ended first". The owner likely pressed the third time because of the first one.
- **Fixed:**
  - `board.start_view`: while the market is closed, START sizes HFM's smallest trade with HFM's last price (`sim.last_price`) and the last hourly stop distance (`analysis.last_stop`). Too small an amount gets the offer page, as on a weekday. An estimate only: nothing trades on it.
  - `hfm_selftest._step`: a run whose mandate a newer grant replaced ends `REPLACED` (migration 0025), quietly; the new START's own message says what runs. Other ends name the cause ("you switched HFM Demo off before it finished").
  - The panel says "the self-test waits for HFM's gold market to open, then runs by itself … nothing more to press" while gold is closed.
- **Tests:** `test_three_starts_on_a_closed_market_like_the_owners_saturday` replays the owner's three presses on the emulator: 100 refused with the reason, the first 2,000 run REPLACED without a FAILED message, the second waits for the open, then BUY and SELL at the emulated HFM, both closed by their take-profit, reconciled, PASSED. `test_migrations.py`: 0025 and its downgrade guard.

## S73 — HFM's older candles for the test lab (2026-11-09)

- **Why:** on 2026-11-09 the owner gave seven trading books to read and use. They agree that the live gold rule must first be replayed, unchanged, over years of the broker's own prices with its costs (Chan, Quantitative Trading 2nd ed. p.85–86: a backtest Sharpe of 1 needs about 2.7 years). The server held HFM's minute candles only since 2026-10-15; MT5 on the Windows VM holds them from late 2022 (its `.hcc` history files, read-only check).
- **The test lab (research, not deployed):** a bar-by-bar replay that calls the live `gold.analysis.read` with complete candles only, fills at the next minute's open (buys at the ask), gap-through stops, stop first when stop and target share a candle, the long swap (triple on Wednesday). On the 3½ weeks stored it reproduces the live trades of 2026-11-09 to the cent (SELL 00:21 UTC stopped, −26.73 replayed vs −26.35 at HFM; BUY 01:38 UTC, stop 4076.97 vs 4076.95) and gives 29 trades, +141 USD, +0.19 R a trade — far too few to judge.
- **Built:**
  - Bridge version 6: RATES may carry `before` (HFM's server time): `copy_rates_from` returns the candles up to it. Read-only, as version 4's RATES.
  - Server: `HfmBridgeAdapter.rates(…, before=)` (needs bridge 6; the error says so); `hfm_candles.utc_to_server`, `hfm_candles.earliest`; job `gold.hfm_deep_history` pages back per timeframe to 2022-11-01 or MT5's oldest candle.
  - RATES answers are no longer kept twice: once read, the command's stored result shrinks to its size (the candles are in `bars`). Before this, 455 hourly answers took 16 MB.
- **Tests:** `test_hfms_older_candles_are_read_page_by_page_through_bridge_6` (5,000 minutes in the emulator: pages of 2,000 and 1,500, then done; nothing sent to HFM; answers not kept twice), `test_a_bridge_older_than_6_reads_no_older_candles`. The S72 Saturday test now keeps the emulated HFM clock in step with the server's at the reopening (it failed about 3 runs in 5 with the HFM clock 30 s ahead).

## S74 — A second HFM demo account with its own bridge (2026-11-10)

- **Why:**
  - The owner asked why the daily rule is not tried on the demo. They chose a second robot (daily, 2,000 demo $, about 11 % risk a trade at 2026's volatility) on a **second HFM demo account** with its own MT5 and bridge.
  - Two robots cannot share one account: one net position per account and instrument, and one active mandate per account.
- **Built (server):**
  - `mt5_bridge.BRIDGES`: `hfm-demo` is primary; `hfm-demo-2` uses adapter `hfm_mt5_demo_2`.
  - `HfmBridgeAdapter(bridge=…)` serves its own bridge's account. The worker builds one adapter per bridge, and `BrokerRegistry.hfms` maps adapter → adapter.
  - `/bridge/v1/sync` checks one token per bridge (`hfm_bridge2_token`, web only). A token syncs only as its own bridge.
  - Only the primary bridge feeds HFM's prices, candles and status. The other is checked against its own account's fingerprint.
  - `cosmic broker hfm-check --bridge hfm-demo-2` and `hfm-trade-check --bridge …` record runs under the bridge's adapter. Both refuse an MT5 account another open HFM account was opened on, and so does the account opening (`sandbox.mt5_account_in_use`).
  - Migration 0026 allows SANDBOX accounts on `hfm_mt5_demo_2`.
  - `deploy.sh` creates the new optional secret file empty once, as `bootstrap.sh` does.
- **Tests (`tests/trading/test_hfm_two_bridges.py`):**
  - Two emulated MT5 terminals: a buy on the second account goes to the second terminal only, and both accounts reconcile.
  - One MT5 account is refused for a second bridge.
  - Each token syncs only as its own bridge, and only the first feeds prices.
  - `test_migrations.py`: 0026 and its downgrade guard.
- **Not yet:**
  - The daily robot itself (S75).
  - The second MT5 terminal and bridge on the Windows VM.
  - The production token, written once the owner agrees.
  - The owner's second demo account.

## S75 — The daily gold robot on the second HFM demo (2026-11-10)

- **Why:** the owner chose a daily robot with 2,000 demo dollars (about 11 % risk a trade) on its own HFM demo account (S74). Its rule is the lab's Run 4 trial 11, as replayed, with no tuning. The lab found no proven edge, so this is a forward test.
- **Built:**
  - `gold/daily.py`:
    - The Turtle breakout on HFM's own daily candles. BUY or SELL on a close beyond the 55-day high or low; exit on a close beyond the 20-day low or high; HFM holds the stop at 2 × ATR(20); no take-profit.
    - One decision per daily candle and mandate, taken at the first fresh HFM price after it closed, and only once the stored price and HFM's status (R09, R10) are fresh too.
    - Sized in whole ounces by the loss at the stop. It never touches the hourly robot's account.
  - **Rule `gold_daily`** (`mandates.py`): on the second HFM demo account only, Automatic only, its risk per trade up to 15 %. Migration 0027 allows over 5 % for this rule only.
  - **The gold page:** a "Daily robot" card with:
    - its status;
    - the rule's levels now and what 1 ounce would lose at the stop;
    - START, with the owner's code (the amount, and a risk % suggested from today's range);
    - OFF;
    - its decisions.
  - **The self-test** reads its own account's bridge report (S74).
- **Tests (`tests/trading/test_gold_daily.py`, two emulated MT5 terminals):**
  - The rule's levels, exits and stop.
  - A breakout buys 2 ounces on the second demo with HFM's stop, decided once a day; the next day's close below the 20-day low closes it. The first demo is untouched, and the books reconcile.
  - The daily break decides nothing and loses nothing.
  - The rule is refused on the first demo, in Ask mode and above 15 %.
  - The owner's START and OFF on the gold page.
  - `test_migrations.py`: 0027 and its downgrade guard.
- **Not yet:**
  - The second MT5 and bridge on the Windows VM.
  - The production token.
  - The owner's second demo account, its contract check and START.
- **The owner's correction, the same day:**
  - The demo must start from **100 USD**, like the future real account, and grow only from its own results; "1:2" (take-profit at twice the risk).
  - The lab (Run 5) showed why this needs a Cent account (0.01-oz steps):
    - On a standard account, 1 ounce is the smallest trade, and 100 USD was gone by 2024-04-25.
    - On cent sizing at 2 % of the balance, 100 USD became 299 by 2026-11, after falling to 51 in 2024.
  - **Nothing is granted.** The release waits for the owner's answer: does myHF offer a Cent demo?
  - Cent (USC) money is still refused by the server (S55); a Cent demo needs that support next.
- **Also fixed:** two real-money lock tests in `test_live_locks.py` created a 30-day activation on the fixture's fixed date (2026-10-10). The banner reads locks on the database's real clock, so those tests failed on every branch from 2026-11-09. They now run at the real time.

## S76 — Everything at 100 USD, in one press (2026-11-10)

- **The owner:** "please fix all thing to 100". Their real account will start with 100 USD; the demo must not use more and must grow only from its own results, 1:2.
- **Found on production (read-only):** the hourly HFM demo robot had been restarted at 12:02 UTC with 10,000 (2 % = 200 a trade).
- **Built:** *Everything at 100 USD* on My Gold Auto-Trader. With the owner's code, in one transaction, it:
  - stops the HFM demo robots (HFM's smallest trade, 1 ounce, cannot be carried by 100 USD at 2 %; an open trade keeps HFM's stop-loss);
  - starts the robot with 100 USD on HFM's live prices in the simulation, from 0.01 ounce: 2 % a trade, take-profit at twice the risk, buying and selling, automatic.
  - It is shown until everything is at 100. Nothing is sent to HFM until a 100 USD Cent account is connected.
- **Test:** `tests/trading/test_gold_hundred.py`. With the HFM demo robot at 10,000, one press revokes it and runs 100 USD at 2 %, take-profit 2R, automatic.

## S77 — The owner's 100 USD rules in the robot (2026-11-10)

- **The owner's rules:**
  - 100 USD, at most 2 USD (2 %) a trade, a take-profit of 4 USD (1:2), at most 6 USD a day, a pause after 3 losses in a row.
  - No martingale, grid or rising risk.
  - The size from the stop distance and the contract, with spread, commission and slippage counted.
  - No trade without a correct size and stop.
  - Real money only after the tests and the examples.
- **Built in the 100 USD robot (`gold/sim.py`; SIMULATED, on HFM's live prices):**
  - `sim.costs`: an ounce's loss at the stop counts an estimated slippage of one spread at the entry and one at the stop's fill, and the commission both ways (HFM charged none on the owner's demo).
  - `sim.size` sizes on that, in 0.01-ounce steps, from the amount or the money left after losses, whichever is less, so the risk never grows after a loss.
  - The target is twice the whole risk of an ounce, costs included (1:2 in money).
  - `sim.day_room`: no trade whose full loss would take the day past its limit.
  - **The pause:** 3 losing trades in a row since it last ran on pause it until the owner switches it on again (and the owner is told).
  - **Not changed:** one trade at a time, and the 20 % drop stop.
- **Examples** (the robot's own sizing; HFM's hourly stops, 1.5 × H1 ATR, over the 30 days to 2026-11-09, 481 values; gold at 4,100, spread 0.35):

  | Case | Stop $/oz | Ounces | Standard lots | Max loss $ (costs incl.) | At the target $ | 1 oz on a standard account risks $ |
  |---|---|---|---|---|---|---|
  | calmest | 14.78 | 0.12 | 0.0012 | 1.86 | 3.72 | 15.48 |
  | quiet | 18.69 | 0.10 | 0.0010 | 1.94 | 3.88 | 19.39 |
  | typical | 22.08 | 0.08 | 0.0008 | 1.82 | 3.64 | 22.78 |
  | busy | 25.49 | 0.07 | 0.0007 | 1.83 | 3.66 | 26.19 |
  | wildest | 35.76 | 0.05 | 0.0005 | 1.82 | 3.64 | 36.46 |

  HFM's standard account trades from 0.01 lot (1 ounce), so the owner's 2 USD needs a Cent account (0.01-ounce steps).
- **Tests:** `tests/trading/test_gold_hundred.py`:
  - never above 2 USD, and the largest size that fits;
  - risk that never grows after a loss;
  - the 6 USD day ceiling;
  - 3 losses in a row pause the robot, and one loss after the owner switches it on again does not;
  - `tests/trading/test_gold_sim.py` updated to the costed sizes and targets.
- **Not done (needs the owner's real account and the live link):**
  - Real money stays off: no live adapter exists (ADR-034 lock 1).
  - **Checking the broker's confirmed stop-loss** against the 2 USD after each fill belongs to that link. So do Cent (USC) money and the account's own contract specification.

## S78 — The 100 USD robot isolated, and its release checklist (2026-11-10)

- **The coordinator's requirements** (pasted by the owner): an isolated 100 USD robot; no robot may control another's trades; the existing robot must remain unaffected; emergency stop; complete audit logs; a release checklist; live execution off until the owner authorises it.
- **Changed:**
  - *Start the 100 USD robot* no longer stops the HFM demo robots: it only creates the 100 USD robot's own account. (S76 had stopped them.)
  - The 100 USD robot now obeys the emergency stop and protection-only mode: no new trade, while open trades keep their stop and target.
  - Its start (owner) and its automatic pause after 3 losses (system) are written to the hash-chained audit.
- **Tests (`tests/trading/test_gold_hundred.py`):**
  - The robot starts isolated and never touches the HFM robot: both decide on the same candle, each for itself.
  - The emergency stop halts it.
- **Checklist:** `docs/reports/2026-11-10-release-checklist-100usd.md`, with every requirement's status, test, evidence and open defect.

## S79 — Robot controls: the owner's rules, profit goals and a safe shutdown (2026-11-11)

- **Why:** the P0 demo directive (2026-11-11) asks for:
  - configurable risk rules;
  - a profit goal (daily, session, long-term; measured on net realized, or net realized plus floating);
  - a safe shutdown at the goal and at the daily loss limit;
  - PAUSE and RESUME;
  - never touching another robot's trades.
- **Built:**
  - **`gold/controls.py`, migration 0028 `robot_controls`:** one row beside each HFM robot's immutable mandate, holding its rules and goals and its status: RUNNING, PAUSED, TARGET_REACHED or LOSS_LIMIT.
  - **Every change is in the hash-chained audit and told to the owner.** The audit actions are `robot.controls_set`, `robot.controls_changed`, `robot.<status>` and `robot.final_result`.
  - **In `hfm_demo._decide_one`,** after the rule's own exit:
    - The robot's own results are computed: today, the session, since START, floating, and losing trades in a row.
    - **The daily loss** (net realized) shuts it.
    - **A reached goal** shuts it.
    - **N losing trades in a row** pause it.
    - **When shut:** its waiting entries are withdrawn (approval revoked, proposal blocked), its own open trades are closed at market through the normal order path (broker-confirmed), and once it holds nothing its final net result is recorded. It never restarts by itself; only RESUME (owner's code) does, with a new session.
    - **When paused:** no entry; open trades keep HFM's stop-loss and take-profit.
    - **The day ceiling:** no entry whose full loss would take the day past the mandate's daily loss.
    - **The take-profit** is the owner's multiple of the whole risk: the stop distance, the 0.1 % limit margin and the fee both ways (1:2 in money).
  - **Portal:**
    - START creates the controls (pause after 3 losses, take-profit 2 × risk).
    - The HFM robot card shows the status, today's, the session's and the since-START net results, the goals, the losing streak, PAUSE, RESUME, and a form for the rules and goals.
    - Routes: `/gold/robot/rules` (code), `/gold/robot/pause`, `/gold/robot/resume` (code).
  - **Earlier robots:** a robot started before S79 has no controls and trades as before.
- **Tests:**
  - `tests/trading/test_robot_controls.py`:
    - the judgement of the loss limit, goals, streak and day ceiling;
    - **end to end on the MT5 emulator:** a daily goal reached on floating profit closes only this robot's 2-ounce buy at market at HFM (closing deal confirmed), then TARGET_REACHED, no new entry, the final net recorded, the audit trail, and books reconciled;
    - the owner's rules, pause and resume in the portal.
  - `test_migrations.py`: 0028 bounds and its downgrade guard.

## S80 — DEMO TRAINING MODE: the robots' trade data and reports (2026-11-11)

- **Built:** `reporting/gold_training.py` and the page `/gold/training` (with `/gold/training.csv`), labelled DEMO TRAINING MODE. It reads only the records the robots already keep; it neither trades nor changes a rule.
- **Per closed robot trade:**
  - the rule version and timeframe;
  - the signal (the decision's reasons), the regime (the hourly trend plus the volatility from the stop distance) and the session;
  - the spread at the decision, the stop and take-profit distances, the planned risk;
  - the net result after commission and swap, the R multiple, the entry slippage;
  - MAE and MFE from HFM's own 1-minute candles while open;
  - the holding time, and the AI opinion's provider and model in force.
- **The report:**
  - count, win rate, profit factor, expectancy (USD and R), average win and loss, largest drawdown;
  - the Sharpe ratio only with 20 trading days or more (otherwise it says why);
  - results by regime and by session;
  - the signals not taken in 90 days, by reason.
- **The page says it plainly:** collected trades are data, not learning; a rule changes only through a new version tested out of sample.
- **Tests:**
  - The report's arithmetic.
  - The real closed trade of the end-to-end goal test, with its entry, spread, target distance, MAE and MFE, net equal to the robot's final result, and versions.
  - The page and the CSV in the portal test.

## S81 — AI Configuration → API Connections: keys typed in the portal, tested end to end (2026-11-11)

- **The owner's choice:** keys are typed in the portal, encrypted. AGENTS.md now states this one exception to "secrets only in secret files"; ADR-014 has the addendum.
- **Built:**
  - `ai/keystore.py`: AES-GCM with a key derived from the server's `secret_key`, the provider bound in, the last four characters for the mask, one active key per provider, revocation, audit with the mask only. Only the worker decrypts, and the decrypted values go to the log scrubber.
  - `ProviderConfig.api_key` prefers the portal key; the gateway refreshes the keys before each call.
  - `ai/connection_test.py` and the job `ai.test_provider`: authentication, model, real inference, structured answer, each failure mode recorded (`ai_provider_tests`, append-only, migration 0029).
  - The page `/ai/connections` (ADMINISTER_SYSTEM): per provider, the key's source and mask, the selected model, the last test and the last successful one, latency and tokens, today's use and cost, and why it is not used. Adding or revoking a key needs the owner's code. The key field is a password field; nothing is kept in the browser.
  - The AI stays a second opinion: it may only stop a trade (the owner's decision of 2026-11-04).
- **Tests:**
  - `tests/integration/test_ai_connections.py`:
    - encryption, mask, audit without the key, the log scrubber;
    - binding: a key moved to another provider cannot be decrypted;
    - revocation;
    - the gateway sends the portal key only to its provider;
    - the test's five outcomes: success, invalid answer, refused key, timeout, rate limit;
    - the portal flow, where the key never appears again, plus a rejected format, an unknown provider (404) and a viewer (403).
  - `test_migrations.py`: 0029.

## S82 — The robot cockpit on the home page (2026-11-11)

- **Built:** `reporting/robot_panel.py` and a "Robot cockpit" section at the top of the command center, labelled "DEMO ACCOUNT · virtual money · real money OFF". For each running HFM demo robot it shows:
  - its status and why;
  - DEMO or NOT DEMO, from HFM's own report and the account kind;
  - HFM and MT5 connection;
  - balance, equity and the robot's amount;
  - today's net and the share of the daily loss limit used;
  - the session's net and the nearest profit goal's progress;
  - each open trade with its stop-loss at HFM, take-profit, floating result and what it can still lose, and their total;
  - today's trades.
- **Overall:**
  - the win rate and profit factor of the closed demo trades, linked to the training report;
  - the AI's approved model and last inference, flagged when not fresh, linked to API connections.
- **Buttons:** START DEMO (My Gold Auto-Trader's start form), PAUSE, RESUME (on the robot card, with the code), and EMERGENCY STOP (the existing kill switch).
- **Tests:** `tests/trading/test_robot_controls.py`:
  - the cockpit during the end-to-end trade (status, DEMO, connections, the open buy's stop 4,070.30 and target 4,168.52 at HFM, 60.00 at risk, the goal's progress, one trade today);
  - the home page's labels and buttons in the portal test.

## S83 — Admin → Broker Connections → HFM MT5: accounts managed in the portal (2026-11-11)

- **The owner's directive (2026-11-11):** connect, test, save, edit, disconnect, reconnect, select and assign HFM MT5 accounts (DEMO and REAL) from the portal, never touching the server. A REAL connection never enables trading. Do not disturb existing robots or positions.
- **Built:**
  - `trading/connections.py` and migration 0030:
    - tables `broker_connections`, `broker_credentials` (sealed), `broker_connection_events` (append-only) and `robot_assignments`;
    - `LOGIN` and `VERIFY` bridge commands.
  - `core/sealing.py`: AES-GCM with a key derived from `secret_key`, bound to the record.
  - Pages `/brokers` (accounts, robots, terminals), `/brokers/new` (the wizard) and `/brokers/{id}`:
    - the account from HFM: broker, server, login, type, currency, balance, equity, leverage, free margin, margin level, status, last synchronisation;
    - actions: test, save, edit, replace or revoke the password, disconnect or reconnect, the execution switch;
    - the history.
- **Terminals:** `hfm-demo`, `hfm-demo-2`, and `hfm-real` (read-only, no adapter, its own token `hfm_bridge3_token`).
- **Bridge 7:**
  - sign-in from the portal; says who is signed in;
  - the account checked again before every order (`expected_account`);
  - the take-profit sent with the entry;
  - the account's `trade_allowed`, margin level and everything open on it reported;
  - a read-only mode for the REAL terminal.
- **Safety:**
  - the type comes from HFM, never the form;
  - REAL only with its investor password; its execution switch is impossible (database constraint);
  - passwords never in a page, log, command row, audit record or bridge journal, and decrypted only to hand one sign-in to the bridge;
  - an already-signed-in account is only verified, never signed in again;
  - behind bridge 6 (today's VM), the demo already signed in on a terminal is verified from that terminal's own report, so the existing demo can be added and assigned before bridge 7 is installed;
  - switching, robot moves and disconnects are refused while positions or orders are open, unless the owner leaves them at HFM with their stop-loss;
  - START needs the Demo Robot assigned to a connected, HFM-verified DEMO account with execution on, shown above the button;
  - every new entry is checked again just before it is sent (`entry_problem`).
- **Take-profit at HFM:** held with the entry. The protection step leaves it to HFM and books HFM's close as the exit (`trade.closed_at_take_profit`).
- **Health** (`broker.health`, 30 s): OK, DEGRADED or DOWN, with incidents.
  - A terminal restarted signed out is signed in again with the saved password.
  - One refusal by HFM stops automatic sign-in and alerts the owner.
- **The gold robot's mandate** may now use either demo terminal's account (the one assigned to the Demo Robot).
- **Tests:** `tests/trading/test_broker_connections.py`, the real bridge program against MT5 emulators through the sync logic. The owner's ten scenarios:
  1. correct credentials, through the portal, with no password anywhere;
  2. incorrect password, with the advice and the terminal signed back in;
  3. wrong server;
  4. terminal down: DOWN, and an unanswered test said in words;
  5. network lost: DEGRADED, entries refused;
  6. reconnection: OK, incident resolved;
  7. restart recovery: signed in again, one refusal then no retries, alert;
  8. identity before every order: START refused without an assignment, the account shown, entries refused with execution off, the bridge refusing another account;
  9. DEMO/REAL from HFM: a REAL declared DEMO refused; REAL read-only, no execution, never handed a trading command; master password flagged CRITICAL;
  10. switching and isolation: refused with an open position, nothing sent; with "leave at HFM" the position is untouched.
  - Also: the take-profit held, taken and booked by HFM; the bridge-6 verification from the report; a fixed naming bug (an HFM close's exit order counted other orders when the trade code contained "-H").
  - In other test files: the migration test, the access matrix, and the START tests (which now assign the Demo Robot).
- **Not yet verified on the real MT5:**
  - bridge 7 on the Windows VM (replacing the bridge file needs the owner's yes);
  - the second and third MT5 terminals there;
  - the owner's own first test of each account in the portal.
  These are listed in the report; nothing is claimed as working on the real terminals until then.

## S84 — The take-profit held by HFM, proven on a real demo order (2026-11-11)

- **The owner's question (2026-11-11):** confirm that broker-held stop-loss and take-profit are both verified on actual HFM demo orders after bridge 7 is installed.
- **Built:**
  - **The test trade on the open demo account (S57):** the smallest buy now carries a take-profit 3 % above beside the stop-loss 3 % below, both sent to HFM (bridge 7). The owner approves it with their code, sees both in MT5, and approves the close; it is reconciled to the cent.
  - **The home page:** shows each open HFM trade's stop and take-profit exactly as HFM's own position record holds them ("none at HFM" otherwise).
  - **The approval packet:** now states how the venue handles the take-profit (`venue_terms.ProtectionTerms.take_profit`): HFM holds it with the entry; the robot watches it only for an older bridge.
  - **The trade check for a new demo** (`hfm-mt5-trade-2`): its buy carries a take-profit 3 % above, and a step checks "HFM holds the take-profit on the position" (bridge 7).
- **Note:** the test trade is refused while any system trade is open on the account ("close it first"). On the existing demo, the earlier robot's trade (ticket 1451365551) must be closed first, which only the owner may approve. The other route is the trade check on a second demo account on terminal 2.
- **Tests:**
  - `test_a_test_trade_goes_the_owners_way`: the take-profit at HFM, HELD, shown on the home page, the packet's wording;
  - `test_a_trade_cycle_on_the_demo_agrees_with_hfms_history`: the new step.

## S85 — The 1-minute rule with a measured probability, and practice trades the owner approves (2026-11-11)

- **The owner's directive (2026-11-11):** one XAUUSD robot on M1 with M5/M15 context; a calibrated probability before every trade with the bands 50 % (automatic), 30 % (ask) and below (reject); broker-held SL and TP; 100 USD reference with 2 USD risk and about 4 USD net; one connected prediction pipeline that records and scores itself; one clear screen. Then, knowing the measurement below: "Practice trades I approve".
- **Measured first (lab Runs 6 and 7, pre-registered):** with the owner's shape at 1 ounce the take-profit came first 26.9 % of the time on 2026 (break-even 33.3 %); the model's calibrated range is 26.1 % to 27.0 %; no signal reaches 30 %; the setup occurs about 36 times a day, lasts a median of 2 minutes and loses 0.39 USD on average.
- **Built:**
  - `gold/probability.py`: model `m1-prob-1` (a versioned constant with its evidence), the features, the setup, the owner's bands, the one trade shape and its arithmetic. Checked against the study on HFM's real candles: 99.94 % identical probabilities on 3,363 candles (largest difference 0.0003), every setup identical.
  - `gold/predictions.py` and migration 0031: a prediction per M1 candle and model (append-only), its outcomes from HFM's later candles (append-only), predicted against happened; and the owner's approvals in advance (`robot_tickets`, sealed, one waiting per robot, an hour's life).
  - `gold/hfm_demo.py`: rule `gold_m1` in the same engine. NO TRADE without an estimate; REJECTED below 30 % and ASK from 30 % unless an approval is waiting; AUTO from 50 %; PRACTICE labelled everywhere; the stop-loss and the take-profit inside the order; nothing with a bridge before 7; the robot pauses when HFM does not hold a protection.
  - `trading/execution/protection.py`: the CRITICAL incident for a take-profit HFM does not hold, ended when HFM holds it or the position is closed. `take_profit_state` now tells NONE from PENDING and UNSUPPORTED.
  - `trading/mandates.py`: rule `gold_m1` (HFM demo only) and its exposure cap of 50 times the amount.
  - START on the HFM demo grants `gold_m1`, sizes by the 1-minute shape (100 USD at 2 % is exactly 1 ounce; less is refused with the reason) and makes no self-test trades.
  - The dashboard's robot cockpit: direction and probability, the last decision, "Approve the next (PRACTICE) trade" with the code and "Withdraw the approval", what such a trade can lose and win and its average, today's remaining risk budget, prediction accuracy.
- **Fixed:** a trade HFM closed itself (take-profit, or by hand) now gets its post-trade review, so it counts in the robot's results and the training report.
- **Broker Connections, from the owner's first use (2026-11-11):** their existing demo landed on Terminal 2, which is not installed, so its test could not run.
  - The wizard no longer asks for a terminal: `connections.choose_slot` takes the terminal whose MT5 is signed in to the account, else a free installed one, else refuses saying what is in the way.
  - Test moves an account saved on a terminal that is not signed in to it to the free one that is (`_relocate`; nothing is sent to MT5), and verifies it there.
  - "Use this account for the Demo Robot": one press switches its DEMO execution on and assigns the robot.
- **Tests:**
  - `tests/unit/test_gold_probability.py` (5): bands, shape and arithmetic; the setup and its mirror; every "no estimate" case; the candle the study did not count; the live calculation against the study's streaming one.
  - `tests/trading/test_gold_m1.py` (9), the real bridge against the MT5 emulator: START at 100 with no self-test, a setup rejected and recorded, the approval in advance (one press, one trade), 1 ounce with SL 4098.40 and TP 4104.30 on HFM's position record, HFM's take-profit booked and counted; the missing-take-profit alarm and pause, and the robot's own close at the target; nothing with bridge 6; the bands at 62 % and 35 % with a test model; outcomes; predictions stored once and scored without a trade; the approval's one-at-a-time, lapse and seal.
  - Updated for the new START: four tests in `test_gold_hfm_demo.py` and `test_gold_sim.py`; the migration test for 0031; the access matrix.
  - `test_the_system_places_the_account_and_repairs_one_saved_on_the_wrong_terminal` in `test_broker_connections.py`.
- **Verified against HFM since S84 was released (read-only probe, 2026-11-11 15:12 UTC):** the owner's test trade T-20261111-X84R, ticket 1455469979, carries on HFM's own position record both its stop-loss 3,928.04 and its take-profit 4,171.01, sent inside the order through bridge 7.
- **Not verified against HFM yet:** a `gold_m1` trade on the real demo (it needs this release and the owner's START and approval); HFM closing a position at that take-profit, and its booking.

## S86 — A trade HFM closed is booked at once: no false stop alarm (2026-11-12)

- **What happened (2026-11-11 15:37 UTC):** the owner closed the S84 test trade from the phone. The stop-loss left with the position, as MT5 does. The system saw only that its stop was gone: it raised "protective order CANCELLED at the venue, not by COSMICTRADING", sent three replacement stops for a position that no longer existed (each refused by HFM) and raised a CRITICAL "protective order failed". The reconciliation booked HFM's deal three minutes later and ended both alarms. For the 1-minute robot that CRITICAL would also have paused it until the owner resumed it.
- **Built:**
  - `execution/protection.py`: in every cycle, before anything is decided about a position's stop, HFM's own deals that closed it (by a person in MT5, or by HFM at the take-profit) are booked as the trade's exit (`_book_venue_closes`; the same booking as the reconciliation's, once). The next cycle decides with the books as they then are, so a part still open keeps or gets its stop.
  - `execution/sync.py`: a stop that ended at HFM is not an alarm when HFM's deals say who closed the position and cover everything the entry still holds (`_closed_at_venue`). No such deal, a part still open, or the venue unreadable keeps the alarm.
  - `reconcile.adopt_venue_close` says whether it booked anything.
- **Not changed:** entries, sizes, stops, targets and the robot's rules. A stop that vanishes without a close in HFM's records still raises both alarms, and the robot still pauses on them.
- **Tests (the real bridge against the MT5 emulator):**
  - `test_a_hand_close_is_booked_at_once_and_raises_no_false_alarm` (`test_hfm_hand_trades.py`): it failed before the change with exactly the two alarms of 2026-11-11; now no alarm, one stop (CANCELLED), nothing sent to HFM after the close, the exit from HFM's deal, the trade's result written, the owner told once, the reconciliation clean.
  - `test_a_practice_trade_closed_by_hand_is_booked_at_once_and_the_robot_runs_on` (`test_gold_m1.py`): the 1-minute robot's practice trade closed by hand; the robot stays RUNNING and its result counts.
  - The take-profit test in `test_broker_connections.py` now also asserts that HFM's own close raises no "protective order" alarm.
- **Verified against HFM since S85 was released (read-only probe, 2026-11-12 08:09 UTC):**
  - Broker Connections on the real terminal: the owner's Test and Save of "cosmic". The system moved it to terminal 1 (MT5 there was signed in to it), bridge 7's VERIFY answered in two seconds, HFM reported a DEMO account at HF Markets (SV) Ltd., USD, and the connection is CONNECTED with health OK.
  - The forward test on HFM's real prices: 103 predictions in 103 minutes (one a candle), scored against HFM's later candles as they resolve (100 buy-side and 96 sell-side outcomes by then), no trade placed.
- **Not verified against HFM yet:** a hand close or a take-profit close of a system trade with this change (the emulator only); a password sign-in through bridge 7 (the owner's account was already signed in); a `gold_m1` trade on the real demo.

## S87 — An order within one second of its prediction: the fast lane (2026-11-12)

- **The owner's rule (2026-11-12):** when the robot predicts, the data is delivered and the trading request is sent at once, within one second.
- **Measured first (production, read-only, 2026-11-12):** the bridge's report every 2.2 to 3.3 s; the robot's decision on average 3.4 s after the candle closed; then up to 5 s for the trading cycle and 2 to 3 s for the bridge's next report. A prediction's order left 3 to 9 seconds after it.
- **Built** (the design and its reasons: ADR-028, addendum S87):
  - **Bridge 8** (`bridge/cosmic_mt5_bridge.py`): the fast lane in its own thread on a connection kept open (prices up a few times a second, orders down and sent to MT5 at once); `ttl_ms`; only the main thread ever calls MT5 (`serve`: the two network threads pass orders to it through a queue); the account read as of one moment; numbered commands and reports; timings.
  - **Server:** `/bridge/v1/fast` and `trading/bridge_fast.py` (migration 0032, table `bridge_fast`); the report's answer offers the lane; orders only, and only beside a fresh report of the demo account.
  - **The robot's step:** `gold/jobs.py` watches for a newly complete 1-minute candle ten times a second; the decision and its order are one step (`hfm_now`, `execution.execute_approved`).
  - **Late is never sent:** `decided_at` and `send_within_ms` on the intent; the adapter, the command's expiry and the bridge each refuse an order whose second has passed. The robot opens nothing while the fast path is not up (`hfm_demo.fast_path_problem`), before the owner's approval is used.
  - **Order of results and reports:** `mt5_bridge.reflects`.
  - **The step itself:** 150 statements and 17 connections from the decision to MT5 (about 185 before).
  - **Dashboard:** a "Speed" line on the robot's card: the rule, whether the fast path is up (and why not), the last order's measured time.
- **Fixed, found in production the same day (2026-11-12 13:04 UTC):** the owner's second approved practice trade (a sell, 1 ounce) was refused by the price check, "R10: mid 3936.20 outside approved band 3935.57–3936.17", and the approval was used up. Nothing was sent to HFM.
  - **Cause (S85's defect):** the risk checks read HFM's price from the stored quotes, which the reports keep every 15 s; the robot decided on the bridge's newest price, 0.36 away, and the 1-minute trade's band is 0.60 wide. The tests had kept the two prices equal by hand.
  - **Fix:** the price a 1-minute trade is decided on is stored as HFM's quote at the decision (`hfm_candles.record_quote`: HFM's own tick, its own time, under the day's fetch run), so the checks judge the trade by the price it was decided on. `test_the_trade_is_checked_against_the_price_it_was_decided_on` reproduces the refusal without the fix.
- **Found by the full check and fixed:** with the order's answer arriving on the fast lane ahead of the report, the trade check's clean-up read the report from before its own buy and left the position open (one run in three). The adapter now gives an order's answer only once the report read after it is stored (`_shown`); `test_an_ambiguous_buy_is_closed_by_the_trade_check` then passed 13 runs of 13, and the same-step test asserts the stored report shows the position when the order's step returns.
- **Measured on this workstation against the MT5 emulator** (not the real path): the decision takes about 0.45 s and the order reaches MT5 about 0.75 s later, most of it this machine's slower database round trips and processor. Production's database answers a statement in 0.7 ms and its processor ran the same Python workload in half the time (read-only probes, 2026-11-12); the estimate there is about half a second. **An estimate until a real order measures it.**
- **Tests:**
  - `tests/unit/test_mt5_bridge.py` (4 new): an order past its time is not sent, judged by the bridge's own clock; the fast lane's request, its order run at once and its result delivered once; the bridge's three threads as they run on the bridge computer, where only one calls MT5 and an order is sent while a report's request is in flight; `reflects`.
  - `tests/e2e/test_bridge_sync.py` (3 new): the endpoint's token; orders only and only beside a fresh demo report; never a non-demo account; a held request answers the moment an order waits.
  - `tests/trading/test_gold_m1.py` (4 new): the order at HFM in the same step as its prediction, on the fast lane, with both protections and its speed recorded, within the statement budget; a late order never sent; nothing opened with bridge 7, the approval still waiting; the robot decides the moment a candle completes.
  - `tests/trading/test_hfm_candles.py` (1 new): the fast lane's price completes a candle without waiting for a report, and is not used without a fresh report.
  - The migration test for 0032. The harness of every HFM test now runs both lanes of the real bridge program.
- **Not verified against HFM yet:** everything here on the real terminal. It needs this release and bridge 8 on the bridge computer (both need the owner's yes). Then: the lane's round trip and the report's timings are read from production, and the first practice trade records its real speed.

## S88 — A stop alarm of a trade that is closed ends by itself (2026-11-12)

- **What happened (production, 2026-11-12 14:25 UTC, before S86 was released):** the owner closed their test trade (T-20261112-E7JP) by hand. The stop-loss left with the position; two replacement stops followed (one refused by HFM, one blocked by the risk checks). The CRITICAL "protective order blocked by risk checks" was written a moment after HFM's deal had been booked, so the booking did not end it, and the portal can only acknowledge an alarm. It stood, saying the position was unprotected, for a trade that was closed. It never blocked trading (only security and accounting alarms do).
- **Built** (`execution/protection.py`):
  - each cycle, an open stop alarm (`protection_degraded`, `protection_blocked`, `unprotected_remainder`) of a trade that is no longer managed is ended once the trade's own books show it holds nothing (`_stop_alarm_over`: checked, not assumed);
  - the first two also end when a protective stop is acknowledged again. Until now only the venue's own close of the trade ended them.
- **Test:** `test_a_stop_alarm_of_a_trade_that_is_closed_ends_by_itself` (`test_hfm_hand_trades.py`): an alarm for an open trade stays; the booking of a hand close ends it; alarms written after the booking end at the next cycle with the reason.
- **Effect at release:** the alarm standing in production since 14:25 UTC ends at the first cycle.

## S89 — Unfinished candles are found at once: the fast lane's first real measurement (2026-11-13)

- **Released 2026-11-13 06:31 UTC:** S86, S87 and S88 (commit 5b2a175; full check 1,245 passed; staging 11 of 11, production 15 of 15, live trading disabled; schema 0032). Bridge 8 installed on the bridge computer at 06:32 UTC under the owner's "deploy and bridge 8" (version 7 kept beside it).
- **Verified in production after it (read-only):**
  - the stale CRITICAL of 2026-11-12 14:25 UTC ended at the first cycle (S88);
  - the robot's decision step takes 148 ms (worker log `gold_hfm_step`);
  - bridge 8 reports as version 8 with its numbering, and the fast lane connected.
- **Measured, and not good enough:** the fast lane's requests arrived every 2.4 s (median) instead of several a second, and the report every 4.2 to 4.8 s. The bridge's own snapshot takes under 1 ms; its round trip to the server outside the server's handling is about 375 ms.
- **Cause:** every price closes the candles before its own with an UPDATE that searched all of HFM's stored candles for the unfinished ones: 0.7 s for the 1-minute candles, 0.4 s for the 5-minute ones, about 1.2 s a price (1.8 million candles since the four-year history was stored on 2026-11-09). It had slowed every report since then, and the fast lane ran it on every new price. Searching only the last three days took 13 ms in all.
- **Built:** migration 0033, index `bars_unfinished` (the candles that are not complete). The closing statement is unchanged and exact at any history size.
- **Test:** `test_unfinished_candles_have_their_own_index`: the index and its condition, the closing statement's own condition, and the planner reading the index for it.
- **While it is not released:** the robot opens nothing and says why (the fast path is not heard from often enough for the one-second rule). No order can leave late.

## S90 — Bridge 9: three order lanes and a price lane (2026-11-13)

- **Released 2026-11-13 07:35 UTC:** S89 (commit caffff7; full check 1,246 passed; staging 11 of 11, production 15 of 15; schema 0033), under the owner's "deploy".
- **Measured in production after it (read-only):**
  - the search for unfinished candles: 4 ms (was about 700 ms for the 1-minute candles), through `bars_unfinished`;
  - the fast lane's request every 0.68 s (was 2.4 s); the report every 1.7 s (was 4.2 to 4.8 s);
  - the robot decided 0.65 to 1.5 s after a candle closed, median 0.83 s over 8 candles (3.4 to 4 s before S87); its decision step took 80 to 200 ms;
  - the round trip from the bridge computer to the server through the internet: 0.36 to 0.40 s that day (0.06 s the day before).
- **The owner's choice (2026-11-13):** both, lanes first: several lanes now, then a direct home-network link brought to them for approval.
- **Built:** bridge 9 (`bridge/cosmic_mt5_bridge.py`): three order lanes held for up to a second each on their own connections, started a third of a second apart, and a price lane every quarter of a second (ADR-028, addendum S90). No server change.
- **Test:** the threaded bridge test now runs the report, three order lanes and the price lane against the emulator: only the main thread calls MT5, each lane has its own way to the server, the holds are 1,000 ms and 0, and the order is sent once.
- **Not measured yet:** an order's own speed on the real path (`speed_*`): it needs a practice trade.

## S91 — The bridge's direct link on the home network (2026-11-14)

- **The owner's approval (2026-11-13):** the direct home-network link, as proposed: one restricted sign-in on the server, nothing new listening on the home network, the internet path as the fallback. Nothing on the server changes before their "deploy".
- **Also here:** the bridge tests wait for the bridge's next report itself, not for a fixed time (the full check of 2026-11-13 failed 1 of 1,246 on a busy workstation: a test waited 0.3 s and read the report from before; it failed 5 of 6 under deliberate load, and passes 4 of 4 under the same load now).
- **Built (ADR-028, addendum S91):**
  - **Bridge 10** (`bridge/cosmic_mt5_bridge.py`): `Link` keeps one `ssh` tunnel to the server (pinned server key, no command, no terminal; tied to the bridge's process on Windows; started again when it ends); `two_ways` sends each request on the link and over the internet the moment it fails; each request carries the measurements of its own path. Without `"direct"` in `config.json` it runs as bridge 9.
  - **Server:** `BridgeOnlyMiddleware` and `COSMIC_BRIDGE_ONLY_PEERS` (the relay's address reaches the bridge's two addresses only); an order's remaining time counted with the way of its own request (`_claim(way_ms=)`); the order's record and the dashboard name the path.
  - **Deployment:** `deploy/compose.bridge-link.yaml` (the relay, on the VM's loopback only), `deploy/vm/bridge-link.sh` (the sign-in: set up, check, verify, remove), `deploy.sh` (takes the handed-in key and address, production only) and `verify.sh` (four checks with the link on, one with it off).
- **Tested:**
  - **The drill** (`scripts/bridge-link-drill.sh`, a real sshd of the VM's release in throwaway containers): 65 of 65 steps. `deploy.sh` itself runs there as root with a stand-in for docker: a bad hand-in stops the release before anything is started; a good one switches the link on; the next release keeps it; a staging release ignores it; a removal leaves nothing. The bridge's own tunnel code carries a request, uses the internet path the moment the tunnel is killed, and brings the tunnel back by itself. The link reaches the relay; a command, a shell, a file copy, another port, a remote forward, a proxy, the same key from another computer, another key and a server showing another key are refused; a change sshd rejects is taken back without a reload; the admin's sign-in is as before; removal ends open connections and leaves nothing.
  - **On the bridge computer (2026-11-14, a temporary folder, removed afterwards; the bridge and MT5 untouched):** the tunnel process ends when the process holding it is killed by force (a loose one survives); the bridge's own tunnel command reaches the real server's sign-in step in about 0.1 s and is refused there, as the sign-in does not exist yet; a wrong pinned key is refused. With `ConnectTimeout` beside `ServerAliveInterval` that SSH client (OpenSSH for Windows 7.7) waited out the whole timeout at every start (5.1 s); the option was dropped.
  - **Small packets (a real sshd, one machine):** a request through the tunnel took 2.7 ms as a rule and up to 90 ms now and then; with `nodelay` on the relay and each request written in one piece, 1.6 ms and at most 2.2 ms.
  - **Automated:** the bridge's two-way posting, the tunnel command and its restart and back-off, a request on the link against a real HTTP server on the loopback (`tests/unit/test_mt5_bridge.py`); the relay's limits and an order's remaining time by path (`tests/e2e/test_bridge_sync.py`); the release guards (`tests/unit/test_deploy_artifacts.py`); the order's record and the dashboard line.
- **Not done yet:** released nowhere. Not measured: the link's own round trip and an order's speed on it (they need the release, bridge 10 on the bridge computer, and a practice trade).

## S92 — What is asked many times a second is found at once (2026-11-16)

- **Released before this:** nothing on the server. S90 was merged on 2026-11-16 (b0f81be; full check 1,246 passed) and **bridge 9 installed on the bridge computer at 07:53 UTC** under the owner's choice of 2026-11-13 (bridge 8 kept beside it; the bridge was back 15 s later, MT5 untouched).
- **Measured in production with bridge 9 (read-only, 2026-11-16):** a lane's request reaches the server every 0.16 s (0.32 s with bridge 8); the round trip over the internet that day 19 ms; no error in the web process, no alert, no position.
- **Found while checking the server after it (read-only):**
  - **"The latest quote" read every quote stored:** 0.19 to 0.37 s a call with 537,000 quotes, and four fifths of everything the database was seen doing. It is asked for every order's risk checks, for every open position and resting paper order in every trading cycle, and by most pages. Both indexes on `quotes` began with (instrument, source), so the newest by time could be read from neither. Not caused by bridge 9; it grew with every quote stored.
  - **"When was HFM's last quote stored"**, asked at every report of the bridge, read every HFM quote.
  - **"Does an order wait for this bridge?"**, asked every 20 ms by each held request (three since bridge 9), read every command ever sent: 705 full reads of the table in 6 s. With the status passed as a value, the plan a long-running process settles on is to read the table.
- **Built:** migration `0034_hot_lookups`: `quotes_latest` rebuilt on (instrument, source time) (its former columns are the unique constraint's own index, which stays), and `bridge_commands_pending` (the waiting commands alone). `latest_quote_statement`, `last_stored_statement` (the newest quote of each of HFM's instruments, one index entry each) and `waiting_statement` (the status written in the statement's text: `bridge_sync.PENDING`).
- **Tested:** `test_what_is_asked_many_times_a_second_never_reads_a_whole_table`: with 60,000 quotes and 5,000 finished commands, and the plans a prepared statement settles on, each of the three reads its index and neither table whole; the downgrade restores the old index. Timed on 540,000 quotes on the workstation: the latest quote 60 ms before, 0.11 ms after; HFM's last stored quote 114 ms before, 0.17 ms after.
- **Not measured yet:** the same on production (after the release), and what it does to the bridge's report (0.28 to 0.5 s each today) and to an order's own time.

## S93 — The direct link and the fast lookups in production; the link's removal made sure (2026-11-17)

- **Released 2026-11-16 09:12 UTC, under the owner's "deploy":** S91 and S92 (commit c82af63; full check 1,261 passed; staging 11 of 11; production 19 of 19, the four bridge-link checks among them; schema `0034_hot_lookups`; live trading DISABLED). The release itself set the link's server side up from the key and the address handed in.
- **Bridge 10 on the bridge computer at 09:13:54 UTC, with the link on** (bridge 9 kept beside it; MT5 untouched; no position was open). Tried first from there with the staged file's own tunnel code: the tunnel up in 0.64 s; through it the sign-in page and the health check answered 404 and the bridge's address 401 without a token.
- **Measured in production (read-only), from 2026-11-16 09:15 to 2026-11-17 05:00 UTC, 1,125 one-minute candles:**

  | What | Before | After |
  |---|---|---|
  | Round trip between the bridge and the server | 19 ms that day over the internet (370 ms on 2026-11-13) | 5 ms on the link (median; every request on it) |
  | The bridge's report, one request | 0.28 to 0.5 s | 0.06 to 0.13 s |
  | "The latest quote", one call | 0.19 to 0.37 s | 3 to 4 ms |
  | Rows the database fetches a second | about 410,000 | about 1,200 |
  | The robot's decision after the candle closed | median 0.50 s, p90 0.73 s | median 0.45 s, p90 0.73 s |

  - **The tunnel:** one SSH session, up for the whole 19 h 45 min; no fallback to the internet path was needed. No error in the web process or the worker.
  - **Where a candle's time goes:** HFM's first price of the new minute is stored a median 0.35 s after the minute turns (p90 0.62 s: HFM's own pace plus the price lane's quarter-second step); the robot has decided a median 0.09 s after that (p90 0.14 s, p99 0.18 s; 1,116 of 1,125 within 0.25 s).
  - **A candle decided 20 s late (2026-11-16 13:43 UTC)** was HFM sending no gold price from 13:43:18 to 13:44:19; the robot decided 0.09 s after the next price came. The candle before each daily break is decided when the market's pause is seen (33 s).
- **Not measured yet:** an order's own speed (`speed_*`). No order has been placed since the release; it needs the owner's approval of a practice trade.
- **Built here: the link's removal ends what runs as its sign-in.** `bridge-link.sh --remove` asked the sign-in's processes to end and deleted it; one that did not end kept running under a user number the next new sign-in could be given (on the server, systemd gives every sign-in a manager of its own that outlives the connection). It now removes the key first, asks, waits, ends what is left, and deletes the sign-in only when nothing runs as it. The drill has a process that ignores being asked to end: it failed there before the change (2 left running) and passes now; 67 of 67 steps. Not released; it matters only when the link is removed.
- **Open:** candle requests (RATES, about every 12 minutes) share the bridge's one MT5 thread with orders; how long one holds it is not measured.

## S94 — Bridge 11: the fallback takes over within about a second (2026-11-17)

- **What happened (read from the bridge computer's log and event log, and the server's records):** on 2026-11-17 at 02:09:13 UTC the bridge computer's network paused for about six seconds while Windows installed a Defender security update (02:08:55 to 02:09:19; such updates come about twice a day, and the one of 2026-11-16 09:59 UTC disturbed nothing). A request on the link got no answer within its 3 seconds; the link was carrying again at 02:09:21.
- **What was wrong here:** each lane then sent its request over the internet path on a connection that had lain unused for the 19 hours the link had carried everything, long dropped somewhere on the way, and waited the fixed 15 seconds for an answer. The four lanes carried nothing from 02:09:13 to 02:09:34. The report kept arriving (prices every second or so; the server stored HFM's quotes at 02:09:11 and 02:09:27 as always), no order was waiting, and the robot uses no approval while the lanes are silent; a setup in those 21 seconds would have been passed over.
- **Built, bridge 11 (the bridge program only):**
  - **A kept connection unused for more than 20 seconds is not used again** (`KEPT_FRESH`): the request opens a new one.
  - **An answer is waited for as long as the request may be held, and a path's patience more:** on the link 1 second (it was 2), over the internet 4 seconds (it was 15 whatever the hold). So a silent link is left after 1 to 2 seconds, and a dead connection on the internet path costs at most 5.
- **Tested:** the night's failure with real connections (a server that answers a connection's first request and swallows the rest): bridge 11 opens a new connection and is answered at once; a connection dead although just used gives up after its hold and patience; a link that takes connections and answers nothing is left within its patience and not tried for the next seconds (`tests/unit/test_mt5_bridge.py`, 32 passed). The drill with bridge 11's code: 67 of 67.
- **Not done yet:** not installed on the bridge computer (it needs the owner's yes; one restart of the bridge of about 15 seconds; no server release).
- **For the owner to decide later:** the daily Defender update on the bridge computer runs at 02:09 UTC, in gold's trading hours; it could be moved into gold's daily break (22:00 to 23:00 UTC).

## S95 — Bridge 12: a held window never stops the bridge (2026-11-17)

- **The outage (read from the bridge computer and the server, read-only):** the bridge's fast lanes stopped at 05:19:17 UTC and its report at 05:59:08 UTC; it was down until 08:39 UTC (3 h 20 min for the lanes). No position was open, no order waited, and the robot opens nothing while the lanes are silent. The server raised "Bridge hfm-demo not reporting", "venue unreachable" and a CRITICAL connection alarm at 06:00 to 06:02 UTC.
- **Cause:** the bridge's console window took no lines. Windows holds a console program that writes while text is selected in its window (QuickEdit). Every thread of the bridge that then wrote a line stopped inside that write, all others waiting behind it for the same handler: the lanes when they first wrote (05:19), the report when it did (05:59). The python process used no CPU; after it was stopped, the start script itself could not write its next line, so it never started the bridge again, and the scheduled task, seeing it still running, started nothing either.
- **Restored at 08:39 UTC** by ending the held start script and running the bridge's scheduled task; **bridge 11 was installed in the same step** (the owner's "yes"; its full check passed, 1,264; backup `cosmic_mt5_bridge.py.v10-before-v11`). Reports and lanes at once, on the direct link (round trip 4 ms).
- **My miss:** at 05:41 UTC I read the bridge's log and reported the night's disturbance, but did not check the server's view of the lanes, which had then been silent for 22 minutes.
- **Built, bridge 12 (the bridge program only):** every line still goes to `bridge.log` at once; lines for the window go through a queue of 500, written by a thread of their own. While the window takes no lines, they wait, then are dropped; `bridge.log` says once that the window takes no lines and what to do (press Esc in it). No bridge thread ever writes to the window. A handler's own failure is no longer printed to the console.
- **Tested:** with logging as bridges 1 to 11 set it up, a thread writing to a held window stops (reproduced); with bridge 12, four threads writing 400 lines each to a held window all finish within seconds, `bridge.log` has all 1,600 lines and the note once, and the window shows lines again once it is free (`tests/unit/test_mt5_bridge.py`, 34 passed).
- **Not done yet:** bridge 12 is not installed (it needs the owner's yes: one restart of about 15 seconds).

## S96 — A silent fast lane beside a reporting bridge is an alert (2026-11-17)

- **Why:** on 2026-11-17 the bridge's lanes stopped at 05:19 UTC and its report only at 05:59 UTC. For those 40 minutes the robot could open nothing (an order must leave within a second) and no alert said so; the dashboard's *Speed* line did, for whoever looked.
- **Built (server):** the freshness check (every 2 minutes) also looks at the fast lane of each bridge that reports: a bridge that has a lane (it used one, and its version is 8 or later) and whose lane has not asked for 60 seconds raises "Bridge hfm-demo: the fast lane is silent" (WARNING, DATA), with what to do; it ends by itself when the lane runs again (`market/jobs._lane_freshness`).
- **Tested:** `test_a_silent_fast_lane_beside_a_reporting_bridge_is_said`: the lane's requests stop reaching the server while the report goes on; no alert at 30 s, the alert at 75 s, ended when the lane runs again; none for a bridge before version 8.
- **Not released:** it needs the owner's "deploy".

## S97 — BUY and SELL side by side on the home page (2026-11-17)

- **The owner (2026-11-17):** "why the probability of trading is only sell … I need the prediction for buy and sell".
- **What it was:** the model has always estimated both directions at every 1-minute candle. The home page led with one: the trends' direction and that trade's probability (for example "DOWN · SELL 26.9 %"), with BUY and SELL in small print.
- **Built:** the tile is now three: the market's direction (the 15- and 5-minute trends, and which setup the robot waits for), and one tile each for BUY and SELL with:
  - its probability that the take-profit comes before the stop-loss;
  - what the owner's rules make of it (opens by itself, asks, NO TRADE), with break-even;
  - its entry limit, stop-loss and take-profit at HFM's price of that prediction;
  - what one ounce ends at on average at that probability.
- **No change to how the robot decides or trades.**
- **Tested:** `test_start_with_100_runs_the_1_minute_rule_and_a_practice_trade_needs_my_approval` reads both tiles, with their prices to the cent and the average (−0.39 an ounce at 26.8 % and 26.9 %).
- **Not released:** it needs the owner's "deploy".

## S98 — The TEST robot: a forward test of the lab's best candidate on the second demo (2026-11-17)

- **The owner's choice (2026-11-17, AskUserQuestion):** "Cent demo, 2 USD a trade": forward-test, on demo money only, the best candidate of the gold lab's 24 pre-registered trials (Run 8, trial 24, BUY side: +0.18 R a trade over 4 years, but the whole rule did not beat random timing and lost slightly in 2026: not an edge, a test).
- **Built:**
  - `gold/trend_buy.py`, the rule exactly as pre-registered: BUY when the 4-hour and 1-hour trends are both up and the 15-minute RSI(14) has just crossed up through 50 with the close above its EMA(21); stop 2 × ATR14 of the 15-minute candles, take-profit twice that (1:2), out after 24 hours; no entry when the spread is over 5 % of the stop. Its 4-hour candles are built from HFM's hours. **Replayed over the same 4 years with the windows the robot loads, it gives the study's 1,580 BUY signals, identical.**
  - `gold/trend_test.py`, the robot (rule `gold_trend_buy`, labelled TEST): once per 15-minute candle, on the second HFM demo account only and automatic (`mandates.grant` refuses anything else); one trade at a time; the stop and the target travel with the order and are held by HFM; closed after 24 hours; sized in the account's own volume steps read from its own terminal's report, within the mandate's loss a trade; the owner's daily loss and pause after three losses (`gold.controls`); the order sent in the same step, only while that terminal's fast lane is up. It runs in the robot step after the daily robot (`gold.jobs.test_now`).
  - The two-terminal test harness can run each terminal's fast lane.
- **Tested** (`tests/unit/test_gold_trend_buy.py`, `tests/trading/test_gold_trend_test.py`): the reading, the 4-hour candles, the prices and the cost floor, the size; on two MT5 emulators a BUY on terminal 2 with its stop and target at HFM, reconciled, closed after 24 hours, terminal 1 never touched; on a standard account (1 ounce at least) the owner's 2 USD buys nothing and the robot says the test needs a Cent account; the grant only on the second demo, automatic.
- **Found, and left for S99 (Cent support):** the risk checks judge every HFM gold order by the instrument's rules, which come from terminal 1's standard account (1 ounce at least, a 1-ounce grid), so a Cent account's 0.15-ounce order would be refused. A Cent account needs its own instrument rules (its own venue and instrument, as the paper `HFM_CENT` mirror has) and its money read in US cents. That waits for the owner's Cent demo, whose real specifications decide it.
- **The owner's controls (part 3):** a *TEST robot* block on My Gold Auto-Trader (`/gold/sim`): its trends and 15-minute momentum now, the account's smallest trade read from its own terminal, its last decisions; **START** with the owner's code on their 100 USD rules (100 USD, 2 USD a trade costs included, 6 USD a day, a pause after three losses in a row; whatever ran on the second demo is replaced), **OFF** without a code (an open trade keeps HFM's stop-loss and target). On a standard second demo it says at once that the test needs a Cent account. Tested: `test_the_owner_starts_and_stops_the_test_robot_on_the_gold_page`.
- **Released 2026-11-17 15:01 UTC** (9206364, with S96, S97 and S99).

## S99 — The HFM demo kept at 100 USD: the owner accepts HFM's balance; gold on margin, demo only (2026-11-17)

- **What happened (production, read-only):** between 11:05 and 11:15 UTC the HFM demo's balance went from 100,136.42 to 236.42 and then 100.00, set by the owner in myHF (they then sent its login and server as the account to use). HFM's balance deals never reach the system (the bridge reports gold's deals only), so the books kept 100,136.42 (20,000 managed, the rest the owner's outside the system), every reconciliation since 11:10 UTC failed on the balance alone, and a CRITICAL alert blocked new exposure on the account. Nothing was open.
- **The owner's choice (AskUserQuestion, 2026-11-17): "Keep it at 100 USD".**
- **Built:**
  - `trading/venue_balance.py`: the owner **accepts HFM's balance** for an HFM demo account, only while nothing is open (at HFM and in the books) and only when its latest check failed on its money alone. The managed money becomes HFM's balance when that is lower, or stays as it was when HFM holds more (the rest kept as the owner's, outside the system's money); either way the books then equal HFM's balance. One balanced ledger transaction (`ADJUSTMENT_RECONCILE`), audited (`account.venue_balance_accepted`); the worker checks the account again at once.
  - **Gold on margin, demo accounts only** (`policy.margin_venues`, `VenueMargin`, `margin_for`): a CFD on a listed venue may be held at up to `max_leverage` times the account's equity (capped at 50 in code, the 1-minute robot's own exposure cap), and only that share of its value is held back from the free cash (R06, R07). Only `SANDBOX` accounts, by a code constant: real money stays fully paid; the spot rule (`max_leverage` 1) is unchanged. A trade still risks only its stop (R19, the owner's 2 USD); a jump past the stop can cost more.
  - **The owner's button** on the home page (with their code): it shows what HFM holds against the books, what accepting does, and the margin it turns on (HFM, at most 50 ×, a new risk-policy version with the reason).
- **Tested:** `tests/trading/test_hfm_balance.py` (the balance set to 100 at the emulated HFM; the check fails; the home page asks; accepted with the owner's code; the books hold 100; the policy holds HFM at 50 × for demo only; audited; the worker's check queued; the check then passes; nothing to accept twice), `tests/unit/test_risk_engine.py` (1 ounce of gold at 4,100 on a 100 USD demo: refused fully paid, passed on margin at 41 ×; 2 ounces refused at 82 ×; a LIVE account stays fully paid; never spot, never an unlisted venue; the cap of 50).
- **Released 2026-11-17 15:01 UTC** (9206364); the owner accepted HFM's balance at 15:03 UTC: the reconciliation passes, the books hold 100.00, HFM margin 50 × for demo only (policy version 5), no open alert (read-only check, 2026-11-18).

## S100 — R08's high-water mark restarts at an accepted balance (2026-11-18)

- **Found (production, read-only, 2026-11-18):** after the owner's acceptance, R08 measured the 100.00 against the account's best snapshot ever, 20,105.09 from the old money: "drawdown 99.50% reached limit 10%". Every new trade on the 100 USD demo would have been refused. None was refused yet: no signal had passed the owner's 30 % threshold since the acceptance (824 decisions, all WAIT).
- **Fixed:** `context_builder.loss_history` counts the highest equity snapshot only from the money's latest restart (`money_restarted_at`: an accepted venue balance, `ledger.BALANCE_ACCEPTED`, that moved CASH), a minute after it (a valuation taken while it was being booked may still hold the old money). The old money's best is no drawdown of the new money; with `before` the history stands as it stood (the rehearsal's replay). The losing streak is the trades' own and carries on. An acceptance that leaves the managed money unchanged (HFM holds more) keeps the history.
- **Tested:** `tests/trading/test_hfm_balance.py`: a best of 20,105.09 before the acceptance and one taken while it was booked are not counted; before it, the history is as it was; after it, R08 passes with drawdown 0.00 %. Without the fix the test fails on the 20,105.09.
- **R08's limits at 100 USD, the owner's choice (AskUserQuestion, 2026-11-18: "20 % and 10 in a row"):** the policy's 10 % below the best (10 USD at 100) and 4 losses in a row (the account already had 2) stopped every new trade before the owner's own rules (2 USD a trade, 6 USD a day, a pause after 3 losses), and nothing restarts them but a change of the policy.
  - `policy.hundred_limits`: R08's limits below 20 % and 10 in a row, raised to them; a limit set higher is never lowered.
  - The home page says so while a robot of at most 100 USD runs (the robot's amount, the limits now in USD, the account's losses in a row), with the owner's button, with their code: a new policy version with the reason; everything else in the policy unchanged. The policy is shared: the limits apply to every account; real money stays off.
  - Tested: `tests/trading/test_hundred_limits.py` (no notice without a 100 USD robot; the notice's figures; the button; nothing left to raise twice; only the two limits change; never lowered). The viewer-refusal test now lists the gold buttons of S98–S100.
- **Released 2026-11-18 07:13 UTC** (9239597); the owner pressed the button at 07:27 UTC (risk policy version 6: 20 %, 10 in a row; read-only check: R08 passes, drawdown 0.00 %).

## S101 — The free AI's second opinion within Groq's free limits (2026-11-18)

- **The owner asked (2026-11-18)** why the 1-minute prediction stays near 27 % and never trades, and for the prediction, its data and the AI to be checked. Read-only on production:
  - **The prediction works and is honest.** 5,428 predictions in 7 days (one a minute while gold trades), 26.5 % to 27.0 %; 9,286 of them resolved against HFM's own prices: predicted 26.8 %, happened 26.9 % (BUY 25.4 %, SELL 28.5 %). Break-even at 1:2 is 33.3 %: a 1-minute trade at a 2 USD stop loses 0.38 an ounce on average (HFM's spread, 0.34, is 18 % of the stop). By the owner's rules (30 % ask, 50 % automatic) it opens nothing, as designed (model `m1-prob-1`, lab Run 6).
  - **The data are live:** HFM's price within a second (the direct link), a prediction every minute, the spread as measured.
  - **The AI's second opinion mostly failed:** 15 answers of 358 requests in 24 hours. Groq (`openai/gpt-oss-120b`) refused 849 of 1,473 requests in a week (HTTP 400: its reasoning counts against the answer's 700-token limit, and answers averaged 640, so the JSON was cut off) and rate-limited 464 (each refusal was asked again a minute later; at about 1,700 tokens a request the free plan's 200,000 tokens a day were gone in hours). OpenRouter's two approved free models answer HTTP 404 (withdrawn); Gemini's model was missing from its list at its last test (2026-11-11). The AI only ever stops a trade, so none of this kept a trade from opening.
- **Fixed:**
  - `ai/adapters/openai_compat.py`: Groq's GPT-OSS models are asked for `reasoning_effort: low` without the reasoning in the response (Groq's "Reasoning" docs, read 2026-11-18); a refusal records the provider's short error code (`request refused HTTP 400 (json_validate_failed)`), never its message or what was generated.
  - `ai/gold_opinion.py`: one request every 14 minutes, answered or not (the last request in `ai_usage`, not only the last answer), about 170,000 tokens a day for the 23 hours gold trades; the answer's room 1,200 tokens.
- **Tested:** `tests/unit/test_ai_adapter_requests.py` (the request to Groq's GPT-OSS; other models and providers unchanged; the refusal's code and nothing generated), `tests/trading/test_gold_ai.py` (a refused request is not repeated within 14 minutes, then is; fails without the fix).
- **For the owner, not code:** the Groq attestation records 1,000 requests a minute and 2,000 a day; Groq's free plan for `openai/gpt-oss-120b` is 30 a minute, 1,000 a day, 8,000 tokens a minute, 200,000 a day (its rate-limits page, 2026-11-18). OpenRouter's two free models need replacing (Admin → AI Configuration).
- **Released 2026-11-18 08:48 UTC** (3c008a0). The first request after it (08:57 UTC) was answered: 988 tokens read, 288 written (640–700 before), 0.8 s; Groq's circuit closed again.

## S102 — Robot A, the TEST robot, in the simulation at 100 USD (2026-11-18)

- **The owner's master specification (2026-11-18)**, after myHF offered them no Cent demo (only Premium, Contest and Zero, all with a 1-ounce minimum for gold; the connected demo's own report: 0.01 lot of 100 oz, step 0.01 lot, tick 0.01, stops level 0, market execution, fill-or-kill, swap long −70.99 a lot, short 0, triple on Wednesday): Robot A at 100 USD, 1 USD a trade preferred and 2 at most, 4 USD a day; a trade the broker's smallest size cannot fit is refused, never forced; three modes (SIMULATED, DEMO, LIVE) kept apart; no capital raised to 1,000; the strategy not changed silently; the two robots never merged.
- **Built:**
  - Migration `0035_sim_rule`: `gold_sim_accounts.rule` (`gold_sim` or `gold_trend_buy`, set at the start, never changed: the existing guard lets only the status change) and `gold_sim_decisions.evaluation` (the table stays append-only). The downgrade refuses while an account trades the TEST rule.
  - `gold/sim.py`: accounts of one rule never stop, decide for or show as those of the other (`running_accounts`, `active_accounts`, `create`, `resume` by rule; the gold page and the home page show the gold reading's simulation as before). An approved trade of the TEST rule takes the rule's own target (2 × the stop distance from the fill).
  - `gold/trend_sim.py`: Robot A on HFM's live prices, SIMULATED. The TEST rule unchanged (`trend_buy`, decided once per 15-minute candle at the first fresh HFM price, acted on at that price; BUY only; out after 24 hours); 100 USD, 1 USD a trade, 4 USD a day with the open trade's loss, HFM's trading day, a pause after three losses in a row; one trade at a time. Before each trade it records the probability of winning (36.6 %) and losing (54.6 %), measured on the rule's own 372 trades (lab Run 8), the expected reward, loss and value at the size, 1:2, the confidence (LOW: a candidate), the reasons for and against (the AI's latest opinion shown as information: the rule is tested as measured), and what the connected HFM demo would need (its own step from its report: 1 oz, about 13 USD at the stop, refused there). Its probability and expected value are those of markets as volatile as the one it trades in (the lab's report of its 372 trades by stop distance, in thirds: calm under 9.46 won 44.4 %, +0.369 R; normal 34.7 %, +0.166 R; volatile from 15.26 won 30.6 %, −0.002 R), with 2026's record beside it (29.4 %, −0.11 R): gold in November 2026 is volatile, where the rule made nothing. The owner's bands on that probability: 30 % to 50 % asks the owner (portal approval with their code; Telegram tells). The day's count: trades completed against the target of 10, the signals, and why the others did not trade (the rule finds about 0.36 a day; never forced). Gold's price step is read from the connected terminal's own specification.
  - The gold page: Robot A's block (START with the owner's code, audited; OFF without one; switched on again after a pause with the code; the trade it asks about with its reasons; the day's count; its last decisions). The worker decides for it in the gold simulation's tick.
- **Tested:** `tests/trading/test_gold_trend_sim.py` (it asks before a buy of 1 USD with its evaluation and the demo's verdict; once a candle; the other simulation keeps running and untouched; approved, the rule's levels and a size within 1 USD with costs; out after 24 hours; the day's count; the bands; START, the approval and OFF on the page, audited), `tests/integration/test_migrations.py` (0035: the rule's values, never changed, the evaluation, the refusing downgrade), the viewer-refusal test (the two new buttons).
- **Released 2026-11-18 11:59 UTC** (7f28c2e, with S103 and S104).

## S103 — The reports of the owner's specification (2026-11-18)

- `docs/reports/2026-11-18-robot-a-hfm-and-backtest.md`: the connected HFM account's gold specification (from its terminal's report), Cent availability (no Cent demo offered; a live Cent account unconfirmed for gold), Robot A's design and why it is simulated, its backtest with every figure section 15 asks for (lab Run 8 trial 24 BUY, re-reported unchanged: 372 trades, +0.177 R, t 2.41, profit factor 1.11, max drawdown 22.6 R, 9 losses in a row, Sharpe 1.2; by year with 2026 at −0.11 R; by volatility with volatile markets at −0.002 R; at spread 0.50 +0.066 R), Robot B's live calibration (26.8 % predicted, 26.9 % happened on 9,286 outcomes), the risk tests, the known limitations and the remaining work. The lab's log records the re-report as a report, not a trial.

## S104 — Robot A's rolling record of its last 20 and 50 trades (2026-11-18)

- **The owner's section 8:** the frequency follows demonstrated performance; a high-performance mode above 80 % won over at least 50 trades with a positive expected value; never more risk; a negative expected value reduces or pauses. Robot A's panel now shows its last 20 and 50 completed trades (`trend_sim.window`, `performance`): trades, the share won, the profit factor, the expected result a trade (USD, and in units of each trade's risk at its stop), the worst drop of the running result, the net; swap included. And the mode in plain words: NORMAL until 50 trades; CAUTION when the expected value over them is not positive (each trade still asks the owner; three losses in a row pause it; 20 % below its best stops it); HIGH PERFORMANCE above 80 % with a positive expected value, which changes nothing: the risk a trade stays the same, and the rule already decides at every 15-minute candle. A 1:2 rule makes money from about 34 % won, so 80 % is not expected.
- **Tested:** `tests/trading/test_gold_trend_sim.py` (the figures on known trades; the last 20 only; each mode's words; the record on the gold page).
- **Released 2026-11-18 11:59 UTC** (7f28c2e), with S102 and S103 (migration 0035).

## S105 — Robot A trades by itself once the owner approves in advance (2026-11-18)

- **The owner (2026-11-18):** "I don't approve every time: if one time I approve, when the prediction happens based on that rule, automatically start the trade … with your idea."
- **Built:** `trend_sim.set_permission` and the gold page's "Approve once: Robot A trades by itself" (the owner's code; audited `gold_sim.test_robot_auto_on`) and "Ask me before each trade again" (no code; audited). Only the permission changes (a new settings row; the settings stay append-only): the money, 1 USD a trade, 4 USD a day, the pause after three losses and the 20 % stop stay. With it, a BUY of the rule opens by itself, said so in its record and on Telegram.
- **The safety rule kept (my proposal, from the owner's own section 5: automatic only with a positive expected value after costs):** it opens by itself only where its record in markets like that moment made money (calm +0.369 R, normal +0.166 R a trade); in volatile markets (−0.002 R; gold in November 2026) it still asks, and says why (`trend_sim.asks_why`). The owner may ask for it to be dropped.
- **Tested:** `tests/trading/test_gold_trend_sim.py` (approved once: a normal-market BUY opens by itself with the rule's levels and the owner's limits; a volatile-market BUY asks and says why; the page's switch both ways, audited), the viewer-refusal test (the two new buttons).
- **Released 2026-11-18 13:46 UTC** (3768a68); the owner approved Robot A's trades in advance at 14:06 UTC (read-only check: permission AUTO; 1 USD a trade and 4 USD a day unchanged).

## S106 — Robot A sells in falling markets too (2026-11-18)

- **Why:** gold fell from 3,883.67 (3 days before) to 3,775.51; all of Robot A's decisions since its start (10 by 14:23 UTC) were "the 4-hour trend is DOWN and the 1-hour DOWN: BUY only when both are UP". The owner asked why no trade, and chose (AskUserQuestion, 2026-11-18) "Add the SELL side".
- **The rule's mirror, exactly as pre-registered** (lab Run 8 trial 24, family C, SELL side): both trends DOWN, the 15-minute RSI(14) just crossed down through 50 with the close below its EMA(21); SELL at HFM's bid, the stop 2 × ATR14 above, the take-profit twice as far below, out after 24 hours at the ask. `trend_buy.read(..., sell=True)` and `levels(..., side)`; read only for Robot A (the TEST robot on the demo reads BUY only, as before). Its signals on the 4 years equal the lab's: 2,512 and 2,512, identical (BUY 1,580, SELL 932; parity106.py, 2026-11-18).
- **Its own record before each trade** (the lab's report of 2026-11-18 on its 224 trades): won 31.2 %, +0.030 R a trade (t 0.32: about break-even, no evidence of an edge); by volatility (its own thirds): calm under 12.16 won 32.4 %, +0.059 R; normal 12.16 to 17.47 won 26.7 %, −0.170 R; volatile from 17.47 won 34.7 %, +0.200 R (75 trades, not reliable); 2026 32.6 %, +0.046 R. The owner's bands on it: in normal markets (26.7 %) a SELL is rejected; elsewhere it asks, or, approved in advance, opens by itself where that side's record made money.
- **The owner's running account** (started before, selling off in its settings) sells from its next decision: a new settings row and an audit event (`gold_sim.test_robot_sell_added`), once. New accounts sell from the start.
- **Tested:** `tests/unit/test_gold_trend_buy.py` (the mirror only when asked for; a SELL's levels), `tests/trading/test_gold_trend_sim.py` (a normal-market SELL rejected; a volatile-market SELL opened by itself at the bid with the stop above and the target below, closed at the ask after 24 hours; an earlier account sells from its next decision, recorded once).
- **Released 2026-11-19 05:21 UTC** (bd26754, over the Cloudflare path: the home network did not reach the server from the workstation). Robot A's next decision (05:30 UTC) turned its selling on, audited once; the first one read "the 15-minute momentum has not just turned down".

## S107 — An unfilled order is said; a provider whose model is gone rests a day (2026-11-19)

- **The owner asked (2026-11-19)** for the robots' live activity checked and fixed. Read-only on production:
  - **Robot A** decided at every 15-minute close (68 by 05:45 UTC), all WAIT while gold fell; selling on since 05:30.
  - **Robot B (1-minute)** decided every minute (decision step 86 ms median, 74–106 ms). On 2026-11-18 at 08:05, 08:37 and 08:54 UTC it sent three PRACTICE sells the owner had approved in advance (1 oz, IOC limit 0.10 below the decision's bid, its 2 USD at the stop). HFM filled none: "bid below the limit (immediate or cancel)". Gold was falling, the move the signal followed; the orders reached HFM 0.71–0.77 s after their decisions (production's stage times: decision, proposal and approval 0.37–0.42 s; the checks again before sending 0.22–0.25 s; to the bridge 0.08–0.09 s; the bridge 0.014–0.019 s; HFM's answer 0.06–0.12 s). Refused rather than filled worse: the owner's 2 USD held.
  - **The owner was told** each as "AUTO TRADE … SELL (open a short) 1 XAU at a limit of …" on Telegram, and nothing when HFM left it unfilled.
  - **The free AI:** Groq answered 23 of 24 requests in 6 hours; OpenRouter's two withdrawn models answered HTTP 404 at every request (25), the breaker resting it only 5 minutes.
- **Fixed:**
  - `execution/sync.py`: an entry that ends with nothing filled (expired or cancelled; a rejection has its message already) tells the owner, once (`order_not_filled`): what was not filled, HFM's reason, and how fast the order reached the market. `mt5_bridge.submit_order` keeps HFM's reason with the order's record (`venue_comment`). The Telegram text: "NOT FILLED — <trade>: the sell of 1 at the limit … was not filled (EXPIRED): bid below the limit (immediate or cancel). Nothing opened, nothing lost. The price had moved past the limit that keeps your loss within its maximum. The order reached the market … ms after its decision." The "AUTO TRADE" message now ends "Sent now: whether it is filled follows in its own message" (the owner's section 14: no success before the broker's confirmation).
  - `ai/state.py`, `ai/gateway.py`: a provider that answers HTTP 404 (the model is not there) rests a day (`MISSING_MODEL_REST`), not 5 minutes; the next day it is asked once again. Its approvals stay for the owner to replace.
- **Not changed, and why:** the 0.10 entry allowance (wider would let a fill lose more than the owner's 2 USD with the stop held in the order). Making the order path faster (each pass of the risk checks about 0.2 s in production, twice an order) is the next step; every check stays.
- **Tested:** `tests/trading/test_hfm_test_trade.py` (an IOC buy the price has left: EXPIRED, nothing bought, the owner told once with HFM's reason and the text), `tests/integration/test_ai_gateway.py` (a 404 rests the provider a day; 14 minutes later it is not asked; a day later it is), the AI and message-format tests.
- **Released 2026-11-19 12:12 UTC** (b056014).

## S108 — The two robots in the daily report (2026-11-20)

- **Robot A's first trade (production, read-only):** a SELL of 0.05 oz at 3,732.36 on 2026-11-19 08:45 UTC (opened by itself under the owner's approval in advance, a volatile market: +0.200 R a trade on that side's record), stop-loss 3,750.79, take-profit 3,695.50; closed at its take-profit (3,694.73) for +1.88 USD on 0.96 risked. The account: 101.88. Since, gold fell further (3,567 on 2026-11-20 10:00 UTC) without the 15-minute momentum turning down again (the rule enters after a pullback, not by chasing).
- **The speed of Robot B's orders, decided against (the owner: "do the best way"):** the order path's ~0.6 s is the server's work, spread over ~150 statements and the checks that must stay (the approval and its packet re-checked before sending, the account's state, the audit trail); the repeats that could go (the bridge report read 4 times, the account check 3 times) are about 25–30 ms. Robot B's trades lose on average even when filled (27 % against 33.3 %), and the one change that would fill them in fast markets (a wider limit) would break the owner's 2 USD maximum.
- **Built:** `reporting/daily.robot_lines`: the daily Telegram report says Robot A's day (its money against its start, the trades closed in 24 hours with won, lost and net, its signals and how many opened, what is open, its record over its last 50 trades and its mode) and Robot B's (its decisions, its best probability against the owner's 30 % and 50 %, the orders it sent). The owner's section 14.
- **Tested:** `tests/trading/test_gold_trend_sim.py` (a trade to its take-profit: the report's lines), the daily-report and HFM tests.
- **Released 2026-11-20 11:21 UTC** (5f05d52). Read-only render on production: Robot A at 101.88 (1 trade, won, +1.88); Robot B 1,379 decisions, best 27.0 %, no order.

## S109 — The robot's end date with its year; the owner keeps their rules (2026-11-20)

- **The owner asked** why both robots still show 27 % and nothing reaches MT5. Production, read-only:
  - Robot B's 6,736 predictions in 7 days span 26.5 % to 27.0 % (33 distinct values). Of 15,303 outcomes resolved on HFM's prices since 2026-11-12, the target came first for 23.9 % of BUYs and 29.2 % of SELLs. Break-even is 33.3 %. The model cannot tell a better moment from a worse one, and says so.
  - The owner armed 18 practice approvals in advance. 3 were used (the 2026-11-18 sells HFM left unfilled), 2 were refused by the price band, 10 expired unused before a setup came, and 1 is waiting now. 2 of 2026-11-12 have no ending written: they were armed before the robot's current permission of 14:16 that day.
  - Robot A's stop would risk about 18 USD on HFM's smallest gold trade (1 oz), against the owner's 2 USD.
- **The owner's choice (2026-11-20):** keep the rules. No practice trades below 30 % by themselves, and no 1-oz trades for Robot A on the demo.
- **Fixed:** the HFM Demo panel's "Runs until" showed "09 Nov", reading like a date already past. The robot's permission runs until 9 Nov 2036, and the tile now shows the year.
- **Tested:** `tests/trading/test_gold_hfm_demo.py` (the end date carries its year).
- **Merged** into main (40a5853) after its full check (1,301 passed); released with S110.

## S110 — Robot A trades real orders on its own HFM demo (2026-11-20)

- **The owner's directive (2026-11-20):** "the robot must always use the HFM demo and the HFM real account when I link, not the simulation way … when the prediction reaches that percentage, instantly start trading, buy or sell, and continue this loop automatically."
- **Their choices**, with the numbers before them:
  - HFM's smallest gold trade at Robot A's stop was 24.63 USD at 11:45 UTC that day.
  - They chose "Yes, real demo orders at 1 oz" over keeping 2 USD a trade in the simulation.
  - They chose "Yes, install it" for a second MT5 on the bridge computer. Two robots cannot share one account: the database allows one active mandate per account, and a buy and a sell held together would break the net position.
- **Built:**
  - **Robot A on terminal 2** (`gold/trend_test`):
    - It reads the rule on both sides, once per 15-minute candle.
    - It trades HFM's smallest trade, never more, with the stop and the 1:2 target in the order.
    - Before each trade it weighs its record in markets as volatile as now (`trend_sim.SIDES`). Below 30 % it rejects. It opens by itself only where that record made money, and leaves the trade otherwise.
    - Every decision that is not sent is told on Telegram, once.
    - A trade still open after 24 hours is closed by the robot (a buy back for a short).
    - The entry allowance is 0.30, about 1 to 3 % of the risk; 0.10 left the 1-minute robot's sells unfilled.
  - **START with the owner's code** (`/gold/test/start`):
    - Terms: 100 USD, at most 30 a trade, 30 a day, a stop after 60 lost (never passed by one more full loss), and a pause after three losses in a row.
    - That demo account's own loss limits go into the risk policy: 60 % below its best, and one trade of up to 75 % of equity at risk. They apply to that SANDBOX account alone, by a reviewed code constant, never to another account or to real money.
    - Robot A's simulation stops (audited `gold_sim.test_robot_moved_to_demo`).
  - **Migration 0036:** the risk per trade of the rule `gold_trend_buy` may be up to 30 %. That rule is granted on the second HFM demo only. The downgrade refuses while such a mandate exists.
  - **The value cap:** Robot A's mandate may hold one ounce, like the 1-minute robot's (`M1_EXPOSURE`, demo only).
  - **The bridge:** a terminal signed in to no account (a new terminal waiting for its first sign-in, or MT5 restarting) is no longer the CRITICAL "non-demo account" alarm. It gets sign-in commands only. Where an account was opened on that bridge, it is a WARNING until signed in again.
  - **The daily report:** Robot A's demo line, with HFM's own balance and equity, its signals and what it sent, its net, and what is open. Robot B's line now counts only Robot B's own decisions.
  - **The gold page:** "Robot A on its own HFM demo", with what one ounce would risk at its stop now.
  - **Terminal 2's bridge token:** on production its secret file was empty (made empty by S74), so a second bridge could not sign in. The release now makes it once on production while it is empty: 32 random bytes, the other secrets' owner and mode, never printed and never replaced (`deploy/deploy.sh`, `test_the_second_bridges_token_is_made_once_on_production_and_never_shown`). The bridge computer gets its copy over SSH.
- **Tested:**
  - `tests/trading/test_gold_trend_test.py` (6):
    - a BUY of 1 oz in a normal market and its 24-hour exit;
    - a SELL of 1 oz in a volatile market and its 24-hour exit;
    - a SELL rejected below 30 %, and a BUY not taken in a market where its record lost, each told once;
    - a market too volatile for 30 USD;
    - the second demo only, Automatic, at most 30 %;
    - START, its policy limits, the simulation stopped, and OFF.
  - Also: `tests/unit/test_trading_primitives.py` (the policy's own limits), `tests/integration/test_migrations.py` (0036), `tests/e2e/test_bridge_sync.py` (no account signed in), and the daily report's line.
- **Not yet:**
  - Terminal 2 on the bridge computer (a second MT5 and bridge; the owner said yes).
  - The owner's new demo account, linked in Broker Connections.
  - START.
- **Released 2026-11-20 14:55 UTC** (29dbdf4, with S109).

## S111 — Robot A's own demo sets itself up; START when ready (2026-11-21)

- **Terminal 2 installed with the owner's yes (2026-11-20, after S110's release):**
  - The release made its server token (64 characters, never shown); it was piped to the bridge computer.
  - MT5 was copied to its own folder, with its data folder made ahead of time (HFM's server list, algorithmic trading on, no account). Bridge 2 runs the same version 12 program.
  - Its startup task was made from bridge 1's.
- **Found on the way:**
  - A never-signed-in MT5 answers the Python API only with "IPC timeout", even with its first-run "Open an Account" window closed. The owner signed terminal 2 in once by hand.
  - Their first sign-in used Robot B's account. The two terminals' fingerprints matched, so terminal 2 was stopped and made to forget that sign-in, and the owner signed it in to a new demo of its own.
  - The owner briefly asked for both robots on one account, then confirmed each robot keeps its own (2026-11-21). The shared-account change was dropped before any commit.
  - The safety check then failed only with HFM's "Market closed": it was Saturday.
- **The owner's request (2026-11-21):** "make the manual things more automated and fast … with your idea".
- **Built:**
  - `gold/robot_setup` and the worker job `gold.robot_setup`, every minute. While Robot A's own demo is not open:
    - Terminal 2 must report a DEMO account in US dollars that no other robot's account was opened on. Otherwise it waits and tells the owner why, once a day.
    - While gold's market is closed (no fresh HFM price), it waits.
    - It runs terminal 2's safety check by itself (the broker contract, as `cosmic broker hfm-check --bridge hfm-demo-2` does) and records it. A failed check is tried again every 15 minutes while the market is open, told once a day per reason.
    - With the check PASSED for that very MT5 account, the account opens by itself (`hfm-demo-2`, up to Robot A's 100 USD managed) through every gate of `sandbox.open_sandbox_account`.
  - **START when ready** (`/gold/test/arm`, with the owner's code; migration 0037 `robot_starts`, sealed, one waiting, only its ending written once):
    - Robot A starts by itself the moment its demo is ready, with the terms shown, through `mandates.grant_approved_in_advance`. That carries out every check of a grant, only for Robot A, and only while the approving owner may still approve trades, as a rehearsal's renewal does.
    - The demo account's own limits go into the risk policy when it is approved.
    - It ends STARTED, REFUSED (with why), CANCELLED (`/gold/test/disarm`, no code) or EXPIRED after 3 days.
  - `trend_test.start`, `terms_for` and `own_limits` are shared by START and START when ready. A START now ends a waiting START when ready.
  - The owner is told on Telegram at each step: approved, check passed or failed, account open, started, refused or lapsed. The gold page shows the setup's stage.
- **Tested:**
  - `tests/trading/test_robot_setup.py` (6): the whole path from the owner's approval to Robot A running on terminal 2, with Robot B's account untouched and nothing traded by the setup; without an approval the account opens and waits; a closed market; terminal 2 on Robot B's account; START when ready used once, cancelled, lapsed, sealed, and refused for an owner who can no longer approve; only Robot A from an approval in advance.
  - Also: `tests/integration/test_migrations.py` (0037) and the security matrix (`/gold/test/arm`, `/gold/test/disarm`).
- **Released 2026-11-21 07:39 UTC** (3144dcd, schema 0037) under the owner's "deploy": full check 1314 passed, staging and production smoke passed, live trading disabled. After it, the setup job ran every minute in production and reported "gold's market is closed".

## S112 — Robot A rehearsed as production stands; its account reconciled the moment it opens (2026-11-21)

- **The owner's request (2026-11-21):** "check the system: will it work like you expected, a perfect automated trading system".
- **Production checked read-only (Saturday, market closed):**
  - Both bridges report every second: DEMO, 100 USD each, version 12, fast lanes fresh.
  - No open incident. No failed job in 24 hours. Telegram messages are delivered.
  - Robot B's mandate is running. Authority is PAPER_TRADING and live trading is disabled.
  - Risk policy version 6. Robot A's own limits enter it when the owner approves START.
- **R10's comparison price:** HFM gold against Binance PAXG over the last 14 days of trading, per 5 minutes (2,727 points). The gap was 16.8 bps at the median, 29.0 at the 90th percentile, 37.9 at most, and never above the policy's 50. On Saturday it read 48, only because HFM is closed while PAXG trades.
- **Robot A's rule in the last 14 days** (its simulation, the same rule): 8 SELL signals and 2 trades, one trade at a time. Both trades reached their target, with stops of 18.4 and 23.9. At 1 oz on the demo they would have risked 18.7 and 24.2 USD, within the 30 allowed.
- **Rehearsal** (`tests/trading/test_robot_a_rehearsal.py`): production's risk policy copied value for value, both demos at 100 USD (HFM's 1:1000), and gold at 3,575 with PAXG 15 bps away.
  - The owner's START when ready leads to the worker's step: the safety check, the account opening and Robot A started.
  - A SELL of 1 oz is sent with HFM holding the stop and the 1:2 target. It reaches the target: +40.03 USD.
  - Two more SELLs hit their stops, and a fourth is still sent at 99 USD.
  - After three losses in a row the next signal waits: Robot A is paused and the owner is told by the robot's name.
  - Robot B's terminal is never touched.
- **Found and fixed:**
  - A newly opened account stays unreconciled until the scheduled reconciliation, which runs every 5 minutes, and R03 refuses every new trade on it until then. The setup step (`gold.jobs.setup_now`) now reconciles Robot A's account the moment it opens.
  - The robots' control messages ("PAUSED", "final net") said "HFM DEMO robot" for both robots. They now name the robot: "Robot A (HFM demo 2)" or "Robot B (HFM demo)" (`controls.robot_name`).
  - Robot A's rule name said BUY only. It now names both sides.
- **Released with S113 on 2026-11-22 15:26 UTC** (one full check for both).

## S113 — Manual Trading: the owner's own workspace for their real account (2026-11-22)

- **The owner's specification (2026-11-22):** a separate Manual Trading mode on their real HFM account. They control every BUY and SELL; Trader Insight advises and never executes. Their decision was "Both: MT5 now, portal button later": they place trades in MT5 now, and the portal's own BUY/SELL is built locked until the nine safety gates pass.
- **Their risk rules replace the PDF's 10 %:** 1 % a trade by default and 2 % at most, changeable only with their code and never above 10 % (the PDF's own maximum). The PDF's 2 trades a day, Monday to Friday, are the defaults.
- **Built (`cosmic.manual`, page `/manual`, migration 0038):**
  - **Live account (`manual/live`).** Read from terminal 3, the read-only terminal (S83). It counts as LIVE only when HFM's own report says REAL, it is the account verified in Broker Connections (same fingerprint), and the report is under 60 s old. Otherwise the page says which check failed: NO TERMINAL, SIGNED OUT, STALE, NOT LIVE or NOT LINKED. It shows balance, equity, free margin, margin level, floating P/L, currency, leverage, open positions and the last update. Price-dependent figures need a quote under 15 s old.
  - **Trader Insight (`manual/insight`).** Robot A's tested rule on HFM's candles gives BUY, SELL or NO TRADE, with entry, stop-loss and target (1:2). The probability shows as **"not verified"**, with the rule's in-sample record in markets as volatile as now: win rate, trades, period and 95 % (Wilson) range. Signal strength (0–5) and setup quality (six tested criteria, each explained) are separate. It also gives every reason not to trade and key levels (previous day's and 24-hour high and low). For news: "not checked: no economic-calendar source is connected".
  - **Calculator (`manual/calc`).** Uses HFM's own contract for the account: contract size, tick size, tick value, minimum, step and maximum volume, and stops level. Lots are rounded down to the step. A minimum lot over the risk is refused with its numbers. It shows money and % at risk, profit at the target, loss at the stop, reward-to-risk, a margin estimate and the spread cost. It refuses unaffordable margin, stops on the wrong side, stops too close for HFM and risk over the limit. It warns on stops within two spreads, too tight or too wide for the 15-minute move, pending-order entries and reward-to-risk below 1:1.5. While the live account is not connected it runs as a labelled PREVIEW on the HFM demo's contract.
  - **Risk engine (`manual/risk`).** Checks the daily loss (HFM's day, realised plus floating, including this trade's risk), open risk against the stop-losses (a position without a stop is refused), positions at once, losses in a row with a cooling-off, trades a day (HFM's deals and the journal), duplicates (the same direction recorded within minutes, or open at about the same price), same-direction and hedge warnings, weekdays, the live account and a fresh price. It never proposes more risk after a loss and warns when the owner does. The rules are versioned and append-only, changed with CHANGE_RISK_LIMITS and their code.
  - **Journal (`manual/journal`).** PLACED, SKIPPED (with why) or a note, recorded as shown with the checks and the insight. It is append-only, a double submission is refused, and each placed trade is matched to HFM's closed position for its result.
  - **Results (`manual/book`).** Today, this week and this month on HFM's day; win rate, average win and loss, profit factor, expectancy and maximum drawdown, all from HFM's deals with every cost. Under 30 trades the page says the sample is too small to change anything.
  - **Portal execution (`manual/execution`), locked.** Every lock is named in plain words: no HFM live adapter in this build; the server's ceiling and live venues; the authority mode; the nine gates; no live activation; the account read-only. `/manual/execute` (the owner's code) records the refusal in the audit log, creates and sends nothing, and the page says "nothing was sent to HFM".
  - **The release makes terminal 3's server token**, once on production, never printed, like terminal 2's.
- **Separation:** `cosmic.manual` imports no AI, workforce, research, execution or mandates module (`tests/unit/test_architecture.py`). The robots, their demo terminals and their mandates are neither read nor changed.
- **Tested:**
  - `tests/unit/test_manual_calc.py` (12): sizing, refusals and limits, cent margin, every risk rule, results, the 95 % range.
  - `tests/trading/test_manual_trading.py` (5): live only when REAL, verified and fresh; preview on the demo contract; a live trade sized and journalled once with HFM's result; rules changed only with the code; portal execution locked with nothing created.
  - Also: the 0038 migration test, the security matrix, accessibility and the deploy token test.
- **Blocked (B-12):** terminal 3 is not installed on the bridge computer, which is reachable only from the owner's home network, and no real account is linked. The page says so and the calculator runs as a PREVIEW.
- **Gates:** 0 of 9 passed in production (2026-11-22). A, B, D, E and H have no evidence recorded yet. C and F wait for a live adapter. G stands at 9 of 20 closed simulated trades and 38 of 30 days. I is the owner's activation.
- **Released 2026-11-22 15:26 UTC** (664eaba, schema 0038, with S112), under the owner's "continue developing and deploying": full check 1334 passed, staging and production smoke passed, live trading disabled. A read-only probe on production then showed: the journal and the rules tables empty, and the app's own login unable to UPDATE or DELETE them; the rules at version 0 (1 % and 2 %); the account NO TERMINAL and the page in PREVIEW; all 7 execution locks closed; 0 of 9 gates; authority PAPER_TRADING; only the demo connection linked. `/manual` answers 303 to the sign-in page when signed out. Terminal 3's token exists (64 bytes, root and the app group only). Both robots' terminals reported within a second, and their jobs ran on schedule.


## S114 — Manual Trading made reliable: the connection proven check by check, costs, the market, the gates (2026-11-22)

- **The owner's next phase (2026-11-22):**
  - prepare the real account's read-only connection;
  - make the calculator exceptionally reliable on HFM's real contract;
  - improve Trader Insight;
  - simplify the page and keep live, preview and historical figures apart;
  - explain the gates;
  - design the portal's future BUY/SELL.
- **The connection, check by check (`manual/live`).** The account is LIVE-CONNECTED only when all 10 checks pass, and the page lists each with what was seen:
  - the terminal reports, under 60 s old, signed in;
  - the broker is HF Markets, and HFM reports a REAL account;
  - it is the account verified in Broker Connections (login and server);
  - HFM refuses orders on the sign-in (the investor password);
  - the terminal says it refuses every trading command (bridge 13);
  - the server has no order route to terminal 3;
  - the bridge's clock agrees with HFM's server time (New York + 7 hours).

  A sign-in with the trading password, or a terminal that does not say it is read-only, is NOT READ-ONLY and never shown as connected. A clock that disagrees leaves the account shown, but its price is never current.
- **Bridge 13 (for terminal 3; the robots' terminals keep bridge 12):**
  - It reports `read_only`.
  - It learns the broker's clock offset only from a tick that has just arrived.
  - Found 2026-11-22 by a read-only probe: terminal 2 (Robot A's) reported −14 hours over the weekend, terminal 1 +2 hours. Terminal 2 reports gold only, and the last tick of a closed market passes a whole quarter of an hour of age every 15 minutes, which the old rule accepted. Terminal 1 also reports `#BTCUSD`, which trades at weekends.
  - Robot A's setup reads its market-open signal from terminal 1's price and was not affected. Terminal 2's offset is used for its deal times and corrects itself at the first new tick.
  - Moving terminals 1 and 2 to bridge 13 is the owner's decision.
- **The calculator (`manual/calc`):**
  - **Lots:** rounded down to HFM's grid (its minimum plus whole steps). A lot size the owner types is checked, never trusted: off the grid, above the maximum or over the risk limit is refused.
  - **Commission:** measured from HFM's own deals on the account, both sides a lot, and counted in the loss at the stop and the profit at the target. Without deals it is shown as "not measured yet".
  - **Swap:** a night from HFM's swap terms (points, money or interest modes), with the triple night.
  - **Costs:** spread plus commission. The margin is labelled an estimate.
  - **Too small:** "NO TRADE: the account is too small for this stop-loss within your rule (at 1 % it fits from about N of equity). Never raise the risk to make it fit."
- **HFM's contract as reported on 2026-11-22** (terminal 1, read-only probe):
  - 100 oz a lot; tick 0.01 worth 1.00 USD a lot;
  - lots 0.01 to 100 in steps of 0.01; stops level 0;
  - swap in points: long −73.56 (−73.56 USD a lot a night), short 0.0; three nights on Wednesday;
  - commission 0 on the demo's 58 deals.
  - The worked examples in `tests/unit/test_manual_examples.py` use exactly this contract.
- **Trader Insight (`manual/insight`):**
  - **Trend:** the rule's own 4-hour and 1-hour reading.
  - **Structure:** the last two hourly swing highs and lows: rising, falling or mixed.
  - **Support and resistance:** the nearest 4-hour swing lows and highs of 30 days, plus the previous day's and the last 24 hours' high and low.
  - **Volatility:** the daily ATR14 against its median over the last year: calm, normal or high.
  - **Probability:** verified only from the forward test (Robot A's simulation, out of sample) and only from 30 closed trades. Until then the in-sample record is labelled HISTORICAL SIMULATION and the forward count is shown.
- **The page:** sections for account, Insight, calculator, preview, results, journal, rules and gates.
  - Every figure carries its kind: LIVE ACCOUNT DATA, PREVIEW (typed equity on the demo's contract) or HISTORICAL.
  - Results come only from HFM's deals on the verified live account; a preview never reaches them.
  - The account panel shows open risk (money and % if every stop is hit; "no limit" for a position without a stop-loss) and today and this week.
  - The BUY/SELL choice uses the site's radio style.
- **The nine gates** are listed on the page with their evidence now, what passes each and the next action and who does it (`manual/execution.NEXT`). Nothing on the page can mark a gate passed.
- **ADR-038** designs the portal's future BUY/SELL:
  - terminal 3 stays read-only for good, and orders go through a separate terminal 4;
  - a summary, then confirmation with the owner's code and a single-use key;
  - everything re-checked on the server at that moment, and duplicates impossible;
  - "Sent, waiting for HFM", never "trade opened"; reconciliation against HFM's positions;
  - the tests required before the lock opens.
- **Tested:**
  - `tests/unit/test_manual_examples.py` (11): five worked examples on HFM's contract with every figure checked by hand, NO TRADE at 100 USD, typed lots, measured commission, margin refusal, the lot grid.
  - `tests/unit/test_manual_insight.py` (4).
  - `tests/trading/test_manual_trading.py` (5, extended): trading password, a terminal not read-only, a skewed clock, 10 of 10 checks, the labels.
  - `tests/unit/test_mt5_bridge.py` (+2): the offset kept through a closed market; `read_only` reported.
- **Released 2026-11-22 20:36 UTC** (92b5a22) under the owner's "continue developing and deploying". Full check 1351 passed; staging and production VM VERIFIED; live trading disabled.
- **The read-only probe after it:**
  - the account NOT CONNECTED: 1 check passed (no order route), the terminal never reported, nothing linked;
  - the contract as listed above, commission 0 measured from 58 demo deals;
  - production's own calculator: 100 USD at 1 % with a 1.00 stop gives 0.01 lot (1.00, +2.00 at 1:2); with a 10.00 stop, NO TRADE ("fits from about 1,000 of equity"); 5,000 at 2 % with a 15.00 stop gives 0.06 lot (90.00, 1.80 %);
  - forward test 2 of 30 trades;
  - structure falling; volatility normal (daily ATR14 103.36, 1.02 × its median).
- **The robots after it:** both bridges reported within 1 s (bridge 12) and their jobs ran on schedule.

## S115 — Manual Trading verified: HFM's figures labelled from evidence, the clock audited, gates checked criterion by criterion (2026-11-23)

The owner's instructions of 2026-11-23 ("Verify, strengthen and complete Manual Trading"): evidence, not claims. Terminal 3 stays read-only for good, the portal's BUY/SELL stays locked, no gate is changed, and both robots are untouched.

- **HFM's figures, verified or not** (`manual/evidence.py`, `docs/reports/2026-11-23-hfm-contract-evidence.md`):
  - Each figure the calculator uses is labelled VERIFIED, MEASURED, REPORTED, CONTRADICTED or NOT REPORTED, from HFM's own bookings, its calculator or only its stated terms.
  - The demo (terminal 1) and the real account (terminal 3, once it reports) are shown side by side; the demo's conditions are never taken for the real account's.
  - On the demo: the contract (100 oz) is verified by HFM's booked profit on 29 closed trades; the spread is measured (median 0.34 over 101,276 quotes in 30 days); commission is 0 over 58 deals, on that account only.
  - The BUY swap is CONTRADICTED: HFM booked 0.00 on three BUYs held over its rollover, where its terms say −73.56 a lot a night. The calculator keeps counting the stated cost, the cautious figure.
  - Margin, freeze level and stop-out are NOT REPORTED by bridge 12.
- **Bridge 13 reads the rest** (still installed only on terminal 3, when the owner is home):
  - per symbol: the freeze level, the margin mode, the initial and maintenance margin, the spread in points, and HFM's own margin of 1 lot BUY and SELL and profit of 1 lot on a 1.00 rise (MT5's `order_calc_margin` and `order_calc_profit`; nothing is sent);
  - per account: the stop-out and margin-call levels and their mode.
- **The calculator:**
  - It uses HFM's own margin figure when read, and says which source it used.
  - It refuses a trade whose loss at the stop-loss would bring the margin level to HFM's stop-out.
  - It warns when the spread is over twice its 30-day median (for a SELL, that its stop is hit by the ask), when there is no current price, and at HFM's freeze level.
- **Trader Insight:**
  - The setup is tested against its market:
    - room to the target (a 4-hour level before it fails the criterion; one nearer than the stop distance is NO TRADE);
    - the hourly structure against the side;
    - high volatility;
    - the weekend (within 2 hours of HFM's Friday close: NO TRADE);
    - a spread over twice its usual (NO TRADE);
    - the rule's 2026 record.
  - The setup quality is named the model's confidence, apart from the win probability. The win probability stays "not verified" below 30 forward trades.
  - The rule's tested record is shown by side, by volatility and for 2026, each with its 95 % range, beside the forward test. The BUY side lost in 2026: −0.11 R a trade over 102 trades.
  - Support and resistance come from the last 30 calendar days of candles inside HFM's trading week. Before, "30 days" meant 720 hourly candles, about six weeks, and included the 25 October candles.
- **Results:** by day, week and month (trades, won, result, the deepest fall within each), the result's distance below its best, and the exposure now. All from HFM's closed deals on the live account only.
- **Robot A's 14-hour clock: audited** (`docs/reports/2026-11-23-clock-audit.md`):
  - Robot A's signals, candles, prices and freshness all come from terminal 1, whose offset stayed right (`#BTCUSD` trades at weekends).
  - Terminal 2 has no fills yet; the decisions taken in a closed market were all WAIT; both failed setup checks had other causes.
  - Found: five impossible quotes stored on 2026-10-25 (Friday's close re-timed by quarter hours), rebuilt on 2026-11-04 into seven flat candles on HFM's Saturday.
  - Replayed with and without them: Robot A's 1,073 readings and the 1-minute rule's 3,402 readings, none changed.
  - The fix (bridge 13 on terminals 1 and 2, and a weekend guard on stored quotes and candles) waits for the owner's approval.
- **Gate G** (`docs/reports/2026-11-23-gate-g.md`):
  - its Binance comparison checks the paper simulator, which HFM's demo trades never use;
  - HFM's own measure today: 20 demo fills at the market, median −0.42 bps, worst +2.05;
  - an HFM fill comparison beside it, its risks, and the exact approval needed. Unchanged until the owner approves.
- **Gates A, B, D, E and H, criterion by criterion** (`docs/reports/2026-11-23-gate-evidence.md`):
  - A gate's record now carries its checklist, and the Manual Trading page shows it.
  - New evidence: `tests/trading/test_gate_d_tampering.py` (an approved trade's side, symbol, quantity, price, account or order type changed afterwards is refused by the database; no order without its pre-send risk check), `tests/unit/test_gate_b_boundaries.py` (R08 at its limits, as property tests), the HFM password revocation test, and memory monitoring (`ops.memory_check`: background work pauses, and an incident opens from 85 % of the container's limit).
  - A is MISSING the real account's type; E is PARTIAL on the VM restart (a month old); B, D and H are fully evidenced once the release's run and a new restore drill pass.
- **Tests:**
  - `tests/unit/test_manual_examples.py` (+9 cases, including a 300-case property test of the round-down);
  - `tests/unit/test_manual_evidence.py` (6), `tests/unit/test_manual_periods.py` (2), `tests/unit/test_manual_insight.py` (+3);
  - `tests/unit/test_mt5_bridge.py` (+1), `tests/unit/test_resources.py` (+4), `tests/integration/test_queue.py` (+1);
  - `tests/trading/test_gate_d_tampering.py` (3), `tests/unit/test_gate_b_boundaries.py` (3), `tests/trading/test_broker_connections.py` (+1);
  - `tests/trading/test_manual_trading.py` (extended).
- **Released 2026-11-23 06:52 UTC** (a82567e) under the owner's standing "continue developing and deploying", with no trade open on either terminal and no order in flight. Full check 1394 passed; staging and production VM VERIFIED; live trading disabled.
- **The read-only probe after it:**
  - the account NOT CONNECTED (1 of 3 checks);
  - the contract table as listed above (spread median 0.34 over 101,661 quotes);
  - production's calculator: 3,000 SELL with a 4.00 stop at 1 % gives 0.07 lot (28.00, +56.00, margin 24.77, "estimated from the leverage 1:1000 (HFM's own figure not read)"); 10,000 BUY with a 25.00 stop at 2 % gives 0.08 lot (200.00); 100 BUY with a 10.00 stop is NO TRADE; a BUY with its stop above the entry is refused.
- **Found by that probe, fixed in the follow-up:** with no live account the daily loss limit read "today's loss (0.00) reached your daily limit (0.00)", since the limit was worked out from an unknown equity of 0. It now says the limit is not checked until the account is connected (`tests/unit/test_manual_calc.py`).
- **The follow-up released 2026-11-23 08:06 UTC** (64b8d84), again with no trade open. Full check 1394 passed; VM VERIFIED; live trading disabled. Production no longer shows "reached your daily limit (0.00)". Both bridges were fresh afterwards and the robot jobs resumed.
- **Gate evidence built, not recorded:**
  - The release's own test results (`make check` at 64b8d84, kept as junit XML) give each gate's checklist: A NOT MET (the real account's type), B every criterion met, D every criterion met, E NOT MET (the VM restart drill is a month old), H every criterion met.
  - The restore drill for H passed at 2026-11-23 08:25 UTC on the release's pre-deploy backup (cosmic-20261123T065027Z): 10 checks, with a tampered copy and a wrong key refused. Over the internet link the 180 MB copy takes about 40 minutes.
  - Recording them (`cosmic golive record`, a permanent append-only write in production) waits for the owner's explicit OK.

## S116 — The owner's real account may be at Exness, read-only (2026-11-23)

The owner tried to add their real Exness account and got "No installed terminal is free for a REAL account (Terminal 1 · demo · HFM's prices holds cosmic)". They asked to use Exness for Manual Trading (ADR-039).

- **Why it happened:**
  - Real accounts are read only on terminal 3, which is not installed on the bridge computer yet (B-12). The message named terminal 1 only because it was the one installed terminal.
  - Beyond that, only HFM was accepted: in the database, and in Manual Trading's checks (company "HF Markets", HFM's clock rule, a gold symbol named exactly XAUUSD).
- **Fixed:**
  - Adding a real account before terminal 3 exists now says so plainly ("that terminal is not installed on the bridge computer yet… Nothing was saved").
  - Broker Connections offers HFM or Exness. Exness is for the real account only, with its investor (read-only) password; migration 0039 enforces it, and its downgrade refuses while an Exness account is saved.
  - The account is verified only when MT5's own report names the chosen broker (WRONG_BROKER otherwise).
  - Manual Trading recognises HFM or Exness (`trading/mt5_brokers.py`) and names the broker in its checks, calculator and evidence.
  - Gold is the account's own symbol: bridge 13 expands `XAUUSD*` from the account, and the server takes XAUUSD or the first name starting with it.
  - The clock: Exness's prices count as current only once bridge 13 has measured the offset from a price that has just arrived (`server_utc_offset_confirmed`). No unverified Exness clock rule is assumed. The server accepts that field (the report model forbids unknown ones).
  - HFM's spread history is not used as Exness's usual spread.
- **Unchanged:** the robots and their HFM demos; terminal 3 stays read-only; portal execution locked.
- **Tests:**
  - `tests/trading/test_manual_trading.py::test_a_real_exness_account_is_read_like_hfms_its_gold_and_clock_from_mt5_itself`;
  - `tests/trading/test_broker_connections.py::test_an_exness_real_account_is_read_only_on_terminal_3_and_its_broker_is_checked` (the owner's exact case first);
  - `tests/integration/test_migrations.py::test_an_exness_account_is_only_ever_the_real_one_read_only_and_blocks_downgrade`;
  - `tests/unit/test_mt5_bridge.py` (the symbol pattern; the confirmed offset).

- **Released** 2026-11-23 10:17 UTC (5f64d69; full check 1398 passed; VM VERIFIED; schema 0039). Terminal 3 was then installed on the bridge computer, read-only (bridge 13, `XAUUSD*`), and waits for the owner's one sign-in on its screen.
- **Follow-up (the owner's second refusal, 2026-11-23):**
  - The owner added the account while terminal 3 was installed but not yet signed in. A never-signed-in MT5 answers the bridge nothing, so the server cannot tell "not installed" from "not signed in".
  - The refusal now says what to do: "that terminal is not reporting yet. If it is installed, its MetaTrader has not been signed in on the bridge computer's screen: sign it in there once (File → Open an Account…), then add the account here again. Nothing was saved."
  - The read-only terminal's texts name the account's broker: the CRITICAL "trading password" alert and the wrong-type refusal no longer say HFM for an Exness account. The advice names myHF for HFM and the Personal Area for Exness.
  - The add-account form's server list is grouped by broker (HFM, Exness) and preselects nothing. The owner had chosen Exness while an HFM server stayed selected, because the list showed HFM's servers only. An Exness server appears once terminal 3 is signed in to that account; until then it is typed in.
  - A server that MT5 reported for the other broker is refused at once ("… is HFM's server, and you chose Exness"), before any terminal is chosen. What a terminal reported outranks what was typed. An unknown server still goes to MT5, whose own report decides (WRONG_BROKER).
  - Tests: the Exness Broker Connections test checks the new refusal text and the early refusal of the other broker's server; the form test checks the groups and that nothing is preselected.

## S117 — The owner's PDF plan, automatic on their real Exness account (2026-11-23)

- **The owner's request:** their plan "Risk management plan challenge 100$ - 25000$" (a PDF, not in the repository) is the source of truth for their real account's rules:
  - 10 % of the balance a trade, worked out automatically;
  - insight, probability and recommendations, fast.
- **Their choices:** "Auto plan, I press Buy/Sell"; 1:2 Balanced; "Exactly the PDF" (no pause after losses). Decisions: ADR-040.
- **Built:**
  - **`manual/challenge.py`:** the PDF's roadmap, trades and days to $25,000, blow-up counts and streak table, all Decimal and equal to the PDF's to the cent. Also the owner's progress since the start against the roadmap, and a fixed-seed simulation (SIMULATED) that reproduces the PDF's variance table.
  - **"Use my PDF plan"** (`POST /manual/plan`, the owner's code, audited `manual.plan_started`):
    - one new rules version: 10 %/10 %, 2 a day, weekdays, 20 % a day, 20 % open, 2 positions, no cooling-off;
    - the balance at that moment is the start.
  - **The daily loss limit** is now a share of the day's starting balance, so the PDF's second trade after a loss is allowed.
  - **A trade's risk** is taken of the balance, or of the equity if lower.
  - **A blank field in the rules form** keeps its value; it fell back to the default before.
  - **"Your next trade, worked out for you":**
    - side, entry at the live price, stop, target at the plan's reward, lots on the account's own contract, and money at risk and at the target;
    - the same checks as the calculator;
    - "Place it in Exness yourself: BUY 0.01 lot XAUUSDm…".
  - **The recommendation (`manual/advice.py`):** TAKE only when the low end of the record's 95 % range clears break-even after the spread; YOUR CALL, SKIP, or UNTESTED at another reward. Still HISTORICAL SIMULATION · IN SAMPLE, not verified.
  - **Insight** no longer counts the four criteria that always held once the rule fired. "Setup quality (model confidence)" is now "Setup checks passed".
  - **The reality check:** the PDF's figures beside the plan simulated at the rule's tested win rates. 34.6 % (all 596 trades): about 1 % of runs reach $25,000, and most fall below $10 on the way. 44.4 % (calm BUYs, ~30 setups a year): the typical run needs about twice the PDF's trades.
  - **Fast:**
    - `/manual/now.json` (one reading for 10 s) and `/static/manual.js` (CSP `'self'`) keep the next trade current;
    - the worker job `manual.setup_watch` sends a TAKE or YOUR CALL setup to Telegram and the portal once per candle and side, with no account number;
    - the page is built only after a new 15-minute candle, measured at about 0.2 s of CPU, so the robots' worker is not slowed.
- **Unchanged:** terminal 3 read-only; no order path to a real account; portal BUY/SELL locked; robots untouched.
- **Tests:**
  - `tests/unit/test_manual_challenge.py` (the PDF's figures; the variance table; the daily limit's second trade);
  - `tests/unit/test_manual_advice.py` (the tiers; the job once per candle);
  - `tests/trading/test_manual_trading.py::test_the_pdf_plan_starts_with_a_code_and_the_next_trade_is_worked_out_and_told`;
  - the security matrix (`/manual/now.json`, `/manual/plan`).
- **Released** 2026-11-24 06:33 UTC (183c924, with the S116 follow-ups; full check 1416 passed; VM VERIFIED; no trade open; both robot bridges fresh after).
- **Follow-up (terminal 3's first report, 2026-11-24):**
  - The owner's Exness account lists two gold symbols, XAUUSD247m (another product) and XAUUSDm. The page took the first in sort order. `live.gold_symbol` now prefers a letters-only suffix (XAUUSDm, XAUUSDc), shortest first. Test: `test_the_gold_symbol_is_the_accounts_own_not_another_gold_product`.
  - On the bridge computer, bridge 3 reads `XAUUSDm` only (its `config.json`; a backup is kept beside it).
  - Terminal 3's first sign-in used the trading (master) password: Exness allows trading, so the CRITICAL "trading password" alert fired, and the account is not shown as live until it is signed in with the investor (read-only) password. The bridge still refuses every order.
  - The owner also signed their real account in on terminal 2 (a demo terminal). Broker Connections looked through the terminals in order, found terminal 2 first, and would have refused the REAL account ("choose that account type"). The terminal signed in to the account is now chosen by its kind first: terminal 3 for a REAL account (`connections._signed_in_to`, also used when a saved account moves). Test: `test_a_real_account_signed_in_on_a_demo_terminal_too_goes_to_terminal_3`.
- **Follow-up (2026-11-25, a refused sign-in taken for a read-only one):**
  - The owner's investor sign-in on terminal 3 was refused by Exness ("Invalid account", terminal 3's journal). MT5 kept showing the account, offline, with trading "not allowed". The page counted that as Exness refusing orders, and Broker Connections verified the account from it.
  - Now the page has an eleventh check, "MT5 is connected to the broker's server". The investor check is judged only while connected, and an offline terminal is "NOT CONNECTED TO THE BROKER" (`live.OFFLINE`).
  - A test or sign-in answered by an offline terminal is NOT_CONNECTED, never verified (`connections.record_result`).
  - The health message names the account's broker.
  - The emulator can be signed in without a link to the broker (`linked`).
  - Tests: the offline case in `test_the_real_account_is_live_only_when_hfm_reports_it_real_verified_and_fresh`, and NOT_CONNECTED then verified again in `test_an_exness_real_account_is_read_only_on_terminal_3_and_its_broker_is_checked`.
- **The owner's choice of 2026-11-25 (ADR-041):** Exness refused every investor password the owner typed, and they chose "Use my trading password".
  - The real account may now be read while signed in with its trading password. The page shows **LIVE-CONNECTED · TERMINAL READ-ONLY** and names the password; Broker Connections verifies it; the "trading password" alarm is no longer raised.
  - Reading only, unchanged: bridge 13 refuses every order, the server sends terminal 3 only sign-in and identity commands, and portal BUY/SELL stays locked.
  - AGENTS.md records the choice.
  - Tests: the trading-password case in `test_the_real_account_is_live_only_when_hfm_reports_it_real_verified_and_fresh` (and the earlier rule when the choice is off), and the verified trading-password sign-in with no alarm and the bridge still refusing an order in `test_9_…` of `test_broker_connections.py`.

## S118 — Terminal 3 heals itself; the plan checked on the owner's own contract (2026-11-25)

- **Bridge 14:**
  - A closed MT5 program is noticed: its API answers nothing. The report fails, the loop connects again, and MT5's `initialize` opens the terminal, which signs in with its saved login. On 2026-11-24 terminal 3's window was closed, and the bridge reported an empty terminal until it was restarted by hand.
  - A symbol pattern (`XAUUSD*`) puts the account's own gold first: the plain name, then a lettered one (XAUUSDm) before any other product (XAUUSD247m).
  - Only terminal 3 is to get bridge 14 for now; terminals 1–2 (the robots) stay on 12 until the owner says otherwise.
- **The PDF plan on the owner's exact Exness contract and balance** (XAUUSDm as terminal 3 reported it; 78.22): a 7.00 stop fits one 0.01 lot (7.00 at risk, +14.00 at 1:2); an 8.00 stop is NO TRADE; a BUY held overnight costs 1.30 a night at 0.01 lot, a SELL nothing.
- **Tests:** `tests/unit/test_mt5_bridge.py::test_a_closed_mt5_is_opened_again_by_connecting_anew`, the pattern order in `test_a_symbol_pattern_reads_the_accounts_own_gold_…`, and `tests/unit/test_manual_challenge.py::test_the_plan_on_the_owners_exness_contract_at_their_balance`. The emulator's closed program answers nothing, and `initialize` with a path opens it.

## S119 — The portal's orders tested on the owner's Exness demo, on terminal 3 (2026-11-25)

The owner asked to trade their real account from the dashboard now. That stays locked (their own nine-gate rule; no live adapter without its sandbox contract tests). The fastest honest route starts with their Exness demo, which they chose to sign in on terminal 3 (ADR-042).

- **Bridge 15:** `"only_account"` binds a bridge to one DEMO account, by its fingerprint in the bridge computer's own `config.json`. With any other account signed in (the real one above all) it reports nothing, refuses every command (sign-ins included), and never signs its terminal in to another account; every send to MT5 looks again at who is signed in at that moment. A read-only terminal never sends at all. Checked on the bridge computer: a second program attached to terminal 3 left its bridge reporting.
- **The Exness demo bridge** (`exness-demo`, adapter `exness_mt5_demo`, venue `EXNESS`, gold `CFD:XAU/USD@EXNESS` = `XAUUSD` on the owner's demo, a Pro account (their real Standard account's is `XAUUSDm`)): its own token (made once on production by `deploy.sh`), its own slot, its own prices, symbol rules and status (never HFM's), its broker contract on Exness's own gold. The real account's bridge (`hfm-real`) is unchanged: read-only, no adapter, never in `BRIDGES`.
- **Migration 0040:** a SANDBOX account may use `exness_mt5_demo`; an Exness connection may be a DEMO with its own password. A REAL Exness connection is still read-only and never executable. The downgrade refuses while either exists.
- **Manual Trading → "Test on my Exness demo"** (`/manual/demo`): the PDF plan's trade worked out on the demo's own price, contract and balance, for BUY and SELL. The setup's own stop on its side, otherwise the rule's usual stop, labelled "not a recommendation". Each trade is proposed, approved with the owner's code, sent with Exness holding its stop-loss and take-profit, then reconciled. Two owner buttons: "Set up my Exness demo here" and "Allow my Exness demo" (a new policy version adding only what is missing).
- **Tests:**
  - `tests/unit/test_mt5_bridge.py`: the bound bridge on its demo and on another or the real account; the last look at sending; the config's fingerprint.
  - `tests/trading/test_exness_demo.py`: end to end on the emulator, and nothing ever queued for `hfm-real`.
  - The 0040 migration test, the deploy token test, and the authz matrix.
- **Not done here:**
  - Portal BUY/SELL on the real account stays locked (ADR-038).
  - The demo's contract run is evidence for gate C, not a pass.

## S120 — The Exness demo, live on the bridge computer; R15 scoped; the demo page in the menu (2026-11-26)

- **On the bridge computer:** the demo bridge (bridge 15, `exness-demo`) installed beside terminal 3's own; it reports the owner's Exness demo (a Pro account, 100 USD) and is bound to its fingerprint. Its broker contract passed 9/9 on that demo, the demo was set up as an account (`exness-demo`) and allowed in the risk policy (version 8) by the owner with their code. Terminal 2's MetaTrader was closed with the owner's yes: it held a failed sign-in of their real Exness account, a critical security incident that refused every trade.
- **R15 (ADR-043):** an accounting alarm about one account stops that account only; security alarms, and accounting alarms that name no single account, still stop every account. `tests/trading/test_r15_scope.py`.
- **Menu:** "Exness demo" (`/manual/demo`) beside Manual Trading, and a link at the top of Manual Trading (the old link sat in the real account's section, hidden while terminal 3 holds the demo). "Set up my Exness demo here" asks for the code when the last one is older than 10 minutes.

## S121 — A broker's cent rounding is booked, so the books equal Exness's to the cent (2026-11-27)

- **The case:** after a take-profit at 3559.053 on the owner's Exness demo, our books held the move exactly (17.789) and Exness credited 17.79. Exness prices gold to 3 decimals and books profit in whole cents. The demo's check failed on 0.001 USD, and its accounting alarm then stopped the demo's own trades (R15, ADR-043).
- **The fix (`trading/reconcile._book_cent_rounding`):** for an MT5 account with nothing open (here or at the venue), a difference **under one cent** from a venue balance **in whole cents** is booked as a labelled `ADJUSTMENT_RECONCILE` (`venue_cent_rounding`: CASH ± the rounding, CAPITAL ∓). Anything of a cent or more, or with anything open, stays a mismatch. HFM (2-decimal prices) never produces one.
- **Tests:** `tests/trading/test_exness_demo.py` closes the demo trade at its take-profit at a 3-decimal price, with the emulator crediting whole cents. The check passes with exactly one −0.003 rounding entry, and the books equal the venue's balance. The emulator models cent-booked profits; the test's Exness clock is UTC, as production showed.

## S122 — A demo trade is still sent when gold moves a little before it leaves (2026-11-27)

- **The case:** the owner pressed BUY on their Exness demo at 08:05 UTC and approved it with their code 14 s later. In those seconds gold fell about 1 USD, and R10 held the trade back: its price range began at the bid when the button was pressed, so the mid falling half a spread was enough to stop a BUY, though a lower price is better for a BUY. A SELL was held back the same way when gold rose.
- **The fix (`trading/exness_demo_trade.band`, the owner's yes of 2026-11-27):** the range the mid may move in is 0.1 % either way of the price (MARKUP, as the order's own limit), and never past halfway to the stop-loss. The far side stays the order's own limit. Only the Exness demo button changes; R10 itself, the robots, HFM's paths and the real account are untouched.
- **Tests:** `tests/trading/test_exness_demo.py`: gold rises 1 USD between the proposal and the owner's approval, the SELL is still sent and fills at the new market price (held back before the fix: no position); the range's figures, including the halfway-to-the-stop bound.

## S123 — Pending orders on the Exness demo: held by Exness until gold reaches the owner's price (2026-11-27, ADR-044)

- **The request:** "when I fill the form and press the start trade button, the gold price is down or up, so the trade is not initiated … add this now". A market trade was already being fixed (S122); the owner also asked for a pending order, as in MT5.
- **The page (`/manual/demo`):**
  - a "Pending order" card: side, the price it opens at, and how long it waits (1, 4 or 8 hours);
  - "Your pending orders at Exness", each with a Cancel button (`POST /manual/demo/pending`, `POST /manual/demo/cancel`).
- **The trade (`trading/exness_demo_trade._propose_pending`):**
  - Worked out from the plan at that price (`manual.demo.work_out(at=…)`) and approved with the owner's code.
  - A LIMIT when gold must come back to it; a STOP_LIMIT when it must go on to it. Refused within a spread of the price, more than 3 % away, or across gold's daily break or weekend.
  - GTD for the chosen hours. The R10 range runs from the price now to its level.
- **Execution:**
  - Entries may be STOP_LIMIT (`Candidate`, `allowed_order_types`, the entry order's `stop_price`).
  - `cancel_expired_entries` cancels a GTD entry whose time is up, in every execution cycle.
  - The adapter never sends a STOP_LIMIT entry to a bridge before 17.
  - The demo's "Allow" button adds STOP_LIMIT to the policy (one new version, with the owner's code).
- **Bridge 17:** a STOP_LIMIT entry is placed as MT5's BUY STOP or SELL STOP, with its stop-loss and take-profit. It is never placed when gold is already at its level, and never IOC. The emulator holds and fills all four pending kinds.
- **Tests:**
  - `tests/trading/test_exness_demo.py`: the kinds, ranges and hours; a BUY STOP waiting at Exness and opening at its price; a SELL LIMIT cancelled by the owner, and another when its hour is up; the refusals; an older bridge never asked.
  - `tests/unit/test_mt5_bridge.py`: bridge 17.
  - The security matrix: the two new forms.

## S124 — Learning mode on the robots' demos: every signal by itself, stopped for the day, and a learning card (2026-11-28, ADR-045)

- **The request:** "make the auto trader robots trade … start trade by themselves … find one logic, the percentage of losing and winning and probability … learn … it is demo money". Neither robot had traded by itself:
  - Robot B: 15,532 decisions, every 1-minute setup rejected at 26.5–27 %;
  - Robot A: terminal 2 signed in to no account since 2026-11-26.
- **The owner's answers:** learning mode on the demos only; three losses in a row stop a robot for the day only; Robot A to an Exness demo (a separate change).
- **Learning mode (`gold.learning`; on a SANDBOX account only):**
  - Robot B (`gold.hfm_demo._decide_m1`) takes every setup by itself, with no approval ticket.
  - Robot A (`gold.trend_test`) takes every signal, below 30 % and without a positive record too.
  - Money limits, the day ceiling, the speed rule, the AI's veto and every risk check still hold, and the broker holds the stop and target.
  - Each trade says LEARNING on its intent (`details.learning`), proposal and page.
- **Stopped for the day (`gold.controls.day_stop`):**
  - Three losing trades in a row today, or the daily loss limit, stop new trades until 00:00 UTC.
  - The robot's status stays RUNNING, so it trades again the next day by itself. Off a demo the old PAUSED / LOSS_LIMIT rules hold.
- **The learning card:**
  - The chance of winning starts at the robot's tested record (Robot B 26.9 %, Robot A 34.6 %) and moves with each closed learning trade, the record counting as 30 trades.
  - Shown beside it: the win and loss percentages with their 95 % range, the net result and the break-even.
  - Labelled LEARNING · DEMO (MEASURED after 30). The rules are never tuned on it.
  - Shown on the home page's robot card, and told once per closed trade on Telegram and the portal (the minute job, `gold.jobs.tell_learning`).
- **Tests:**
  - `tests/trading/test_robot_learning.py` (5).
  - The owners' band tests (`test_gold_m1.py`, `test_gold_trend_test.py`) run with learning mode off.

## S125 — Both robots on their own Exness demos; gold's market data from Exness (2026-11-28, ADR-046)

- **The directive:** "permanently migrate both Robot A and Robot B to Exness". The owner signs terminals 1 and 2 in to an Exness demo of each robot's own. Everything else is ready first, for a Monday release once every check passes, so that their connection is the only dependency left.
- **Terminals:**
  - Terminal 1: Robot B, bridge `exness-demo-1`, adapter `exness_mt5_demo_1`, account `exness-demo-1`.
  - Terminal 2: Robot A, bridge `exness-demo-2`, adapter `exness_mt5_demo_2`, account `exness-demo-2`.
  - Each bridge is bound to its demo (bridge 17, `only_account`). Each terminal's token syncs as either of its own two bridges. Migration 0041 adds the two adapters and Robot B's START when ready.
- **Market data (`hfm_candles.FEED = EXNESS`):**
  - Exness's gold and candles come from one bridge at a time, terminal 1's first (`mt5_bridge.feeds_market`, `market_bridge`).
  - The history is paged from that bridge. Exness's server clock is UTC; gold's trading week stays New York + 7 hours (`week_clock`).
  - The lab's deep paging is off.
  - Exness gold's signal series is its own candles.
- **The robots:**
  - Each finds its home from its account (`gold.home`): broker, gold, the terminal it is priced at, and the terminal its orders go to.
  - Robot B: `hfm_demo.robot_b_terms`, `start_robot_b`. Robot A: `trend_test`.
  - Both set themselves up (`robot_setup`: one spec per robot, `robots()`) and start with the owner's START when ready (`/gold/robot-b/arm`; Robot A's as before).
  - The move: once a robot's own Exness account is open, its run on its HFM demo ends and that HFM account is DISABLED (`accounts.disable`). This happens only while nothing of the robot is open there.
- **Pages and reports:**
  - The home page's robot card shows each robot's own gold and terminal. Its HFM sections are hidden once the HFM account is disabled.
  - The gold page has Robot A's section (its broker and learning card) and a Robot B section with its START when ready.
  - The daily report names each robot's demo, and the robots' names follow their demos.
- **Tests:**
  - `tests/trading/test_robots_on_exness.py` (6, marked `exness_market`, the product's own setting).
  - The 0041 migration test.
  - The earlier HFM tests run with HFM's market data (`tests/conftest.py`).
- **On the bridge computer, after the owner's sign-in** (outside the repo, `~/.cache/cosmic-checks/exness-move/`):
  - `fp-task.ps1 -Terminal N` reads the demo's fingerprint.
  - `rebind.ps1 -Terminal N -BridgeHash …` installs bridge 17, renames the bridge and binds it. Everything replaced is backed up.
  - `undo-rebind.ps1 -Terminal N` restores the earlier setup.

## S126 — Prediction audit, the robots' order path 0.3 s faster, NONE never counted as a loss (2026-11-28)

- **The request:** the owner's directive of 2026-11-28. Finish the automated robots; audit the probability model and the forward test; improve prediction quality only with out-of-sample evidence; measure the whole execution timeline.
- **The audit of m1-prob-1** (production's forward test, 28,144 scored outcomes, 2026-11-11 to 11-28):
  - Calibrated: 26.8 % predicted, 26.2 % happened.
  - **No discrimination:** AUC 0.49; the Brier score equals a constant guess.
  - The 240-minute horizon never binds: NONE 0 %, TP after a median of 5 minutes, SL after 2.
  - 26.2 % is what a driftless random walk gives for +4.35 before −1.55 at HFM's spread (26.3 %).
- **The lab's Run 9** (pre-registered; 4 years of HFM M1; walk-forward 2024, 2025, 2026; trial 25):
  - LightGBM against the logistic baseline on richer features: AUC 0.49–0.53.
  - No top decile with a positive EV after costs, even at Exness's spread (best −0.02 an ounce).
  - **Not adopted; the baseline stays.**
- **NONE counted apart** (`predictions.accuracy`): "happened" is TP ÷ (TP + SL); `undecided` counts NONE. A prediction neither reached within the horizon is never a loss.
- **The order path** (production, read-only, Robot B's last orders of 2026-11-18):
  - From candle close: the decision at +0.24–0.59 s; MT5 asked 0.72–0.77 s after it, 0.71–0.75 s of that on the server; the broker's answer at +1.2–1.5 s.
  - Each entry EXPIRED: the price moved past its 0.10 allowance.
  - The cause of most of the server time: `market.data.latest_venue_status` (each risk check, two or three an order) read and sorted every status row of the venue (110,000 for HFM: 130 ms).
  - Now the venue's newest row is read backwards on its own index: 0.3 ms on production's data, the same row (`latest_venue_status_statement`).
  - Expected saving: about 0.3 s of the 0.75 s.
  - The portal's Exness demo orders: accepted 0.6–1.0 s after creation, filled 0.1–0.2 s later, the stop and target seen held at the broker 1.1–1.7 s after the fill.
- **S125 follow-up:** the robots' own Exness gold is exempt from the stored-signal-series check (`mandates.ROBOT_OWN_SERIES`); the auto-trader's history job is unchanged.
- **Tests:**
  - `test_a_forward_outcome_neither_reached_is_never_counted_as_a_loss`;
  - `test_a_venues_newest_status_is_read_on_its_own_index` (the plan at 50,000 rows);
  - the ingestion and bridge-sync tests of the venue status.

## S127 — Each robot's card counts its orders: sent, filled, not filled (2026-11-28)

- **The request:** the owner's direction of 2026-11-28: investigate why Robot B's three entries expired, and improve execution only without weakening price protection; never chase a missed price, never widen the allowed deviation.
- **Why the three expired** (production, read-only):
  - All three were SELLs decided as the 1-minute momentum turned down, the limit at the bid − 0.10.
  - The bid fell through the limit before the order arrived (0.72–0.77 s after the decision). At 08:37 the new minute had already opened below the limit.
  - The broker correctly filled nothing.
  - Such an entry fills only when the price turns back, so filled trades are biased towards reversals. The fill rate must therefore be seen beside the results.
  - The improvement within the rules is speed: S126 removes about 0.3 s from the server's part.
- **The learning card (`gold.learning.Card`):** orders sent, filled, not filled (expired) and refused, from the robot's learning entries. A not-filled entry is never a trade, won or lost. Shown on the home page and the gold page, and in each closed trade's message.
- **Tests:**
  - `test_an_entry_the_price_has_left_is_not_filled_never_chased_and_never_a_trade`: on Exness's emulated demo the price moves 0.40 past the BUY's limit. Nothing fills, the one order keeps its limit, and the card counts sent 1, filled 0.
  - Robot B's Exness test counts sent 1, filled 1.

## S128 — A robot moves to its Exness demo only by the owner's START (2026-11-28)

- **The request:** the owner, 2026-11-28: "Do not silently switch Robot B from HFM to Exness or allow either robot to trade on the wrong account."
- **The gap:** in S125 a robot's HFM run ended as soon as its own Exness account opened by itself, before any START.
- **The fix (`robot_setup.retire`):**
  - It acts only while the owner's START has the robot running on its own Exness account.
  - The HFM run then opens nothing more: PAUSED while a trade of it is open (the broker holds that trade's stop and target), ended once it is flat, and its HFM account DISABLED.
  - It runs at once after the START: after a START when ready (`_start`) and after Robot A's own START.
- **Before any release** (outside the repo, `~/.cache/cosmic-checks/exness-move/`):
  - `demo_fp.py` verifies each terminal from MT5 itself: demo, Exness, its demo server, USD, balance about 100, leverage, trading allowed, the Pro gold contract.
  - `rebind.ps1` refuses a terminal holding the other robot's demo or the owner's own.
- **Tests:**
  - `test_the_move_waits_for_the_owners_start_then_ends_the_hfm_run`;
  - `test_an_hfm_run_with_a_trade_still_open_opens_nothing_more_until_it_closes`.

## S129 — Each demo account's record apart: HFM and Exness never added together (2026-11-28)

- **The request:** the owner, 2026-11-28: "Keep HFM and Exness performance completely separate."
- **The gap:**
  - The learning cards were already per run. But the training report and the home page's headline grouped closed trades by rule, not by account.
  - After the move, Robot B's HFM trades and its Exness trades would have made one number.
- **The fix (`reporting/gold_training`):**
  - Each trade carries its account (`Trade.account`).
  - `Report.by_account` gives each account's own trades, win rate, expectancy, net after costs, profit factor, worst drawdown and longest losing streak (`summary`, in the order the trades closed).
- **Pages:**
  - The training report opens with "Each demo account apart". Its tables by regime and by session say that they put every account together.
  - The home page's results tile shows each account apart and no combined figure.
- **Tests:** `tests/unit/test_gold_training_accounts.py`.

## S131 — The free AI models ordered by their measured record, each with its tasks (2026-12-03)

- **The request:** the owner, 2026-12-03, after approving eight more OpenRouter free models: "set them up based on their performance, assign them a task".
- **What production showed (read-only probes, 2026-12-03 15:17 UTC):**
  - The gold second opinion ran on Groq's `openai/gpt-oss-120b`: 477 answers in the form since 2026-11-26, a median of 1.2 s.
  - OpenRouter had never answered: 382 failures in a row. Its approved `nvidia/nemotron-3.5-super-vl:free` answered HTTP 404, and that rested the whole provider for a day, every day.
  - OpenRouter's public lists showed which approvals can work:
    - Free chat models: nemotron-3-ultra, nemotron-3.5-super-vl, nemotron-3.5-lightning and nemotron-3-nano-omni.
    - Embedding models only: nemotron-3.5-embed-1b and -8b.
    - Not listed at all: pplx-decider ×2, lingdt-decision-fast and span-01-lite.
- **The fix (ADR-014 addendum S131):**
  - `ai/performance.py`: each model's record over 7 days. Routes within a tier are ordered by the Wilson lower bound of the answered-in-form share, then median latency, then approval order. A 404 rests only its model.
  - `ai/trials.py` (job `ai.model_trial`, every 30 min): a model not asked for 6 hours answers the second opinion's fixed sample once.
  - The adapter keeps OpenRouter's 404 reason as a fixed phrase.
  - A new OpenRouter approval queues its price check at once. NOT_LISTED says the model can do no task here.
  - The AI page shows "Who does which task" and each model's record and tasks.
- **Tests:** `tests/integration/test_ai_performance.py`; `test_a_model_that_is_gone_rests_a_day_and_its_providers_other_models_are_asked`; `test_a_model_not_there_says_why_in_a_fixed_phrase_never_the_message`.

## S132 — Maintenance off the candle closes; Robot A's second starts when it decides (2026-12-04)

- **In production** since 2026-12-04 09:34 UTC (9a612ec).

- **What production showed (read-only probes, 2026-12-04):**
  - Robot A's first signal since START, BUY on the 00:45 candle, was not sent. Its time was 01:00:01.513 UTC; its order reached the bridge adapter at 01:00:02.569, 1,056 ms later, and was refused there as too late (S87). Nothing reached Exness.
  - That time was the start of the tick's round, not of Robot A's decision. The steps before it in the same round (the simulation, Robot B's decision and self-test, the predictions, the daily robot) had already used part of the second.
  - The hourly audit-chain check (`ops.audit_verify`, 1.8 s of database work) and four health checks started at 01:00:01.8, beside Robot A's decision.
  - Over 24 hours, 96 fifteen-minute closes: the 5-minute reconciliation (about 1 s) started within 3 s of 18 of them, the audit check of 10.
  - Robot A's own reads took 100 to 180 ms on a quiet database.
- **The fix (no rule, limit or deadline changed):**
  - **Maintenance off the closes (`worker/main.py`, `bucket_of`):** a schedule every 5 minutes or longer starts 30 s past its boundary. Schedules faster than that stay on their boundaries, among them the quotes, the AI's second opinion and the robots' own ticks.
  - At the release, the first period under the new rule is the old rule's current one, which has already run, or the next one. No period runs twice, and none is skipped.
  - **Robot A's second starts when Robot A starts deciding (`gold/jobs.py`):** `test_now` takes the clock's time when it is called. The send deadline is still one second from that time.
  - **Robot A's timing (`gold_test_step`):** once per 15-minute candle, its decision time and its order step, as Robot B has (`gold_hfm_step`).
  - **The refusal text:** "its time to leave for the broker had passed (too late)". It said "HFM"; the robots trade on Exness now.
- **Tests:**
  - `tests/unit/test_off_the_close.py`: no new maintenance period at any minute's close; faster schedules unchanged; the switch runs no period twice; Robot A's time is taken after the steps before it.
  - `test_maintenance_is_enqueued_30_seconds_past_the_close`.

## S133 — Robot B's demo: the AI's second opinion as a note, not a stop (2026-12-04)

- **In production** since 2026-12-04 11:50 UTC (bbb17a0).

- **The request:** the owner, 2026-12-04, after being offered "keep AI veto" or "AI note only" for Robot B: "make the trade happen".
- **What production showed (read-only probes, 2026-12-04):**
  - From START (2026-11-30 09:28 UTC) the gold second opinion (Groq `openai/gpt-oss-120b`) said WAIT 347 times in 348.
  - From 2026-12-03 15:22 to 2026-12-04 07:00 UTC Robot B found 17 setups (10 BUY, 7 SELL), and the AI stopped all 17.
  - Its one trade since START came at 2026-12-04 07:32 UTC, when the AI said SELL. It was a SELL of 1 oz, filled 739 ms after the decision at 3638.827. Exness held its stop-loss 3640.722 and take-profit 3634.822, and closed it at the stop at 07:36 for −1.89 USD (balance 100.00 → 98.11).
- **The change (ADR-045 addendum S133):**
  - On a demo in learning mode, a fresh opinion that disagrees with the setup is a note in the decision's reasons; the trade opens. Learning mode applies only to SANDBOX accounts, never to a real one.
  - The trade's intent records `ai_opinion` and `ai_model`.
  - Where learning mode is off, the opinion still stops the trade (S68).
  - `second_opinion.fresh`, `stop` and `note`: one read of the opinion per decision, inside the one-second step.
  - The AI page says the opinion is a note only on a demo in learning mode.
- **Unchanged:** Robot A; the money limits; R01–R20; the one-second rule; the entry within 0.10 or not at all; the broker-held stop and target; the day stop after three losses; the mandate's daily and total loss limits.
- **Tests:** `test_robot_b_takes_its_setup_on_its_demo_when_the_ai_says_wait_and_notes_it`. Also run: `test_gold_ai.py`, `test_gold_m1.py`, `test_robot_learning.py`, `test_gold_hfm_demo.py` and the AI integration tests, 71 passed.

## S134 — Robot B at 10 % of its balance a trade, on its own demo (2026-12-04)

- **The request:** the owner, 2026-12-04: "take 10 % of the balance for each trade risk the robots that way". Offered the choices, they answered "10 % for Robot B", then chose both offers: 10 %, and its limits raised for it.
  - They were told first that 10 % would stop Robot A from trading at all: its stop of 15 to 17.50 an ounce does not fit 10 USD. Robot A keeps its terms.
- **What production showed (read-only probes, 2026-12-04):**
  - Robot B's demo: 98.11 USD, hedging, Exness's leverage 1:2000.
  - Gold: 3,728.34 / 3,728.48.
  - Risk policy v10 has no limits of that demo's own. Its 5,000 an order, 10,000 held, 50 × on margin and 4 % at risk would each refuse a trade of 10 % (4 ounces, 14,913.92 USD of gold, 8.00 at the stop).
  - Robot B's mandate: 2 % (the database allowed 5 % at most for its rule), open trades worth at most 50 × its money.
- **The change (ADR-047):**
  - **Robot B's terms:** 10 % of its money a trade, of at most 100 USD of its demo's balance at START. Three trades' worth a day, a stop after 60 % lost, two open at most.
  - **Each trade risks 10 % of the balance at that trade** (from the books, or the equity when lower), never more than the mandate's. At 98.11 that is 4 ounces.
  - A Robot B run granted before, and every other rule, is sized as before.
  - **Its rule's ceilings:** `max_risk(gold_m1)` = 10. Migration 0042 (the database's check, with a downgrade that refuses while such a mandate exists). Open trades up to 500 × its money above 5 %.
  - **An account's own size limits** (`AccountLimits`, demo accounts only): order, held, exposure and margin leverage. Ceilings 100,000 and 500 ×; kept in order. Unset ones stay out of the policy's hash, so every stored version keeps its hash.
  - **Robot B's demo** (`exness-demo-1`): 25,000 an order, 50,000 held, 500 × on margin, 20 % at risk, 60 % below its best.
  - **The button:** the gold page's "Robot B: risk 10 % of its balance a trade" (`POST /gold/robot-b/start`, the owner's code). It sets those limits, then replaces Robot B's run with one at 10 %; a trade it has open keeps its stop and target. START when ready sets the same limits with the owner's code.
  - **Texts:** the card, the START texts and the trade's summary say the share of the balance and the ounces (plural).
  - **Two small fixes found on the way:**
    - The AI's note had a double full stop.
    - The home page's auto-trader board raised an error when its oldest running mandate traded a robot's own gold (no stored series). It now shows no data for that market. On production the oldest is still the simulated `hfm-sim` run, so the page was not affected.
- **Unchanged:** Robot A; learning mode and its day stop; the one-second rule; the entry within 0.10 or not at all; the broker-held stop and target; every other risk check; every other account's limits; the owner's real account (read-only); no live adapter.
- **In production** since 2026-12-05 07:50 UTC (bbc11c4; full check 1,477 passed). The owner pressed the button at 08:02 UTC: risk policy version 11, with Robot B's demo's own limits only. Robot B's run is at 10 % of 98.11 (9.81 a trade, 29.43 a day, 58.86 in all, two open at most). Its run at 2 USD was replaced, with nothing open.
- **Tests:**
  - `tests/unit/test_robot_b_ten_percent.py` (4);
  - `test_an_accounts_own_limits_stored_before_its_size_limits_keep_their_hash`;
  - `test_a_demo_accounts_own_sizes_and_leverage_apply_to_it_alone`;
  - `test_robot_bs_ten_percent_trade_fits_its_own_demos_limits_and_no_other_account`;
  - `test_the_owner_moves_robot_b_to_10_percent_of_its_balance_with_their_code`;
  - `test_robot_b_sets_up_its_own_exness_demo_and_takes_a_setup_there_by_itself` (now 5 ounces, sent and filled);
  - `test_robot_bs_demo_may_risk_up_to_10_percent_and_blocks_downgrade`;
  - the security matrix (the new route).

## S135 — R10 compares a reference market after its usual gap (2026-12-05)

- **What production showed (read-only probes, 2026-12-05):**
  - On 2026-12-04, 15:11 to 21:18 UTC, R10 refused all 20 of Robot B's setups: "venues differ by 56 to 74 bps (limit 50)".
  - Exness's gold is compared with Binance's PAXG/USDT, its reference market. HFM's gold has been stale since the move (ADR-046).
  - PAXG minus Exness's gold, by 4-hour median: −10 to −24 bps on 11-30 to 12-02, then −36 to −58 bps on 12-04 (96 to 99 % of the minutes beyond −50 from 16:00 UTC).
  - The median over the last 1,440 shared minutes was −43.5 bps. Measuring it takes 90 to 170 ms.
- **The owner's choice** (2026-12-05), of three offered: "compare to its usual gap".
- **The change (ADR-048):**
  - `market/usual_gap.py`: the median gap over the most recent 1,440 shared minutes within 7 days. At least 120 minutes are needed (else the comparison is raw, as before), and it is held to at most 150 bps either way.
  - `md.cross_source_deviation`, with the instrument's venue: a reference market's price is divided by (1 + its usual gap) before comparing. The limit is unchanged.
  - R10 says when it compared beyond the usual gap.
  - The worker measures the gaps every 5 minutes (`market.usual_gaps`). The checks read the kept value, which is re-measured where needed after 30 minutes.
- **Unchanged:** the 50 bps limit; every other check; the pages' raw figures; both robots' rules.
- **Tests:** four in `tests/trading/test_cross_check.py`; `test_r10_says_when_a_reference_was_compared_after_its_usual_gap`.

## S136 — The robots on Telegram, in plain words (2026-12-05)

- **The request:** the owner, 2026-12-05: "moderate the Telegram bot and make it amazing with your idea".
- **What production showed (read-only probes, 2026-12-05):**
  - Robot B's one trade of 2026-12-04 came as five messages: "AUTO TRADE …", the entry's fill, the stop's fill, "closed", and the learning card.
  - They named the account (`exness-demo-1 [SIMULATED · DEMO]`), not the robot.
  - They said "confirmed by HFM" and "on 1-hour bars" for Exness's 1-minute trade.
  - They showed order codes (`ct-T-…-SL1`), quantities of 1.000000000000000000, and refusals as "10004 Requote".
  - The commands (`/trader`, `/rehearsal`, `/gold`, `/golive`) predate the robots.
  - `/trader` failed with the home page's error (fixed in S134).
- **The change:**
  - `/robots` and `/why`, with buttons (Refresh, "Why no trade?", "Robots now").
  - Telegram's command menu.
  - `/help` rewritten around the robots.
  - The robots' own messages (`notify/telegram/robots.py`):
    - 🤖 sent, with the trade's own numbers;
    - ✅ filled;
    - ⏭️ not filled or ⛔ not placed, with the reason in words;
    - the result in one line;
    - the learning card in three lines;
    - a stop's or target's fill SKIPPED for Telegram.
  - The trade's numbers in the `auto_trade` payload (side, effect, quantity, entry, stop, target). The fill's purpose and side in `order_fill`.
- **Unchanged:** every other account's messages; the approval path (in the portal); the emergency stop; read-only answers.
- **Tests:**
  - `tests/unit/test_telegram_robots.py` (6);
  - `test_robots_and_why_answer_with_their_buttons`;
  - the capability test (`/robots`, `/why` and the buttons need the right to read accounts);
  - `/robots` and `/why` on the emulated Exness demos (`test_robot_b_sets_up_its_own_exness_demo_and_takes_a_setup_there_by_itself`);
  - the learning message (`test_robot_learning.py`).

## S137 — Each robot sizes itself from its measured edge (2026-12-06)

- **The request:** Directive v3 of 2026-12-06 (the owner, with a reviewer).
  - §3: AdaptiveRisk.
  - Decision 1: "Replace Robot B's fixed 10 % with AdaptiveRisk on demo (the owner asked that the robot decide its own size)".
- **The Day-0 report** (read-only probes and the lab's records, 2026-12-06) confirmed the reviewer's findings:
  - Robot B: no edge (S126), −0.19 to −0.21 R a trade before costs.
  - Robot B at 10 % since 2026-12-05 08:02 UTC: 4 oz at 98.11, no trade yet.
  - Robot A: the only candidate edge (Run 8 BUY +0.177 R; 2026 −0.11 R). Median stop 11.84, so 1 oz is about 12 % of 100 USD.
  - Exness's gold on both demos: 100 oz a lot, minimum and step 0.01, FOK filling, no commission; a spread of 0.14 in every session (median and p90; p99 0.154 late).
  - The baseline: `make check` at 0e85197, 1,489 passed, 0 failed, 0 skipped.
- **The change (ADR-049):**
  - `trading/adaptive_risk.py`: v3's formula, pure and Decimal, with the DEMO and REAL constants (configuration may only lower them).
  - `gold/edge.py`:
    - Robot B's edge from its model's forward outcomes on its setups (Wilson lower bound);
    - Robot A's from its record, the regime shrunk toward the side (k = 50).
  - `trading/flags.py`: Robot B ENFORCE, Robot A SHADOW.
  - Robot B's size is the smaller of its mandate's and its own. Production's measure (2026-12-06, read-only): 596 setups, 28.52 % target-first, so an edge of −0.144 R with a lower bound of −0.233 R. Unproven, so the probe: 1 ounce, 2.00 USD (2.04 % of 98.11, within a demo's 3 %), not 4.
  - The edge is measured in 82 to 166 ms on production, so it is kept for 10 minutes (`edge.FRESH`), off the one-second path.
  - Demo or real comes from the account's own kind: paper and sandbox are demos, any other account is real.
  - Robot A's own size is recorded beside each decision ("SHADOW — …"), not used.
  - Each trade's intent records the choice (`adaptive_risk`).
  - Telegram /robots says how Robot B sizes itself. /why calls a decision older than 5 minutes "Last check …", not "Now".
- **Unchanged:** every outside limit (the mandates, the risk policy, the checks, the broker's rules); both robots' rules; real accounts.
- **Tests:**
  - `tests/unit/test_adaptive_risk.py` (9, including 400 Hypothesis cases);
  - `test_robot_b_sets_up_its_own_exness_demo_and_takes_a_setup_there_by_itself` (1 oz on the emulated Exness demo, the recorded choice, /robots).

## S138 — The 100 USD real account simulated, and Robot A's learning run (2026-12-06)

- **The request:**
  - The owner's decisions of 2026-12-06:
    - the real account starts with 100 USD;
    - Robot A's demo at 10,000 USD for learning, in R;
    - Option A: a SIMULATED 100 USD Cent book for both robots.
  - Reply #1 of 2026-12-06, items 2, 5 and 8:
    - Robot A ENFORCE at 10,000;
    - multi-outcome Kelly;
    - the reviewer's oracle in CI.
- **Found (read-only probe, 2026-12-06 12:25 UTC):** both robots' demo balances were changed at Exness between 12:05 and 12:10 UTC (Robot B 98.11 → 101.00, Robot A 100.00 → 102.00). Every check of both accounts since has failed on the balance, so new trades are blocked until the owner accepts the broker's balance on the home page (existing since S99).
- **The change (ADR-050):**
  - **`gold/cent_book.py`:** each robot's filled Exness demo trades replayed in time order on a SIMULATED 100 USD Cent book.
    - Size: 1 % for the first 100 trades, 2 % after, times the governor, within the real 3 % heat, in 0.01-ounce steps.
    - Result: the demo's own result per ounce.
    - Beside each trade, AdaptiveRisk's real verdict today.
    - Computed when shown and never stored; on the gold page and in /robots.
  - **`trading/governor.py`:** v3 §4's ladders and breakers, pure. Used by the Cent book only.
  - **Robot A's learning run:**
    - one START with the owner's code accepts the broker's balance, gives Robot A all of it, sets its demo's size limits (100,000 USD of gold, 50 × margin) and starts a run at 5 % / 6 % / 30 %;
    - a learning run sizes itself (ENFORCE), within its mandate and 100,000 USD of gold: its probe, 0.5 % a trade, for every trade (calm-market BUY included) until 100 of its own Exness demo trades in R have a one-sided 95 % lower bound above 0 (`gold/edge.robot_a`, `choose(min_trades=100)`), or a reviewed Run 10 result (the owner's rule of 2026-12-06: the lab's trend trial failed its pre-registration, t 2.12 and random-entry p 0.115, and 2026 lost 0.110 R a trade, so its tested record is not evidence for its size);
    - its 100 USD run stays at 1 ounce (SHADOW) until then;
    - results in R on its card and its Telegram messages.
  - **`adaptive_risk`:**
    - `kelly_outcomes`, used by `choose(outcomes=…)` (Robot A's own demo results in R, to 0.05 R, once they count);
    - `choose(min_trades=…)`: the measured trades an edge needs (never fewer than 30; Robot A's 100);
    - `steps`, shared.
  - **`tests/oracles/`:** the reviewer's oracle, byte for byte, run by pytest (numpy as a dev dependency).
  - **Corrected:**
    - the gold page's "about 4 ounces" for Robot B (1 ounce since S137);
    - the home page's balance alert says the demo's broker.
- **Unchanged:**
  - Robot B and its demo;
  - every real account, with no order path to one;
  - the risk policy's own limits (only Robot A's demo gets its own, with the owner's code).

## S139 — Exness only: HFM's code dormant behind one switch (2026-12-06)

- **The request:** the owner's decision of 2026-12-06, "EXNESS ONLY":
  - CosmicTrading uses one broker, Exness;
  - remove HFM from everything they see: templates, Telegram, reports, job names, settings, page titles, the user guide;
  - keep the HFM code dormant behind one switch (off), not deleted, so no test breaks and the history stays readable;
  - HFM jobs must not run, and HFM accounts stay disabled;
  - report a before/after count of "HFM" in user-facing text (target 0) and the files changed.
- **Found (read-only probes, 2026-12-06):**
  - the HFM demo accounts are `DISABLED` since S125;
  - the paper accounts `hfm-sim` and `rehearsal-hfm-cent-100` are idle (no active run, no trade ever);
  - `gold.hfm_deep_history` still ran every 20 seconds, doing nothing (60,621 runs);
  - four alarms about the HFM demos' silent bridges and accounts were still open;
  - the shared code the Exness robots run still said HFM in its messages.
- **The change (ADR-051):**
  - **`core/exness_only`:** the one switch, `HFM = False`, read at each use; `hidden(name)` for things named for HFM. It is in `core` so that the market data's watch may read it too.
  - **The worker:**
    - serves no HFM bridge (`mt5_bridge.served`);
    - does not schedule `gold.hfm_deep_history`;
    - never lets the daily robot on the second HFM demo decide;
    - neither renews nor shows the HFM Cent rehearsal (`rehearsal.rehearsals`);
    - stops watching HFM's sources and closes the open HFM alarms (`market.jobs.rest_dormant_hfm`); terminal 3's `hfm-real`, the owner's real Exness account, is never touched by it.
    - Exness's candle job is renamed `gold.candle_history`; its old name still runs a run already queued.
  - **Pages:**
    - the "HFM demo" page and the HFM test trade answer 404, with no menu link;
    - the home page's HFM section, the gold page's HFM demo and daily robot cards, the HFM mode, Go-live's HFM readiness and the rehearsal page's HFM Cent comparison are not shown;
    - HFM-named accounts, instruments, sources and bridges are out of sight;
    - Broker Connections lists no HFM account, terminal or server, and refuses a new HFM account;
    - the cockpit names each robot's own broker, and the bridges are named by their terminals.
  - **Words:** 226 message strings of the shared code, the templates and the user guide say Exness, or "the broker".
  - **Tests:**
    - HFM's tests run its code switched on (`tests/conftest.py`); those marked `hfm_dormant` run it off, as the product ships.
    - `tests/trading/test_exness_only.py` signs in as the owner in production's world, crawls every page reachable from the dashboard, sends every Telegram command, reads every message and the reports, and counts "HFM".
- **Measured (the same crawl, 2026-12-06):**
  - before S139 (38132fa): HFM said 434 times in 63 places, the menu on every page among them;
  - after: 0;
  - history, kept as it was: 34 times in 8 places (the audit trail, and alerts sent before the switch).
  - Text kept in the code: template text 229 → 125, message strings 449 → 154, the user guide 92 → 0. What remains is HFM's own dormant code (its pages, readiness, test trade, daily robot and Cent rehearsal), its data-source names, migrations and the administrator's command line, all shown only with the switch on.
- **History:** the audit trail and the alerts already sent keep their words: it is never rewritten.
    - `tests/unit/test_hfm_dormant.py` tests the switch itself.
- **Unchanged:**
  - both robots' trading;
  - every real account, with no order path to one;
  - the HFM accounts' records;
  - the bridge computer's names and configuration;
  - internal module names.

## S139a — Robot A's learning run stops 30 % below its best: two locks (2026-12-06)

- **The request:** Qodo's review of S137+S138 (PR #1) found one P1: Robot A's learning run states a stop for good at 30 %, but its demo account kept the risk policy's 60 % below its best. After a gain, a fall of 30 % from its best that leaves it above its starting money passed both checks. The owner approved, on 2026-12-06, "two locks": the 30 % stop in Robot A's decision step, and the same 30 % on its account (exness-demo-2) in the risk policy.
- **The change (ADR-052):**
  - **Lock 1** (`gold/trend_test.below_best`, `breaker`, in `_decide_one`): each decision of a learning run measures its demo's equity against its best since START, as R08 does (`context_builder.loss_history(since=)`). At 30 % or more it stops for good: `LOSS_LIMIT`, audited, told on Telegram. It opens nothing more and does not start again by itself; an open trade keeps its broker-held stop-loss and target. An unknown equity opens nothing.
  - **Lock 2** (`trend_test.account_limits`, `own_limits`): a learning run's demo account stops new trades 30 % below its best (60 % for the 100 USD run). START sets it. For the run already going (started before S139a, at 60 %), the gold page offers "Set Robot A's account stop at 30 % below its best", with the owner's code (`POST /gold/test/account-stop`).
  - The gold page states both stops on Robot A's card.
- **Tests:** `tests/trading/test_robots_on_exness.py`:
  - `test_robot_a_s_learning_run_stops_for_good_30_percent_below_its_best_two_locks`. The run gains to 14,500 and falls back to its 10,000 (31.03 % below its best, nothing lost). With its account at 60 %, its own step stops it, tells the owner and stays stopped. The owner's button sets 30 %, and Robot B's limits are untouched. With its own step out of the way, R08 refuses the trade alone.
  - `test_a_learning_run_s_own_stop_is_30_percent_below_its_best`: the line (29.99 % trades, 30.00 % stops).
- **Qodo's review of S139a (PR #3):** 8 findings, none P0 or P1. Fixed:
  - the stop is judged first on every decision (a 24-hour exit too);
  - its entries not yet sent are withdrawn;
  - its best is never below its START money;
  - the button changes only the stop, and only down;
  - the card says "stopped for good";
  - the confirmation shows only for a learning run.
- **Qodo's second review (PR #3, 2026-12-07):** 6 findings, two of them P1. All fixed, each with a test that fails on the code before it:
  - **P1, the stop latched first.** It is judged on each new candle before a fresh price, the venue's status or its price step are needed. Those only build an order. Test: with the venue's status too old for an order, the run is still stopped, and it stays stopped once its equity is back above the line.
  - **P1, no deadlock.** `controls.withdraw_entries` locks the robot's entries first, in one order, then their approvals, as the sending of an entry does. Test: two PostgreSQL transactions, the sending holding the entry; the old order deadlocked.
  - **Lock 2 from the run's START.** `AccountLimits.drawdown_from` (hashed only when set); `context_builder.drawdown_from`. A new run on the same money is not stopped by an older best; a 30 % fall after its own START is. The button sets it to the running run's START.
  - **An approval binds its own account's rules.** `RiskPolicyParams.same_for_account`, `policy_at`, `execution/entry._same_rules`. Robot A's button no longer voids an entry of Robot B approved and not yet sent. A change to the policy's own rules still voids it (AT05).
  - **No limit pinned.** Without its account's own limits the button refuses. It never copies the policy's open risk into them.
  - **The card.** NEEDS ATTENTION when the stopped run still holds a trade and terminal 2 is silent.
- **Qodo's third review (PR #3, 2026-12-07):** 8 findings, 3 of them High. All fixed; the eighth had already been fixed in the second round.
  - **High:** one lock order for every writer of an entry and its approval:
    - the authority state, shared;
    - then the entries, in id order;
    - then their approvals;
    - then the audit chain.

    The robot's stop (`trend_test.latch`) withdraws before it records itself. `approvals.revoke` and `expire_sweep` lock the entry first, and `controls.withdraw_entries` shares the authority state. A stop, a send, a revocation, an expiry and the emergency stop never deadlock.
  - **High:** a risk check's R08 window comes from the policy it judges with (`context_builder.build_context(policy=)`).
  - **Medium:**
    - an approval survives only policy versions that all checked its account the same way (`entry._same_rules`, `policy.versions_after`);
    - the account-stop button refuses a run that changed after the page was read;
    - the card warns as soon as the 24-hour exit would wait (its own price check);
    - an unreadable policy leaves the card standing.
- **Qodo's fourth review (PR #3, 2026-12-07):** 2 new findings, both High. Both fixed.
  - **A robot's decision takes the authority state shared before it writes anything** (`controls.decision_locks`). Without this, Robot B reaching its profit goal could deadlock with the owner's emergency stop.
  - **`expire_sweep` locks all its entries in one id-ordered pass.** Without this, it could deadlock with a robot's stop across an older expired proposal and a newer entry.
  - Two race tests on two connections, each failing on the code before.
- **Unchanged:** sizes, signals, exits, Robot B's own limits, the 100 USD run, every real account.

## S139c — Robot B's daily cap counts its filled trades (2026-12-07)

- **The request:** the owner's choice (b) of 2026-12-07: "count only filled trades. The daily loss limit stays as it is." On 2026-12-07 one real trade used all five of Robot B's approvals (the others requoted or expired at Exness), and it was blocked from 09:03 UTC.
- **The change (ADR-053; `trading/mandates.usage`, `CAP_COUNTS_FILLS`):**
  - Robot B's cap counts an approved entry that filled, or that may still fill (an entry on its way counts until it is known not to fill).
  - A requoted, expired or refused entry never counts.
  - An approved entry never handed on for sending stops counting once its time to leave (1 s) has passed: it is never sent. An entry whose answer was lost keeps its place until its outcome is known (Qodo's review).
  - Nothing else changes: the daily loss limit, the other limits, and every other rule's cap.
- **Test:** `tests/trading/test_robot_b_cap.py`. Seven unfilled entries in one day (five requoted, one expired, one refused by the terminal) leave the count at 0. The eighth fills and counts 1.
- **Qodo's review (PR #5):** 3 findings, none High, all fixed. The slot of an entry past its time to leave is freed at once. A test runs both sides of the cap on one day. The ADR no longer promises a maximum realised loss: a gap past the stop can exceed the daily limit before it stops new entries.
- **Unchanged:** signals, sizes, exits, Robot A, every real account.

## S139b — Qodo's other findings on S137+S138 (2026-12-06)

- **The request:** the owner's instruction of 2026-12-06: after S139, fix Qodo's findings on S137+S138 (PR #1), the P1 first (S139a, ADR-052). These are the other nine, P2 and P3.
- **The money of a learning run (`trading/venue_balance`, `/gold/test/start`):**
  - **Two presses at once** (Qodo 1): accepting the broker's balance and giving a robot all of its demo's money now lock the account first (`_lock`, `SELECT … FOR UPDATE`). A second press waits, then finds nothing left to give.
  - **Another account on its terminal** (Qodo 3): giving all the money trusts only a fresh report of the MT5 login the account was opened on (`broker_balance(now=)`, through `mt5_bridge.report_problem`, the same rule an order needs).
  - **START right after "Accept balance"** (Qodo 6): START accepts again only when that would change the books (`Gap.changes`). Before, it rolled back with "the books already hold the broker's balance".
- **Robot A's results in R** (Qodo 9; `gold/learning.entry_fills`, `edge.robot_a`, the learning card): a trade's R is its net over the filled ounces times the filled price's distance to its stop. A trade with no fill recorded keeps its plan's. The planned ounces and limit counted a partial fill, or a fill better than the limit, wrongly, and its edge's lower bound with them.
- **Robot B's edge after costs** (Qodo 10; `adaptive_risk.EdgeStats.b`, `edge.of_rate`): its target-first rate keeps the reward-to-risk it was measured at (its model's 2 to 1, before the spread). AdaptiveRisk takes the lower bound's win rate back at that ratio. It judges the edge at each trade's own reward after its costs (Exness's spread: about 1.76 to 1), and sizes from that rate. Before, a lower bound just above 0 at 2 to 1 counted as proven while it was below 0 after costs. Robot B's edge is negative today, so its size does not change.
- **The SIMULATED 100 USD Cent book (`gold/cent_book`):**
  - Qodo 4: its state for a new trade is today's; yesterday's day halt is over.
  - Qodo 5: a trade closes when its exit filled, not when its review was written.
  - Qodo 7: the real rules beside each trade cap it at 1 % only for its first 100 trades.
  - Qodo 8: they include the governor, and a trade the book's breaker refuses is one a real account would not take either.
- **The robots' OFF reaches a dormant HFM run** (Qodo's last review of S139, P3): OFF ends every active run of the demo robots' rules, an HFM one too while HFM's code is dormant (`hfm_demo.gold_mandates(dormant_too=True)`). None is active on production.
- **Tests:**
  - `test_hfm_is_neither_offered_nor_acted_on_and_its_runs_never_decide` (OFF ends the dormant run);
  - `test_two_presses_at_once_give_the_money_once_and_only_from_the_account_s_own_login` (`tests/trading/test_hfm_balance.py`);
  - `test_robot_a_s_learning_run_starts_right_after_the_balance_is_accepted_and_its_r_is_of_its_fills` (`tests/trading/test_robots_on_exness.py`);
  - `test_robot_b_s_rate_is_judged_at_each_trade_s_reward_after_its_costs` (`tests/unit/test_adaptive_risk.py`);
  - three Cent book tests (`tests/unit/test_cent_book.py`).
- **Qodo's review of PR #4 (2026-12-08):** 7 findings, 1 of them High. All fixed.
  - **High: a demo's money moves only on the MT5 login it was opened on.** That login comes from the audit record of its opening (`mt5_bridge.opening_login`). Before, it was inferred from the newest passed contract run on its terminal (`opened_on`), so another login could be trusted. An account without that record never has its money moved. `opened_on` reads the same record first. A read-only check on production (2026-12-08) found each of the three Exness demo accounts with exactly one such record, matching its terminal's report.
  - **One report answers everything.** Giving a robot all its demo's money reads the books, then one report: login, freshness, nothing open, and balance.
  - **START is not refused by an acceptance just before it.** It accepts the balance only if still needed, decided under the account's lock (`accept_if_needed`).
  - **The SIMULATED Cent book:**
    - the real rules' first-100 cap counts the trades a real account would have taken;
    - the governor's day breaker holds for the day once tripped (`day_halted`); a later winning exit never lifts it.
  - **Robot B's Telegram card** calls its edge proven only after its trades' costs, as its sizing judges it (`adaptive_risk.lcb_after_costs`).
  - **OFF ends a dormant HFM run quietly:** audited, with no message naming the broker kept out of sight (`mandates.end(quiet=)`).
  - **Tests:**
    - three in `tests/trading/test_hfm_balance.py` (the opening login, an order arriving while the books are read, START racing an acceptance);
    - two in `tests/unit/test_cent_book.py`;
    - one each in `test_governor.py` and `test_telegram_robots.py`;
    - the dormant OFF test in `test_exness_only.py`.
- **Qodo's second review of PR #4 (2026-12-08):** 1 new finding, High. Fixed.
  - **START judges its terminal's report when it reads it,** after any wait for the account's lock, not when START began (`manage_all(clock=)`). Before, a report that expired while START waited could still move the money.
  - Test: `test_start_that_waited_past_its_terminal_s_report_moves_no_money` (`tests/trading/test_hfm_balance.py`): the terminal falls silent while START waits 20 s for the lock; START refuses and no money moves. It fails on the code before.
- **Unchanged:** signals, exits, both robots' sizes today (Robot A at its probe, Robot B at its probe with a negative edge), every real account.

## S140 — The morning report: the robots first (2026-12-07)

- **The request:** the owner's request of 2026-12-06: every morning, each robot's trades, wins and losses in R, its balance, the SIMULATED 100 USD Cent book and anything blocked, in the system's own 05:00 UTC Telegram report.
- **What production showed:** the daily report was cut at 3,900 characters, mid-line, every day (2026-12-06 and 2026-12-07), and the robots' lines came near its end.
- **The change (`reporting/morning`, `reporting/daily`):**
  - The robots open the report, each apart:
    - whether it runs, or why not;
    - its balance as Exness reports it, and its result since START;
    - the trades it closed in the last 24 hours, each in R and in USD. R is the net over what it would lose at its stop, from the entry as it filled (`learning.entry_fills`); a trade whose stop is unknown is never given an R;
    - wins and losses, its record since START, and what is open;
    - its entries of the last 24 hours, and why the others were not traded, counted, in plain words: its daily cap, a risk check by name, the broker's answer, the 1-second rule;
    - a terminal that is not reporting, as BLOCKED.
  - The SIMULATED 100 USD Cent book follows. The health lines, accounts and briefing come after it.
  - The report is cut only between lines, and then says so ("… (the rest on the portal)").
  - If the robots' section cannot be built, a note says so, and the report still goes out.
  - The old robot lines keep only Robot A's simulation, while that runs.
- **Tests:**
  - `tests/unit/test_morning_report.py`: every reason production recorded, in words; R per trade; the cut between lines.
  - `tests/trading/test_morning_report.py`: Robot B's trade at Exness hits its stop. The report opens with it: −1.0 R from its fill, its balance, 1 tried and 1 filled, then the Cent book; a silent terminal 1 shows as BLOCKED; a failing section leaves a note and the rest goes out.
  - `test_robot_a_buys_one_ounce_in_the_uptrend_and_closes_after_24_hours` (`tests/trading/test_gold_trend_test.py`) reads Robot A from the new section.
- **Unchanged:** every robot's decisions, sizes and limits, every account, and the time the report is sent. Read-only.
- **Qodo's review of PR #6 (11 findings: 10 Medium, 1 Low; no High), all fixed:**
  - **A failed query no longer stops the whole report.** The robots' section, each robot, the Cent book and the briefing each run under their own savepoint. Before, a failed statement left the report's transaction aborted, so the note was written but every later query failed and no report went out. A failure is logged with its traceback (`log.exception`).
  - **One robot or the Cent book failing hides nothing else.** Each part has its own failure boundary and note.
  - **An open trade's protection is checked, not assumed.** A trade is "with Exness (protection check OK)" only when the position's protection state is ACTIVE and no stop-loss or take-profit incident is open. Otherwise a WARNING line opens the robot's lines.
  - **Open trades come from fills.** They are found through any mandate of the robot's rule on its account, ended ones included, by what each entry still holds (not what a new exit could take). An exit not yet filled is said ("an exit of 1 oz on its way").
  - **Closes are dated by the exit's fill.** A trade is reported once, in the first report after both its exit filled and its review was written; it is dated by the fill.
  - **Setups stopped before an order are counted** ("Setups not tried": a trade already open, the speed rule, …), in stable buckets from the robot's recorded decisions, never twice with an entry.
  - **"RUNNING, stopped for today: …"** when the learning-mode day stop holds.
  - **The entries' 15-second freshness rule** (`sim.FRESH`), not the panel's 60 seconds, decides BLOCKED. The balance says "last reported … ago" when its report is old. No usable price is said too.
  - **Risk refusals are named by check.** That covers proposal-time ("R08 …") and execution-time ("Blocked: R08 … | R06 …") refusals, one entry once under its first check.
  - **The Cent book's current governor halt is said** ("HALTED (SIMULATED): …"; `cent_book.Book.halted`).
  - **Required lines come first, and reasons are bounded.** Each robot's required lines (status, warnings, balance, totals, open, entries) and the Cent book come before each closed trade, one per line (up to 12 a robot, no longer only 5), so a long list shortens only itself. Reasons are bounded to 70 characters.
- **The forward test scored nothing while Robot B ran (found 2026-12-09, fixed here; `gold/predictions.tick`):**
  - **The cause:** Robot B's decision runs before the forward test in the same loop and stores the candle's prediction itself. The forward test then found it and returned before scoring.
  - **The damage:** production had no outcome scored after 05:40 UTC on 2026-12-09 (89 minutes pending at 07:09). Outcomes were scored only at moments when the robot did not reach its setup check.
  - **The fix:**
    - outcomes are now scored once at each new candle, whoever stored its prediction;
    - the scoring window is 24 hours (was 6) over the last 1,600 candles, so the missed outcomes are caught up after the release;
    - a prediction older than the candles read is skipped, never judged on later candles.
  - **Test:** `test_outcomes_are_scored_though_the_robot_made_each_candle_s_prediction_first` (`tests/trading/test_gold_m1.py`). It fails on the code before.
- **Exness only in the morning report (the owner, 2026-12-09: "it must say 'with Exness (protection check OK)' … so HFM can never come back in what I read"):**
  - Production's robots are on Exness, so the report says "with Exness (protection check OK)". "With HFM" appeared only in the HFM test world, where HFM's dormant code is switched on.
  - The report never prints a broker name hidden while HFM is dormant: `morning.broker_word` says "the broker" in its place, through `exness_only.hidden`.
  - `test_nothing_the_owner_sees_says_hfm` now builds the morning report on its own and counts HFM in it: 0. It also checks that both robots' parts are built and none is replaced by a failure note.
  - The open trade's exact line, in production's Exness world, is checked in `tests/trading/test_morning_report.py`.
- **Qodo's second review of PR #6 (5 findings, all Medium; no High), all fixed:**
  - **One trade's protection never vouches for another's.** "Protection check OK" now comes from the broker's own record of that very trade in its terminal's fresh report of the robot's account (`mt5_bridge.entry_protection`):
    - every position of the trade carries exactly its stop and its target;
    - together they hold all it still has open.
    - Before, the account's one position state could say ACTIVE for a second trade whose stop the broker did not hold yet. An open incident still comes first.
  - **A report of another account is never shown as the robot's.** The terminal's report must be of the robot's own demo (`mt5_bridge.account_problem`: the trading path's own rule, without the report's age): a demo, in USD, the login the account was opened on. Otherwise it says "BLOCKED: terminal N reports another account …", and neither the balance nor the equity is shown.
  - **The day's stop needs no price.** It is worked out from realized results alone, so a silent terminal no longer turns "stopped for today" into "RUNNING". Both are said.
  - **The trading mode is said.** In an emergency stop or protection only: "BLOCKED by the trading mode: …". Its open trades and their protection are still shown.
  - **A prediction is judged only on its own four hours (`gold/predictions._window`).**
    - A candle that opened later never decides it, however few candles came between.
    - After a gap in the feed (more than 5 minutes of open market without a candle; gold's daily break and weekend are not gaps), nothing is decided, not even "neither": a level may have been reached in the gap.
    - Before, the first 240 candles read could reach hours past the deadline. The day-long catch-up window made that likelier.
    - "Neither" is said only once a candle after the four hours shows they passed, dated at their end.
  - **Tests:**
    - `test_one_entry_s_protected_position_never_vouches_for_another_s` and `test_a_report_of_another_account_is_never_taken_for_the_robot_s` (`tests/unit/test_morning_report.py`);
    - `test_an_outcome_is_never_decided_by_a_candle_after_its_four_hours_or_across_a_gap` (`tests/trading/test_gold_m1.py`);
    - in `tests/trading/test_morning_report.py`: Exness's record loses the trade's stop while the account's state still says ACTIVE (WARNING); protection only (BLOCKED, the trade still shown); a silent terminal with the day's stop reached (both said); terminal 1 reporting terminal 2's login with a distinctive balance (BLOCKED, the balance never shown).
- **Qodo's third review of PR #6 (4 findings, all Medium; no High), all fixed:**
  - **A terminal off its broker confirms nothing.** When MT5 has lost its link to Exness, or its Algo Trading is off, and the bridge still reports, the report says "BLOCKED: terminal N: …" (`mt5_bridge.trading_off`, the order path's own rule). A cached position never earns "protection check OK", and the balance is labelled "last known".
  - **A login that cannot be checked shows nothing.** When the login the robot's account was opened on is not on record (`mt5_bridge.opened_on` is None), its terminal's figures and its trades' protection are not shown, with a WARNING. The order path is unchanged.
  - **A closed market is not a gap in the feed.** Once the broker's own 1-minute history of a prediction's four hours has been read after they ended (`hfm_candles.broker_read`: the hourly `gold.candle_history` read of 1,500 candles), its minutes without a candle are its market's (a holiday's early close). The prediction is judged on it. Before that, a gap of more than 5 open minutes still holds it back.
  - **Held-back predictions never crowd out newer ones.** `predictions.score` reads every prediction of the 24-hour window still without both outcomes, not only the oldest 400.
  - **Tests:**
    - `test_predictions_a_gap_holds_back_never_keep_newer_ones_from_being_scored` (`tests/trading/test_gold_m1.py`): 468 predictions held back by two 30-minute gaps and a newer one with its target hit. The newer one is scored at once and nothing else is written. After the broker's own history is read, each is judged on it.
    - The holiday-close cases in `test_an_outcome_is_never_decided_by_a_candle_after_its_four_hours_or_across_a_gap`.
    - In `tests/trading/test_morning_report.py`: terminal 1 off Exness while reporting (BLOCKED, no "OK", balance last known), and an unverifiable login (no figures, a WARNING).
- **Released to production 2026-12-09 19:08 UTC (9e3352d, PR #6; full check 1,621 passed; VM VERIFIED; live trading disabled).** Read-only after: the forward test caught up (1,616 outcomes of predictions from 05:40 UTC on; none older than four hours left unscored), all three Exness bridges fresh, the morning section with the robots first and Exness named.

## S140a — Qodo's fourth review of PR #6 (2026-12-09)

Qodo's fourth review of 9e3352d: 5 findings (4 Medium, 1 Low; no High). S140 was released as checked; these follow.
- **A read during a closure scores without a new candle.** The outcomes are scored by a job of their own, `gold.predictions_score` (`predictions.score_now`), every 5 minutes, 30 s off the candle closes. Every pass scores (since Qodo's review of PR #7, below: at first a pass ran only when the newest candle or the broker's history read had changed): a read during the weekend or a holiday decides predictions with no new candle. The scoring window is the broker read's (4 days), so a prediction before a long closure (Christmas and its weekend) is judged when the market reopens, not dropped after a day.
- **Scoring never delays a robot's step.** The robots' one-second loop (`gold.sim_tick`) only stores each candle's prediction (`predictions.tick`). Each prediction's window is taken once for both sides, read in place (no copy of the candles after it), and the event loop is let go between predictions.
- **The broker read is one snapshot.** `hfm_candles.broker_read` returns when the history was asked, and its oldest and newest candle, from one statement (`BrokerRead`). Before, a read stored between its two statements could leave the oldest candle as nothing, and the pass stopped.
- **A read must reach the end of the four hours.** `predictions.confirms`: the read was taken after they ended, from before them, and its newest candle is their last minute of open market or later (since Qodo's review of PR #7, below: at first, in their last 5 minutes), or the market was closed from it to their end (a weekend, the daily break; each broker's own hours since Qodo's review of 8c721ae, below). A read that stops earlier while the market was open may come from a terminal that lost its broker: its missing minutes are not a closed market. A holiday's early close is judged once a read after the market reopened reaches past it. And `gold.candle_history` stores nothing while MT5 has lost its link to the broker; it asks again at its next run (10 minutes), not in an hour.
- **An unverifiable login hides the figures, never an outage.** The morning report reads the terminal's age and its link (`Terminal.off`) whatever account it reports. "Has not reported for …" and "MT5 has lost its link to the broker" are said beside the unverifiable-login WARNING or the other-account BLOCKED. The balance and the protection stay unshown.
- **Tests:**
  - `tests/unit/test_forward_test_jobs.py`: the scoring job starts 30 s past each 5-minute boundary, never on a close; the robots' loop decides Robot A while a scoring pass never ends; the history job asks and stores nothing from a terminal off its broker, and reads every timeframe once linked.
  - In `tests/trading/test_gold_m1.py`:
    - `test_the_brokers_history_confirms_four_hours_only_when_it_reaches_their_end`;
    - `test_a_read_that_stops_inside_the_four_hours_never_closes_their_gap`: a read that stops 90 minutes early records nothing; a full read then records the hit at minute 200;
    - `test_a_read_during_a_closure_scores_its_four_hours_without_a_new_candle`: a Friday prediction scored by the weekend's read, with the same newest candle;
    - the robots' step never scores.
  - In `tests/trading/test_morning_report.py`: an unverifiable login with a silent terminal, and then with one off its broker (both said, no figures).
- **Qodo's review of PR #7 (4 findings, all Medium; no High), all fixed:**
  - **A read must reach the very end of the four hours.** `predictions.confirms` leaves no open-market minute unseen after the read's newest candle; only a closed market (a weekend, the daily break) may follow it. The 5 minutes a quiet market may lack inside the four hours are no proof at their end: a level reached there would have been lost to a "neither" that nothing could correct.
  - **One terminal off its broker never holds back the history.** `gold.candle_history` reads from the first market data bridge, in order, that reports now, is linked to its broker and keeps the broker's clock (`jobs.history_adapter`). It is read-only: no robot's order is routed by it.
  - **A catch-up reads every candle it needs.** `predictions.score` reads every complete candle from the oldest pending prediction's on (`hfm_candles.candles_from`), not the newest 1,600, so a prediction days old is judged on its own stored candles.
  - **Every pass scores.** The skip cache is gone: an older candle filled in later (the daily backfill) changes neither the newest candle nor the read, so no key of the two could say that nothing changed. A pass with nothing pending reads one statement.
  - **Tests:** in `tests/trading/test_gold_m1.py`:
    - `test_a_read_five_minutes_short_of_the_four_hours_end_never_says_neither`: a read ends at minute 235, and nothing is recorded; a full read then records the hit at 238;
    - `test_a_catch_up_reads_every_candle_its_predictions_need`: 1,900 candles, with the hit at 100;
    - `test_a_candle_filled_in_later_is_scored_at_the_next_pass`.
    
    In `tests/unit/test_forward_test_jobs.py`: the first terminal off its broker or silent, so the second is read; the first linked, so it alone is read; both off, so nothing is read and it asks again in 10 minutes.
- **Qodo's review of 8c721ae (2 Medium, 1 Low; no High), all fixed:**
  - **Each broker's own gold hours.** `predictions.gold_open` counted 16:58 and 16:59 New York as open, while Exness's candles (13,483 stored 2026-11-26 to 12-10) end each day, Fridays too, with the one opening at 16:57 and start again at 18:00 (on Sundays at 18:01). A weekend read ending with Friday's 21:57 UTC candle therefore never confirmed four hours ending in the closure: their "neither" waited for Sunday's candles (a daily close: an hour). `predictions.SESSIONS` holds each broker's hours in New York time; Exness's hourly history (2021 on) has the same 17:00 New York break in summer and winter. Only the forward test's scoring reads these hours: no robot's decision does.
  - **A terminal that cannot answer a timeframe hands it to the next.** `jobs.history_adapters` lists every market bridge fit to read from (reporting, its account checked, linked to its broker, on the broker's clock, a bridge version that sends candles). `gold.candle_history` asks each timeframe of the first; one that does not answer in time is not asked again that run, and one with no candles hands that timeframe to the next. Any timeframe left unread is asked again at the next run (10 minutes), though the 15-minute candles are fresh: a failed read never counts as the hour's.
  - **The notes above follow the rules now in force** (the scoring pass, the end of the four hours).
  - **Tests:** `test_gold_hours_are_each_brokers_own_in_new_york_time` (winter, summer, HFM), `test_a_timeframe_the_first_terminal_cannot_answer_comes_from_the_second`, `test_a_timeframe_no_terminal_answers_is_asked_again_at_the_next_run` and an old bridge program in `test_the_brokers_history_is_read_from_a_terminal_linked_to_its_broker` (`tests/unit/test_forward_test_jobs.py`); the weekend case now ends Friday's feed at 21:57 UTC and a read one minute short of it is refused (`tests/trading/test_gold_m1.py`).
- **Qodo's review of 99a15e4 (3 Medium; no High), fixed with S141:**
  - **A timeframe left unread is never hidden.** A partial read kept the last whole read's time, so when that was recent and the read had repaired the 15-minute candles, the 1-minute ones could wait for the hour. The timeframes still to read now have their own list (`jobs.HISTORY_LEFT`): each is taken out once stored, and what is left is asked for again at the next run (10 minutes), however fresh the others are. An error in the middle of a run leaves the rest on it too. A terminal that does not answer in time is not asked again that run, so the timeframe it hung on goes to the end of the list: it never keeps the others waiting.
  - **The candle still forming is no answer.** A terminal that sends only that one hands the timeframe to the next terminal, and it stays on the list if none has a closed candle.
  - **A retry asks only for what is left,** not for the other timeframes again: their pages hold the terminal's one MT5 thread, which an order also needs. Everything is asked for again an hour after it last was, or when the newest 15-minute candle is old (unless those candles are themselves still to read).
  - **Tests** (`tests/unit/test_forward_test_jobs.py`): `test_a_timeframe_no_terminal_answers_is_asked_again_by_itself_at_the_next_run`, `test_a_repaired_history_never_hides_the_timeframe_still_unread`, `test_old_15_minute_candles_still_to_read_do_not_read_the_others_again`, `test_a_run_the_database_stops_leaves_the_rest_to_the_next_one`, `test_a_timeframe_that_hangs_never_keeps_the_others_waiting`, `test_the_hour_runs_from_the_last_time_everything_was_asked_for`, and the forming candle in `test_a_timeframe_the_first_terminal_cannot_answer_comes_from_the_second`.
- **Released to production 2026-12-10 11:06 UTC (99a15e4, PR #7; full check 1,632 passed; VM VERIFIED; live trading disabled).** Read-only after: all three Exness bridges fresh and linked to their broker, Robot A RUNNING and Robot B PAUSED by the owner as before, `gold.predictions_score` on its schedule, and no prediction past its four hours left without its outcomes (the 147 rows without any are those made without a probability: the market closed or about to).

## S141 — The governor of Directive v3 §4 in SHADOW on the robots' demos (2026-12-09)

The owner's decision of 2026-12-06: on the robots' demos, the governor's size ladder replaces "stop for the day after 3 losses in a row". Shadow first (this slice), then enforce (S142, its own release, once the shadow's records are read).
- **The switch:** `flags.GOVERNOR`: SHADOW for Robot B (`gold_m1`) and Robot A (`gold_trend_buy`), OFF for anything else. It changes only by a reviewed release.
- **The governor's state** (`controls.governor_now`, in `controls.results`, so every decision has it at no extra statement): the robot's own closed trades since START, each by its own fills and on the UTC day it closed, in the order they closed (since Qodo's review of PR #8, below), on the amount it started with (its mandate's capital). A PAUSE and a RESUME change none of it. It uses the demo breakers: 6 % of a UTC day's start lost stops the day; 30 % from its best suspends it.
- **Beside each entry** (both robots): what the governor would make of it (`controls.governed`): its size times the multiplier, down to the volume step; nothing under the smallest trade; nothing while a breaker halts; never more than the size it has. It is a reason line "SHADOW — governor v3, not acting: …" just before the decision's own line, which stays last, and a `governor` record in the trade's details (mode, multiplier, halted, why, quantity). The trade itself is unchanged.
- **Beside each stop for the day after losing trades in a row:** what the governor would do instead: trade on at its multiplier, or open nothing either (a breaker). Never beside the daily loss limit's stop, which stays on the demos. The 3-loss stop still acts.
- **The morning report:** one line per robot after its record: "Governor v3 (SHADOW, not acting yet): its next trade …".
- **Worth knowing before S142:** Exness's smallest gold trade is 1 oz (0.01 lot), and Robot B trades 1 oz on its 100 USD demo. So any multiplier below 1 means Robot B would not trade, and its shadow says so ("… is under the smallest trade (1 oz): it would not trade"). Robot A, on its 10,000 USD demo, has room to shrink.
- **Tests:** `tests/unit/test_governor_shadow.py` covers the state from closed trades (the streak, the re-arm, the drawdown, the day and demo breakers), the shrink to the volume step, the shadow beside a 3-loss stop but not the daily loss limit, and the entry's line and record. `tests/trading/test_robot_learning.py` covers Robot B's entry and its 1-loss stop, and Robot A's entry, each with its shadow line before its own. `tests/trading/test_morning_report.py` covers the morning line after the record.
- **Qodo's review of PR #8 (2 High, 4 Medium):**
  - **A trade's own result** (High, fixed). A review's result is worked out from the account's average entry price: right for the account, but with two trades open at once a part of one's result is written to the other, and a win can read as a loss. The governor now counts each trade by its own fills (`controls._by_its_own_fills`).
  - **The day a trade closed** (High, fixed). A loss made at 23:59 and reviewed after midnight stopped the new day. Its day is now its last exit's fill.
  - **Reviews of the same moment** (fixed) are read in the order their trades closed, then by their id; before, in whatever order the database gave them.
  - **The smallest trade** (fixed). Robot A's is read from its own terminal (`volume_min`), not taken to be its volume step. The stop's note and the morning line say a smaller trade at the size of the robot's last closed one, and that it "would not trade" when that is under the smallest: for Robot B's 1 oz, any multiplier below 1.
  - **RESUME does not reset the governor** (kept, now documented and tested). A button that forgot the losses would raise the size after them. "The owner restarts it" is a new START: its own trades, its own amount. What lifts a 30 % suspension is for the owner to confirm before S142 enforces it.
  - **Swap credits** (not changed). A fill's fee is never negative, so a net credit would be left out of a trade's result. None exists here: gold on all three Exness demos has `swap_long` -627.4 points and `swap_short` 0 (read 2026-12-10). One that appeared would show as a balance difference, which stops the account until the owner accepts it.
  - **Tests:** `tests/trading/test_governor_records.py` (two trades open at once through the real booking, a review after midnight, reviews of the same moment; it fails with any of the three put back), and `tests/unit/test_governor_shadow.py`.
  - **For a slice of its own** (the owner's OK first: both change what the robots count or may open):
    - **The recorded result.** The robots' own counts (losses in a row, won and lost, R) read that same review result. Of the robots' 17 closed trades up to 2026-12-10, two were open together (2026-12-08); each was recorded 0.021 USD off and no win or loss changed places.
    - **A second BUY beside an open one is always refused.** Robot B may have two trades open, but the books hold a demo CFD as if paid in full: with 1 oz bought, the free cash (R07) reads about -3,700 USD, so a second BUY is refused ("needs 7.56 … free cash is -3684.83"; three times since 2026-11-30: twice on 2026-12-08, once on 2026-12-09). Two SELLs are not (two were open together on 2026-12-08), because a sale adds its value to that cash. It refuses trades the owner's rule allows and opens none it should not; the open-risk and position limits hold either way.
- **Released to production 2026-12-10 13:21 UTC (b131ac3, PR #8; full check 1,646 passed; VM VERIFIED; live trading disabled).** Read-only after: the three Exness bridges fresh, Robot A RUNNING, Robot B PAUSED by the owner, no incident. The governor on their real trades: Robot A (3 closed) at full size; Robot B (10 closed, 1 won) x0.5, so its 1 oz "would not trade". Its words said "after 3 losses in a row x0.5", while the step had been reached by six losses before a win: corrected in S141b.

## S141a — Robot B's PAUSE and RESUME on its own card, and an MT5 reconnect is no alarm (2026-12-10)

The owner could not find Robot B's PAUSE on 2026-12-10. The only one was on the dashboard, under a line naming its account and not the robot. Once paused, its card on My Gold Auto-Trader still said RUNNING, and its RESUME was only in the HFM section, hidden since S139. The same night, from 01:45 UTC, four CRITICAL "non-demo account" alarms reached Telegram for the robots' own demos.
- **Robot B's card says what it is.** `board.RobotBSetup` reads the robot's controls: RUNNING only while they say so, otherwise PAUSED (amber), or LOSS LIMIT / TARGET REACHED, with since when and why. While it is RUNNING but stopped for today, it says so in the morning report's words ("stopped for today: 3 losing trades in a row today (your limit is 3); it starts again by itself at 00:00 UTC"). It never says that Exness holds a trade's stop: the robot also pauses itself when Exness does not, and that reason is shown.
- **PAUSE and RESUME on that card,** through the existing routes: PAUSE Robot B (no code: it only takes risk away) and RESUME Robot B (the owner's code). RESUME says what it starts afresh: its losing trades in a row count from 0 again, even if they had stopped it for today (so since S124); today's loss limit and its number of trades a day still count the whole day. Both come back to the card.
- **PAUSE pauses only a RUNNING robot** (`controls.set_status(only_from=…)`, decided by the database as it writes). PAUSE is on two pages now, so an old page could rename the robot's own pause ("The broker does not hold the stop-loss of …") to the owner's, or stop a robot that is closing its trades. Neither opens a new trade, so nothing is lost.
- **The dashboard names the robot:** "RUNNING — Robot B (Exness demo 1) · exness-demo-1: …", the button "PAUSE Robot B", and a paused robot's RESUME leads to its card. While it is paused, the dashboard no longer says that it starts again by itself or takes every setup.
- **MT5 reconnecting on the bridge's own demo is no non-demo alarm** (`bridge_sync.reconnecting`).
  - **Cause:** MT5 moves to a better access point by itself and may then "perform full synchronization". All 11 such alarms of the Exness demos (2026-11-27 to 12-10, 2 to 59 s) fell inside one of these synchronizations by the terminals' own journals, to the second; a sign-in without that step raised none. Each was CRITICAL on Telegram and stopped every account meanwhile (R15).
  - **What was missing** was not stored, but only the currency fits: the bound bridges report only after checking the account's fingerprint and its DEMO mode, and the currency is the one thing only the server checks. If it is ever anything else, the alarm stays CRITICAL and now says what.
  - **Only this is excused:** a report with the fingerprint of the account opened on that bridge, in DEMO mode, with no currency. It still gets no trading command. It is noted in the portal at once (`trading.bridge_reconnecting:<bridge>`, INFO) and is a WARNING on Telegram once 2 minutes have passed without a complete report; R15 stops no other account for it. The 2 minutes run from the first incomplete report, whether more of them come, come with gaps, or stop: the health job (every 30 seconds) tells of a terminal that went silent in the middle of a reconnect, and says that it is silent.
  - **Said as it is everywhere:** `account_problem` words it "MT5 is reconnecting and has not loaded the account yet" (it read "the account's money is in an unknown currency"), so a robot's decision, the morning report and a reconciliation that meets it no longer speak of another account or tell the owner to log MT5 back in. It refuses exactly what it refused before. The reconciliation's alarm for it is its own (`accounting.venue_unreachable:<account>:reconnecting`), so a terminal that then goes silent with a trade open is told again, with the advice for that. The morning report says "reconnecting" only from a report under 15 seconds old; from an older one it says that the last report was not complete, beside how long the terminal has been silent.
  - **Everything else is the CRITICAL alarm at once, as before:** another account, another currency, any other mode, or an account the server cannot recognise. A reconnect does not end an alarm already open: it stays until a complete report of that account, or until MT5 is signed in to no account (S110). Its text now also says what is wrong with the account.
- **Qodo's review of PR #9 (4 Medium, 2 Low; no High), all fixed:**
  - **A reconnect that ends between two runs of the health job** after 2 minutes is told once, as over ("MT5 reconnected after 2 min 5 s"): it was resolved without a word (`bridge_sync._end_reconnect`).
  - **Told while MT5 still reported, then silent:** the health job brings an open reconnect's words up to date without a new message, so it says that the terminal is silent and no longer that both robots wait for it.
  - **No login on record to recognise the account by:** a report without its currency is never said to be reconnecting there (the CRITICAL alarm already did not excuse it); it is said as before S141a, "an unknown currency", with that advice.
  - **One outage, told once.** A reconnect in the middle of an outage that began as a silence is that same outage: one incident, its words the latest, no new message; a silence after it is not told again. A reconnect on its own is said in the portal only (its advice is to wait; the bridge's own alert tells the owner once it lasts). A silence after a reconnect is told, with its own advice. New trades stay blocked until the account reconciles.
  - **HFM's recovery check** counts a reconnect as an outage, and says it as one.
  - **Robot B's PAUSE, RESUME and the dashboard's RESUME link** go to its own card by its account (`robot_setup.card_of`), whether HFM's section is shown or not.
  - **Tests:** `tests/e2e/test_bridge_sync.py` (back at 125 seconds; told, then silent; no login on record), `tests/trading/test_hfm.py::test_a_reconnect_inside_an_outage_is_that_outage_and_is_told_once`, `tests/trading/test_hfm_real_ready.py::test_recovery_is_shown_from_a_real_outage`, and the card test with HFM's section shown too.
- **Unchanged:** the robots' rules, sizes and stops, who may pause or resume, every order route and adapter, and what gets a trading command.
- **Known and left:**
  - A decision already under way in the second PAUSE is pressed can still send that one order, with its stop and target.
  - Gold's candles come from the first Exness terminal that reports, terminal 1 (S125). While terminal 1 reconnects it still reports, so no terminal makes candles and both robots wait; the WARNING says so. Letting the next terminal take over then would change what the robots read: the owner's choice, in a slice of its own.
- **Tests:**
  - `tests/unit/test_bridge_reconnect.py`: what is and is not a reconnect, its words, its own reconciliation cause, and the health job;
  - `tests/e2e/test_bridge_sync.py::test_mt5_reconnecting_on_the_bridges_own_demo_is_no_alarm_unless_it_lasts`;
  - `tests/trading/test_robots_on_exness.py::test_robot_b_s_own_card_pauses_and_resumes_it_and_says_which_it_is` (as production ships, HFM's code dormant);
  - `tests/trading/test_morning_report.py`: the card stopped for today, and the report while terminal 1 reconnects and once it is silent.

- **Released to production 2026-12-11 18:51 UTC, on its own** (5f59e98, PR #9; full check 1,658 passed; VM VERIFIED; live trading disabled), the owner's "deploy S141a" after their RESUME of Robot B had not reached the server (its button was in the hidden HFM section). Read-only after: S141a's code present, no live adapter, all three Exness reports fresh, no incident since; Robot B's card drawn from production says PAUSED (since 10 Dec 06:12 UTC, paused by the owner) with RESUME Robot B and the owner's code; Robot A RUNNING as before.

## S141b — A trade's own result, a SELL's review, and Robot B's second BUY (2026-12-10)

Faults in how trades are recorded and allowed, three found while answering Qodo's review of PR #8 and one by this slice's own review (ADR-054). All are older than S141. The first two change what the robots count and what Robot B may open, so this goes live only with the owner's OK.
- **A trade's result is its own.** A review took it from the account's average entry price, so with two trades open at once a part of one's result was written to the other. `fills.own_result` works it out from the trade's own fills, with the books' own arithmetic (`fills.book`, now one function for both). A trade that was alone in its market has the very figure it had before. What the books realized is kept beside it (`actual.realized_in_the_books`).
- **A second BUY beside an open one is let in, as a second SELL already was.** R07 read the cash of books that hold a demo CFD as paid in full: about 3,700 USD below zero with 1 ounce bought, so Robot B's second BUY was refused three times since 2026-11-30. On a demo with CFDs on margin it now judges the free margin: equity less what the open positions and resting entries hold back at the policy's leverage. Robot B's other limits are unchanged. Real money and every fully-paid account are judged as before.
- **A SELL's review is right.** Its exit price was its own entry price, and the parts of its result and its entry slippage had a BUY's signs. The result in USD was right. Past reviews are append-only: the training page takes the exit and the slippage from the fills instead, and the page of an old SELL says that its parts are not shown.
- **The training page's "how far it went" columns** (MAE, MFE) read HFM's candles alone, so every trade at Exness had none. They read the trade's own broker's.
- **The governor says why a step is held.** With a step reached by a longer losing streak and held through a win, it named the present, shorter streak beside it ("after 3 losses in a row x0.5"). It now says "after a losing streak x0.5 (until 2 wins or a new best)". Words only: the multiplier was right.
- **R20, the real-money cap, counts a short as a long.** It was left out. Real trading stays off, and no account can reach this check today.
- **No trade against an open one** (found by this slice's own review, before any release). Exness's demos would hold a SELL beside a BUY; the books hold one direction, so the second fill would stay out of them and its alarm would block every account. The old cash check refused a SELL beside a BUY by accident, and a BUY beside a SELL was let in. Now R12 refuses both, on every account, and Robot B says why it waits. It never happened on production.
- **The portfolio and the morning report show each account's own limits** (`queries.portfolio`, `policy.for_account`). They showed the policy's 20 % drop for every account, while the risk check judged Robot A's demo at its own 30 % and Robot B's at 60 %.
- **One outage is told once by the account's own alarm too** (found by a second review of S141a). A terminal that is back but still loading its account was "healthy again" in Broker Connections, so a silence after it rang the owner's phone a second time. It is now "MT5 is reconnecting" (DEGRADED): an open alarm stays open, and on its own it is said in the portal only (`connections.check_health`).
- **HFM's recovery check counts only outages that can end by themselves:** a silence and a reconnect, not another account or another currency on the terminal, which somebody ends (S141a had counted all; the page is hidden while HFM is dormant).
- **Qodo's review of PR #10 (2 High, 6 Medium), all fixed:**
  - **High: two entries of one account at the same moment.** The execution cycle and a robot's own sending could each authorise another approved entry of the account, neither seeing the other's order. They are now taken one at a time per account. It never happened; it is older than S141b.
  - **High: cash from before a fill beside positions from after it.** The equity could be too high by a whole trade for one check. The account's cash, positions, open orders and result of the day are now read as of one moment (`context_builder.books_now`, which Robot B's own sizing uses too), or they are unknown and the check does not pass. Older than S141b too.
  - **An exit whose id sorts before its entry's** (another process's clock) still gives the trade's own result: its entries are taken first.
  - **How far a trade went** (the training page): between its first entry fill and its last exit fill, not its proposal and its review; a SELL at the ask, from the spread at its decision.
  - **A real account's terminal that has been loading for 2 minutes** is told on Telegram, once (the bridge's own alert is for demos), and it hides no other warning. A short reconnect stays in the portal.
  - **An unknown cash** is shown as UNKNOWN, never as 0.00.
  - **Robot B's stop for good** takes its waiting entries back before it writes its record, as Robot A's does, so it cannot deadlock with a send of one of them.
  - **HFM's recovery check** does not count an outage closed because another cause took its place.
  - **The release steps** in the runbook pause Robot B first, since it decides every minute; start only if nothing is open after the close; resume it only if its last trade today did not lose (RESUME counts its losses in a row from 0 again).
- **Qodo's second review of PR #10 (3 P0, 2 P2; on the fixes above), all fixed:**
  - **P0: what ended while an entry waited.** An entry that waited for another one of its account was judged by the time before its wait: an approval or an intent that had expired meanwhile, or a news window that had opened, still let it out. The check is now timed after every wait (`execute_intent`).
  - **P0: a stop cancelled while the prices were read** still counted as a protection in the loss if every stop is hit (R19), and could let a trade in beside a holding with no stop. The account's books are now stamped by their ledger's length and every order's version, before and after the whole reading, prices included; anything that changed, and it is all read again (5 tries, 0.02 s apart). The first stamp, the cash and the day's result are one statement, so an order still leaves within its speed budget (167 statements of at most 170, `test_gold_m1.py`).
  - **P0: an exit judged on a reading that never settled.** After every try was overtaken by a fill, the last holding stood beside orders from after it, and an exit could be let through for more than was left. All of it is unknown then and the exit is not sent; it keeps its approval, and the next cycle tries it again.
  - **P2: a trade whose fills' ids are out of order and that left dust** (a fee taken in its own asset): its result depends on the order of its fills, so when the ids show that order is wrong the books' figure stands. Robots' trades at Exness and HFM pay in USD and never leave any.
  - **P2: how far a trade went** (the training page, its CSV) is taken from the whole 1-minute candles inside it and its own exit price; the minutes it entered and left in also hold prices from before and after it. A trade with no whole clock minute inside it shows none, and the page says so.
  - **The review of these fixes** (two independent reviewers: no high or medium fault) found two more, fixed too: an approval that ended while the account was read is no longer used (`execute_intent` takes the time again as it uses it); and a trade closed by hand while another job settled its stop could end with no result, and so never count in the losses in a row or the robot's day (older than S141b, in production: `adopt_venue_close` now writes the result after its audit record, as the stop's settlement does).
- **Qodo's third review of PR #10 (1 P0), fixed:** an entry's checks judged the time from before its account was read; a blackout (R13) that began during the read, a fraction of a second, could let it through. They now judge the moment after the read, and the blackout once more as the approval is used. Tests: `tests/trading/test_one_moment.py::test_a_blackout_that_begins_during_the_check_holds_the_entry` (while the account is read: the risk check itself refuses it; as it is sent: refused before the approval is used); each fails without its half of the fix.
- **Qodo's fourth review of PR #10 (1 P0, 1 P2, 1 P3), fixed:**
  - a blackout that began after the approval was used could still let the entry reach the broker. The hand-off to the broker now asks R13 once more, under the order's lock, just before the call; an entry refused there is never transmitted, and exits are never held;
  - a refusal found as the approval is used is kept in the risk-check history as the last pre-submission run;
  - each run and its refusal are dated at the moment they were judged.
  - Tests: the same test, with a third case (at the broker: authorised, refused, never sent) and the history checked in each case.
- **Qodo's fifth review of PR #10 (1 high, 2 medium, 1 low), fixed:**
  - an entry let through at the hand-off could still wait in the terminal's queue into a blackout: it now carries the next blackout's start as the time it must leave by (`send_by`), and the bridge refuses a command past it;
  - a refusal at the hand-off is kept as the last risk run, and the refusal is dated after the lock wait;
  - an entry order is stamped when its approval was used, after the check that allowed it, so the fill reports find that check's quote.
  - Tests: `test_an_entry_is_sent_before_the_next_blackout_or_not_at_all`, `test_an_entry_order_is_stamped_after_the_check_that_allowed_it`, and the hand-off case's history and date. Each fix undone fails its test.
- **The robots' own day (the owner's decisions of 2026-12-14, final; both robots, demo and real, settings of each robot's rule):**
  - no daily trade cap;
  - the only daily stop is the money lost in the day, Robot A 100 USD and Robot B 30 USD. Until 00:00 UTC, on any account, never a stop for good; an open trade keeps its stop and target;
  - losses in a row never stop or pause them; the account's lock after 10 in a row stays.
  - Code: `mandates.ROBOT_RULES`, `NO_DAILY_TRADE_CAP`, `RULE_DAILY_LOSS_LIMIT` (`Mandate.day_limit`), `NO_LOSS_STREAK_STOP`, and `controls.robots_day` and `streak_stops`. Each robot's card shows its day.
  - Before: Robot B had 5 trades a day, 29.43 USD a day and a stop after 3 losses in a row; Robot A had 5 trades a day, 100 USD (by its account) and a stop after 3 losses in a row.
  - Tests: `tests/unit/test_robots_own_day.py`, and `test_robot_b_cap.py` (the sixth trade fills; both cards). Tests that stated the old figures were updated. ADR-053 and ADR-045 amended.
- **The switch to real, the owner's requirement (2026-12-14), for the READY/switch work (not built):** each robot's daily loss limit and stop for good shown in USD and as % of the real balance, confirmed by the owner or replaced with new USD values before the switch completes (ADR-050). Until then no robot can start on a real account: `test_a_robot_never_sets_itself_up_on_a_real_account`, both robots.
- **A test that failed one run in three (found by the full check of 2026-12-13):** `test_robot_b_s_stop_for_good_never_deadlocks_with_a_send_of_its_entry` waited for Robot B's stop to queue behind a held entry by polling `pg_stat_activity` inside one transaction. Postgres reads that view once per transaction, so a first poll before the stop queued hid its wait for good. The stop always queued, as the code intends; the test could not see it. Every such poll (5, in `test_robots_on_exness.py` and `test_hfm_balance.py`) now clears the snapshot first (`pg_stat_clear_snapshot()`). Passed 8 runs in a row; it had failed 2 of 6 on the commit before.
- **GitHub's own check runs to its end again.** Its limit was 30 minutes and the full suite takes over an hour, so every run was cancelled; the limit is now 3 hours (`.github/workflows/ci.yml`).
- **Unchanged:** the books (position, average cost, cash), the reconciliation, the robots' rules, sizes, stops, daily limits and number of trades, and every order route.
- **Tests:**
  - `tests/unit/test_trade_books.py`: alone in its market, the very result of the books; two at once, each its own and together the books'; Qodo's own example; fees in the metal; exits that do not fit. A trade whose ids are out of order and that left dust goes to the books.
  - `tests/trading/test_trade_books.py`: Robot B with two BUYs, then two SELLs, open at once through the real booking: both let in, each review with its own result and exit, and the training page. A setup the other way while one is open: Robot B waits; and if it did ask, the risk check refuses it. How far a trade went, from its whole minutes and its exit price alone.
  - `tests/unit/test_risk_engine.py`: the margin left for a second trade, bought and sold; a resting entry; unknown equity; real money paid in full; R20 and a short; one direction at a time, both ways, on every account, exits untouched.
  - `tests/unit/test_attribution.py`: the parts of a SELL add up.
  - `tests/unit/test_governor.py`: a step held from a longer streak.
  - `tests/trading/test_robots_on_exness.py`: the morning report names Robot A's own 30 %.
  - `tests/trading/test_one_moment.py`: two approved entries executed at once (one is sent); a fill booked while the account is read (and an unknown cash said, not shown as 0); a trade closing while it is read; Robot B's size of one moment. Qodo's second review: an approval that ends, and a news window that opens, while an entry waits for another one; a stop cancelled while the account is read (refused by R19); an account that never settles (its exit waits, and goes with the next cycle); an approval that ends while the account is read. Each fails without its fix. `tests/trading/test_hfm_hand_trades.py`: a trade closed by hand while its stop is settled gets its result.
  - `tests/trading/test_robots_on_exness.py::test_robot_b_s_stop_for_good_never_deadlocks_with_a_send_of_its_entry`; `tests/trading/test_broker_connections.py::test_a_real_account_still_loading_after_two_minutes_is_told_once`. Each fails without its fix.
  - `tests/trading/test_broker_connections.py`: a reconnect on its own, and one in the middle of an outage; `tests/trading/test_hfm_real_ready.py`: another account is no outage that ends by itself.

## S141f — Robot B's order step stays fast as its trades add up (2026-12-16)

The owner's decision of 2026-12-15: "make Robot B's order step faster. No rule, limit or safety check removed or weakened; the 1-second rule stays exactly as it is" (ADR-058, DIR-48).
- **Measured first, on production (read-only).** From its decision to the hand-off to its bridge, Robot B's step went from 654 ms (median, 12-07) to 900 ms (12-15), and 15 of its 41 entries on 12-15 were refused too late by the 1-second rule (5 of 6 on 12-16 by 04:55 UTC). The causes:
  - `hfm_demo._held_entries`, every candle: three statements for each entry the robot had ever filled, 13 ms at 1 (12-07) to 274 ms at 32 (12-16);
  - the robot's edge, measured inside the order's second whenever ten minutes had passed: 82 to 166 ms;
  - next in line, found by this slice's independent review: the robot's own results (`controls.results`) summed every trade's fills again for each trade between about 20 and 300 of them, 21 ms at 31 closed trades on production and 163 ms at 250 on the test setup.
- **Fixed:**
  - what the past trades hold in one read (`proposals.available_by_intent`), value for value `entry_available`, built once when the module loads; on production 2 to 3 ms at 277 trades, a fixed number of passes over the tables;
  - the edge measured by the forward test's job (`gold_jobs.keep_edge_fresh`, from `gold.predictions_score`, every 5 minutes), outside the orders' seconds; a decision that finds none kept (up to 5 minutes after a restart) or one 10 minutes old still measures it itself, as before; one statement (`predictions.setups_record`);
  - the robot's own results summed once (`controls.results`): on production the same rows for all 36 runs of both robots, 21 ms became 5.
- **Found before the release:** the first version read the whole orders table once for every past trade (production's own query plan, 2026-12-16), so the step would have slowed again within weeks. Replaced, and the gate now catches it.
- **The speed gate** (`tests/trading/test_robot_b_speed.py`): production's path for Robot B, 4 trades, the scheduled jobs for a quarter of an hour, then 50, 100, 200 and 400 more past trades, then one more trade. It fails over 160 statements up to the hand-off (157 as production ships), when the long history adds any, when a read goes through more than 5 times the rows of its tables at any of those sizes (`EXPLAIN ANALYZE`), or when the edge is measured inside a step. Each known fault put back fails it. Its time is printed, not asserted (the same work took 0.5 to 3.7 s on the shared development machine as other programs' load swung).
- **Unchanged:** every rule (R01-R20), limit, lock, audit record, order event and notification; the final check before sending reads the database afresh; the 1-second rule (the same moment of decision, 1,000 ms, the same refusal); no migration.
- **Tests:** `tests/trading/test_robot_b_speed.py`; `tests/unit/test_available_by_intent_sql.py` (a fixed number of passes, never one a trade); `tests/trading/conftest.py` (after every trading test, `available_by_intent` equals `entry_available` for every intent, in one REPEATABLE READ snapshot); `tests/unit/test_forward_test_jobs.py` (the job as it is registered: the edge measured again after outcomes are written or at 4 minutes, not before; a failed measure keeps the kept one; the decision's own 10-minute rule unchanged); `tests/trading/test_robot_learning.py` (`setups_record` gives `accuracy`'s figures). `tests/trading/broker_helpers.py`: `verify_now` waits up to six counted rounds (a test failed once under load in S141c's full check of 2026-12-15).
- **Live since 2026-12-16, 10:36 UTC** (c0be3a4, the owner's "deploy S141f"). On production before any trade: 289 of 289 held amounts equal to the old way; Robot B's decision on a minute without a trade 337 ms (median) before, 111 to 140 ms after.
- **After the release, from the second independent review (one of its four parts finished; no wrong value found):** the held sums are made once by construction (`MATERIALIZED`), whatever plan PostgreSQL settles on, and the gate explains each read both ways. Two sentences here and in ADR-058 said "once" and "whatever the number of trades" where the code reads its tables a fixed number of times and grows in a straight line: corrected.

## S141c — A trade the owner closes by hand is the owner's (2026-12-11)

**Live since 2026-12-16, 14:36 UTC** (f0fe6eb, the owner's typed "deploy S141c").

The owner closed Robot A's trade T-20261209-AEKW by hand in MT5 on 2026-12-09, on purpose, and asked for evidence on five points; production showed it detected in about 5 s, booked exactly (+14.22 USD, Exness's own deal), counted in the day and the limits, and the robot going on, but counted as Robot A's own win everywhere it is judged and told in three messages that never said the owner closed it (ADR-055).
- **The mark:** `trading.hand_close.closed_by_owner`, from the exit's own first event (`closed_by_hand`, written as the broker's deal is booked), so past trades are read the same; a new review records `closed_by_owner`.
- **Not in the robot's record:** the learning card and its Telegram card (`learning._closed`), Robot A's measured edge (`edge.robot_a`), the morning report's won, lost and R (`morning.closed_trades`, its own line "closed by you in MT5"), the training page's statistics, for the rules it lists, Robot B's (`gold_training.report`; the trade stays listed, "closed by you in MT5", its CSV outcome CLOSED BY OWNER; Robot A's rule is not on that page).
- **Still in the money and the limits:** the books, the reconciliation, the day's result and loss limit, the losses in a row (R08 and the robots' day stops), the account's stops. Unchanged code.
- **Told once:** "✋ Robot A: trade closed by the owner in MT5, result +X USD." (`notify/telegram/robots.py`, `runner.py`); the hand-close alert stays in the portal when the deal closed the whole trade.
- **Unchanged:** every order, rule, limit and size.
- **Tests:** `tests/trading/test_owner_close.py`: Robot A's trade on its emulated Exness demo closed by hand: detected in the next order cycle, booked from the broker's deal (its net the broker's, the books its balance, the reconciliation passes), counted in the day and the losses in a row, marked, out of its edge, card, morning record and training statistics, told once in the owner's words, and its next signal taken.
- **The independent review (2026-12-13), both fixed:** the Auto-trader board and the weekly and monthly account lines left the owner's close in the robot's wins and losses; and a close only in part by hand, with the rest closed by the robot's own exit, was told as the owner's whole close. Tests: `test_owner_close.py` checks the board, the week and the message in part.
- **Qodo's review of PR #12 (2026-12-16, 4 minor findings), all answered:** the board and the weekly and monthly lines read the mark from the exit itself, so the owner's trade of 2026-12-09, reviewed before S141c, no longer counts as Robot A's win there; the daily report's list, the Portfolio page and the trade's own page say "closed by you in MT5"; the training page and its CSV show no R for it; a close in part is told as what it is (what is still open), then the trade's result once.
- **Found by the test of a close in part, an older fault:** the broker's stop, placed for the whole position, stayed "partly filled" for ever once a part had been closed by hand, so the trade never got its result and its loss never counted in the robot's day. It had never happened on production. The stop now ends with what it filled, once the broker is done with it and the books hold nothing more of the trade (`execution/sync.py`).
- **Tests added:** `test_owner_close.py`: a review written before S141c reads the same on the board, in the week, the daily list, the Portfolio page and the trade's page; a part closed by hand, then the stop on the rest, in two reports of the terminal and in one; Robot B's trade closed by hand listed for training without an R, on the page and in the CSV.
- **GitHub's automatic check is green again:** every test passed there, but its last step failed on three style notes of an older shellcheck (0.9.0, SC2015) in the deploy scripts. The three lines are written as if/then, with the same logic.

## S141d — The news guard (2026-12-11)

**Live since 2026-12-17, 18:51 UTC** (239b5cb, the owner's typed "deploy S141d").

The owner asked twice on 2026-12-11 whether the robots skip new trades around big US news, and then typed "build the news guard", as its own slice after S141c (ADR-056).
- **The calendar:** `trading.news`, the official dates of the US jobs report and the CPI (the BLS schedules, 8:30 a.m. New York), of GDP with the PCE prices (the BEA's schedules, released together at 8:30 a.m., one window) and of the Fed's decisions (the Federal Reserve's meeting calendar, 2:00 p.m. on the second day), December 2026 to December 2027 (48 releases), read 2026-12-11; New York time to UTC with its own clock. The rest of December 2026: GDP with PCE on the 23rd, 13:15 to 13:45 UTC.
- **The windows:** 15 minutes before and after each release. The Fed's runs from 15 minutes before to 90 minutes after, 13:45 to 15:30 New York: its whole press conference (2:30 p.m., about an hour), by the owner's choice of 2026-12-13 in place of 45 minutes. The owner's three changes of 2026-12-11 evening (PCE and GDP, the Fed's window, December 2026 confirmed) and their approval of the other three choices (trades by hand held too, no new trade after the calendar's end, the Fed's window widened rather than a guessed press-conference time).
- **Held:** both robots, on every decision inside a window, a signal or not, wait before asking anything ("WAIT — news window: the US jobs report at 13:30 UTC on 08 Jan: no new trade from 13:15 to 13:45 UTC"), so their decision cards say it all through the window; R13 refuses any new trade in a window, on every account, the owner's trades by hand from the dashboard included; exits never. A pending order from the dashboard whose life (1, 4 or 8 hours) meets a window is refused when proposed, since it could fill at any moment of it (the independent review, 2026-12-13). The gold analysis and Manual Trading pages show the window now or the next one; Manual Trading says a trade placed in MT5 by hand is not held.
- **After the calendar's end** (1 January 2028) every new trade waits (R13 UNKNOWN); the morning report warns 30 days before. Runbook §15: next year's dates, once a year.
- **Shown:** the dashboard's robot cockpit (the window now, or the next) and the morning report (the next window, and the last that held a signal).
- **Tests:** `tests/unit/test_news_guard.py` (the official times in UTC across both clock changes, December 2026's four windows, the window's edges, the Fed's 90 minutes (13:45 to 15:30 New York in winter and in summer), the next window, the calendar's end, R13 inside, outside and after, exits untouched, the policy's own windows first); `tests/trading/test_news_guard.py` (Robot A holds a signal in a window, says so, the morning report and the dashboard show it, and it trades after; Robot B held through the Fed's press conference and taken after it; any new trade refused in a window while an exit still goes; each robot's /why card says the window for a signal held and for a decision with none; the morning report counts the signals held, not every decision); `tests/trading/test_news_guard_manual.py` (the owner's trade by hand from the dashboard refused in a window, nothing sent to Exness; a pending order of 4 hours that meets a window refused, one of an hour that ends before it proposed).
- **Found while moving it onto S141c (2026-12-16):** the cockpit still said the Fed's window ends 45 minutes after the decision, after the owner chose 90; the rule itself held 90. The morning report and the cockpit now say one sentence, `news.RULE`, made of the rule's own numbers. Tests: the sentence in `tests/unit/test_news_guard.py`, the cockpit in `tests/trading/test_news_guard.py`.
- **An order sent moments before a window** carries the window's start as the time it must leave by (`checks.next_blackout`, S141b): its bridge never sends it later. Test: `test_robot_b_s_order_just_before_a_news_window_leaves_before_it_or_not_at_all`.
- **The next window, checked again on the BEA's own schedule on 2026-12-16:** GDP and Personal Income, 23 December 2026, 8:30 a.m. New York: no new trade from 13:15 to 13:45 UTC.
- **Qodo's review of PR #13 (2026-12-17: 1 P0, 1 P3, 1 low), all fixed:** a pending order by hand must end at least an hour before a news window, because Exness holds it until the server's cancel is confirmed (the robots' orders never wait there); a decision that waits for something else in a window says the window too; an outdated sentence in `gold/timing.py`. Tests: `test_news_guard_manual.py` (an order that ends too close to a window), `test_news_guard.py` (a robot paused in a window; no estimate in a window), `tests/unit/test_news_guard.py`.

## Development stopped by the owner (2026-12-10)

The owner, after the summary of all strategy research: "I choose A: stop here. Finish the safety work in progress (S141a, S141b), then stop new development. Keep Robot A trading on its demo at probe size, Robot B paused, and the morning report running. Real money stays off."
- **Why:** 41 pre-registered strategy trials (Runs 0 to 14, 2026-11-09 to 2026-12-10), none passed.
  - The bar since Run 10: at least 300 trades; the lower bound of the mean net result (z 2.64) above 0; 3 of 4 periods positive; positive at higher costs; better than random entries on the same side with the same exits (p at most 0.0042); a random-entry control that loses its cost; positive on Exness's own prices.
  - 33 tests were made under it. 13 of 17 BUY tests ended above 0 while gold rose, but random BUYs with the same exits often made more than half as much. 15 of 16 SELL tests ended below 0.
  - The nearest: Robot A's rule in the sessions where its own record was best, BUY, +0.20 R in 320 trades, lower bound −0.007 R, with 80 % of it from 2025.
- **Left running:** Robot A on its demo at its probe size (0.5 % a trade), the morning report, the alarms, the nightly backups, and the free AI second opinions.
- **Left off:** real money (no live adapter; the real account's bridge refuses every order); Robot B (paused by the owner; its RESUME needs their code); the governor v3, which only records what it would do (S141).
- **Not built:** the governor's enforcement (S142) and the rest of the Robot Brain plan (S143 to S150). Before S142, the owner decides what lifts a 30 % suspension, with the shadow records in hand.
- **If it is taken up again:** another rule on the same price history is a new, counted trial (from 42 on) with little chance. A new round needs new information (the dollar, interest rates, positions), the same bar, and an end date set by the owner.
- **Keeping it running:** §2 (daily), §5 (backups and the monthly drill) and §11 (the bridge computer) of `docs/15-operations-runbook.md`.

## S141g — The robots' own database connections, and a warm-up (2026-12-17)

**Live since 2026-12-18, 09:37 UTC** (7c10e25, the owner's typed "deploy S141g"); the worker's log: `robots_warmed_up`, 228 reads in 5.5 s, 32 row locks refused as expected, nothing failed.

The owner's decisions of 2026-12-16 ("warm up before the robots decide") and 2026-12-17 (its own small release, right after the news guard) (ADR-058's addendum, DIR-49).
- **Measured first, on production (read-only).** After S141f, from 2026-12-16 14:36 to 2026-12-17 13:26 UTC, 17 of Robot B's 52 entries were still refused too late, and 3 of Robot A's 4 signals of 12-17. The step shared the worker's 5 connections with every other job: each keeps only its last 100 statements prepared, so the others pushed the step's out, and each is renewed after 30 minutes. The step's 130 reads: 350 ms on a connection that knows them, 460 ms after other jobs, 600 to 690 ms on a new one; 340 ms with room for 500 statements, also after other jobs.
- **Own connections** (`Database.own_lane`, the worker only): both robots' steps run on 2 connections that nothing else uses (2 more at most), each with room for 500 prepared statements, never renewed while they work; a broken one is replaced when it is next asked for.
- **The warm-up** (`gold/warm.py`): before the worker's first job it asks, on each of those connections, what each robot's order asks, about its account's last order. READ ONLY transactions alone (`Database.read_only`), so PostgreSQL itself refuses a write or a row lock. What fails is named in a warning (`robots_warm_up_incomplete`) and costs only speed; 10 seconds at most.
- **Unchanged:** every rule (R01-R20), limit, lock, check, record and message; the 1-second rule; no migration.
- **Tests:** `tests/integration/test_own_lane.py` (what the step starts uses its own connections and nothing else does; without them everything works as before; more statements stay prepared than a step has; a read-only transaction refuses every write and lock and leaves nothing behind); `tests/trading/test_robot_b_speed.py` (Robot B's speed gate on those connections: every statement of a step on them, none still to be prepared there after the first order; after a restart the warm-up writes nothing, opens just the two connections, and leaves the first order at most 32 of its 157 statements to prepare, 28 as shipped, 76 without it); `tests/trading/test_robots_warm_up.py` (the same for Robot A, with a refused proposal as its newest: 24 of 152, 79 without; a read that breaks, a robot that cannot be asked, a read that hangs, the database away, a connection lost).
- **Qodo's review of PR #14 (2026-12-17: 1 P1, 1 medium), both fixed, and one found by our own measuring:** a refused proposal as the newest no longer ends the warm-up; a read that raises is named, not skipped in silence; the warm-up prepares exactly the two connections the robots get (it had opened four and kept two, one of them nearly cold). **Its second review (2026-12-18: 1 P1, 1 low), both fixed:** a robot with no order yet is warmed up as well (its first order ever met 45 statements for the first time, 24 now, tested in `test_robots_warm_up.py`); a write refused by the READ ONLY transaction is named, only a row lock is expected to be.


## S141i — A broker's cent rounding is booked deal by deal (2026-12-18)

The owner's decision of 2026-12-18: "record each trade's rounding exactly as Exness reports it, so this never stops Robot B again", right after S141g (ADR-059, DIR-50).
- **What happened (production, read-only):** two of Robot B's trades closed at 07:30:42 and 07:33:22 UTC and a third opened at 07:35:02, before the check ran with nothing open. Exness books each close's profit in whole cents, the books the exact result: +0.004 and +0.008 made 1.2 cents with a trade open, which the S121 sum books only when nothing is open and under a cent. The check failed from 07:35, R03 refused Robot B's new trades, and only the owner's acceptance of Exness's balance (74.77) cleared it. On Robot B's last 20 closes Exness's difference ran from 0.006 below to 0.008 above the exact result; MT5 reported some as -1.9300000000000002.
- **Deal by deal** (`HfmBridgeAdapter.deal_roundings`, `reconcile._book_deal_roundings`, `reconcile.bookable`, `reconcile.books_equal_since`): each of the system's closing deals, the profit Exness booked against the exact result of its own prices (the position's opening price, the deal's price, the ounces), booked once (`venue_deal_rounding`, the deal's ticket as its reference), open trades or not. Only under a cent from a profit in whole cents (a double within a billionth of a cent is that cent, `mt5_bridge._money`); only for a fill recorded after the books last equalled Exness's balance (a passed check, the S121 sum, the owner's acceptance, the opening), so nothing from before is booked twice (by time alone, also for two things of one instant: Qodo's reviews of PR #15, the second one fixed in S141k); never a trade the owner made by hand. The S121 sum stays for what is left.
- **Unchanged:** every rule (R01-R20), limit and check; no migration.
- **Tests:** `tests/trading/test_deal_rounding.py` (the morning of 2026-12-18 replayed on the MT5 emulator: a close booked the S121 way first and never again; two closes and an open trade, one profit reported with MT5's double noise: both roundings booked, the check passes; nothing booked twice; the owner's own trade by hand books no rounding. Without the change the check fails on 1.2 cents; without the double's reading, on 0.8. Two trades that close in the very instant a check passed: both booked, where the times alone left 1.2 cents and the check failed; a trade the S121 sum covered, checked again in that instant: not booked twice); `tests/unit/test_deal_rounding_rule.py` (only a rounding: whole cents, under a cent); `tests/trading/test_exness_demo.py` (the S121 case, now booked deal by deal).

## S141k — An order recorded as not sent is never sent (2026-12-19)

Qodo's sixth review of PR #10 (2026-12-15 06:22 UTC, one minute after S141b's release) was found unanswered on 2026-12-19, while the evidence for the final Qodo report was collected. Its eight findings were checked against the code and, read-only, against production.
- **1 (P0), real, fixed:** since S141b an entry without a time limit of its own (a trade by hand from the dashboard; never a robot's, which has one second) took the start of the next blackout as the time it may wait for its terminal, in place of the 20 seconds of every other command. Since the news guard (S141d, 2026-12-17) a blackout is always ahead, often days. A terminal that went silent just after its last report and came back after the server had given up (25 s) was then still handed the order: the portal said "not sent", and Exness had it, with its stop and target. Reproduced on the MT5 emulator. On production it never happened: no entry since 2026-12-11 recorded as not sent was handed to a bridge, none could have waited longer than 60 s, nothing is waiting (read 2026-12-19).
  - An entry waits 20 seconds at most, or until the blackout when that is sooner (`HfmBridgeAdapter.submit_order`).
  - Before a command is called unsent it is withdrawn in one statement (`_taken_back`); if a bridge has taken it at that very moment, its outcome is unknown and is read from Exness, never called unsent.
- **2 (P0 by Qodo), true, without effect today:** the bridge program looks at an order's remaining time when it starts on it, not again as it asks MT5. Between the two it needed 93 ms at most for Robot B (118 entries since 2026-12-01) and 172 ms for Robot A (9), against a window that opens 15 minutes before the news. The second look comes with the bridge program's next version.
- **3 and 4 (P0 by Qodo), the owner's to decide:** a robot's daily loss limit counts what is lost and the new trade's full loss, not what a trade already open can still lose, so Robot B's day could end about one trade (2 USD) past its 30. That is the rule as the owner gave it (2026-12-14: new trades stop after 30 USD lost); the stricter reading changes which trades it takes. Its worst day so far is -12.92 USD.
- **5, dormant:** only on the HFM demo's START, refused since S139 (Exness only).
- **6, fixed:** the START pages of both robots, the learning run's offer and the RESUME text said terms from before 2026-12-14 (a pause after three losses in a row, 6 % or one trade's worth a day). They now say each rule's own day (100 and 30 USD, `RULE_DAILY_LOSS_LIMIT`).
- **7, fixed:** the account's lock after losses in a row is shown from the risk policy, not as a fixed "10". Without a readable risk policy (every risk check then fails closed) the gold page still shows, without that number: the full check's authorization test found the page answering 409 there.
- **8, fixed:** Robot B could not be started on a balance under 50 USD (its 30 USD day was more than its stop for good): after a stop for good, every START would have been refused. Its stored day term is now at most its stop for good; the day the checks keep stays 30 USD, and below 50 USD the stop for good comes first. Below about 67 USD its own size rule still lets it open nothing (1 ounce at its stop is more than 3 % of its money): that is told to the owner with S141e.
- **Also, from Qodo's second review of PR #15 (S141i, 2026-12-19: 1 medium), fixed here:** a fill's rounding was told from one already in the books by its time and its ID, but the portal and the worker each make their own IDs. Now by time alone (`reconcile.books_equal_since`), and an acceptance by the owner is never dated before a fill it holds (`venue_balance._dated`). It needed both programs to act in the same microsecond, or within the few milliseconds of one press; the same check then put the books right, since nothing can be open after an acceptance until a check passes.
- **An independent review (2026-12-20, read-only: four reviewers, each finding then challenged by a verifier):** no P0 or P1; the books nothing. Fixed here:
  - An order is judged at the moment it is handed to its terminal (`bridge_sync.apply_sync`: the clock read again before `_lane_up` and `_claim`). Before, the report path used the time its report came: an order whose time ran out while the report was stored was still handed out, late by that much (since S74 and S87; only when the fast lane falters).
  - A withdrawn command says "the bridge did not take the request in time" (it was never handed out), not "did not answer".
  - The daily robot's card shows without a readable risk policy too (`board.daily_trader`), so the whole gold page does.
  - The START and arm texts name the account's own lock after losses in a row, from the policy, as the cards do.
  - Left for S141e, with its computed "needs": the START texts do not say that below about 67 USD Robot B starts but opens nothing, and the armed card and the STARTED message quote the 100 USD terms where the run gets its balance's.
- **Unchanged:** every rule (R01-R20), limit and size; the robots' orders and their one second; no migration.
- **Tests:** `tests/trading/test_sent_or_not.py` (the order withheld, recorded as not sent, withdrawn at once and said so, the terminal back 5 s or 40 s later: nothing is sent, where the code before sent it; the order taken as it is given up: unknown, never unsent; a report stored slowly: the order whose time ran out meanwhile is not handed out, where the code before sent it); `tests/unit/test_robot_b_ten_percent.py` (START on 49.99, 40 and 12.50 USD); `test_robot_setup.py`, `test_robots_on_exness.py`, `test_robot_b_cap.py` (the pages' words, and the lock shown as the policy has it); `tests/trading/test_gold_sim.py` (the gold page without a risk policy, its daily candles stored, and with it); `tests/trading/test_deal_rounding.py` (a trade that closes as the owner accepts Exness's balance, with the other program's ID and with its time taken 20 ms before: its rounding is not booked again; the code before booked it twice and back).

## S141l — Both robots trade now: Robot A's option a), Robot B's smallest trade (2026-12-21)

The owner's command of 2026-12-21: "Both robots trade NOW on their demos, with the balance they have. Robot B: keep it running as it is. Robot A: switch to option a) (4-hour trend + 15-minute trigger, no 1-hour filter) so it trades more often. Same risk 0.5 %, same stop and target at Exness." Released with S141i and S141k in one deploy; demo-only, no extra reviews (the owner, the same day).
- **Robot A, option a):** its rule (`trend_buy.read`, `h1_filter=False`; `trend_test.H1_FILTER`) takes the side from the 4-hour trend alone, with the same 15-minute trigger, stop (2 × ATR14), target (twice as far), 24 hours, cost floor, 0.5 % probe size and daily loss limit. Lab Run 16 trial 50: about 1.2 trades a day against 0.8, +0.008 R a trade, no edge; its records quote that evidence. The 1-hour trend is still read and shown. The owner's Manual Trading helper keeps both trends (`manual.insight`).
- **Robot B, its smallest trade:** it stood still from 2026-12-18 12:25 UTC at 65.29 USD, its smallest trade (1 ounce, about 2.00 USD at its stop) being 3.06 % of its money, over the 3 % a demo allowed the broker's smallest trade (`adaptive_risk.CONSTANTS`, `probe_max`). A demo now allows it up to 5 %, the ceiling no demo trade passes: Robot B trades 1 ounce down to about 40 USD. A real account is unchanged (0: no trade below the minimum).
- **Unchanged:** stop-loss and take-profit held by Exness, the daily loss limits (A 100 USD, B 30 USD), the news guard, every risk check (R01-R20), the stops for good, the account's lock after 10 losses in a row; no migration.
- **Tests:** `tests/unit/test_gold_trend_buy.py` (option a: the 4-hour trend UP and the 1-hour DOWN is a BUY, nothing with both trends; the SELL mirror; the 4-hour trend against the turn: nothing, and why); `tests/trading/test_owner_command_2026_12_21.py` (Robot B at 65.29 and at 40.00 USD buys 1 ounce with its stop and target at Exness; at 39.99 its own size refuses, and says why; all three fail with the 3 % cap); `tests/unit/test_adaptive_risk.py` and `tests/trading/test_gold_trend_test.py` updated.

## S141e — Reliability: an outside watchdog, long-run alarms, System health (2026-12-13)

The owner's reliability request of 2026-12-11: "safety work, allowed under my 10 Dec stop" (ADR-057). Every alarm that existed was listed for them, with its trigger, its speed to Telegram and its test, in the reliability report of 2026-12-13.
- **The outside watchdog:** the owner's own free Healthchecks.io check.
  - Every minute the worker sends it "alive" (`ops.watchdog`, the job `ops.watchdog_ping`). When Telegram's own sending has stopped, it sends "failed" and why, and the owner hears it by email. Stopped means a message waiting over 10 minutes, one failed in the last hour, or the bot silent for 5 minutes. It is judged only where an owner is linked to Telegram (never on staging, which runs no bot).
  - The check's own grace time (10 minutes) tells the owner when the signal stops: the server, the worker, the database, the home internet or the power down.
  - The ping address is typed by the owner on the System health page with their code. It is sealed at once and shown, and audited, only by its last four characters. Only `https://hc-ping.com/…` is accepted (`notify.watchdog`).
  - If the check cannot be reached for 10 minutes, a WARNING here.
- **Long-run alarms** (`ops.long_run`, the job `ops.long_run_health`, every 5 minutes):
  - the disk's 14-day trend (sampled hourly into `ops_samples`, migration 0043): a WARNING 60 days before 85 % is used, CRITICAL 21 days before;
  - the domain's expiry date (RDAP) and the site certificate's (a handshake), read daily; the Cloudflare access token's, typed by the owner. Each warned at 45/14 days, the certificate at 14/5;
  - the AI approvals, 7 days before the last one in use ends;
  - Telegram's sending stopped: CRITICAL.
- **Releases** now remove the old programs' images, and the build cache older than 7 days (`deploy.sh`, once the release is healthy). They keep the newest three, and every program production or staging ran in its last three releases (one Docker for both: a rollback always finds its program). About 30 GB of the disk's 49 % today is old programs.
- **The System health page** (`/health`, "System health" in the menu; the former page is "Operations" under More): GREEN or RED for each part, the time of its last good signal, and why it is red. The parts are:
  - the website, the database, the worker, Telegram;
  - the morning report, the backups, the restore drill;
  - terminals 1–3, Exness gold prices;
  - each robot, and each robot's books against Exness;
  - the disk; the domain, certificate and access token; the AI approval;
  - the outside watchdog, and the alarms.

  A silent bridge is red, never "market closed".
- **A robot that stands still says so** (added 2026-12-19). On 2026-12-18 at 12:25 UTC Robot B's 65.29 USD fell under the 66.67 its own size rule needs for the smallest trade (one ounce loses 2.00 USD at its stop, and that may be at most 3 % of its money). It refused 17 setups that afternoon. With nothing open its money could not change by itself, and the owner only read "17× the robot's own size". Now `hfm_demo.stands_still` asks the question by the same rule as the decision, read-only:
  - the morning report says BLOCKED, what it has and what it needs;
  - System health shows the robot red, and its card says it;
  - one message a day, as it refuses a setup.

  Nothing about its size or its trades changes.
- **Robot B's START says what its smallest trade needs, and STARTED gives its run's own amounts** (added 2026-12-21; the independent review of S141k, START-1 and PAGE-3). Since S141k a START below 50 USD is granted, and from 50 to 66.67 USD it always was, yet such a run opens nothing; and START WHEN READY was worded, and its STARTED message sent, with the amounts of 100 USD (at 45 USD: "a stop after 60.00 lost", when its run stops after 27.00). Now:
  - each START and START WHEN READY on the gold page says what its smallest trade loses at its stop now, the least money its own size rule allows that on, and, when its money is known and under that, that it would start but open nothing (`hfm_demo.smallest`, the same reading `stands_still` now uses);
  - an approved START WHEN READY says its terms in % (10 % a trade, 30 USD a day at most, a stop after 60 % lost, of its balance then, at most 100 USD), with the amounts on 100 USD given as such;
  - the STARTED message is built from the run it was granted (`robot_setup._start`): its money, its share, at most what a trade, a day and in all.

  No rule changes: such a run is granted and fails closed, as before.
- **The alarms that had no test have one** (added 2026-12-19, the owner's order of that day), and four faults found by writing them are fixed (ADR-057 §6):
  - the fast lanes of the robots' own Exness terminals are watched, each by its own report (`market.jobs._lanes`): since S125 only the owner's terminal was, and once closed it was told as "still sends its report";
  - the audit alarm says that new trades are refused on every account while it is open (R15 does that);
  - the "unprotected remainder" alarm ends once a stop covers the remainder (`execution/protection.py`);
  - a failed safety check says why ("Algo Trading is off in MT5"), not "DEGRADED" (`brokers/hfm_check.py`).
- **Bridge 18** (ADR-057 §7), installed on the Windows computer while gold is closed; the server needs nothing of it:
  - `bridge.log` is capped at 10 MB, with the five before it kept (60 MB at most); a move Windows refuses keeps every line and every older file, and is tried again a minute later (`_CappedLog`);
  - an order's time limit is looked at again at the very moment MT5 is asked (`Bridge._order_send`; Qodo's review of 2026-12-15).
- **The Auto-trader page shows SELL trades too** (the owner's OK of 2026-12-16). It was written before shorts and left every SELL out: 27 closed trades for Robot B, where its own card said 37. A SELL's prices, result and stop are read its own way, and a Side column tells them apart.
- **The independent review of S141e (2026-12-22; two reviewers that did not write it, each finding checked by a third): no P0 or P1; four P2, all fixed:**
  - System health showed a terminal green on a fresh report alone, while Algo Trading was off in MT5, MT5 had lost the broker, or its fast lane was silent (then no robot can send an order). Now a terminal is green only when MT5 would take an order: `system_health.terminal_part` reads `mt5_bridge.trading_off` and the lane by the lane alarm's own rule (60 s, bridges from 8).
  - One read that failed (an unreadable risk policy) failed the whole page, Robot B's card and the morning report. Now `hfm_demo.stands_still` says the policy or gold's terms cannot be read (its decision fails closed on the same read), and each group of parts is read in a savepoint of its own: a failure turns only that group red.
  - An RDAP answer of another shape (a list, odd events) raised out of the long-run job before its alarms were judged, every 5 minutes. Now `expiry.expiry_in` takes any shape as no date, the certificate's date is guarded the same way, and each reader in `ops.long_run_health` fails alone.
  - Bridge 18's log: after a refused move of an older file, the next move put bridge.log onto bridge.log.moving and its lines were lost. Now the earlier move is finished first, and until it can be every line still goes to bridge.log.
- **Tests:**
  - `tests/unit/test_reliability.py`: the ping address's checks; a refused address never called; the disk's forecast; the RDAP date; the public host and its domain.
  - `tests/integration/test_reliability.py`:
    - the address sealed and the signal "alive", or "failed" with the reason, when a Telegram message waits 11 minutes; the same as a CRITICAL here;
    - the watchdog out of reach: no alarm at 9 minutes, a WARNING at 10, resolved when it answers; nothing sent without an address;
    - the disk's WARNING, CRITICAL, or nothing when not growing; the expiry dates at 100, 30 and 10 days; the AI approval 3 days before it ends;
    - samples once an hour, expiry dates once a day, an unread date never stored;
    - the database keeps every address and sample (one in use; no delete; no change; known measures only).
    - where no owner is linked to Telegram (staging), no Telegram alarm; once linked, a silent bot is one;
    - both jobs as the worker runs them (every minute at safety priority; every five minutes after trading), the dates read and their alarm raised.
  - `tests/e2e/test_system_health.py`:
    - the page green and red by part (a worker heartbeat 2 minutes old red, and why);
    - the owner's address set (refused unless at hc-ping.com; never on the page; its last four only, in the audit too), the watchdog green after a signal, then removed;
    - the access token's date (21 days red, a year green, a wrong date refused);
    - the menu;
    - a viewer reads the page and sets nothing.
  - `tests/unit/test_deploy_artifacts.py`: the release's cleanup, run against a fake Docker: the newest three and both roots' last three releases kept, the others removed; a failed listing removes nothing and the release still succeeds.
  - The authz matrix classifies `/health` and its three forms.
  - `tests/trading/test_robot_b_stands_still.py`: with 66.66 USD no trade, one message a day, and the morning report, System health and the card say why; with 66.67 it trades and none of them says it. Both STARTED messages give the run's own amounts. At 45 USD: the page's START WHEN READY says what its smallest trade needs and that it would stand still, the approval its terms in %, and STARTED 4.50 a trade and a stop after 27.00.
  - `tests/trading/test_trader_page_sides.py`: a SELL beside a BUY, open and closed.
  - The alarms that had none (`tests/alarms.py` reads an alarm as the owner gets it, on the portal and on Telegram):
    - `tests/integration/test_alarms.py`: the audit chain broken (a stored event altered) and verified again; the disk at 15 and 10 % free; the memory at 85 and 95 %, and a reading that cannot be had;
    - `tests/integration/test_ai_gateway.py`: an outgoing AI prompt blocked, told without the blocked text;
    - `tests/trading/test_alarms.py`: an oversell, a fill the wrong way, a fee as large as its fill (none of them booked); a stop the checks refuse; a remainder too small for a stop; an order state that cannot be;
    - `tests/trading/test_terminal_alarms.py`: a robot's own silent lane; a closed terminal, not told as a lane; no Exness terminal reporting;
    - `tests/trading/test_robot_alarms.py`: a failed safety check, a demo without money, an account that cannot open, a refused START WHEN READY, and Robot A's signal refused while the audit alarm is open.
  - `tests/unit/test_mt5_bridge.py` (bridge 18): an order whose time passes while it is looked up is not sent, and not on a second delivery, while a stop after it is placed; `bridge.log` and the five before it, never a sixth, in order; a move Windows refuses loses no line and no older file, and is tried once a minute.
- **The independent review (2026-12-13), ten findings, all fixed (ADR-057 §4):**
  - the AI warning reads the model approvals' review dates as well as the attestations;
  - a "failed" the watchdog took counts as reaching it, and a removed or replaced address ends the unreachable alarm;
  - a non-numeric port is refused in words;
  - the typed token date is never cleaned up;
  - the disk is measured as `df` counts it;
  - a stalled feed in market hours is red;
  - a failed match with Exness is red at once;
  - the morning report is green only once sent;
  - the e2e test's two dates are a second apart.
  - Tests: `tests/unit/test_reliability.py` (port, stalled feed, failed match, df measure) and `tests/integration/test_reliability.py` (the AI's five cases and "stopped", a taken "failed", the kept date, the morning report).

## S141e2 — The off-site backup copy, and Telegram's patient retries (2026-12-23)

The second part of S141e, on the owner's decisions of 2026-12-22 (the copy goes to Backblaze B2 and their workstation; the key is typed only into the portal) and 2026-12-23 ("A single failed Telegram message should retry, and only repeated failures should raise CRITICAL and the Healthchecks 'down' email"). ADR-060.
- **The B2 key** is typed by the owner on the System health page with their code (`/health/offsite`). Before it is kept it is checked with B2's native API v4 (`ops.b2`, `ops.offsite.check_key`):
  - a key for one bucket, allowed to write, list and read, not limited to another folder;
  - a small test file uploaded under `backups/`.

  What it may do beyond a copy is said and recorded, never refused. It is then sealed (migration 0044, `ops_offsite_keys`) and shown and audited only by the last four characters of its key ID. Errors give B2's status and short code, never its answer, the key or a token.
- **The daily copy** (`ops.offsite.run`, the job `ops.offsite_copy`, every 5 minutes at background priority):
  - only while gold is closed (the daily break or the weekend) with 20 minutes of it left, because production and the trading computer share the home internet line; a copy still running 3 minutes before gold reopens stops;
  - the upload runs in a thread, and the newest complete set goes once under `backups/<stem>/`, with each file's size and SHA1 checked by B2 and reported back the same;
  - once a month each file is read back from B2 and its SHA256 compared with the set here;
  - each try is a line in `ops_offsite_copies`, append-only by a trigger.
- **The workstation's copy** (`scripts/copy-backups-home.sh`, daily by its cron):
  - over the home network only, checked by the set's own `.sha256`;
  - 7 daily, 4 weekly and 3 monthly kept;
  - one line appended to `home-copies.jsonl` on the server (`deploy.sh` creates it, 0660), which the worker reads.

  `scripts/drill-backups.sh --from-home` drills that copy.
- **Alarms:**
  - the copy failed two tries in a row (WARNING);
  - the read-back failed twice or differs (WARNING);
  - no set made in the last 48 hours is in B2 (CRITICAL: Monday's 02:30 set waits about 44 h for the next weekday break);
  - the bucket at 8 GB (WARNING).

  Each ends by itself; removing the key ends them all.
- **System health** shows "Off-site copy (Backblaze B2)" and "Copy on your computer" (green up to 3 days), in a group of their own.
- **Telegram's patient retries** (`notify.telegram.runner`):
  - a message that cannot be sent is tried after 30 s, 1, 2, 4 and 5 minutes (six tries, 12.5 minutes) before it is FAILED (`notifications.tried_at`, migration 0044);
  - `ops.watchdog.not_well` counts failures only when two messages failed with none sent since, a message waited 15 minutes, or the bot is silent;
  - one sent message ends the CRITICAL alarm and the watchdog's "failed".

  The morning of 2026-12-23 (two messages lost in a few minutes' internet drop, then an hour of CRITICAL while 25 messages went out) would now have delivered both and raised nothing.
- **The S141e review's two P3:**
  - the watchdog address refuses spaces and hidden characters inside it, and a ping to an address httpx cannot read is said, not raised;
  - the app may update only the five watchdog columns `remove` and `tick` write (column-level grant).
- **Tests:**
  - `tests/integration/test_offsite.py` (B2 is the in-process fake `tests/b2fake.py`, answering as B2's documentation describes):
    - the key checked, sealed and never shown;
    - seven refusals in plain words without a secret;
    - the newest set copied once, only in gold's break with 20 minutes left, never chunked, then read back, then nothing;
    - one failed try retried and two in a row an alarm, resolved by a success;
    - a read-back that differs is an alarm;
    - a copy that would run into trading stops;
    - two days without a copy CRITICAL, resolved by a copy, and 8 GB a WARNING;
    - the key removed: no copy, the alarms resolved;
    - System health's two lines.
  - `tests/integration/test_telegram_retries.py`:
    - the retry times;
    - one failure then sent on its next try, with no alarm;
    - six tries over 12 minutes before FAILED;
    - two failures with none sent, which is CRITICAL plus the watchdog's "failed", then one sent, which resolves both and sends "alive";
    - one failure alone is no alarm;
    - a failure before the last sent message is not counted.
  - `tests/unit/test_offsite.py`:
    - gold's closed hours, winter and summer time, and the weekend;
    - the adapter: a new upload address after a refusal, a refusal for good not retried, five refusals ending in words without secrets, the stop time, the size, checksum and file name sent, a stored size that differs refused, the stored total and the read-back hash, B2 out of reach;
    - Telegram's due times;
    - the watchdog address's hidden characters, and httpx's InvalidURL.
  - `tests/unit/test_copy_backups_home.py`: the real script with a stand-in `ssh`:
    - the newest complete set copied, kept 0600 and recorded, and once only;
    - 7/4/3 kept;
    - a set that fails its checksums is never kept or recorded.
  - `tests/integration/test_migrations.py`: 0044's log append-only and checked, one key in use, the app's column rights (keys: only removed; watchdog: only its five), and the downgrade giving the whole UPDATE back.
  - `tests/e2e/test_system_health.py`: the owner types the key (a refused key said; never on the page; last four; audited), then removes it; a viewer sets nothing. The authz matrix classifies the two new forms.
  - The S141e tests now encode the new rule: a message waiting 16 minutes; two failed messages.
- **The independent review (two reviewers, 2026-12-23; no P0), all fixed and tested:**
  - P1: two copies could run at once. Now one at a time (`_BUSY`); a job that finds one running does nothing (`test_one_copy_at_a_time`).
  - P2:
    - an odd line in `home-copies.jsonl` or `restore-drills.jsonl` raised out of the worker's heartbeat on every beat, so no job ran. Only the last 64 KB is read, an odd line is skipped, and a failing report is an error in the beat, never a stop (`test_a_record_log_with_odd_lines_never_fails_the_backups_report`);
    - the Telegram alarm cleared itself after an hour while Telegram was still down (and told the watchdog "alive"). The hour is gone (`test_the_alarm_stays_while_no_message_gets_through_however_long`);
    - a set dated in the future from a compromised server would never be pruned at home. Refused (`test_a_set_dated_in_the_future_is_refused`).
  - P3:
    - Backblaze's addresses are matched whole (`test_only_backblazes_own_addresses_are_followed`);
    - odd answers and unreadable addresses are B2 errors, said as a failed try (`test_odd_answers_and_unreadable_addresses_are_b2_errors`);
    - a removed key or watchdog address stays removed, by a trigger (`test_a_removed_key_or_watchdog_address_stays_removed`);
    - a session never shows its token (`test_a_session_never_shows_its_token`);
    - the home copy unpacks only the set's four files and keeps none if anything is not a plain file (`test_a_set_holding_a_link_is_never_kept`); writes over ssh are tried once; the manifest moves last;
    - an upload breaks off in the middle of a file when gold's reopening nears (`test_an_upload_still_running_at_its_stop_time_breaks_off_in_the_middle`);
    - a try after a failure never sends again what B2 holds (`test_a_try_after_a_failure_never_sends_again_what_b2_holds`); after two failed tries the next upload waits 2 h and the next read-back a day (`test_after_two_failed_tries_the_next_waits`);
    - each Telegram send waits 15 s at most and a batch stops after 60 s (`test_a_batch_that_runs_long_leaves_the_rest_untried`);
    - the workstation's drill uses the home network too; System health's text no longer names winter hours.

## S151a — Robots C and D, part 1: terminals 4 and 5 known to the server, dormant (2026-12-25)

The owner's request and answers of 2026-12-22 (ADR-061): two more robots on Robot A's rule, each on its own new Exness demo. This first part makes their terminals known to the server; no robot uses them yet.
- **Two demo bridges, each bound to its own demo:** `exness-demo-4` (adapter `exness_mt5_demo_4`, "Terminal 4 · Exness demo (Robot C)") and `exness-demo-5` (`exness_mt5_demo_5`, "Terminal 5 · Exness demo (Robot D)"), in `BRIDGES`, `EXNESS_DEMOS`, `SLOTS`, the sandbox venues, the DEMO environments, Exness's held stops, the home words and the contract check's choices. **They never feed Exness's market** (`feeds_venue` False): the candles, prices, symbol rules and venue status keep coming from terminals 1 to 3.
- **Their tokens** (`exness_demo4_token`, `exness_demo5_token`): made once on production by `deploy.sh` (never shown or replaced), created empty by bootstrap, staging, local verify and the link drill, mounted in the web process only; each syncs only as its own bridge.
- **Migration 0045** (CHECK constraints only): the two adapters on SANDBOX accounts only; ROBOT_C and ROBOT_D STARTs; `gold_trend_d` up to 10 % a trade. The downgrade refuses while any is saved.
- **The web process's database pool** 10 (+10 at a peak) instead of 5 (+5), for six bridges; all pools together stay well under Postgres's 80.
- **Tests:**
  - `tests/trading/test_terminals_4_and_5.py`:
    - the labels, DEMO only, never LIVE, Exness-held stops;
    - each token syncs only as its own bridge, and Robot A's terminal never as C's or D's;
    - an unknown token is refused;
    - neither ever makes the candles, even when they are the only bridges reporting;
    - no robot uses them yet.
  - `tests/integration/test_migrations.py`: 0045 up and down, LIVE refused for both adapters, ROBOT_E refused, D's 10.01 % and C's 5.01 % refused, the downgrade refusing in turn for an account, a START and a mandate, then running.
  - `tests/unit/test_deploy_artifacts.py`: both token blocks made once and never shown, created everywhere, web-only mounts; the web pool within Postgres's limit.
  - `tests/unit/test_hfm_dormant.py`: the served bridges, none named for HFM.
- **Two independent reviewers** (each finding checked by a third), fixed:
  - **P1, a false CRITICAL alarm stopping every account.** Before C's and D's accounts are opened (S151d), an MT5 reconnect on terminal 4 or 5 (its DEMO report without the currency for a few seconds, S141a) found no opened account to compare with, and raised "reports a non-demo account" as a CRITICAL SECURITY alarm: R15 would refuse Robot A's and Robot B's entries meanwhile. Now `first_reconnecting`: a bound Exness demo bridge, no account opened on its adapter, its fingerprint, DEMO and only the currency missing is a reconnect note; any other mode, another currency, an unbound bridge or no fingerprint stays CRITICAL.
  - **P1/P2, the shared market data.** While no account is opened there, their USD demo reports wrote Exness's shared quotes, symbol rules and venue status (R10 reads them; whichever bridge came first won). Now only bridges with `feeds_venue` do; terminals 4 and 5 keep only their own state and commands.
  - **P1, a test not updated:** `test_exness_only` now expects the worker's five Exness demo adapters.
  - **P2, a test that proved nothing:** the LIVE row now carries a key, so only `accounts_adapter_check` can refuse it (matched by name); after the downgrade the three narrower checks are proven back.
  - **P3, the page:** their Operations cards said "It sets itself up" and offered a hand "Open ... account" form; now "nothing uses it yet", no form, and the route and the worker refuse (`ROBOT_OPENED`).
  - **P3, the migration's words:** the 10 % check cannot see the account (as for `gold_m1` and `gold_trend_buy`); confining `gold_trend_d` to Robot D's demo is S151c's grant code, with a test.
  - Also: `scripts/copy-backups-home.sh` is executable now (S141e2's first copy in production said "Permission denied": its tests run it through bash), with a test; the fast lane refuses each new token as another bridge.
  - Tests: `tests/trading/test_terminals_4_and_5.py` (18), `tests/unit/test_copy_backups_home.py`.

## S151b — Robots C and D, part 2: a demo account's own daily loss %, and Robot D's ceilings (2026-12-25)

The owner's answers of 2026-12-22 (ADR-061, addendum): Robot C's daily limit is 6 % and Robot D's 30 % of the balance at 00:00 UTC; Robot D's demo alone may stop for good 80 % below its best and place up to 500,000 USD of gold an order. No account uses any of it yet (S151d sets C's and D's own limits).
- **A demo's own daily loss %** (`trading/policy`): `AccountLimits.max_daily_loss_pct` (at most `MAX_ACCOUNT_DAILY_LOSS_PCT`, 30; hashed only when set) and `RiskPolicyParams.daily_loss_limit`: that % of the day's start in cents, rounded down; the policy's `max_daily_loss` (100 USD) for every other account; demo accounts only (`ACCOUNT_LIMIT_KINDS`).
- **R08** (`risk/checks.loss_limits`): the day's start is today's equity less today's closed and open results (the balance at 00:00 UTC); FAIL at the limit with its % and the start in the words; UNKNOWN when no limit can be worked out; the old words byte for byte without a %.
- **The portfolio page** (`queries.loss_limit_rows`): each account's daily limit as R08 judges it, UNKNOWN when unknown.
- **Ceilings:** `MAX_ACCOUNT_DRAWDOWN_PCT` 80 (was 60), `MAX_ACCOUNT_NOTIONAL` 500,000 (was 100,000). Robot B (`ROBOT_B_DRAWDOWN_PCT` 60), the owner's demo (`EXNESS_DRAWDOWN_PCT` 60) and Robot A (`LEARNING_NOTIONAL` 100,000) keep theirs by their own constants.
- **Storage** (`policy._stored`, a review): the unset later limits are left out of the stored policy, as from the hash, so a rollback to the version before reads it (with a null key it refused the whole policy and blocked every new trade). Money accepted during the day counts in that day's start (said in ADR-061).
- **A fresh reviewer** (AGENTS.md, a risk change): no P0/P1/P2; both P3s handled (the storage above; the mid-day money written down).
- **Tests:** `tests/unit/test_demo_own_day_loss.py` (13): C's 6 % and D's 30 % at 599.99/600.00 and 2,999.99/3,000.00 with the words; a day that gained first; unset → 100 USD as before; never on LIVE, PAPER or another demo; cents rounded down, a start of nothing or less; the three ceilings and what they refuse; hashes unchanged while unset, and Robot A's, Robot B's and the owner's demo's policy hashes as on a398a58; the portfolio rows. `tests/unit/test_trading_primitives.py` (the new ceilings). `tests/integration/test_policy_and_ledger.py` (an unset later limit is not stored, a set one is, the same policy and hash read back).

## T1 — The Telegram bot, step 1: a button menu for the owner only (2026-12-25)

The first of the five steps of the owner's bot plan (requested and approved 2026-12-25, with `/pause` and `/stop` a CONFIRM button only and `/resume` with their code, for step 4). Built in waiting time. ADR-062.

- **The menu** (`notify/telegram/menu`): `/start` and `/help` show buttons by group (See, Understand, Learn, Control, Alerts; a group shows once it has a button). Step 1: Robots now, Why no trade?, Status, News windows, Trades waiting for you, 🛑 Emergency stop. Every button's data starts with `m:` and fits 64 bytes; a message whose buttons would not fit goes without them.
- **Screens in place:** a pressed button's screen replaces the pressed message (`runner.show`), with Refresh and Menu under it; unchanged → nothing sent, the button says "Up to date"; a message too old to edit → a new one. The S136 buttons (`rb:r`, `rb:w`) open the same way.
- **One registry of screens** (`notify/telegram/screens`): READ ONLY transaction (`Database.read_only`), 3 s per statement, 15 s cache for the robots' card, Why and Status, cut to 4,096 characters, fixed words when a screen fails (its error logged only); 30 screens a minute at most.
- **`/news`:** the next five news windows in the owner's time (UTC+3), a window open now, the calendar's end.
- **Owner only:** every command and button refused, with fixed words, to a linked user without the owner's role; link codes only for an active owner (`linking._owner_only` in `create_link_code_for` and `link`; the portal's form 403 and its button hidden).
- **Masking before Telegram** (`notify/telegram/mask`, `runner.Masker`): every answer, edited screen and outbox message; the stored MT5 logins (read every 5 minutes) and any bare number of 7+ digits show "…" and the last four digits; decimals, prices and trade codes' dates stay whole.
- **Moved to the portal:** `/trader`, `/rehearsal`, `/golive` answer which page has the board; `reporting.rehearsal.telegram_lines` and `reporting.edge.telegram_lines` removed (no other use).
- **Emergency stop from the menu:** one CONFIRM button valid 3 minutes, as `/stop <reason>`.
- **Architecture:** `cosmic.notify` may not import `cosmic.ai` or `cosmic.workforce` (`test_architecture.py`).
- **Tests:** `tests/unit/test_telegram_menu.py` (24: the menu's buttons and text, commands, fit, the owner's time, `/news`, masking), `tests/trading/test_telegram_bot_t1.py` (8: edit in place and "Up to date", masking on answers and the outbox, read-only and the 3 s limit, the cache, every screen scanned for secrets and numbers, the menu's stop, the press limit, the portal's link code for the owner only); `tests/trading/test_telegram.py` (owner only for every command and button, link codes, the robots' buttons in place); road, rule-watch and the Exness crawl updated.

## S151c — Robots C and D, part 3: their rules, sizing and limits as code (2026-12-28)

The owner's request and answers of 2026-12-22 (ADR-061, addendum S151c). Nothing runs them yet: their setups (S151d) and their cards, START and runtime (S151e) use it. Robot A's code (`gold/trend_test.py`) is untouched.
- **Their rules** (`trading/mandates`): `gold_trend_c`, `gold_trend_d` (`ROBOTS_CD`, the owner's settings written once); granted only on their own demo (SANDBOX on terminal 4's or 5's adapter), automatic, hourly, Exness gold alone, one trade, risk exactly 2 % / 10 %, the loss a trade exactly its USD cap, START money = its demo's whole balance (C 200 to D 1,000 at least, 1,000,000 at most), until stopped, never renewing; their demos take no other rule. **The mandate's total stop does not apply to them** (`Mandate.total_stops`; `stop_due`, `entry_refusal`): only their own 50 % / 80 % stop ends them. Their stored day term is a record only (R08's % judges; `controls.day_room` refuses their entries, fail closed; `controls.day_stop` says nothing for them); no half size; governor and edge sizing OFF by name (`flags`); not in the research catalog; their grant message in their own words (Robots A's and B's unchanged).
- **Only Robot D's demo past the demo limits** (`policy.AccountLimits`): any other account's row above 60 %, 100,000 USD or 6 % a day is refused.
- **`gold/trend_cd`** (new): their profiles, START terms (its demo's whole balance, its USD cap a trade), their demo's own limits (C 50 % / 3 % open / 100,000 / 50x / 6 %; D 80 % / 15 % / 500,000 / 100x / 30 %) written with the owner's code to their own demo only, the size (budget in whole cents, rounded down; a WAIT when one step is too big or a figure is unknown or not a number; within the demo's gold, margin and the mandate's money), the daily stop as a ceiling one more full loss never passes (`day_room`, as Robots A's and B's), and the stop for good.
- **One day's start** (`risk/context.AccountState.day_start_balance`): R08, the portfolio page and the robots' own stop use the same formula, so they agree to the cent.
- **Their names kept** (`policy.ROBOT_DEMOS`): no account is opened by hand as `exness-demo-4` or `-5` (demo route and worker, and paper accounts, refuse).
- **A fresh reviewer** (AGENTS.md): no P0/P1; three P2s fixed (START money = the whole balance; the fixed term never judging them, readers listed for S151e in ADR-061; one more full loss never past the daily limit); P3s fixed or written down (rollback after their rows are stored; the lock's scope).
- **Four more reviewers with adversarial verifiers** (sizing brute-forced over 300,000 inputs, the daily stop against R08 over 120,000 states): no P0/P1; confirmed P2s fixed (the total stop acting first below 5,000 / 400: it no longer applies to C and D; a stand-in mandate without a rule key; `day_stop` showing them stopped every day) and P3s fixed or written down (paper accounts kept from their names; START above 1,000,000 refused in words; warm-up and the Operations list for S151e); two refuted.
- **Tests:** `tests/unit/test_robots_c_d_rules.py` (70: keys, settings, terms from any START balance, the total stop never ending them (also `stop_due`), the lock, sizing worked examples, whole cents, not-a-number and a grid that risk never passes the share, the daily stop equal to R08's to the cent with a trade open and D at its 30 %, one more full loss never past the limit, A's daily steps never judging C and D by the fixed term, the stop for good at 49.99/50.00 and 79.99/80.00); `tests/trading/test_robots_c_d_grant.py` (40, database: granted only on its own demo in its own words, refused on every other adapter, a paper and a real account with the reason matched, every other rule refused on their demos, every non-START term refused, START only with the demo's whole balance, their own limits to their own demo and name only, no paper account under their names); `tests/unit/test_s151c_robots_a_b_unchanged.py` with `golden_s151c_robots_a_b.json` (captured on 037a65b: Robots A's and B's terms, limits, risk, words, names and records unchanged); `tests/unit/test_demo_own_day_loss.py` and `tests/unit/test_robots_own_day.py` (C's row at 50 %, the settings pinned).

## S151d — Robots C and D, part 4: their setups; nothing trades (2026-12-28)

ADR-061, addendum S151d. C and D can reach READY; they have no START before their cards (S151e).
- **Their demos open by themselves** (`gold/robot_setup`): terminal 4 for C, terminal 5 for D, with the demo's whole balance when their START would accept it; `arm`, `_start`, `Spec.terms` and `Spec.start` refuse them.
- **Three more conditions for C and D:** their terminal's bridge says it is bound to its own demo, names its login, and no other terminal reports that login now. The holder of an MT5 account is named by its adapter (`HOLDERS`, `sandbox.mt5_account_holder`).
- **The 05:00 UTC report in two messages** (`reporting/daily.daily_reports`): the robots, then health, accounts and briefing; sent in order (`notify/telegram/runner`), counted as one report by the watchdog and System health.
- **The warm-up** warms only the rules it knows (`gold/warm.WARMED`: Robots A and B); the news-held counts follow the robots' order; "your robots wait" in the reconnect warning.
- **An independent plan check** before the code: no real-account path and no way for C or D to trade by themselves; its three findings are built in (the bound bridge, the health page and the watchdog with a report of two messages).
- **Three independent reviewers of the code,** findings verified by another: no P0, P1 or P2; one P3 fixed (the status line once the check has passed).
- **Tests:** `tests/trading/test_robots_c_d_setup.py` (database and the real bridge program: opening with 10,000.00 and 12,345.67, every refusal, money, no START), `tests/unit/test_s151d_robot_setup_a_b_unchanged.py` with its golden file (captured on af80e27), `tests/integration/test_telegram_retries.py` and `test_reliability.py` (the two messages), `tests/trading/test_daily_report.py`, `test_morning_report.py`, `test_robot_b_cap.py` (never on a real account, now for C and D too), `test_terminals_4_and_5.py`, `test_robots_on_exness.py`, `tests/e2e/test_bridge_sync.py`.

## S151e1 — Robots C and D, part 5a: their step; still no START (2026-12-28)

ADR-061, addendum S151e1. C and D can decide, size and send; no route starts them, so nothing trades.
- **Their own step** (`gold/trend_cd_step`): Robot A's signal, price, stop and target on their own demos, each at its own share of its balance, one trade at a time, out after 24 hours; their own day, stop for good, lock and the news guard.
- **Their turn** (`gold/jobs.cd_now`): after Robot A's in every round, C then D, each sending only its own order within its own second; a new 1-minute candle goes to Robot B first; an A whose step ends without a decision holds them back at most 3 seconds.
- **One reading of their money against their limits** (`trend_cd.standing`) for the step and, next, their cards; `trend_cd.start`, called by nothing yet.
- **The warm-up:** Robots A and B exactly as before, then C or D, started only in the time left; a slow read of theirs is ended by PostgreSQL, not by closing a connection.
- **Tests:** `tests/trading/test_robots_c_d_step.py` (the real loop and bridge program, terminals 1, 2, 4 and 5), `test_robots_c_d_speed.py` (statements prepared after a restart with four robots), `test_s151e_robots_a_b_unchanged.py` with its golden file (captured on 2f7114e's own code), `tests/unit/test_robots_c_d_standing.py`, `test_robots_c_d_turn.py`.
- **Three independent reviewers** (money; the loop and the warm-up; the tests), findings verified by others: no P0, P1 or P2; five P3s fixed (the warm-up's 10 seconds could still cut off a read of C's or D's; four tests missing; two sentences here and in ADR-061 that said too much).
- **Not measured:** real step times with four robots, terminals 4's and 5's price against terminal 2's, the web process with five trading bridges.

## S151e2 — Robots C and D, part 5b: START, PAUSE, RESUME and OFF on their own cards (2026-12-28)

ADR-061, addendum S151e2. The owner can start both; nothing starts them by itself.
- **The four buttons** (`gold/trend_cd_start`, `/gold/robot/c|d/start|pause|resume|off`): START and RESUME with a code typed each time, PAUSE and OFF without one; each one transaction; an entry not sent yet is withdrawn before anything audited is written. The other OFF buttons withdraw theirs too.
- **Their cards** on My Gold Auto-Trader, `/robots`, `/why`, the trader and Operations pages, the morning report, System health and the home page show their shares of the balance, never the amounts stored at START; UNKNOWN when a figure is not known.
- **Two independent reviewers** (the buttons; the pages and messages): no P0 or P1; two P2s (an OFF pressed while a START commits left the new run going; Operations still said "in a later release") and three P3s, all fixed.
- **A second, fresh review of the finished code** (security; locks and transactions; figures and words; tests): no P0 or P1. Fixed, each with a test that fails without it: the Auto-trader page's stops answered as done while a START committed (P2); "Stop all" could deadlock with the emergency stop (P2) and with the expiry sweep (P3); the permission was asked after the locks (P3). Words: a day with no room for another full loss said "waiting for a signal" (P2); the Auto-trader page, the home page and the 05:00 briefing said RUNNING for a paused or stopped C or D (P2); six P3s. The tests had seven gaps, now closed (no fault behind them).
- **Tests:** `tests/trading/test_robots_c_d_start.py` (through the portal, the real loop, the bridge program and emulated terminals).
- **Not measured:** as in S151e1.

## S151f — Robots C and D, parts 6 and 7: the daily "Robot race" and its weekly picture (2026-12-29)

ADR-061, addendum S151f. One message a day with Robots A, B, C and D side by side, from the day C or D first starts; until then nothing is sent.
- **`reporting/race`** (read only) and the job `notify.robot_race`; Telegram shows the message's table in one width (`Reply.table`, `runner.in_one_width`), the Alerts page too.
- **`notify/telegram/race_chart`**: Mondays' picture, a PNG drawn with the standard library by the bot; the worker stores only its numbers (`race.chart`).
- **`gold/loss_lock`**: an account locked after losing trades in a row (R08) is said in words wherever a robot's state is shown, and told once. Found in production on 2026-12-29: Robot B's demo locked since 2026-12-23 15:37 UTC (98 entries refused) while every screen said RUNNING. The lock itself is unchanged.
- **`/robots` without a gold price** (the daily break, the weekend) says "Floating now UNKNOWN". Until now it worked an open trade's floating result out from a price of 0, so Robots A and B showed a loss of the trade's whole value (found on 2026-12-29 by reading; display only, no decision reads it).
- **A fresh review of the finished code** (two views, each finding checked by another agent): no P0 or P1. Fixed: Change was worked back from Exness's balance, so money not yet accepted or the owner's own hand trades there moved it (P2); the fall began again at a deposit the robot does not trade (P2); after a refill the picture and the table disagreed (P2). P3s: level robots named as one leader, an open hand trade shown as the robot's, a terminal off its broker not said, the picture's words lost with it when Telegram does not take it.
- **A second review, of those fixes and of the lock's words** (two views, each finding checked by another agent): no P0 or P1. Fixed: while a trade was closed in part, or one of Robot B's two, the money the race counts from was wrong (P2); the lock was told as final while a second trade of Robot B's could still end it (P2). P3s: no word of money put in while a trade is open, and "0.00 USD" on an emptied demo; Robot B's RESUME and the home page promising trades to a locked account; the morning report saying a locked robot "starts again by itself"; the lock's time and its one message after the owner changes the limit; a locked robot that is switched off shown as READY.
- **Tests:** `tests/unit/test_robot_race.py` (the text, its width, escaping, figures not known), `tests/unit/test_robot_race_chart.py` (a sound PNG, its lines where the numbers say, the names apart, nothing cut off), `tests/trading/test_robot_race.py` (real robots and books: once a day, after the report, from the first START; the picture on Mondays alone; the deepest fall; money put in; a trade closed in part), `tests/trading/test_trade_books.py` (one of Robot B's two closed), `tests/trading/test_loss_lock.py` and `tests/unit/test_loss_lock.py` (the lock's words everywhere, its time, told once), `tests/integration/test_telegram_retries.py` (both through the real outbox, tried again as every message).
- **Looked at:** three pictures drawn from invented numbers. **Not seen yet:** a real one, as neither C nor D has started.

## T2 — The Telegram bot, steps 2 to 4: the screens to see and understand (2026-12-29)

The "See" and "Understand" screens of the owner's bot plan (approved 2026-12-25), read only, so in one release. Built in waiting time. ADR-062, addendum T2; the screens are listed in `docs/11` §3.3.

- **New screens** (`notify/telegram/screens`): `/status` (one screen for everything), `/robot A` (one robot's full card), `/trades`, `/today`, `/week`, `/health`, `/lasttrade`; `/why` rewritten, for one robot with its last six setups. The letters A, B, C and D are buttons under a screen of one robot.
- **One reading of a robot** (`screens/facts`): its state, by the functions its own step judges by; each robot in its own savepoint. **What it still holds** in one statement (`facts.holding`), compared in a test with the morning report's own count.
- **Plain words** (`screens/words`): every reason a robot can write has its sentence; an unknown one is shown as recorded, without its tag and version.
- **Never guessed:** a balance only from a report of the robot's own account, with its time once it is over a minute old; "Exness holds its stop and its target" only from the broker's own record in a fresh report; the price is DELAYED.
- **The owner's own closes by hand** count in the money, never as the robot's win, loss or R.
- **Tests:** `tests/unit/test_telegram_see.py`, `test_telegram_words.py`, `test_telegram_results.py`, `test_telegram_menu.py`; `tests/trading/test_telegram_see.py` (four robots on every screen against their emulated terminals; how trades ended; the day's and the week's borders; a silent terminal; one robot that cannot be read; the statements each screen may ask for).
- **Seen with production's data, read only (2026-12-29, 12:21 to 12:38 UTC):** each within Telegram's size; two wordings were corrected after it. **Not seen yet:** the screens on the owner's own Telegram.

## T5, T7, T9 — The Telegram bot, step 3: gold, words, lessons and the race (2026-12-29)

The rest of "understand and learn" in the owner's bot plan (approved 2026-12-25), read only, in one release. Built in waiting time. ADR-062, addendum T5, T7 and T9; the screens are listed in `docs/11` §3.3.

- **`/gold`** (`screens/gold`): Exness's gold as the robots see it, in place of the old research board: sell and buy price (DELAYED), the price gap and its usual over 24 hours, the day's high, low and range from 00:00 UTC, the open sessions in the owner's time, each trend from the function its robot decides by, and what each robot waits for. It never makes a prediction.
- **`/race`** (`screens/race`): the daily race message's own table, on demand; before Robot C or D first starts, Robots A and B, each from the START of its newest run (`race.side_by_side`).
- **`/explain`** (`glossary`, `screens/learn`): 30 trading words in simple English, each with an example on a 100 USD account; other spellings are understood, and a word not known offers the nearest.
- **`/lesson`** (`lessons`): 30 lessons (12 risk, 9 discipline, 9 testing), one a day by the owner's date, each with a question, three buttons and an answer to each. Nothing is stored.
- **Shared parts:** a screen may show lines in one width (`Shown.table`), in the pressed message too, and may take a word after its name (`takes_words`).
- **Tests:** `tests/unit/test_telegram_learn.py` (every example's arithmetic worked out again, no phrase of advice or promise, one right answer each, sizes, buttons), `tests/unit/test_telegram_menu.py`, `tests/trading/test_telegram_gold_and_race.py` (`/gold` against the emulated terminal's price, the stored candles and the robots' own functions, and with gold closed; `/race` before C and D start), `tests/trading/test_telegram_bot_t1.py` (a table in one width), `tests/trading/test_telegram_see.py` (the statements each may ask for).
- **Seen with production's data, read only,** as T2's. **Not seen yet:** the screens on the owner's own Telegram.

## T6 — The Telegram bot, step 4: pause and resume a robot (2026-12-29)

Control, as the owner answered the plan on 2026-12-25: `/pause` and `/stop` by one CONFIRM button, `/resume` with their code. Built in waiting time. ADR-062, addendum T6; `docs/11` §3.4.

- **`gold/owner_controls`:** PAUSE and RESUME for any of the four robots, by the robot's name only, under the locks its own decision takes. PAUSE withdraws an entry not sent yet. RESUME lifts only a pause the owner made (`controls.BY_THE_OWNER`) and changes the status only.
- **`/resume` also needs** a fresh report of the robot's own demo, Exness's own record of the stop and target of every open trade, no order on its way, and no trade at Exness that the books do not hold; checked when asked and again behind the robot's own locks after the code. It says when Robot B would have paused itself meanwhile, and leaves that to the portal.
- **The code** (`notify/telegram/codes`): every message that holds one is deleted at once and used up; only one sent alone acts, and only for the newest question. Tries are counted one at a time and audited; ten wrong ones close the step for five minutes, whatever restarts, and the owner is told. Approvals on Telegram (switched off) use the same check.
- **`identity`:** `require` asks a Telegram principal for a fresh code too, and a code of an authenticator not confirmed yet is refused. The check locks the owner's row without holding up a robot's decision that names them.
- **The emergency stop's CONFIRM** no longer ends when another question is asked after it, and a press that fails says so; until now it ended in silence.
- **The user guide** still told of Robot B's 5 trades a day and a stop after three losses in a row, both gone since S141b (2026-12-15): corrected.
- **Reviews:** two independent ones, as the owner asked for this step: no P0, one P1, eight P2, eighteen P3, several found by both; every one fixed, each with a test.
- **Tests:** `tests/trading/test_telegram_control.py` (robots on emulated terminals: one paused while the others trade; every refusal; a wrong, used, late and eleventh code; a busy robot; a START at the moment of a pause; no limit lifted), `tests/trading/test_telegram_codes.py` (25 codes at once, a code seen anywhere, a stop that failed), `tests/unit/test_telegram_control.py` (what is deleted and when; which question a code answers; everything the bot names that can change something, read from the code by `tests/writers.py`).
- **Not seen yet:** the buttons and a deleted message on the owner's own Telegram.

## T8 — The Telegram bot, step 5: choose your messages, and the daily lesson (2026-12-29)

The last step of the owner's bot plan (approved 2026-12-25). Built in waiting time. ADR-062, addendum T8; `docs/11` §3.5.

- **`/alerts`** (`screens/alerts`, `notify/telegram/choices`): trades, reports, the race and the lessons on or off, and quiet hours (22 to 07, 23 to 07, 00 to 08, the owner's time), all by buttons; each change audited. Migration 0046, `telegram_alert_prefs`.
- **What may be held back** (`notify/categories`): those four kinds only. Alarms, a robot's state, refusals, unconfirmed orders and stops, the owner's own closes, permissions and approvals are always sent, and so is a kind nobody sorted.
- **Held back** is recorded `SKIPPED` with its reason; the portal keeps the message; one line counts what quiet hours held back when they are over. The health page's morning report stays green when the owner switched it off, and says so.
- **The lesson of the day** (`notify.daily_lesson`): at 18:00 the owner's time, once, with its three answers as buttons.
- **Tests:** `tests/unit/test_alert_categories.py` (every kind of message in the code is sorted; which of the robots' messages are marked), `tests/unit/test_telegram_alerts.py` (quiet hours in the owner's time, the screen's buttons, the lesson), `tests/integration/test_telegram_alerts.py` (held back, counted once, across restarts; every safety kind sent in quiet hours; unreadable choices; the audit log; the owner only; no light red), `tests/integration/test_migrations.py` (0046 up and down).
- **Not seen yet:** the screen and a quiet night on the owner's own Telegram.

## TA-1 — Trade autopsy: a card and one cause for every closed trade (2026-12-30)

The owner's request of 2026-12-25 (answers 2026-12-25 and 2026-12-28). Built in waiting time. ADR-063.

- **`reporting/autopsy`** (the judge): the owner's labels, their fixed order and limits, as arithmetic over one trade's facts. One main label; the other causes listed, never counted; a fact not on record is not judged.
- **`reporting/autopsy_facts`** (the reader): the closed trades of Robots A, B, C and D, each by its rule on its own demo; the result from the trade's own fills; its best and worst moment from Exness's candles and quotes, the parts closed before it included; the alarms of its own terminal only.
- **`/gold/autopsy`:** the cards, the newest first, for all robots or one. Read only, for whoever may read the accounts.
- **No migration, and no change to trading.** `gold/learning` and the robots' records are unchanged.
- **Tests:** `tests/unit/test_autopsy.py` (each label at its limit and just past it, the order, what is not judged), `tests/trading/test_autopsy.py` (robots on emulated terminals: a stop hit as decided, a stop filled far below, a part closed by hand and the rest at the target, the robot's own exit after 24 hours with a requote, a close from the portal, a terminal silent during the trade; each result against the broker's own deals; the page).
- **Next:** TA-2 (refused and missed signals), TA-3 (the weekly summary and the bot).

## TA-2 — Trade autopsy: the refused and missed signals (2026-12-30)

The owner's answers of 2026-12-28. Built in waiting time. ADR-063, addendum TA-2.

- **`reporting/autopsy_signals`** (the judge): what stopped a signal, by the last line its robot wrote or its proposal's and its order's own record: REFUSED, MISSED, or only counted. A reason nobody sorted is shown with its own words.
- **`reporting/autopsy_signals_facts`** (the reader): the decisions of Robots A, B, C and D with a side and no fill, Robot B's side from its forecast when it had not read its rule; its proposal's stop and target, else its rule's own arithmetic; what the price did after, from Exness's stored 1-minute candles (SIMULATED); the week's numbers.
- **`/gold/autopsy/signals`:** the cards, the newest first, by robot and by kind. Read only, for whoever may read the accounts.
- **No migration, and no change to trading.**
- **Tests:** `tests/unit/test_autopsy_signals.py` (every reason the robots' code can write is sorted, read from the code; each refusal of the checks, the run, the bridge and the broker; the arithmetic; the words), `tests/trading/test_autopsy_signals.py` (robots on emulated terminals: a requote, an order too late, a news window at the decision and just before sending, a stop for good, a lock, a pause, a trade held; Robot B's hidden side and an order the price left behind; target, stop, both in one candle, 24 hours, missing candles; the page).
- **Next:** TA-3 (below).

## TA-3 — Trade autopsy: each robot's week by cause (2026-12-30)

The last part of the plan sent to the owner on 2026-12-25. Built in waiting time. ADR-063, addendum TA-3.

- **`reporting/autopsy_week`:** a robot's trades closed in a week, by main label only, with their result and R; a trade the owner closed or changed by hand is in the money and never in the robot's own figures; its refused and missed signals by what stopped them.
- **`/gold/autopsy/week`:** this week, or the one a date is in. Read only, for whoever may read the accounts. The three pages of the trade autopsy share their links.
- **The bot:** `/week` shows each robot's trades by cause and its missed and refused signals; `/lasttrade` shows the whole card, in the owner's time.
- **The reader asks a fixed number of questions,** however many trades: 124 trades take 17 statements, before 263, with the same facts in every field.
- **No migration, and no change to trading.**
- **Tests:** `tests/unit/test_autopsy_week.py` (the sums worked out by hand, the owner's trades apart, the bot's lines, the whole card in the owner's time, the page's dates), and more in `tests/trading/test_autopsy.py`, `test_autopsy_signals.py` and `test_telegram_see.py` (robots on emulated terminals: the week against the terminals' own results, its edges in time, the page, `/week` and `/lasttrade`).

## RQ-1 — A requote in the middle of a close, and the missing requote tests (2026-12-30)

The owner's answer of 2026-12-22 to the requote question: "Yes to the small requote fault (an exit over several positions of one entry) and the missing requote tests, as a small slice after Robot C and D." Built in waiting time.

- **The fault:** the bridge closes an entry's positions one after the other and stops at the first one Exness refuses. When the first had closed and the second was requoted ("10004"), the server recorded the whole close as refused. The part that had closed was missing from the books until the accounts were next compared (every five minutes).
- **It has not happened** (production read on 2026-12-30: no order ever refused after a part of it closed; none of the 130 entries on the terminals' records held as several positions). It could never open a position, send an order twice or remove a stop.
- **The fix is on the server only; the bridge program is unchanged.** Such an order counts as taken in part (`nothing_done`): the next poll books the part that closed, the order ends `EXPIRED`, its exit says "partially filled: closed 1 of 3", and the next candle's close takes the rest. The Trade Autopsy still counts the requote.
- **The owner's messages:** a refused close was told as a refused entry ("Nothing opened, nothing lost"); on Robot A's demo this happened twice (8 and 27 December 2026). It now says that the trade is as it was. A close done in part says "(part)".
- **No migration.** What an entry's or a stop's refusal does is unchanged.
- **Tests:** `tests/trading/test_requotes.py`, Robot A on an emulated Exness terminal with instant execution, end to end:
  - a requoted entry: refused once, never sent again on that candle; the next signal is a new decision with its own price, approval and order;
  - a requoted close: nothing closed, its stop-loss and target untouched at the broker, the books unchanged; the next candle closes it at the new price;
  - a trade held as two positions, the first closed and the second requoted: booked at once, nothing left for the comparison to find, the rest closed on the next candle, the result both parts'. It failed before the fix.
- `tests/unit/test_mt5_bridge.py`: the bridge's own answer in that case. `tests/unit/test_telegram_robots.py`: the words.
- **Known, for a later bridge version:** when MT5's answer for the second position is lost, the bridge looks it up by the close's own number and finds the first position's deal. The server books by the terminal's deals, so the books stay right.

## CE-1 — Robots A, C and D together (2026-12-30)

The owner's request of 2026-12-25: "A combined exposure view for Robots A, C and D (when they hold the same signal at once), for the dashboard and /status." Built in waiting time.

- **Why:** the three trade one rule, so one move of gold can decide all their trades at once. At full size a shared signal can cost about 50 + 200 + 1,000 USD at their stops.
- **`reporting/combined`:** while at least two of them hold gold: whether it is the same signal (the same 15-minute candle and side, by each robot's own record of that candle), the ounces by side, their worth, the result now, and what they make if every stop or every target is hit. Robot B and the owner's hand trades are never counted.
- **Never a half-known sum:** a stop, a target or a price that is not on record leaves its total "not known". A robot that could not be read is named.
- **The dashboard** has a section of its own under the robot cockpit, for whoever may read the accounts; it is shown from when Robot C or D is set up. An error in it never hides the rest of the page.
- **The bot's `/status`** has three lines more, only while two of them hold gold, in the owner's time.
- **Read only:** no limit, no order and no size depends on it. No migration.
- **Tests:** `tests/unit/test_combined.py` (the sums worked out by hand: one signal, different signals, opposite sides, unknown parts); `tests/trading/test_combined.py` (four robots on emulated Exness terminals: each figure against the terminals' own numbers, the page with its accessibility check, `/status`, one stop hit, the next signal, a robot that cannot be read).

## TM-1 — The Trade Monitor, part 1 (2026-12-30)

The owner's plan of 2026-12-13, confirmed on 2026-12-25: each open trade minute by minute, and why it is as big as it is. ADR-064. Built in waiting time.

- **`gold/odds`:** the chance that an open trade of Robots A, C and D reaches its target before its stop, a versioned constant table (`m15-open-1`) of the rule's own 2,096 past trades: by quarters of R and stretches of six hours open, with how many trades stood there. Checked on years it had not seen: 2.8 points off on average (2025 and 2026 read from 2021 to 2024), 3.0 to 6.5 points for each year read from the others.
- **`reporting/monitor`:** each open trade: its result, distances, best and worst so far, price gap, the broker's own confirmation of its stop and target, the chance or why it is "not calibrated". Robot B's trades are watched too, without a chance.
- **`reporting/size`:** why a trade is as big as it is, from what its robot stored with its decision. On the monitor and, new, on every autopsy card and in `/lasttrade`.
- **The page `/gold/monitor`** (under More), read again every minute, with a drawing of the trade between its stop and its target (no JavaScript).
- **The bot's `/trades`:** best and worst so far, the chance now, the price gap, and the news window.
- **Three messages** (`reporting/trade_watch`, kind `trade_watch`), each told once: +1 R, near its stop (three quarters of the way), a news window that starts while it is open; one message for a signal that Robots A, C and D share. The owner's "Trades" switch and quiet hours hold them back.
- **The minute job** `notify.trade_watch` starts at second 30, between two candle closes: `Periodic` has a second of its own for that (`offset_seconds`); every other schedule is unchanged.
- **No migration, and no change to trading.**
- **Tests:** `tests/unit/test_monitor.py` (every figure, reason, message and the drawing by hand; the table's shape and edges); `tests/trading/test_monitor.py` (Robots A, C and D on emulated Exness terminals: each figure against the terminals' own numbers, the page with its accessibility check, `/trades`, each message once, a news window, a robot that cannot be read; Robot B's trade); `tests/unit/test_off_the_close.py` (the job's second).

## SH-1 — Gold's holidays (2026-12-30)

While gold was closed for Christmas 2026, System health showed its prices and both robots in red: its calendar knew the weekend and the daily break only. No alarm was sent, but a red light must mean a fault.

- **`market/gold_holidays`:** when Exness's gold is closed for a US holiday, and when it opens again. Read from Exness's own 15-minute candles since 18 July 2021: all 58 such closings, each year the same days, and Christmas 2026 as the server's own candles have it. On a day it stops early, the minute differs from year to year, so it is known to within two hours.
- **System health** (the page and the bot's `/health`): on such a day the prices and the robots are green, with the holiday's name and when gold opens again. A feed that stops at any other time stays red, and a silent bridge is red on a holiday too.
- **The bot's `/status` and `/trades`, and the home page's checklist** say the holiday by name instead of "a holiday, or its prices have stopped".
- **The Trade Monitor** says when a trade whose 24 hours end on a holiday is closed, and the autopsy counts no prices as missing while gold was closed for one.
- **Words and lights only:** no robot, check or order asks this calendar. They need a fresh price, as before. No migration.
- **Tests:** `tests/unit/test_gold_holidays.py` (each of the 59 closings; no other holiday claimed in those years; the years to 2040 in order; what each page and the bot say).

## HN-1 — The development harness (2026-12-30)

The owner's request of 2026-12-13, items 5 to 10: the work must survive a change of session or account, and its gates must not depend on the goodwill of whoever writes the code. Nothing of the product changes: no page, no message, no trading, no migration.

- **The test guard** (`scripts/guard_tests.py`): compares the tests and the gates with the commit a change starts from, by reading the code. It names each test that is gone, asserts less, has fewer rows or is left out, and each gate that changed; it fails unless the owner's own words stand as a new NOTE in the log. What it cannot compare never passes. It runs in `make check`, in the CI and in a commit hook (`make hooks`).
- **Tried on our own past:** over the last 40 commits it was quiet on 34 and named 13 places in the other six, all of them deliberate changes. Over everything that waits for release it named one: the Telegram menu's test, which had one assertion fewer than production's. It has a better one now.
- **Five skills** (`.claude/skills/`): the release and its check, the full check, a pre-registered lab run, the review cycle, a report to the owner.
- **The written rules** (`AGENTS.md`): a new test fails on the old code first; three tries for a red gate, then stop; nobody judges their own work.
- **`docs/HARNESS-LOG.md`:** one line per slice since S141e, and a sentence a week.
- **Tests:** `tests/unit/test_guard_tests.py`: 22 ways to make the tests weaker, each on a small repository of its own; what only moved passes; a note allows only what it names; a real commit is stopped by the hook. Ten faults put into the guard and the hook on purpose were all noticed.

## MR-1 — Added money is no profit in the weekly and monthly report (2026-12-31)

Robot A's demo went from 100 to 10,000 USD on 2026-12-06, and its trades have made 89.91 USD since. The report on December would have read "+9,989.91 %": its change was the last equity against the first. Found while the release's pages and messages were tried with the clock set to the New Year; the owner's yes of 2026-12-31.

- **`reporting/periodic.measured`:** each stretch from one move of money to the next counts from the money it began with, and the stretches multiply. The largest fall starts again from the new money, as R08's best does (S100). A sample within a minute of a move may hold the money of before or after it, so it is not used.
- **The report names each such move** under its account: "9,900.00 USD added on 06 Dec: not counted as profit or loss". Its definitions say the same.
- **`trading/queries.money_moves`:** one place reads when money was added or taken out; the Robot race had its own copy.
- **An account without such a move** reads exactly as before. Words only: no trading, no page, no migration.
- **Tests:** `tests/trading/test_period_reports.py`: December's own story and a month in which money is taken out, through the whole report (the first read "+9989.91 %" on the old code); ten series worked out by hand.
- **Tried on production's own data**, read only, with the clock on 1 January 2027: December's line for Robot A's demo goes from "+9989.91 %" to "+0.90 %", with the 9,900 USD named under it. But for the definitions, every other line of the monthly and the weekly report is the same.

## GC-1 to GC-3 — Robot B's new rule, Gold's Clock (2027-01-02)

The owner's request of 2027-01-01 and "yes to the plan" of 2027-01-02 (ADR-065): Robot B's 1-minute rule lost and is closed; its demo gets the lab's trial 40, a BUY at 11:00 and out at 02:00 New York, as a labelled experiment. The lab found **no evidence** for it. Three slices, one release; no migration.

- **GC-1, the rule and its limits** (dormant until GC-3):
  - `gold/golds_clock`: the day, the average day, the prices and the hours, pure. **Against the lab's own list of 972 trades on Exness's prices (November 2022 to August 2026): the same 972, each with the same entry, stop, target and way out.**
  - `mandates.SHARE_ROBOTS`: 0.5 % of its balance a trade (at most 500 USD), 1 % a day, for good 15 % below its best, one trade a day; only on Robot B's own demo, which takes no other rule once the old one is closed.
  - `context_builder.counted`: the lock's count of losing trades starts with the new rule's first START on that demo, and only with that one. Only that demo is asked so (`fresh_count`): every other account's question to the database is word for word as it was, which the story of Robots A and B (S151e) proves; it had noticed a first version that asked every account.
- **GC-2, the step, START and the old rule's end:**
  - `gold/golds_clock_step`, in the robots' one-second loop: four looks in the minute after 11:00 New York for its BUY, four at 02:00 for its close and then one a minute; each order leaves within a second of its decision or never; each day gold trades has its row, a trade or the reason why there was none.
  - Its close is tried until it works, whatever stops new trades; after ten minutes a critical alarm says what to do by hand.
  - START, PAUSE, RESUME and OFF are Robot C's and D's; its START refuses a balance that is too small for one ounce at today's stop, and says which one to set.
  - The old rule's run ends by itself once nothing of it is open.
- **GC-3, the switch and everything the owner reads:** `mandates.ENDED_RULES` closes the 1-minute rule; Robot B's card, the bot's screens, the morning report, the race, the monitor, the autopsy, System health and the Cent books show Gold's Clock with its label, and the old rule's record apart. System health judges it by its days, not by candles.
- **The rehearsal (2 January):** the release, the STARTs of Robots C, D and B, the first BUY and its close, on last night's backup restored on the workstation, with the bridge's own program and practice terminals that hold the real trades. Every step went as planned under the real risk policy. It showed four wrong texts, mended before the release: the auto-trader page and the daily report's lines added the old rule's 112 trades to the new rule's, that page said Gold's Clock follows Robot A's signals, its START message named 500 USD a trade without the 0.5 %, and between the demo's new balance and START the Home page offered a second button, "accept the balance", which keeps most of the new money apart from the robot; it now names that START.
- **Tests:** the rule against the lab's figures; refused orders, holidays, a weekend with the change to winter time, a silent terminal, a restart, a requote, a gap through its stop; the day of the release with the old run still holding a trade; the whole life of a trade on every page and screen. Code broken on purpose was noticed by a test each time.
- **Not done on purpose:** nothing of Robots A, C and D changes; the old rule's code stays with its tests.
