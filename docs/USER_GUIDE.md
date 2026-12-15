# OpenRouter Token Factory (`ortf`) — User & Launch Guide

> **Shareable onboarding guide** for developers launching `openrouter-token-factory` from GitHub in **VS Code**, in a **local browser**, or directly in **GitHub Codespaces**.

---

## 1. Why Use `ortf`? (Key Benefits)

Using OpenRouter directly from an IDE or agent loop often wastes paid credits on simple prompts, hits `:free` `20 RPM` rate limits (which still burn your daily `:free` request cap), or exposes secrets to prompt-logging upstream providers.

**`ortf` fixes all four problems locally on `http://127.0.0.1:8787`:**

| Benefit | How `ortf` Delivers It |
| :--- | :--- |
| **`$0` Free-Tier Intelligence** | Dynamically discovers `:free` models and partitions them into `free-light`, `free-workhorse`, and `free-heavy` (no hardcoded model slugs). Paces requests at **`18 RPM`** (safely under OpenRouter's `20 RPM` cap) so you don't waste your `50` or `1,000` daily `:free` requests on `429` errors. |
| **Lower Paid Spend (`:floor` + Downshift)** | In `ortf/auto`, simple tasks harvest `:free` models while funded complex tasks sort capable paid models by lowest cost (`:floor`). If your balance drops below `$1.00`, `ortf` automatically caps complexity at `workhorse`. If your balance is `$0.00` (detected via `/api/v1/credits`), `ortf/auto` routes **all tiers** to `:free` so you never hit `402` errors. |
| **Zero-Token Cache & Code-Safe Compression** | Enabled by default, an exact SHA-256 + near-duplicate Jaccard (`>= 0.94`) SQLite cache serves repeated low-temperature prompts in milliseconds at `$0` cost (exact matches are scoped to token + mode + tier + messages; near-duplicate matches to token + mode + tier). Note that `prompt_cache` stores the SHA-256 key, token ID, mode, tier, selected model, normalized prompt words, full response JSON, and timestamps in local SQLite until expiry (1-hour default, `cache.ttl_seconds: 3600`); set `cache.enabled: false` in `~/.ortf/config.yaml` (or clear `prompt_cache` in `~/.ortf/ortf.db`) if you want to disable local response caching. Code-safe whitespace compaction & history windowing shrink bloated agent histories without mutating fenced code blocks. |
| **Uptime & Stream Failover** | Queries OpenRouter `/endpoints` telemetry to prefer routes with `>= 98.0%` 30-min uptime (falling back to candidates ordered by best uptime when no probed candidate qualifies; unprobed candidates and missing telemetry can pass through), quarantines flaky routes via a SQLite circuit breaker, and fails over pre-first-token `429/502/503/504` or `12s` TTFT timeouts on SSE streams. |
| **Zero-Trust Security & PII Firewall** | Your master `sk-or-v1-...` OpenRouter key stays in your OS keyring (or a versioned PBKDF2-HMAC-SHA256 + AES-256-GCM file vault at `~/.ortf/vault.enc`; legacy Fernet vaults remain readable) and is **never** given to your IDE or pushed to GitHub. Clients use scoped `ortf_local_...` tokens with a daily USD budget enforced via a ledger pre-check and an estimated in-process reservation before dispatch (concurrent requests in one process cannot jointly exceed the remaining budget by estimate, but it is not a hard cap on billed spend: billed cost can exceed the estimate, and separate worker processes do not share reservations). Outbound messages are scanned for secrets, PII, Luhn credit cards, prompt injections, and markdown exfiltration beacons (`auto_upgrade_zdr`, `redact_local`, or `block`). |
| **Built-In Web Chat UI & Live Usage Dashboard** | Includes a local streaming **Chat Playground** (`http://127.0.0.1:8787/chat`) and auto-refreshing **Usage & Quota Dashboard** (`http://127.0.0.1:8787/`) plus a terminal dashboard (`ortf top`). |

---

## 2. Security First: Never Put Your OpenRouter Key in GitHub

- **Do NOT commit** your `sk-or-v1-...` key to any file in a GitHub repository.
- This repo's `.gitignore` already excludes `.env`, `.ortf/`, `*.db`, `*.enc`, `*.key`, `*.secret`, and `*API*Key*.txt`.
- Store your OpenRouter key privately using one of:
  1. **Local Machine:** `ortf init` (saves into Windows/macOS/Linux OS keyring or a versioned PBKDF2-HMAC-SHA256 + AES-256-GCM file vault at `~/.ortf/vault.enc`; legacy Fernet vaults remain readable).
  2. **GitHub Codespaces (Browser):** **GitHub Settings → Codespaces → Secrets** (`OPENROUTER_API_KEY` — encrypted to your personal GitHub account, invisible to anyone viewing the public repo).
  3. **Docker:** Runtime environment variables `$OPENROUTER_API_KEY` and `$ORTF_MASTER_PASSPHRASE` (`docker-compose.yml` requires `ORTF_MASTER_PASSPHRASE` with no default).

---

## 3. Automated Launch Options

### Option A — One-Command Local Launch + Auto VS Code Setup

#### Windows (PowerShell)
```powershell
git clone https://github.com/sparshgupta21/openrouter-token-factory.git
cd openrouter-token-factory
.\scripts\launch.ps1 -SetupVSCode
```
What `launch.ps1` automates:
1. Creates `.venv` (if needed) and installs `ortf`.
2. Runs `ortf init` on first launch (reads `$env:OPENROUTER_API_KEY` if set, or prompts visibly with `--show-input`).
3. With `-SetupVSCode`, runs `ortf setup vscode --apply` to mint a scoped `ortf_local_...` token and automatically register all 5 `ortf/*` models in `%APPDATA%\Code\User\chatLanguageModels.json` (preserving any existing providers).
4. Starts `ortf serve` at `http://127.0.0.1:8787`.

After launching, in **VS Code**:
1. Press **`Ctrl+Shift+P`** → run **`Developer: Reload Window`**.
2. Open the **Chat** panel, click the model dropdown, and choose **`ORTF Free Only (18 RPM Paced)`** or **`ORTF Auto (Free + Smart Paid)`**.

#### macOS / Linux
```bash
git clone https://github.com/sparshgupta21/openrouter-token-factory.git
cd openrouter-token-factory
chmod +x scripts/launch.sh
./scripts/launch.sh --setup-vscode
```

*(Optional background auto-start on login: run `ortf service install`, check with `ortf service status`, or stop with `ortf service stop`. Requires `git >= 2.40` when cloning because this repo uses SHA-256 object hashes.)*

---

### Option B — Launch Directly in Your Browser via GitHub Codespaces

This repo includes [`.devcontainer/devcontainer.json`](../.devcontainer/devcontainer.json) for 1-click browser launch:

1. In your GitHub account, go to **Settings → Codespaces → Secrets** and add **`OPENROUTER_API_KEY`** (with your `sk-or-v1-...` key) and grant access to this repository.
2. Open the repository on GitHub and click **Code → Codespaces → Create codespace on main**.
3. Once the browser IDE opens (port `8787` is pre-configured to auto-forward):
   - If you added the Codespaces secret, `ortf init` runs automatically on startup (otherwise run `ortf init --show-input` in the Codespace terminal).
   - Start the proxy in the Codespace terminal:
     ```bash
     ortf serve --host 0.0.0.0 --port 8787
     ```
   - Click the forwarded port `8787` browser link (or append `/chat`) to open the **Usage Dashboard** and **Web Chat UI** directly in your browser.
   - To also wire Copilot Chat inside the Codespace VS Code window, run `ortf setup vscode --apply` in the Codespace terminal and reload the window.

---

### Option C — Browser Web Chat UI & Usage Dashboard (No IDE Required)

Once `ortf serve` is running:
- **Usage & Quota Dashboard:** `http://127.0.0.1:8787/`
  - Shows daily `:free` requests remaining (`50` or `1,000`), UTC reset countdown, account balance, cache hit rate, USD saved vs. flagship baseline, recent requests, and circuit breakers.
- **Built-in Streaming Chat Playground:** `http://127.0.0.1:8787/chat`
  - Paste any `ortf_local_...` client token (mint one anytime via `ortf token create --name web-chat`), select a mode (`ortf/free-only`, `ortf/auto`, etc.), and chat with real-time streaming and per-message routing badges.

---

## 4. Choosing the Right Mode (`$0` vs. `$10` Credit Tip)

| Virtual Model | Best For | Spend Behavior |
| :--- | :--- | :--- |
| **`ortf/free-only`** | Users who want **$0.00 spend always** (even after adding `$10` to unlock `1,000` RPD!) | Strictly `:free` models only, `18 RPM` paced, local PII redaction. Never touches paid credits. |
| **`ortf/auto`** | Best overall balance of speed, capability & savings | Uses `:free` for all tiers when balance is `$0`. When funded (`> $0`), harvests `:free` for `nano`/`light` prompts and routes `workhorse`/`frontier`/ZDR prompts to cheapest `:floor` paid models. |
| **`ortf/paid`** | Consistent paid reliability | Paid `:floor` models only; prefers `>= 98%` 30-min uptime routes, falling back to the best available when none qualify. |
| **`ortf/secure-zdr`** | Sensitive code/data | Paid ZDR-only (`zdr: true`, `data_collection: "deny"`) + local PII redaction & re-hydration. |
| **`ortf/fast`** | Latency-critical interactive turns | Sorts upstream providers by `p90 <= 1.2s` latency and `p50 >= 60 tok/s` throughput. |
| **`ortf/phantomgpu`** | Running a model on your own Colab GPU | $0 ORTF cost for relay requests. See [relay setup and privacy](../README.md#use-your-own-colab-gpu-via-phantomgpu). |
