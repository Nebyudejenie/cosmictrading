# ADR-014: Free-only AI gateway with attestations and fail-closed policy
- **Status:** Accepted · **Date:** 2026-10-10
- **Context:** free tiers are account-level (Groq, Gemini) or model-level (OpenRouter `:free`); none offers an API that proves a call is free for Groq/Gemini; Cerebras' free access is a 30-day credit trial; Gemini's official pages could not be fetched on 2026-10-10.
- **Decision:** one OpenAI-compatible adapter with per-provider config; calls require an owner attestation (Groq/Gemini: account without billing), an approved model ID with evidence and review expiry, and for OpenRouter a `:free` ID plus a runtime pricing check of 0 for every price field and no fallback routing. HTTP 402 or reported cost > 0 disables the provider immediately. Cerebras is not allowlisted. No local models, no Ollama.
- **Consequences:** AI is NOT_CONFIGURED until the owner supplies keys and attestations — the honest state today.

## Addendum (S81, 2026-11-11): AI keys typed by the owner in the portal

- **The owner's choice** (2026-11-11, asked against the rule "secrets live only in secret files"): API keys are typed in Admin → AI Configuration → API Connections, so the owner can add, replace and revoke them without server access.
- **Storage:** `ai_provider_keys` (migration 0029) holds only AES-GCM ciphertext.
  - The key is derived with HKDF-SHA256 from the server's `secret_key`.
  - The provider is bound in as associated data: a stored key cannot be decrypted for, or sent to, another provider.
  - Only the last four characters are kept, for the mask.
  - One active key per provider; replaced or revoked, never deleted.
  - Every change is audited with the mask only.
- **Use:**
  - The web process only encrypts, masks and revokes.
  - The worker decrypts before each AI call (`keystore.refresh`), registers the values with the log scrubber, and prefers them to a secret file's key.
  - Free AI only (FREE_CLOUD_AI_ONLY, $0, fail closed) is unchanged: a billing signal still turns a route off.
- **The test** (`ai/connection_test.py`, recorded append-only in `ai_provider_tests`): authentication, model availability, a real inference of the gold second opinion on supplied XAUUSD data, and validation against its schema.
  - Timeouts, rate limits, refusals, billing signals and invalid answers are each recorded.
  - It trades nothing.
- **Risk accepted:** whoever holds both the database and the server's `secret_key` can read the keys. That is the same exposure as the secret files on that server.

## Addendum (S131, 2026-12-03): models ordered by their measured record

- **The owner's request** (2026-12-03, after approving eight more OpenRouter free models): "set them up based on their performance, assign them a task".
- **What production showed that day:**
  - The gold second opinion ran on Groq's `openai/gpt-oss-120b`: 477 answers in the form since 2026-11-26, a median of 1.2 s.
  - OpenRouter had never answered: one approved model answered HTTP 404 on every request, and S107's rule rested the whole provider for a day each time, so no other OpenRouter model was ever asked.
  - Of the eight new approvals, two are embedding models (no chat) and four are not in OpenRouter's model list. Only two new ones (and two older ones) are free chat models.
- **Decision:**
  - **Order.** Within each tier, a task asks the models in the order of their record over 7 days (`ai/performance.py`). The record is the lower end of the 95 % Wilson interval of the share answered in the required form, then the median time to answer, then the order approved. Rate limits and billing signals are not counted.
  - **Who serves what.** The owner's tier still says which tasks a model may serve (`gateway.TIERS`). The record only orders them, so a model proven on many answers stays ahead of one lucky on a few.
  - **Trials.** A model nothing asked for 6 hours answers the gold second opinion's fixed sample once (`ai/trials.py`, job `ai.model_trial`), through the gateway with its quota and accounting, so that it has a record too. It is never cached and never acted on.
  - **A missing model rests alone.** A 404 rests that model a day; the provider's other models are still asked. OpenRouter's reason is kept as a fixed phrase, never its message: the account's privacy settings exclude this free model; no provider serves it now; or no provider the account allows serves it.
  - **At once.** A new OpenRouter approval's free price is checked when it is approved, not at the next 6-hourly check.
  - **Clearly unusable.** A model that is not in the provider's chat-model list says it can do no task here.
- **Unchanged:** free routes only ($0, fail closed, no paid fallback); the second opinion can only stop a trade, never start one; it keeps its model unless another's record is better.
- **The page:** AI providers shows "Who does which task" (each task's models in the order asked) and each model's record and tasks.
