import { apiFetch, state, qs, toast, esc, statusBadge, todayIso } from "../api.js";

export async function renderOverview(container) {
  const localTz = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  const today = todayIso();
  const weekAgo = new Date(Date.now() - 6 * 86400000).toISOString().slice(0, 10);

  container.innerHTML = `
    <div class="page-header">
      <div>
        <h1>Overview &amp; Analytics</h1>
        <p>Live service health, email metrics, queue status, and timezone-aware daily reporting.</p>
      </div>
      <div class="actions-row">
        <button id="ov-reload" class="btn btn-primary btn-sm">↻ Reload Stats</button>
      </div>
    </div>

    <div class="grid-4" id="ov-kpis">
      <div class="stat-card"><div class="stat-label">Service Health</div><div class="stat-value">…</div></div>
      <div class="stat-card"><div class="stat-label">Emails (Draft / Approved / Sent)</div><div class="stat-value">…</div></div>
      <div class="stat-card"><div class="stat-label">Open / Click / Bounce</div><div class="stat-value">…</div></div>
      <div class="stat-card"><div class="stat-label">Queues (Gen / Send)</div><div class="stat-value">…</div></div>
    </div>

    <div class="card">
      <div class="card-header">
        <h3 class="card-title">Deliverability &amp; Anti-Spam Readiness</h3>
        <span class="badge badge-blue">Senders • DNSBL • Suppressions</span>
      </div>
      <div id="ov-deliverability" class="empty-state">Authenticate to inspect deliverability readiness.</div>
    </div>

    <div class="grid-2">
      <div class="card">
        <div class="card-header">
          <h3 class="card-title">Day Stats (Timezone-Aware)</h3>
          <span class="badge badge-blue">GET /api/emails/day-stats</span>
        </div>
        <div class="form-grid" style="margin-bottom:10px">
          <div class="form-group">
            <label>Date</label>
            <input id="ov-day-date" type="date" value="${today}" />
          </div>
          <div class="form-group">
            <label>Timezone</label>
            <input id="ov-day-tz" type="text" value="${esc(localTz)}" />
          </div>
        </div>
        <div class="actions-row" style="margin-bottom:12px">
          <button id="ov-day-btn" class="btn btn-primary btn-sm">Load Day Stats &amp; Emails</button>
        </div>
        <div id="ov-day-result" class="empty-state">Click to load day stats.</div>
      </div>

      <div class="card">
        <div class="card-header">
          <h3 class="card-title">Date Range Stats</h3>
          <span class="badge badge-blue">GET /api/emails/range-stats</span>
        </div>
        <div class="form-grid" style="margin-bottom:10px">
          <div class="form-group">
            <label>Start Date</label>
            <input id="ov-range-start" type="date" value="${weekAgo}" />
          </div>
          <div class="form-group">
            <label>End Date</label>
            <input id="ov-range-end" type="date" value="${today}" />
          </div>
        </div>
        <div class="actions-row" style="margin-bottom:12px">
          <button id="ov-range-btn" class="btn btn-primary btn-sm">Load Range</button>
        </div>
        <div id="ov-range-result" class="empty-state">Click to load range breakdown.</div>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        <h3 class="card-title">Day Emails Detail</h3>
        <span class="badge badge-blue">GET /api/emails/day-emails</span>
      </div>
      <div id="ov-day-emails" class="empty-state">Load Day Stats to inspect matching emails.</div>
    </div>
  `;

  async function loadKpis() {
    const kpiBox = document.getElementById("ov-kpis");
    const pid = state.projectId;

    const results = await Promise.allSettled([
      apiFetch("/health", { auth: false }),
      state.token
        ? apiFetch(pid ? `/api/emails/project/${pid}/stats` : "/api/emails/stats")
        : Promise.reject(new Error("No JWT")),
      state.token ? apiFetch("/api/queue/stats") : Promise.reject(new Error("No JWT")),
      state.token
        ? apiFetch(`/api/send-queue/stats${qs({ project_id: pid })}`)
        : Promise.reject(new Error("No JWT")),
      state.token ? apiFetch("/api/approve-queue/stats") : Promise.reject(new Error("No JWT")),
    ]);

    const health = results[0].status === "fulfilled" ? results[0].value : null;
    const emailRes = results[1].status === "fulfilled" ? results[1].value?.stats || {} : null;
    const genQ = results[2].status === "fulfilled" ? results[2].value : null;
    const sendQ = results[3].status === "fulfilled" ? results[3].value : null;
    const appQ = results[4].status === "fulfilled" ? results[4].value : null;

    kpiBox.innerHTML = `
      <div class="stat-card">
        <div class="stat-label">Service Health</div>
        <div class="stat-value">${health ? statusBadge(health.status) : statusBadge("offline")}</div>
        <div class="stat-sub">Worker: ${health?.worker_running ? "Running" : "Stopped"} • Scanner: ${
      health?.scanner_last_seen ? new Date(health.scanner_last_seen).toLocaleTimeString() : "N/A"
    }</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">Emails (Total / Approved / Sent)</div>
        <div class="stat-value">${emailRes ? `${emailRes.total_emails ?? 0} / ${emailRes.total_approved ?? 0} / ${emailRes.total_sent ?? 0}` : "Need JWT"}</div>
        <div class="stat-sub">Rejected: ${appQ?.total_rejected ?? "—"} • Scope: ${pid ? pid.slice(0, 8) + "…" : "All projects"}</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">Engagement (Opens / Clicks / Bounces)</div>
        <div class="stat-value">${emailRes ? `${emailRes.total_opens ?? 0} / ${emailRes.total_clicks ?? 0} / ${emailRes.total_bounces ?? 0}` : "—"}</div>
        <div class="stat-sub">${emailRes ? `Open ${emailRes.open_rate ?? 0}% • Click ${emailRes.click_rate ?? 0}% • Bounce ${emailRes.bounce_rate ?? 0}%` : "Authenticate to load"}</div>
      </div>
      <div class="stat-card">
        <div class="stat-label">Queues (Gen / Send)</div>
        <div class="stat-value">${genQ && sendQ ? `${genQ.queue_size ?? 0} / ${sendQ.queue_size ?? 0}` : "—"}</div>
        <div class="stat-sub">Gen Done: ${genQ?.total_completed ?? "—"} • Sent: ${sendQ?.total_sent ?? "—"} • Failed: ${sendQ?.total_failed ?? "—"}</div>
      </div>
    `;

    const delivBox = document.getElementById("ov-deliverability");
    if (!state.token) {
      delivBox.innerHTML = `<div class="empty-state">Paste a JWT Bearer token in the top bar to load deliverability readiness.</div>`;
      return;
    }
    const [sndRes, hlthRes, supRes] = await Promise.allSettled([
      apiFetch(`/api/senders/${qs({ project_id: pid })}`),
      apiFetch("/api/policy/health"),
      apiFetch(`/api/policy/suppressions${qs({ project_id: pid })}`),
    ]);
    const senders = sndRes.status === "fulfilled" ? sndRes.value?.senders || [] : [];
    const snaps = hlthRes.status === "fulfilled" ? hlthRes.value?.snapshots || [] : [];
    const sups = supRes.status === "fulfilled" ? supRes.value?.suppressions || [] : [];

    const verifiedSenders = senders.filter((s) => s.is_verified && s.is_active).length;
    const blacklistedCount = snaps.filter((h) => h.blacklist_status === "blacklisted").length;
    delivBox.innerHTML = `
      <div class="grid-4">
        <div class="stat-card"><div class="stat-label">Verified Active Senders</div><div class="stat-value">${verifiedSenders} / ${senders.length}</div></div>
        <div class="stat-card"><div class="stat-label">Domain Health Snapshots</div><div class="stat-value">${snaps.length}</div><div class="stat-sub">Blacklisted: ${blacklistedCount}</div></div>
        <div class="stat-card"><div class="stat-label">Suppressed Recipients</div><div class="stat-value">${sups.length}</div><div class="stat-sub">Bounces, unsubscribes &amp; manual</div></div>
        <div class="stat-card"><div class="stat-label">Auto-Approved / Rejected</div><div class="stat-value">${appQ ? `${appQ.total_approved ?? 0} / ${appQ.total_rejected ?? 0}` : "—"}</div></div>
      </div>
    `;
  }

  async function loadDay() {
    const d = document.getElementById("ov-day-date").value;
    const tz = document.getElementById("ov-day-tz").value.trim() || "UTC";
    const dayBox = document.getElementById("ov-day-result");
    const listBox = document.getElementById("ov-day-emails");
    try {
      const [stats, emails] = await Promise.all([
        apiFetch(`/api/emails/day-stats${qs({ date: d, project_id: state.projectId, timezone: tz })}`),
        apiFetch(`/api/emails/day-emails${qs({ date: d, project_id: state.projectId, timezone: tz, page: 1, page_size: 25 })}`),
      ]);
      dayBox.innerHTML = `
        <div class="grid-4">
          <div class="stat-card"><div class="stat-label">Sent</div><div class="stat-value">${stats.sent ?? 0}</div></div>
          <div class="stat-card"><div class="stat-label">Approved</div><div class="stat-value">${stats.approved ?? 0}</div></div>
          <div class="stat-card"><div class="stat-label">Drafted</div><div class="stat-value">${stats.drafted ?? 0}</div></div>
          <div class="stat-card"><div class="stat-label">Rejected</div><div class="stat-value">${stats.rejected ?? 0}</div></div>
        </div>
      `;
      const rows = emails.emails || [];
      if (!rows.length) {
        listBox.innerHTML = `<div class="empty-state">No emails recorded on ${esc(d)} (${esc(tz)}).</div>`;
        return;
      }
      listBox.innerHTML = `
        <div class="table-wrap">
          <table>
            <thead><tr><th>Lead</th><th>Email</th><th>Subject</th><th>Type</th><th>Status</th><th>Send Status</th></tr></thead>
            <tbody>
              ${rows
                .map(
                  (e) => `<tr>
                    <td>${esc(e.record_name || e.recipient_name || "Lead")}</td>
                    <td>${esc(e.recipient_email || "—")}</td>
                    <td>${esc(e.subject)}</td>
                    <td><span class="badge">${esc(e.email_type)}</span></td>
                    <td>${statusBadge(e.status)}</td>
                    <td>${e.send_status ? statusBadge(e.send_status) : "—"}</td>
                  </tr>`
                )
                .join("")}
            </tbody>
          </table>
        </div>
      `;
    } catch (err) {
      dayBox.innerHTML = `<div class="empty-state">${esc(err.message)}</div>`;
      toast(err.message, "error");
    }
  }

  async function loadRange() {
    const start_date = document.getElementById("ov-range-start").value;
    const end_date = document.getElementById("ov-range-end").value;
    const tz = document.getElementById("ov-day-tz").value.trim() || "UTC";
    const box = document.getElementById("ov-range-result");
    try {
      const data = await apiFetch(
        `/api/emails/range-stats${qs({ start_date, end_date, project_id: state.projectId, timezone: tz })}`
      );
      const days = Object.values(data || {});
      if (!days.length) {
        box.innerHTML = `<div class="empty-state">No data in range.</div>`;
        return;
      }
      box.innerHTML = `
        <div class="table-wrap">
          <table>
            <thead><tr><th>Date</th><th>Drafted</th><th>Approved</th><th>Sent</th><th>Rejected</th></tr></thead>
            <tbody>
              ${days
                .map(
                  (r) => `<tr>
                    <td>${esc(r.date)}</td>
                    <td>${r.drafted}</td>
                    <td>${r.approved}</td>
                    <td>${r.sent}</td>
                    <td>${r.rejected}</td>
                  </tr>`
                )
                .join("")}
            </tbody>
          </table>
        </div>
      `;
    } catch (err) {
      box.innerHTML = `<div class="empty-state">${esc(err.message)}</div>`;
      toast(err.message, "error");
    }
  }

  document.getElementById("ov-reload").onclick = loadKpis;
  document.getElementById("ov-day-btn").onclick = loadDay;
  document.getElementById("ov-range-btn").onclick = loadRange;
  await loadKpis();
}
