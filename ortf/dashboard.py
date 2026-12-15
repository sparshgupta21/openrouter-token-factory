"""Self-contained, offline-capable HTML dashboard UI for OpenRouter Token Factory."""

from __future__ import annotations

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>OpenRouter Token Factory — Usage Dashboard</title>
  <style>
    :root {
      --bg: #0b101b;
      --panel: #131b2e;
      --panel-alt: #182238;
      --border: #253352;
      --text: #e6edf7;
      --muted: #8b9bb8;
      --accent: #38bdf8;
      --green: #34d399;
      --amber: #fbbf24;
      --red: #f87171;
      --purple: #a78bfa;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }
    .wrap {
      max-width: 1180px;
      margin: 0 auto;
      padding: 24px 20px 40px;
    }
    header {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 22px;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 12px;
    }
    .dot {
      width: 11px;
      height: 11px;
      border-radius: 50%;
      background: var(--green);
      box-shadow: 0 0 10px var(--green);
    }
    h1 {
      margin: 0;
      font-size: 1.35rem;
      font-weight: 700;
      letter-spacing: -0.01em;
    }
    .sub {
      color: var(--muted);
      font-size: 0.85rem;
    }
    .controls {
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
    }
    .pill {
      background: var(--panel);
      border: 1px solid var(--border);
      padding: 6px 12px;
      border-radius: 999px;
      font-size: 0.82rem;
      color: var(--muted);
    }
    .pill strong { color: var(--text); }
    button {
      background: var(--panel-alt);
      color: var(--text);
      border: 1px solid var(--border);
      padding: 7px 14px;
      border-radius: 8px;
      cursor: pointer;
      font-size: 0.84rem;
      font-weight: 600;
    }
    button:hover { border-color: var(--accent); color: var(--accent); }
    .cards {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
      gap: 14px;
      margin-bottom: 18px;
    }
    .card {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 16px 18px;
    }
    .card-label {
      color: var(--muted);
      font-size: 0.8rem;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      margin-bottom: 6px;
    }
    .card-value {
      font-size: 1.7rem;
      font-weight: 700;
      letter-spacing: -0.02em;
    }
    .card-foot {
      margin-top: 6px;
      font-size: 0.82rem;
      color: var(--muted);
    }
    .green { color: var(--green); }
    .accent { color: var(--accent); }
    .amber { color: var(--amber); }
    .purple { color: var(--purple); }
    .quota-panel {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 16px 18px;
      margin-bottom: 18px;
    }
    .quota-row {
      display: flex;
      justify-content: space-between;
      align-items: baseline;
      flex-wrap: wrap;
      gap: 8px;
      margin-bottom: 10px;
    }
    .bar-bg {
      width: 100%;
      height: 12px;
      background: #0d1424;
      border: 1px solid var(--border);
      border-radius: 999px;
      overflow: hidden;
    }
    .bar-fill {
      height: 100%;
      width: 0%;
      background: linear-gradient(90deg, var(--accent), var(--green));
      transition: width 0.35s ease;
    }
    .section {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 12px;
      overflow: hidden;
      margin-bottom: 18px;
    }
    .section-head {
      padding: 13px 18px;
      border-bottom: 1px solid var(--border);
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-weight: 600;
      font-size: 0.95rem;
    }
    .table-wrap { overflow-x: auto; }
    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 0.85rem;
    }
    th, td {
      padding: 10px 14px;
      text-align: left;
      border-bottom: 1px solid rgba(37, 51, 82, 0.55);
      white-space: nowrap;
    }
    th {
      color: var(--muted);
      font-weight: 600;
      font-size: 0.76rem;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      background: rgba(11, 16, 27, 0.35);
    }
    tr:last-child td { border-bottom: none; }
    .badge {
      display: inline-block;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 0.72rem;
      font-weight: 600;
      border: 1px solid var(--border);
      background: var(--panel-alt);
      color: var(--text);
      margin-right: 4px;
    }
    .badge-free { color: var(--green); border-color: rgba(52, 211, 153, 0.4); }
    .badge-cache { color: var(--accent); border-color: rgba(56, 189, 248, 0.4); }
    .badge-pii { color: var(--amber); border-color: rgba(251, 191, 36, 0.4); }
    .badge-err { color: var(--red); border-color: rgba(248, 113, 113, 0.4); }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 0.82rem; }
    .empty { padding: 24px; text-align: center; color: var(--muted); }
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div class="brand">
        <div class="dot" id="statusDot"></div>
        <div>
          <h1>OpenRouter Token Factory</h1>
          <div class="sub">Local Proxy Usage &amp; Quota Dashboard &bull; <span class="mono">http://127.0.0.1:8787</span></div>
        </div>
      </div>
      <div class="controls">
        <span class="pill">Mode: <strong id="modeVal">-</strong></span>
        <span class="pill">Updated: <strong id="updatedVal">-</strong></span>
        <button id="toggleBtn" onclick="toggleAuto()">Pause</button>
        <button onclick="refreshStats()">Refresh Now</button>
      </div>
    </header>

    <div class="quota-panel">
      <div class="quota-row">
        <div>
          <strong>Daily <code>:free</code> Requests Remaining</strong>
          <span class="sub" id="resetCountdown"></span>
        </div>
        <div class="mono" id="quotaLabel">- / -</div>
      </div>
      <div class="bar-bg"><div class="bar-fill" id="quotaBar"></div></div>
      <div class="card-foot" id="quotaNote">Loading quota...</div>
    </div>

    <div class="cards">
      <div class="card">
        <div class="card-label">Account Balance</div>
        <div class="card-value accent" id="balanceVal">-</div>
        <div class="card-foot" id="accountTypeVal">-</div>
      </div>
      <div class="card">
        <div class="card-label">Total Requests</div>
        <div class="card-value" id="reqVal">0</div>
        <div class="card-foot" id="latencyVal">Avg latency: -</div>
      </div>
      <div class="card">
        <div class="card-label">Cache &amp; Compaction</div>
        <div class="card-value purple" id="cacheRateVal">0%</div>
        <div class="card-foot" id="tokensSavedVal">0 tokens saved</div>
      </div>
      <div class="card">
        <div class="card-label">Saved vs Flagship</div>
        <div class="card-value green" id="savedUsdVal">$0.0000</div>
        <div class="card-foot" id="actualSpendVal">Actual spend: $0.0000</div>
      </div>
    </div>

    <div class="section">
      <div class="section-head">
        <span>Recent Requests</span>
        <span class="sub" id="breakerPill">Circuit Breakers: Checking...</span>
      </div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Time (UTC)</th>
              <th>Client</th>
              <th>Mode / Tier</th>
              <th>Model Selected</th>
              <th>Badges</th>
              <th>Tokens (In / Out)</th>
              <th>Latency</th>
              <th>Cost</th>
            </tr>
          </thead>
          <tbody id="recentBody">
            <tr><td colspan="8" class="empty">Loading requests...</td></tr>
          </tbody>
        </table>
      </div>
    </div>
  </div>

  <script>
    let autoRefresh = true;
    let timer = null;

    function formatUtcReset() {
      const now = new Date();
      const nextReset = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate() + 1, 0, 0, 0));
      const diffSec = Math.max(0, Math.floor((nextReset - now) / 1000));
      const h = Math.floor(diffSec / 3600);
      const m = Math.floor((diffSec % 3600) / 60);
      return ` • Resets at 00:00 UTC (in ${h}h ${m}m)`;
    }

    function escapeHtml(str) {
      return String(str ?? "").replace(/[&<>"']/g, c => ({
        "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
      }[c]));
    }

    async function refreshStats() {
      try {
        const res = await fetch("/v1/ortf/stats", { cache: "no-store" });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();

        document.getElementById("statusDot").style.background = "var(--green)";
        document.getElementById("modeVal").textContent = data.default_mode || "auto";
        document.getElementById("updatedVal").textContent = new Date().toLocaleTimeString();

        const q = data.quota || {};
        const rem = Number(q.free_daily_remaining ?? 0);
        const lim = Math.max(1, Number(q.free_daily_limit ?? 50));
        const pct = Math.max(0, Math.min(100, (rem / lim) * 100));
        document.getElementById("quotaLabel").textContent = `${rem} / ${lim} remaining`;
        document.getElementById("quotaBar").style.width = `${pct}%`;
        document.getElementById("resetCountdown").textContent = formatUtcReset();
        document.getElementById("quotaNote").textContent =
          lim <= 50
            ? "Free-tier account cap: 50 :free requests/day & 20 RPM (paced locally at 18 RPM). Adding $10+ credits on OpenRouter raises this to 1,000/day."
            : "Upgraded account cap: 1,000 :free requests/day & 20 RPM (paced locally at 18 RPM).";

        const bal = q.credit_remaining;
        document.getElementById("balanceVal").textContent =
          bal === null || bal === undefined ? "Unlimited" : `$${Number(bal).toFixed(4)}`;
        document.getElementById("accountTypeVal").textContent =
          q.is_free_tier_account ? "Free-tier account (auto-routes to :free)" : "Funded OpenRouter account";

        document.getElementById("reqVal").textContent = String(data.total_requests ?? 0);
        document.getElementById("latencyVal").textContent = `Avg latency: ${Math.round(data.avg_latency_ms || 0)} ms`;

        const hitRate = ((Number(data.cache_hit_rate || 0)) * 100).toFixed(1);
        document.getElementById("cacheRateVal").textContent = `${hitRate}%`;
        document.getElementById("tokensSavedVal").textContent =
          `${Number(data.total_tokens_saved || 0).toLocaleString()} tokens saved (${data.cache_hits || 0} cache hits)`;

        document.getElementById("savedUsdVal").textContent = `$${Number(data.total_saved_usd || 0).toFixed(4)}`;
        document.getElementById("actualSpendVal").textContent =
          `Actual spend: $${Number(data.total_actual_cost_usd || 0).toFixed(5)}`;

        const qRoutes = data.quarantined_routes || [];
        const bEl = document.getElementById("breakerPill");
        if (qRoutes.length > 0) {
          bEl.innerHTML = `<span class="badge badge-err">${qRoutes.length} route(s) quarantined</span>`;
        } else {
          bEl.innerHTML = `<span class="badge badge-free">All routes healthy</span>`;
        }

        const tbody = document.getElementById("recentBody");
        const rows = data.recent_requests || [];
        if (rows.length === 0) {
          tbody.innerHTML = '<tr><td colspan="8" class="empty">No requests recorded yet. Send a chat message from VS Code to see live activity.</td></tr>';
        } else {
          tbody.innerHTML = rows.map(r => {
            const badges = [];
            const cost = Number(r.actual_cost_usd || 0);
            if (cost === 0 && Number(r.status_code) === 200) badges.push('<span class="badge badge-free">FREE</span>');
            if (r.cache_hit) badges.push('<span class="badge badge-cache">CACHE</span>');
            if (r.pii_triggered) badges.push('<span class="badge badge-pii">PII</span>');
            if (Number(r.status_code) >= 400) badges.push(`<span class="badge badge-err">${escapeHtml(r.status_code)}</span>`);
            return `<tr>
              <td class="mono">${escapeHtml(r.timestamp)}</td>
              <td>${escapeHtml(r.client_name)}</td>
              <td><span class="badge">${escapeHtml(r.mode)}</span><span class="badge">${escapeHtml(r.tier)}</span></td>
              <td class="mono">${escapeHtml(r.selected_model)}</td>
              <td>${badges.join("") || "-"}</td>
              <td class="mono">${Number(r.prompt_tokens || 0).toLocaleString()} / ${Number(r.completion_tokens || 0).toLocaleString()}</td>
              <td class="mono">${Number(r.latency_ms || 0)} ms</td>
              <td class="mono">$${cost.toFixed(5)}</td>
            </tr>`;
          }).join("");
        }
      } catch (err) {
        document.getElementById("statusDot").style.background = "var(--red)";
        document.getElementById("quotaNote").textContent = `Cannot reach proxy stats endpoint: ${err.message}`;
      }
    }

    function toggleAuto() {
      autoRefresh = !autoRefresh;
      document.getElementById("toggleBtn").textContent = autoRefresh ? "Pause" : "Resume";
      if (autoRefresh) refreshStats();
    }

    refreshStats();
    timer = setInterval(() => { if (autoRefresh) refreshStats(); }, 2000);
  </script>
</body>
</html>
"""
