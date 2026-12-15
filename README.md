# OpenRouter Token Factory (`ortf`)

<p align="center">
  <img src="docs/assets/hero.png" alt="ortf: route every token to the right model" width="100%" />
</p>

<p align="center">
  <a href="https://github.com/sparshgupta21/openrouter-token-factory/actions/workflows/ci.yml"><img src="https://github.com/sparshgupta21/openrouter-token-factory/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
  <img src="https://img.shields.io/badge/version-0.1.0-blue" alt="Version 0.1.0" />
  <img src="https://img.shields.io/badge/python-3.11%2B-blue" alt="Python 3.11+" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="License: MIT" /></a>
</p>

A local-first, OpenAI-compatible LLM routing proxy, CLI, and Python SDK engineered for **OpenRouter** (with extensible adapters for **Ollama**, **Groq**, **Together AI**, and **Fireworks AI**).

`ortf` sits transparently at `http://127.0.0.1:8787/v1` between your IDE or AI SDK (**VS Code Copilot BYOK, Cursor, Cline, Continue, Node.js, Python, LangChain**) and OpenRouter—dramatically reducing spend and preventing `:free` rate-limit exhaustion without sacrificing uptime, latency, or privacy.

---

## Architecture

```text
  IDE / SDK (VS Code, Cursor, Cline, Continue, Python, Node.js)
        │  Authorization: Bearer ortf_local_...
        │  Model: ortf/auto | ortf/free-only | ortf/paid | ortf/secure-zdr | ortf/fast
        ▼
┌──────────────────────────────────────────────────────────────────────┐
│                   ortf FastAPI Proxy (127.0.0.1:8787)                │
│                                                                      │
│  1. Scoped Token Auth & Daily USD Budget Guard   (ortf/vault.py)     │
│  2. 3-Layer PII / Secret / Injection Firewall    (ortf/security.py)  │
│  3. Code-Safe Compaction & History Windowing     (ortf/compressor.py)│
│  4. Intent, Capability & SLA Profiler            (ortf/profiler.py)  │
│  5. Exact SHA-256 + Jaccard SQLite Cache         (ortf/cache.py)     │
│  6. Live Catalog + 18-RPM Pacer + CircuitBreaker (ortf/health.py)    │
│  7. Mode-Aware Router & Pre-Token SSE Failover   (ortf/router.py)    │
└──────────────────────────────────────────────────────────────────────┘
        │  Master key from OS Keyring / versioned PBKDF2-HMAC-SHA256 + AES-256-GCM File Vault
        ▼
  OpenRouter API (/models, /endpoints, /key, /chat/completions)
```

---

## Key Features

- **Dual `$0` Free & Paid Intelligence:** Dynamically discovers and partitions `:free` models into `free-light`, `free-workhorse`, and `free-heavy` (never hardcoding model slugs), paces `:free` calls at `18 RPM` below OpenRouter's `20 RPM` limit, harvests free quota for simple prompts in `auto` mode, and appends `:floor` for lowest-price paid routing.
- **Credit-Cliff Downshifting:** Automatically caps complexity at `workhorse` when your OpenRouter balance drops below `$1.00`.
- **Uptime & Pre-First-Token Failover:** Prefers endpoints with `>= 98.0%` 30-minute uptime (falling back to candidates ordered by best available uptime when no probed candidate qualifies; unprobed candidates and missing telemetry can pass through), quarantines flaky routes via a SQLite-persisted circuit breaker, maintains KV-cache session stickiness, and fails over pre-first-token `429/502/503/504` or `12s` TTFT timeouts on SSE streams.
- **Zero-Trust Security & PII Guardrails:** Stores your master OpenRouter key in the OS keyring (with a versioned PBKDF2-HMAC-SHA256 + AES-256-GCM file vault fallback; legacy Fernet vaults remain readable), issues scoped `ortf_local_...` client tokens with daily USD budgets (enforced via a ledger pre-check and estimated in-process reservation before dispatch, not a hard cap on billed spend), detects API keys/JWTs/PII/Luhn credit cards/high-entropy secrets, and supports `auto_upgrade_zdr`, `redact_local` (with response re-hydration), or `block`.
- **Zero-Prompt Persistence:** Prompts and completions are never written to logs or the request ledger. The local SQLite response cache (on by default, scoped per token and mode, 1-hour TTL) stores normalized prompt words and full response JSON until expiry; disable it with `cache.enabled: false` in `~/.ortf/config.yaml`.

---

## Quickstart & Automated Launch

> **New to `ortf`?** Read the full **[User & Launch Guide](docs/USER_GUIDE.md)** (**[PDF Edition](docs/USER_GUIDE.pdf)**) for a breakdown of benefits, GitHub Codespaces 1-click browser launch, and automated VS Code setup.
> **Prerequisite:** This repository uses Git's SHA-256 object format (`git >= 2.40` required to clone).

### 1. One-Command Automated Launch (Recommended)
- **Windows (PowerShell):**
  ```powershell
  git clone https://github.com/sparshgupta21/openrouter-token-factory.git
  cd openrouter-token-factory
  .\scripts\launch.ps1 -SetupVSCode
  ```
- **macOS / Linux:**
  ```bash
  git clone https://github.com/sparshgupta21/openrouter-token-factory.git
  cd openrouter-token-factory
  chmod +x scripts/launch.sh
  ./scripts/launch.sh --setup-vscode
  ```
- **GitHub Codespaces (Browser IDE):** Click **Code → Codespaces → Create codespace on main** (uses [`.devcontainer/devcontainer.json`](.devcontainer/devcontainer.json); store `OPENROUTER_API_KEY` privately in **GitHub Settings → Codespaces → Secrets**).

### 2. Manual Install & Launch
```bash
git clone https://github.com/sparshgupta21/openrouter-token-factory.git
cd openrouter-token-factory
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows:     .venv\Scripts\activate
pip install -e .
ortf init
ortf setup vscode --apply
ortf serve
```
Then open **`http://127.0.0.1:8787/`** in your browser for the built-in **Usage & Quota Dashboard** and **Chat Playground** (`/chat`), or reload VS Code (`Developer: Reload Window`) and select **`ORTF Free Only`** / **`ORTF Auto`** in Chat.

> **Security Note for GitHub Users:** Never commit your `sk-or-v1-...` OpenRouter API key to a public GitHub repository. Always store it locally via `ortf init` (OS keyring / versioned PBKDF2-HMAC-SHA256 + AES-256-GCM file vault; legacy Fernet vaults remain readable) or pass `OPENROUTER_API_KEY` via environment variables / encrypted GitHub Codespaces Secrets.

### 3. Monitor Live Savings
```bash
ortf top
```

### 4. Simulate Routing Offline
```bash
ortf simulate "Architect a multi-tenant RBAC service" --mode free-only
```

---

## Virtual Models & Modes

Use these virtual model IDs (exposed on `GET /v1/models`) or pass the `X-ORTF-Mode` header:

| Virtual Model | Behavior |
| :--- | :--- |
| `ortf/auto` | Harvests `:free` models for `nano`/`light` prompts, routes complex/tool prompts to `:floor` paid models, upgrades to ZDR on PII, and downshifts below `$1.00` balance. |
| `ortf/free-only` | Uses `:free` models only (`free-light` / `free-workhorse` / `free-heavy` -> `openrouter/free`), enforces `18 RPM` pacing, and forces local PII redaction. |
| `ortf/paid` | Excludes `:free` models and routes to paid models with `:floor` price sorting, preferring `>= 98%` 30-minute uptime routes and falling back to the best available when none qualify. |
| `ortf/secure-zdr` | Paid models only with `zdr: true`, `data_collection: "deny"`, and mandatory local PII redaction/re-hydration. |
| `ortf/fast` | Injects latency/throughput SLA sorting (`p90 <= 1.2s`, `p50 >= 60 tok/s`). |
| `ortf/phantomgpu` | Uses your enabled phantomgpu relay to run a model on your Colab GPU at $0 ORTF cost. |

### Use your own Colab GPU via phantomgpu

Install the relay and start it with the model you want to serve.

```bash
pip install phantomgpu
phantomgpu serve MODEL --gpu T4
```

Enable the provider in `~/.ortf/providers.yaml` (or `$ORTF_HOME/providers.yaml`).

```yaml
providers:
  phantomgpu:
    enabled: true
```

ORTF resolves each relay setting at startup. The provider's `base_url`, `api_key`, and `default_model` take precedence over `PHANTOMGPU_BASE_URL`, `PHANTOMGPU_API_KEY`, and `PHANTOMGPU_MODEL`. For any remaining settings it reads the latest relay from `~/.config/phantomgpu/endpoints.json`. Set `PHANTOMGPU_HOME` if the relay uses a different directory. Restart ORTF when the relay URL, model, or key changes.

Run `ortf serve` and send requests to `http://127.0.0.1:8787/v1` with model `ortf/phantomgpu` and an ORTF client token allowed to use `phantomgpu`. You can create one with `ortf token create --name colab`.

The relay handles one request at a time, including streams. ORTF waits up to 10 seconds for the relay slot, capped by `server.request_timeout_seconds`, and briefly retries relay-busy responses. Relay requests have $0 cost in the ORTF ledger. When the relay is unavailable, `fallback_to_openrouter: true` allows budgeted fallback if OpenRouter credentials and the required token mode are available.

**Privacy.** Prompts sent through the relay leave your machine for your Google Colab runtime. ZDR-required requests can use the relay only when you explicitly set `is_private_local: true`.

---

## IDE & SDK Integration

Generate a scoped token and ready-to-paste configuration in one command:

```bash
ortf setup vscode
ortf setup cursor
ortf setup cline
ortf setup continue
ortf setup node
```

### Python (`openai` SDK)
```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8787/v1",
    api_key="ortf_local_...",
)

resp = client.chat.completions.create(
    model="ortf/auto",
    messages=[{"role": "user", "content": "Explain WAL mode in SQLite concisely."}],
)
print(resp.choices[0].message.content)
```

---

## Security Model

1. **Master Key Isolation:** Local tools never see your real `sk-or-v1-...` OpenRouter key. Clients receive scoped `ortf_local_<32-hex>` tokens verified via salted SHA-256 and constant-time `hmac.compare_digest`.
2. **Three-Layer Outbound Firewall:**
   - **Layer 1:** Detects cloud keys (`AKIA...`, `sk-or-v1-...`, `ghp_...`, `AIza...`, `xoxb-...`), private keys, JWTs, `.env` secrets, high-entropy strings, emails, phones, SSN, PAN, Aadhaar, and Luhn-validated credit cards.
   - **Layer 2:** Enforces `auto_upgrade_zdr`, `redact_local` (`[ORTF_SEC_N]` placeholders restored in output), or `block` (`HTTP 400`).
   - **Layer 3:** Flags indirect prompt injections and strips markdown image exfiltration beacons (`![...](https://...?...)`).

---

## Docker Deployment

`docker-compose.yml` requires `ORTF_MASTER_PASSPHRASE` (there is no default):

```bash
export ORTF_MASTER_PASSPHRASE="your-strong-passphrase"
export OPENROUTER_API_KEY="sk-or-v1-..."
docker compose up -d --build
```

---

## Development

```bash
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows:     .venv\Scripts\activate
pip install -e ".[dev]"
pytest -v
ruff check .
```

---

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for branching, commit conventions, and pull request requirements.

---

## Governance

See [GOVERNANCE.md](GOVERNANCE.md) for intended use, automated routing behavior, data handling, and known limitations.

---

## Changelog

See [CHANGELOG.md](CHANGELOG.md) for release history and unreleased changes.

---

## License

MIT License — see [LICENSE](LICENSE).
