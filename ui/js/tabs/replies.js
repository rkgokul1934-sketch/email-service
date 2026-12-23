import { apiFetch, state, qs, toast, esc, fmtDate, openModal } from "../api.js";

export async function renderReplies(container) {
  container.innerHTML = `
    <div class="page-header">
      <div>
        <h1>Inbound Replies &amp; Interested Leads</h1>
        <p>Track prospect replies separated cleanly between interested conversations and opt-out / negative responses.</p>
      </div>
      <div class="actions-row">
        <select id="rep-filter" style="width:185px">
          <option value="interested">Interested Replies Only</option>
          <option value="all">All Replies</option>
          <option value="opt_out">Negative / Opt-Out Only</option>
        </select>
        <button id="rep-reload-btn" class="btn btn-primary btn-sm">↻ Refresh Replies</button>
      </div>
    </div>

    <div class="grid-3" id="rep-stats" style="margin-bottom:14px">
      <div class="stat-card"><div class="stat-label">Interested Replies</div><div class="stat-value" id="rep-cnt-pos">—</div><div class="stat-sub">Ready for 1-to-1 reply in Gmail</div></div>
      <div class="stat-card"><div class="stat-label">Negative / Opt-Out</div><div class="stat-value" id="rep-cnt-neg">—</div><div class="stat-sub">Auto-suppressed &amp; stopped</div></div>
      <div class="stat-card"><div class="stat-label">Total Logged Replies</div><div class="stat-value" id="rep-cnt-all">—</div><div class="stat-sub">Inbound IMAP matches</div></div>
    </div>

    <div class="card">
      <div class="card-header">
        <h3 class="card-title">Reply List</h3>
        <span class="badge badge-blue">GET /api/emails/replies</span>
      </div>
      <div id="rep-list" class="empty-state">Loading replies…</div>
    </div>
  `;

  async function viewSentEmail(draftId) {
    if (!draftId) return toast("Original email ID unavailable", "warning");
    try {
      const d = await apiFetch(`/api/emails/${draftId}`);
      const wrap = document.createElement("div");
      const raw = d?.context_snapshot?.original_body || d?.body || "";
      wrap.innerHTML = `
        <div class="email-preview-box">
          <div class="email-preview-subject">Subject: ${esc(d.subject || "(no subject)")}</div>
          <div class="email-preview-body" style="white-space:pre-wrap">${esc(String(raw).replace(/<[^>]+>/g, " "))}</div>
        </div>
      `;
      openModal(`Sent Email (${d.email_type || "email"} v${d.version ?? 1})`, wrap);
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function unmarkReplied(recordId) {
    if (!recordId) return;
    if (!confirm("Unmark replied for this lead so follow-ups can resume?")) return;
    try {
      await apiFetch(`/api/leads/${recordId}`, { method: "PATCH", body: { replied: false } });
      toast("Lead unmarked as replied", "success");
      await loadReplies();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function loadReplies() {
    const sentiment = document.getElementById("rep-filter").value;
    const box = document.getElementById("rep-list");
    box.innerHTML = `<div class="empty-state">Loading replies…</div>`;
    try {
      const res = await apiFetch(`/api/emails/replies${qs({ sentiment, limit: 100 })}`);
      document.getElementById("rep-cnt-pos").textContent = res.interested_count ?? 0;
      document.getElementById("rep-cnt-neg").textContent = res.opt_out_count ?? 0;
      document.getElementById("rep-cnt-all").textContent = res.total ?? 0;

      const rows = res.replies || [];
      if (!rows.length) {
        box.innerHTML = `<div class="empty-state">No ${sentiment === "interested" ? "interested" : sentiment === "opt_out" ? "opt-out" : ""} replies recorded yet.</div>`;
        return;
      }

      box.innerHTML = `
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Lead / Prospect</th>
                <th>Status</th>
                <th>Reply Preview</th>
                <th>Original Email Subject</th>
                <th>Replied At</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody>
              ${rows
                .map((r) => {
                  const isPos = r.sentiment === "interested";
                  const badge = isPos
                    ? `<span class="badge badge-green">💬 Interested</span>`
                    : `<span class="badge badge-red">🚫 Negative / Opt-Out</span>`;
                  return `<tr>
                    <td>
                      <strong>${esc(r.lead_name || r.from_email)}</strong><br/>
                      <span class="stat-sub">${esc(r.from_email)}${r.company_name ? ` • ${esc(r.company_name)}` : ""}</span>
                    </td>
                    <td>${badge}</td>
                    <td style="max-width:300px;white-space:normal">${
                      r.reply_snippet
                        ? esc(r.reply_snippet)
                        : `<span class="stat-sub">Replied in inbox thread</span>`
                    }</td>
                    <td style="max-width:240px;white-space:normal">${esc(r.original_subject || r.reply_subject || "—")}</td>
                    <td><span class="stat-sub">${fmtDate(r.replied_at)}</span></td>
                    <td>
                      <div class="actions-row">
                        ${r.email_draft_id ? `<button class="btn btn-xs" data-act="view" data-draft="${esc(r.email_draft_id)}">View Sent</button>` : ""}
                        ${r.record_id && isPos ? `<button class="btn btn-xs btn-warning" data-act="unmark" data-rid="${esc(r.record_id)}">Resume</button>` : ""}
                      </div>
                    </td>
                  </tr>`;
                })
                .join("")}
            </tbody>
          </table>
        </div>
      `;

      box.querySelectorAll("button[data-act]").forEach((btn) => {
        btn.onclick = () => {
          if (btn.dataset.act === "view") viewSentEmail(btn.dataset.draft);
          if (btn.dataset.act === "unmark") unmarkReplied(btn.dataset.rid);
        };
      });
    } catch (err) {
      box.innerHTML = `<div class="empty-state">${esc(err.message)}</div>`;
      toast(err.message, "error");
    }
  }

  document.getElementById("rep-filter").onchange = loadReplies;
  document.getElementById("rep-reload-btn").onclick = loadReplies;
  if (state.token) await loadReplies();
}
