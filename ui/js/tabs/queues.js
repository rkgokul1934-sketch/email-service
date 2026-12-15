import { apiFetch, state, qs, toast, esc, statusBadge, fmtDate, openModal } from "../api.js";

export async function renderQueues(container) {
  container.innerHTML = `
    <div class="page-header">
      <div>
        <h1>Queues, Workers &amp; Send Jobs</h1>
        <p>Start/stop workers, trigger scans, run auto-approve sweeps, pause client sending, and retry failed send jobs.</p>
      </div>
      <div class="actions-row">
        <button id="q-reload" class="btn btn-primary btn-sm">↻ Refresh All</button>
      </div>
    </div>

    <div class="grid-3">
      <!-- Generation Queue -->
      <div class="card">
        <div class="card-header">
          <h3 class="card-title">1. AI Generation Queue</h3>
          <span class="badge badge-blue">/api/queue/*</span>
        </div>
        <div id="gq-stats" class="stat-sub" style="margin-bottom:10px">Loading…</div>
        <div class="actions-row">
          <button id="gq-start" class="btn btn-xs btn-success">Start</button>
          <button id="gq-stop" class="btn btn-xs btn-warning">Stop</button>
          <button id="gq-scan" class="btn btn-xs btn-primary">Scan Leads</button>
          <button id="gq-clear" class="btn btn-xs btn-danger">Clear</button>
          <button id="gq-log" class="btn btn-xs">Logs</button>
        </div>
      </div>

      <!-- Approve Queue -->
      <div class="card">
        <div class="card-header">
          <h3 class="card-title">2. Auto-Approve Queue</h3>
          <span class="badge badge-blue">/api/approve-queue/*</span>
        </div>
        <div id="aq-stats" class="stat-sub" style="margin-bottom:10px">Loading…</div>
        <div class="actions-row">
          <button id="aq-sweep" class="btn btn-xs btn-primary">Sweep Existing Drafts</button>
        </div>
      </div>

      <!-- Send Queue & Client Pause -->
      <div class="card">
        <div class="card-header">
          <h3 class="card-title">3. SMTP Send Queue</h3>
          <span class="badge badge-blue">/api/send-queue/*</span>
        </div>
        <div id="sq-stats" class="stat-sub" style="margin-bottom:10px">Loading…</div>
        <div class="actions-row" style="margin-bottom:8px">
          <button id="sq-start" class="btn btn-xs btn-success">Start</button>
          <button id="sq-stop" class="btn btn-xs btn-warning">Stop</button>
          <button id="sq-scan" class="btn btn-xs btn-primary">Scan Approved</button>
          <button id="sq-log" class="btn btn-xs">Logs</button>
          <button id="sq-circuit" class="btn btn-xs">Circuit Health</button>
        </div>
        <div class="actions-row">
          <button id="sq-pause-client" class="btn btn-xs btn-danger">Pause Client</button>
          <button id="sq-resume-client" class="btn btn-xs btn-success">Resume Client</button>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        <h3 class="card-title">Send Jobs</h3>
        <div class="actions-row">
          <select id="sq-job-status" style="width:130px">
            <option value="">All Statuses</option>
            <option value="queued">queued / retry</option>
            <option value="sending">sending</option>
            <option value="sent">sent</option>
            <option value="failed">failed</option>
            <option value="bounced">bounced</option>
          </select>
          <button id="sq-load-jobs" class="btn btn-primary btn-sm">Load Jobs</button>
          <button id="sq-retry-all" class="btn btn-warning btn-sm">Retry All Failed</button>
        </div>
      </div>
      <div id="sq-jobs-box" class="empty-state">Loading send jobs…</div>
    </div>
  `;

  async function refreshAll() {
    if (!state.token) return;
    try {
      const [gq, aq, sq, cs] = await Promise.all([
        apiFetch("/api/queue/stats"),
        apiFetch("/api/approve-queue/stats"),
        apiFetch(`/api/send-queue/stats${qs({ project_id: state.projectId })}`),
        state.clientId ? apiFetch(`/api/send-queue/client-status/${state.clientId}`) : Promise.resolve(null),
      ]);

      document.getElementById("gq-stats").innerHTML = `
        Worker: ${statusBadge(gq.worker_running ? "active" : "paused")}<br/>
        Queued: <strong>${gq.queue_size}</strong> • Processing: ${gq.processing} • Done: ${gq.total_completed} • Failed: ${gq.total_failed}
      `;
      document.getElementById("aq-stats").innerHTML = `
        Approved: <strong>${aq.total_approved}</strong> • Rejected: <strong>${aq.total_rejected}</strong>
      `;
      document.getElementById("sq-stats").innerHTML = `
        Worker: ${statusBadge(sq.worker_running ? "active" : "paused")} ${cs ? (cs.paused ? statusBadge("paused") : statusBadge("active")) : ""}<br/>
        Queued: <strong>${sq.queue_size}</strong> • Sending: ${sq.sending} • Sent: ${sq.total_sent} • Failed: ${sq.total_failed}
      `;
      await loadJobs();
    } catch (e) { toast(e.message, "error"); }
  }

  async function loadJobs() {
    const status = document.getElementById("sq-job-status").value;
    const box = document.getElementById("sq-jobs-box");
    try {
      const data = await apiFetch(`/api/send-queue/jobs${qs({ status, project_id: state.projectId, limit: 50 })}`);
      const jobs = data.jobs || [];
      if (!jobs.length) {
        box.innerHTML = `<div class="empty-state">No send jobs matching filter.</div>`;
        return;
      }
      box.innerHTML = `
        <div class="table-wrap">
          <table>
            <thead><tr><th>Recipient</th><th>Sender</th><th>Status</th><th>Attempts</th><th>Sent / Scheduled</th><th>Error</th><th></th></tr></thead>
            <tbody>${jobs
              .map(
                (j) => `<tr>
                  <td><strong>${esc(j.recipient_email)}</strong><div class="stat-sub">${esc(j.recipient_name || "")}</div></td>
                  <td>${esc(j.sender_email || "—")}<div class="stat-sub">${esc(j.sender_domain || "")}</div></td>
                  <td>${statusBadge(j.status)}</td>
                  <td>${j.attempt_count} / ${j.max_attempts}</td>
                  <td><span class="stat-sub">${fmtDate(j.actual_sent_at || j.scheduled_at)}</span></td>
                  <td><span class="stat-sub">${esc(j.error_message || "")}</span></td>
                  <td>${j.status === "failed" || j.status === "retry" ? `<button class="btn btn-xs btn-warning" data-retry="${j.id}">Retry</button>` : ""}</td>
                </tr>`
              )
              .join("")}</tbody>
          </table>
        </div>
      `;
      box.querySelectorAll("button[data-retry]").forEach((b) => {
        b.onclick = async () => {
          const r = await apiFetch(`/api/send-queue/retry/${b.dataset.retry}`, { method: "POST" });
          toast(r.message, "success");
          loadJobs();
        };
      });
    } catch (e) {
      box.innerHTML = `<div class="empty-state">${esc(e.message)}</div>`;
    }
  }

  const bindAction = (id, path, method = "POST") => {
    document.getElementById(id).onclick = async () => {
      try {
        const res = await apiFetch(path, { method });
        toast(res.message || res.status || "Done", "success");
        refreshAll();
      } catch (e) { toast(e.message, "error"); }
    };
  };

  bindAction("gq-start", "/api/queue/start");
  bindAction("gq-stop", "/api/queue/stop");
  bindAction("gq-scan", "/api/queue/scan");
  bindAction("gq-clear", "/api/queue/clear");
  bindAction("sq-start", "/api/send-queue/start");
  bindAction("sq-stop", "/api/send-queue/stop");
  bindAction("sq-scan", "/api/send-queue/scan");

  document.getElementById("gq-log").onclick = async () => {
    const res = await apiFetch("/api/queue/log?limit=50");
    const entries = res.entries || [];
    openModal(
      "Generation Queue Log",
      entries.length
        ? `<div class="table-wrap"><table>
            <thead><tr><th>Time</th><th>Record ID</th><th>Outcome</th><th>Detail</th></tr></thead>
            <tbody>${entries
              .map(
                (e) => `<tr>
                  <td><span class="stat-sub">${fmtDate(e.timestamp)}</span></td>
                  <td><span class="stat-sub">${esc(String(e.record_id || "").slice(0, 8))}…</span></td>
                  <td>${e.success === true ? statusBadge("completed") : e.success === false ? statusBadge("failed") : statusBadge("paused")}</td>
                  <td>${esc(e.detail || "—")}</td>
                </tr>`
              )
              .join("")}</tbody></table></div>`
        : `<div class="empty-state">No generation queue log entries yet.</div>`
    );
  };
  document.getElementById("sq-log").onclick = async () => {
    const res = await apiFetch(`/api/send-queue/log${qs({ limit: 50, project_id: state.projectId })}`);
    const entries = res.log || res.entries || [];
    openModal(
      "Send Queue Log",
      entries.length
        ? `<div class="table-wrap"><table>
            <thead><tr><th>Time</th><th>Recipient / Sender</th><th>Outcome</th><th>Detail</th></tr></thead>
            <tbody>${entries
              .map(
                (e) => `<tr>
                  <td><span class="stat-sub">${fmtDate(e.timestamp)}</span></td>
                  <td><strong>${esc(e.recipient_email || e.job_id || "—")}</strong>${e.sender_email ? `<div class="stat-sub">via ${esc(e.sender_email)}</div>` : ""}</td>
                  <td>${e.success ? statusBadge("sent") : statusBadge("failed")}</td>
                  <td>${esc(e.detail || "—")}</td>
                </tr>`
              )
              .join("")}</tbody></table></div>`
        : `<div class="empty-state">No send queue log entries yet.</div>`
    );
  };
  document.getElementById("sq-circuit").onclick = async () => {
    const res = await apiFetch(`/api/send-queue/senders/health${qs({ project_id: state.projectId })}`);
    const senders = res.senders || [];
    openModal(
      "Sender Circuit-Breaker Health",
      senders.length
        ? `<div class="table-wrap"><table>
            <thead><tr><th>Sender</th><th>Circuit Breaker</th><th>SMTP Status</th><th>Health Score</th></tr></thead>
            <tbody>${senders
              .map(
                (s) => `<tr>
                  <td><strong>${esc(s.email)}</strong></td>
                  <td>${statusBadge(s.state)} <span class="stat-sub">${s.state === "closed" ? "Healthy" : s.state === "open" ? "Tripped" : "Recovering"}</span></td>
                  <td>${statusBadge(s.smtp_status)}</td>
                  <td>${s.health_score ?? 100}%</td>
                </tr>`
              )
              .join("")}</tbody></table></div>`
        : `<div class="empty-state">No active senders found.</div>`
    );
  };
  document.getElementById("aq-sweep").onclick = async () => {
    try {
      const res = await apiFetch("/api/approve-queue/sweep", { method: "POST" });
      toast(`Swept ${res.processed}: ${res.approved} approved, ${res.rejected} rejected`, "success");
      refreshAll();
    } catch (e) { toast(e.message, "error"); }
  };
  document.getElementById("sq-pause-client").onclick = async () => {
    if (!state.clientId) return toast("Client ID required in top bar", "warning");
    await apiFetch(`/api/send-queue/pause/${state.clientId}`, { method: "POST" });
    toast("Sending paused for client", "warning");
    refreshAll();
  };
  document.getElementById("sq-resume-client").onclick = async () => {
    if (!state.clientId) return toast("Client ID required in top bar", "warning");
    await apiFetch(`/api/send-queue/resume/${state.clientId}`, { method: "POST" });
    toast("Sending resumed for client", "success");
    refreshAll();
  };
  document.getElementById("sq-retry-all").onclick = async () => {
    if (!state.projectId) return toast("Set Project ID in top bar first", "warning");
    const res = await apiFetch(`/api/send-queue/retry-all-failed${qs({ project_id: state.projectId })}`, { method: "POST" });
    toast(res.message, "success");
    refreshAll();
  };

  document.getElementById("q-reload").onclick = refreshAll;
  document.getElementById("sq-load-jobs").onclick = loadJobs;
  document.getElementById("sq-job-status").onchange = loadJobs;
  await refreshAll();
}
