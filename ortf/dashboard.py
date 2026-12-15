"""Self-contained, offline-capable HTML Chat UI & Usage Dashboard for OpenRouter Token Factory."""

from __future__ import annotations

DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>OpenRouter Token Factory — Chat &amp; Usage Dashboard</title>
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
      padding: 20px 20px 40px;
    }
    header {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 18px;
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
      font-size: 1.3rem;
      font-weight: 700;
      letter-spacing: -0.01em;
    }
    .sub {
      color: var(--muted);
      font-size: 0.84rem;
    }
    .controls {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }
    .tabs {
      display: flex;
      gap: 6px;
      background: var(--panel);
      border: 1px solid var(--border);
      padding: 4px;
      border-radius: 10px;
    }
    .tab-btn {
      background: transparent;
      border: none;
      color: var(--muted);
      padding: 7px 14px;
      border-radius: 7px;
      cursor: pointer;
      font-weight: 600;
      font-size: 0.86rem;
    }
    .tab-btn.active {
      background: var(--panel-alt);
      color: var(--accent);
      border: 1px solid var(--border);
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
    button:disabled { opacity: 0.5; cursor: not-allowed; }
    .btn-primary {
      background: #0ea5e9;
      border-color: #0284c7;
      color: #04121f;
    }
    .btn-primary:hover { background: #38bdf8; color: #04121f; }
    .view { display: none; }
    .view.active { display: block; }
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
      font-size: 1.65rem;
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
      gap: 10px;
      flex-wrap: wrap;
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

    /* Chat UI styles */
    .chat-shell {
      display: flex;
      flex-direction: column;
      height: calc(100vh - 150px);
      min-height: 520px;
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 12px;
      overflow: hidden;
    }
    .chat-toolbar {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 10px;
      padding: 12px 16px;
      background: var(--panel-alt);
      border-bottom: 1px solid var(--border);
    }
    .field-group {
      display: flex;
      align-items: center;
      gap: 6px;
      font-size: 0.82rem;
      color: var(--muted);
    }
    select, input[type="password"], input[type="text"], textarea {
      background: var(--bg);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 7px 10px;
      font-size: 0.85rem;
      font-family: inherit;
    }
    select:focus, input:focus, textarea:focus {
      outline: none;
      border-color: var(--accent);
    }
    .token-input { width: 250px; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; }
    .chat-messages {
      flex: 1;
      overflow-y: auto;
      padding: 18px;
      display: flex;
      flex-direction: column;
      gap: 14px;
    }
    .msg {
      max-width: 85%;
      padding: 12px 15px;
      border-radius: 12px;
      border: 1px solid var(--border);
      white-space: pre-wrap;
      word-break: break-word;
    }
    .msg-user {
      align-self: flex-end;
      background: #172a46;
      border-color: #284b7a;
    }
    .msg-assistant {
      align-self: flex-start;
      background: var(--panel-alt);
    }
    .msg-error {
      align-self: flex-start;
      background: rgba(248, 113, 113, 0.12);
      border-color: rgba(248, 113, 113, 0.5);
      color: #fecaca;
    }
    .msg-meta {
      margin-top: 8px;
      padding-top: 6px;
      border-top: 1px solid rgba(37, 51, 82, 0.6);
      font-size: 0.74rem;
      color: var(--muted);
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
    }
    .msg pre {
      background: #090d16;
      border: 1px solid var(--border);
      padding: 10px 12px;
      border-radius: 8px;
      overflow-x: auto;
      margin: 8px 0;
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 0.82rem;
    }
    .chat-compose {
      padding: 12px 16px;
      border-top: 1px solid var(--border);
      background: var(--panel-alt);
      display: flex;
      gap: 10px;
      align-items: flex-end;
    }
    .chat-compose textarea {
      flex: 1;
      resize: vertical;
      min-height: 46px;
      max-height: 180px;
    }
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <div class="brand">
        <div class="dot" id="statusDot"></div>
        <div>
          <h1>OpenRouter Token Factory</h1>
          <div class="sub">Local Proxy, Chat Playground &amp; Quota Monitor &bull; <span class="mono">http://127.0.0.1:8787</span></div>
        </div>
      </div>
      <div class="controls">
        <div class="tabs">
          <button class="tab-btn active" id="tabUsageBtn" onclick="switchTab('usage')">Usage &amp; Quota</button>
          <button class="tab-btn" id="tabChatBtn" onclick="switchTab('chat')">Chat</button>
        </div>
        <span class="pill">:free Left: <strong id="headerQuotaPill">-/-</strong></span>
        <span class="pill">Mode: <strong id="modeVal">-</strong></span>
      </div>
    </header>

    <!-- USAGE VIEW -->
    <div id="usageView" class="view active">
      <div class="quota-panel">
        <div class="quota-row">
          <div>
            <strong>Daily <code>:free</code> Requests Remaining</strong>
            <span class="sub" id="resetCountdown"></span>
          </div>
          <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
            <span class="mono" id="quotaLabel">- / -</span>
            <button id="toggleBtn" onclick="toggleAuto()">Pause</button>
            <button onclick="refreshStats()">Refresh Now</button>
          </div>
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

    <!-- CHAT VIEW -->
    <div id="chatView" class="view">
      <div class="chat-shell">
        <div class="chat-toolbar">
          <div class="field-group">
            <label for="chatModel"><strong>Model</strong></label>
            <select id="chatModel">
              <option value="ortf/free-only">ortf/free-only ($0.00 Strictly Free)</option>
              <option value="ortf/auto" selected>ortf/auto (Smart Free + Paid)</option>
              <option value="ortf/paid">ortf/paid (:floor Cheapest Paid)</option>
              <option value="ortf/secure-zdr">ortf/secure-zdr (Zero Retention + Redact)</option>
              <option value="ortf/fast">ortf/fast (Low Latency SLA)</option>
            </select>
          </div>
          <div class="field-group">
            <label for="chatToken"><strong>Client Token</strong></label>
            <input id="chatToken" class="token-input" type="password" placeholder="ortf_local_... (from ortf init)" oninput="saveToken(this.value)" />
          </div>
          <button onclick="clearChat()">New Chat</button>
        </div>

        <div class="chat-messages" id="chatMessages">
          <div class="empty" id="chatEmpty">
            Enter your local <code>ortf_local_...</code> client token above (saved only in your browser's localStorage) and start chatting.<br/>
            Tip: Use <strong>ortf/free-only</strong> to stay at <strong>$0.00</strong> even if you add $10 credits for 1,000 RPD.
          </div>
        </div>

        <div class="chat-compose">
          <textarea id="chatInput" rows="2" placeholder="Ask anything... (Enter to send, Shift+Enter for newline)" onkeydown="handleChatKey(event)"></textarea>
          <button class="btn-primary" id="sendBtn" onclick="sendChat()">Send</button>
        </div>
      </div>
    </div>
  </div>

  <script>
    let autoRefresh = true;
    let chatHistory = [];
    let isStreaming = false;

    function switchTab(tab) {
      const isChat = tab === "chat";
      document.getElementById("usageView").classList.toggle("active", !isChat);
      document.getElementById("chatView").classList.toggle("active", isChat);
      document.getElementById("tabUsageBtn").classList.toggle("active", !isChat);
      document.getElementById("tabChatBtn").classList.toggle("active", isChat);
      if (isChat) {
        window.history.replaceState(null, "", "#chat");
      } else {
        window.history.replaceState(null, "", "#usage");
      }
    }

    function saveToken(val) {
      try { localStorage.setItem("ortf_local_token", val.trim()); } catch (_) {}
    }

    function loadSavedToken() {
      try {
        const saved = localStorage.getItem("ortf_local_token") || "";
        document.getElementById("chatToken").value = saved;
      } catch (_) {}
    }

    function clearChat() {
      if (isStreaming) return;
      chatHistory = [];
      document.getElementById("chatMessages").innerHTML =
        '<div class="empty" id="chatEmpty">Conversation cleared. Send a message below.</div>';
    }

    function handleChatKey(e) {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        sendChat();
      }
    }

    function escapeHtml(str) {
      return String(str ?? "").replace(/[&<>"']/g, c => ({
        "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
      }[c]));
    }

    function renderFormattedText(text) {
      const parts = String(text || "").split(/(```[\\s\\S]*?```)/g);
      return parts.map((part, idx) => {
        if (idx % 2 === 1) {
          const inner = part.replace(/^```[^\\n]*\\n?/, "").replace(/```$/, "");
          return `<pre><code>${escapeHtml(inner)}</code></pre>`;
        }
        return escapeHtml(part);
      }).join("");
    }

    async function sendChat() {
      if (isStreaming) return;
      const inputEl = document.getElementById("chatInput");
      const token = (document.getElementById("chatToken").value || "").trim();
      const model = document.getElementById("chatModel").value;
      const text = inputEl.value.trim();
      if (!text) return;

      const box = document.getElementById("chatMessages");
      const empty = document.getElementById("chatEmpty");
      if (empty) empty.remove();

      if (!token) {
        const errDiv = document.createElement("div");
        errDiv.className = "msg msg-error";
        errDiv.textContent = "Please paste your ortf_local_... client token first (run `ortf token create --name web-chat` if needed).";
        box.appendChild(errDiv);
        box.scrollTop = box.scrollHeight;
        return;
      }

      inputEl.value = "";
      chatHistory.push({ role: "user", content: text });

      const userDiv = document.createElement("div");
      userDiv.className = "msg msg-user";
      userDiv.textContent = text;
      box.appendChild(userDiv);

      const assistantDiv = document.createElement("div");
      assistantDiv.className = "msg msg-assistant";
      const contentSpan = document.createElement("div");
      contentSpan.textContent = "...";
      const metaDiv = document.createElement("div");
      metaDiv.className = "msg-meta";
      assistantDiv.appendChild(contentSpan);
      assistantDiv.appendChild(metaDiv);
      box.appendChild(assistantDiv);
      box.scrollTop = box.scrollHeight;

      isStreaming = true;
      document.getElementById("sendBtn").disabled = true;

      let fullReply = "";
      try {
        const res = await fetch("/v1/chat/completions", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "Authorization": `Bearer ${token}`
          },
          body: JSON.stringify({
            model,
            stream: true,
            messages: chatHistory
          })
        });

        if (!res.ok) {
          let errText = `HTTP ${res.status}`;
          try {
            const errJson = await res.json();
            errText = errJson?.error?.message || errText;
          } catch (_) {}
          throw new Error(errText);
        }

        const metaBadges = [
          `<span class="badge">${escapeHtml(res.headers.get("X-ORTF-Mode") || model)}</span>`,
          `<span class="badge">${escapeHtml(res.headers.get("X-ORTF-Tier") || "-")}</span>`,
          `<span class="badge badge-free mono">${escapeHtml(res.headers.get("X-ORTF-Model-Selected") || "-")}</span>`,
          `<span class="badge badge-cache">Cache: ${escapeHtml(res.headers.get("X-ORTF-Cache") || "MISS")}</span>`,
          `<span class="badge badge-pii">PII: ${escapeHtml(res.headers.get("X-ORTF-PII-Action") || "NONE")}</span>`
        ];
        metaDiv.innerHTML = metaBadges.join("");

        const reader = res.body.getReader();
        const decoder = new TextDecoder();
        let buffer = "";

        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          buffer += decoder.decode(value, { stream: true });
          const lines = buffer.split("\\n");
          buffer = lines.pop() || "";

          for (const line of lines) {
            const trimmed = line.trim();
            if (!trimmed.startsWith("data:")) continue;
            const payload = trimmed.slice(5).trim();
            if (!payload || payload === "[DONE]") continue;
            try {
              const obj = JSON.parse(payload);
              const delta = obj?.choices?.[0]?.delta?.content;
              if (delta) {
                fullReply += delta;
                contentSpan.innerHTML = renderFormattedText(fullReply);
                box.scrollTop = box.scrollHeight;
              }
            } catch (_) {}
          }
        }

        if (!fullReply) {
          contentSpan.textContent = "(empty response)";
        }
        chatHistory.push({ role: "assistant", content: fullReply });
        refreshStats();
      } catch (err) {
        assistantDiv.className = "msg msg-error";
        contentSpan.textContent = `Error: ${err.message}`;
        metaDiv.innerHTML = "";
        chatHistory.pop();
      } finally {
        isStreaming = false;
        document.getElementById("sendBtn").disabled = false;
      }
    }

    function formatUtcReset() {
      const now = new Date();
      const nextReset = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate() + 1, 0, 0, 0));
      const diffSec = Math.max(0, Math.floor((nextReset - now) / 1000));
      const h = Math.floor(diffSec / 3600);
      const m = Math.floor((diffSec % 3600) / 60);
      return ` • Resets at 00:00 UTC (in ${h}h ${m}m)`;
    }

    async function refreshStats() {
      try {
        const savedTok = (document.getElementById("chatToken")?.value || "").trim();
        const reqHeaders = savedTok ? { "Authorization": `Bearer ${savedTok}` } : {};
        const res = await fetch("/v1/ortf/stats", { cache: "no-store", headers: reqHeaders });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();

        document.getElementById("statusDot").style.background = "var(--green)";
        document.getElementById("modeVal").textContent = data.default_mode || "auto";

        const q = data.quota || {};
        const rem = Number(q.free_daily_remaining ?? 0);
        const lim = Math.max(1, Number(q.free_daily_limit ?? 50));
        const pct = Math.max(0, Math.min(100, (rem / lim) * 100));
        document.getElementById("headerQuotaPill").textContent = `${rem}/${lim}`;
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
          tbody.innerHTML = '<tr><td colspan="8" class="empty">No requests recorded yet. Send a message from the Chat tab or VS Code to see live activity.</td></tr>';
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

    loadSavedToken();
    if (window.location.pathname === "/chat" || window.location.hash === "#chat") {
      switchTab("chat");
    }
    refreshStats();
    setInterval(() => { if (autoRefresh) refreshStats(); }, 2000);
  </script>
</body>
</html>
"""
