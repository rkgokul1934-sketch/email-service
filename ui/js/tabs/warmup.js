import { apiFetch, state, toast, esc, statusBadge } from "../api.js";
import { renderKvGrid } from "../renderers.js";

export async function renderWarmup(container) {
  container.innerHTML = `
    <div class="page-header">
      <div>
        <h1>Autonomous P2P Warmup</h1>
        <p>Start, pause, resume, configure, and test Peer-to-Peer synthetic warmup &amp; IMAP spam rescue.</p>
      </div>
      <div class="actions-row">
        <select id="wu-sender-sel" style="width:260px"><option value="">Select a sender…</option></select>
        <button id="wu-load-btn" class="btn btn-primary btn-sm">Load Warmup Data</button>
      </div>
    </div>

    <div class="grid-2">
      <div class="card">
        <div class="card-header">
          <h3 class="card-title">Warmup Controls &amp; Settings</h3>
          <span class="badge badge-blue">/api/senders/{id}/warmup/*</span>
        </div>
        <div class="form-grid" style="margin-bottom:12px">
          <div class="form-group">
            <label>Strategy</label>
            <select id="wu-strategy">
              <option value="conservative">conservative (28 days)</option>
              <option value="moderate">moderate (14 days)</option>
              <option value="aggressive">aggressive (7 days)</option>
            </select>
          </div>
          <div class="form-group">
            <label>Target Daily Limit</label>
            <input id="wu-target" type="number" value="50" min="10" />
          </div>
          <div class="form-group">
            <label>Reply Rate (%)</label>
            <input id="wu-reply" type="number" value="40" min="10" max="100" />
          </div>
          <div class="form-group">
            <label>Mode</label>
            <input id="wu-mode" type="text" value="peer_pool" />
          </div>
        </div>
        <label class="checkbox-row" style="margin-bottom:12px">
          <input id="wu-pool-en" type="checkbox" checked /> Enable P2P Warmup Pool
        </label>
        <div class="actions-row">
          <button id="wu-start" class="btn btn-success btn-sm">▶ Start</button>
          <button id="wu-pause" class="btn btn-warning btn-sm">⏸ Pause</button>
          <button id="wu-resume" class="btn btn-primary btn-sm">⏯ Resume</button>
          <button id="wu-save-cfg" class="btn btn-sm">Save Settings</button>
        </div>
        <hr style="border:none;border-top:1px solid var(--border);margin:14px 0" />
        <div class="actions-row">
          <button id="wu-test-dispatch" class="btn btn-xs">Test Dispatch P2P</button>
          <button id="wu-test-imap" class="btn btn-xs">Test IMAP Rescue</button>
          <button id="wu-test-advance" class="btn btn-xs">Test Advance Day</button>
        </div>
        <div id="wu-test-out" style="margin-top:10px"></div>
      </div>

      <div class="card">
        <div class="card-header">
          <h3 class="card-title">Live Warmup Stats</h3>
          <span class="badge badge-blue">GET /warmup/stats</span>
        </div>
        <div id="wu-stats" class="empty-state">Select a sender to inspect stats.</div>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        <h3 class="card-title">Daily Progression Logs (warm_up_logs)</h3>
        <span class="badge badge-blue">GET /warmup/logs</span>
      </div>
      <div id="wu-logs" class="empty-state">No logs loaded.</div>
    </div>
  `;

  async function populateSenders() {
    if (!state.token) return;
    try {
      const data = await apiFetch("/api/senders/");
      const sel = document.getElementById("wu-sender-sel");
      const list = data.senders || [];
      sel.innerHTML = `<option value="">Select a sender…</option>` + list.map((s) => `<option value="${s.id}">${esc(s.email)} (${esc(s.warm_up_status)})</option>`).join("");
      if (list.length) {
        sel.value = list[0].id;
        await loadWarmup();
      }
    } catch (e) {
      toast(e.message, "error");
    }
  }

  function sid() {
    const v = document.getElementById("wu-sender-sel").value;
    if (!v) toast("Select a sender first", "warning");
    return v;
  }

  async function loadWarmup() {
    const id = sid();
    if (!id) return;
    try {
      const [stats, logs] = await Promise.all([
        apiFetch(`/api/senders/${id}/warmup/stats`),
        apiFetch(`/api/senders/${id}/warmup/logs`),
      ]);
      document.getElementById("wu-strategy").value = stats.warmup_strategy || "conservative";
      document.getElementById("wu-target").value = stats.warmup_target_limit || 50;
      document.getElementById("wu-reply").value = stats.warmup_reply_rate || 40;
      document.getElementById("wu-mode").value = stats.warmup_mode || "peer_pool";
      document.getElementById("wu-pool-en").checked = Boolean(stats.is_warmup_pool_enabled);

      const schedEntries = Object.entries(stats.schedule || {});
      const schedHtml = schedEntries.length
        ? `<div style="margin-top:8px">
            <div class="kv-label" style="margin-bottom:6px">Daily Volume Ramp Schedule</div>
            <div class="chip-list">
              ${schedEntries
                .map(
                  ([day, limit]) => `<span class="badge ${Number(day) === Number(stats.warm_up_day) ? "badge-green" : ""}">Day ${esc(day)}: ${esc(limit)}/day</span>`
                )
                .join("")}
            </div>
          </div>`
        : `<div class="stat-sub">No custom ramp schedule loaded.</div>`;

      document.getElementById("wu-stats").innerHTML = `
        <div class="grid-3" style="margin-bottom:10px">
          <div class="stat-card"><div class="stat-label">Status</div><div class="stat-value">${statusBadge(stats.warm_up_status)}</div><div class="stat-sub">Day ${stats.warm_up_day}/${stats.total_days}</div></div>
          <div class="stat-card"><div class="stat-label">Sent Today / Limit</div><div class="stat-value">${stats.warmup_sent_today} / ${stats.daily_limit}</div><div class="stat-sub">Total Sent: ${stats.total_warmup_sent}</div></div>
          <div class="stat-card"><div class="stat-label">Health / Rescued</div><div class="stat-value">${stats.health_score}% / ${stats.spam_rescued_count}</div><div class="stat-sub">Replies: ${stats.total_replies}${stats.inbox_placement_rate != null ? ` • Inbox: ${stats.inbox_placement_rate}%` : ""}</div></div>
        </div>
        ${schedHtml}
      `;

      const rows = logs.logs || [];
      document.getElementById("wu-logs").innerHTML = rows.length
        ? `<div class="table-wrap"><table>
            <thead><tr><th>Date</th><th>Day</th><th>Sent / Allowed</th><th>Opens</th><th>Bounces</th><th>Spam Rescued</th><th>Replies</th><th>Health</th><th>Decision</th></tr></thead>
            <tbody>${rows
              .map(
                (l) => `<tr>
                  <td>${esc(l.date || "—")}</td>
                  <td>${l.day_number}</td>
                  <td>${l.emails_sent} / ${l.emails_allowed}</td>
                  <td>${l.opens}</td>
                  <td>${l.bounces}</td>
                  <td>${l.spam_rescued_count}</td>
                  <td>${l.replies_sent}</td>
                  <td>${l.health_score}</td>
                  <td>${statusBadge(l.decision)}</td>
                </tr>`
              )
              .join("")}</tbody></table></div>`
        : `<div class="empty-state">No progression logs recorded yet.</div>`;
    } catch (e) {
      toast(e.message, "error");
    }
  }

  document.getElementById("wu-load-btn").onclick = loadWarmup;
  document.getElementById("wu-sender-sel").onchange = loadWarmup;

  document.getElementById("wu-start").onclick = async () => {
    const id = sid(); if (!id) return;
    try {
      const res = await apiFetch(`/api/senders/${id}/warmup/start`, {
        method: "POST",
        body: {
          strategy: document.getElementById("wu-strategy").value,
          target_limit: Number(document.getElementById("wu-target").value),
          reply_rate: Number(document.getElementById("wu-reply").value),
          mode: document.getElementById("wu-mode").value,
        },
      });
      toast(res.message || "Warmup started", "success");
      loadWarmup();
    } catch (e) { toast(e.message, "error"); }
  };

  document.getElementById("wu-pause").onclick = async () => {
    const id = sid(); if (!id) return;
    try {
      const res = await apiFetch(`/api/senders/${id}/warmup/pause`, { method: "POST" });
      toast(res.message || "Warmup paused", "success");
      loadWarmup();
    } catch (e) { toast(e.message, "error"); }
  };

  document.getElementById("wu-resume").onclick = async () => {
    const id = sid(); if (!id) return;
    try {
      await apiFetch(`/api/senders/${id}/warmup/resume`, { method: "POST" });
      toast("Warmup resumed", "success");
      loadWarmup();
    } catch (e) { toast(e.message, "error"); }
  };

  document.getElementById("wu-save-cfg").onclick = async () => {
    const id = sid(); if (!id) return;
    try {
      await apiFetch(`/api/senders/${id}/warmup/settings`, {
        method: "PATCH",
        body: {
          strategy: document.getElementById("wu-strategy").value,
          target_limit: Number(document.getElementById("wu-target").value),
          reply_rate: Number(document.getElementById("wu-reply").value),
          mode: document.getElementById("wu-mode").value,
          is_warmup_pool_enabled: document.getElementById("wu-pool-en").checked,
        },
      });
      toast("Warmup settings saved", "success");
      loadWarmup();
    } catch (e) { toast(e.message, "error"); }
  };

  for (const [btnId, endpoint] of [
    ["wu-test-dispatch", "dispatch-test"],
    ["wu-test-imap", "imap-scan-test"],
    ["wu-test-advance", "advance-test"],
  ]) {
    document.getElementById(btnId).onclick = async () => {
      const id = sid(); if (!id) return;
      try {
        const res = await apiFetch(`/api/senders/${id}/warmup/${endpoint}`, { method: "POST" });
        const outEl = document.getElementById("wu-test-out");
        if (endpoint === "dispatch-test") {
          outEl.innerHTML = `<div class="result-panel"><div class="result-header"><strong>P2P Warmup Dispatch</strong>${statusBadge(res.status)}</div>${renderKvGrid([["From", res.from], ["To Peer", res.to]])}</div>`;
        } else if (endpoint === "imap-scan-test") {
          outEl.innerHTML = `<div class="result-panel"><div class="result-header"><strong>IMAP Spam Rescue Scan</strong>${statusBadge(res.status)}</div>${renderKvGrid([["Sender", res.sender], ["Opened", res.opened_count ?? 0], ["Spam Rescued", res.rescued_count ?? 0], ["Auto-Replies", res.replied_count ?? 0]])}</div>`;
        } else {
          const evalRes = res.result || {};
          outEl.innerHTML = `<div class="result-panel"><div class="result-header"><strong>Day Advancement Evaluation</strong>${statusBadge(evalRes.decision || res.status)}</div>${renderKvGrid([["Day", evalRes.day_number ?? "—"], ["New Daily Limit", evalRes.new_daily_limit ?? "—"], ["Health Score", evalRes.health_score !== undefined ? `${evalRes.health_score}%` : "—"], ["Status", evalRes.status || res.status]])}</div>`;
        }
        toast(`${endpoint} completed`, "success");
        loadWarmup();
      } catch (e) { toast(e.message, "error"); }
    };
  }

  await populateSenders();
}
