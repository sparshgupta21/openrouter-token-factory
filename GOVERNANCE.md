# AI Governance

This document describes what OpenRouter Token Factory (`ortf`) actually does in code, how it handles data and automated routing decisions, and where its controls stop.

## Intended Use

`ortf` is a local developer-tool LLM routing proxy, CLI, and Python SDK sitting between local IDEs/SDKs and OpenRouter. It supports human developers by automating model selection and cost/reliability routing according to user-selected modes. It does not make autonomous decisions about individuals or act as an unattended compliance gateway.

## Automated Routing Decisions

Model selection is deterministic and rule-based (no ML classifier is used):

- **Inputs:** Requested mode (`auto`, `free-only`, `paid`, `secure-zdr`, `fast`, `phantomgpu`), heuristic complexity tier from `IntentProfiler` (`nano`, `light`, `workhorse`, `frontier` based on token count, payload flags like `tools`/`reasoning`, and keyword regexes), live OpenRouter catalog pricing (`:floor` sorting), account/key quota state, SQLite circuit-breaker quarantine state, and `/endpoints` 30-minute uptime telemetry.
- **Transparency:** Each proxied response returns `X-ORTF-Mode`, `X-ORTF-Tier`, `X-ORTF-Model-Selected`, `X-ORTF-Cache`, and `X-ORTF-PII-Action` headers, and routing can be previewed offline with `ortf simulate`.
- **LLM forwarding:** `ortf` forwards caller prompts and generation parameters (such as `temperature`) to upstream models without overriding `temperature`; `prompt_cache` treats an omitted `temperature` as `0.0` solely to decide cache eligibility.

## Data Handling & Audit Trail

- **Leaves the machine:** Prompt messages (after optional whitespace compaction, history windowing, beacon stripping, and local redaction if active), routing/provider preferences, and API requests to OpenRouter (`/models`, `/endpoints`, `/key`, `/credits`, `/chat/completions`).
- When phantomgpu handles a request, prompt messages are sent to the user's Google Colab runtime through the local relay.
- **Stored locally (`~/.ortf/` by default):**
  - **Request ledger (`request_ledger` in `ortf.db`):** Metadata only—timestamp, `token_id`, mode, tier, `selected_model`, `provider_name`, `cache_hit`, `pii_triggered`, token counts, cost estimates, latency, and `status_code`. No prompt or completion text is stored in the ledger or application logs, and generation hyperparameters (e.g., `temperature`) are not recorded.
  - **Response cache (`prompt_cache` in `ortf.db`):** Enabled by default across routing modes. Stores the SHA-256 key, `token_id`, mode, tier, `selected_model`, normalized prompt words, full response JSON, and timestamps until expiry (1-hour TTL, `cache.ttl_seconds: 3600`) for eligible non-streaming, low-temperature, non-tool requests without detected sensitive data. Exact matches are scoped to `token + mode + tier + messages` and near-duplicate matches to `token + mode + tier`; disable with `cache.enabled: false` in `~/.ortf/config.yaml`.
  - **Vault & tokens:** The master OpenRouter key is stored in the OS keyring or in a versioned (v2) PBKDF2-HMAC-SHA256 (480,000 iterations, fresh 16-byte salt, 32-byte key) + AES-256-GCM (fresh 12-byte nonce) file vault at `~/.ortf/vault.enc` (legacy v1 Fernet vaults are still readable). Scoped `ortf_local_...` client tokens are stored in `client_tokens` as salted SHA-256 hashes.

## PII, Secret & Injection Scanning Limits

`SecurityEngine` scans `user`, `tool`, and `function` messages (`system` and `assistant` roles are not scanned) using regexes, Luhn credit-card checks, and Shannon entropy (`> 4.2` near secret keywords). It enforces `auto_upgrade_zdr`, `redact_local`, or `block`.

- **Best-effort only:** Pattern-based detection can miss novel credentials, obfuscated PII, or rephrased prompt injections, and can trigger false positives.
- **Prompt-injection surface:** Untrusted user and tool text reaches upstream LLMs. Matching injection patterns adds an `X-ORTF-Security-Warning` header rather than blocking the request; markdown image beacons with query parameters are replaced with `[ORTF_STRIPPED_BEACON]`.

## Human Oversight

Users control default and per-request routing modes (`X-ORTF-Mode` or virtual model IDs), PII policies (`X-ORTF-PII-Action` or per-token `privacy_level`), and cache/compression config in `~/.ortf/config.yaml`. Scoped client tokens can be inspected (`ortf token list`) and revoked immediately (`ortf token revoke <token_id>`).

## Fairness & Out-of-Scope Uses

As a local routing proxy, `ortf` does not collect protected attributes or perform individual-level scoring; any disparate-impact risk arises from how downstream callers use upstream LLMs. `ortf` is **not** a regulatory compliance control (e.g., GDPR, HIPAA, SOC 2, EU AI Act, SR 11-7) and must not be used as the sole safeguard for regulated, legal, medical, financial, or HR decisions without additional review and controls.

## Known Limitations

- **Budget pre-check and reservation:** Daily budget enforcement combines a ledger pre-check with an estimated in-process reservation before dispatch, so concurrent requests in one process cannot jointly exceed the remaining budget by estimate. It is still not a hard cap on billed spend: billed cost can exceed the estimate, and separate worker processes do not share reservations.
- **Uptime preference with fallback:** `filter_healthy_models` prefers endpoints with `>= 98.0%` 30-minute uptime, falling back to candidates ordered by best available uptime when no probed candidate qualifies; missing telemetry and unprobed candidates can pass through.
- **Local cache persistence:** Enabled by default, `prompt_cache` retains the SHA-256 key, `token_id`, mode, tier, `selected_model`, normalized prompt words, full response JSON, and timestamps in SQLite until expiry (1-hour TTL, `cache.ttl_seconds: 3600`), scoped per token, mode, and tier (plus messages for exact matches); set `cache.enabled: false` in `~/.ortf/config.yaml` (or clear the table) if local persistence is unacceptable.
