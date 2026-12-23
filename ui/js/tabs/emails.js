import { apiFetch, state, qs, toast, esc, statusBadge, fmtDate, openModal, closeModal } from "../api.js";
import { renderSpamCheckCard, renderVerificationCard, renderEmailPreviewCard, renderDraftMetadataCard } from "../renderers.js";

export async function renderEmails(container) {
  container.innerHTML = `
    <div class="page-header">
      <div>
        <h1>Emails &amp; AI Generation</h1>
        <p>Generate personalized AI outreach emails, review drafts, edit copy, regenerate, or transition statuses.</p>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        <h3 class="card-title">Compose Manual Draft (Standalone Full Queue Send)</h3>
        <span class="badge badge-blue">POST /api/emails/manual-draft</span>
      </div>
      <form id="em-man-form" class="form-grid">
        <div class="form-group"><label>Recipient Email*</label><input id="em-man-email" type="email" required placeholder="lead@company.com" /></div>
        <div class="form-group"><label>Recipient Name</label><input id="em-man-name" type="text" placeholder="Sukumar" /></div>
        <div class="form-group"><label>Company</label><input id="em-man-company" type="text" placeholder="Acme Corp" /></div>
        <div class="form-group"><label>Country (Timezone)</label><input id="em-man-country" type="text" placeholder="IN or USA or UK" /></div>
        <div class="form-group">
          <label>Email Type</label>
          <select id="em-man-type">
            <option value="cold_outreach">cold_outreach</option>
            <option value="follow_up">follow_up</option>
            <option value="re_engagement">re_engagement</option>
            <option value="intro">intro</option>
          </select>
        </div>
        <div class="form-group"><label>Subject*</label><input id="em-man-subj" type="text" required placeholder="Quick thought on your Q2 outreach" /></div>
        <div class="form-group" style="grid-column: 1 / -1">
          <label>Body* (must include greeting e.g. Hi Name, and closing e.g. Best, Name)</label>
          <textarea id="em-man-body" rows="5" required placeholder="Hi Sukumar,&#10;&#10;Wanted to share a quick idea for your team.&#10;&#10;Best,&#10;Gokul"></textarea>
        </div>
        <div class="actions-row" style="grid-column: 1 / -1">
          <label class="checkbox-row"><input id="em-man-approve" type="checkbox" checked /> Auto-Approve &amp; Queue Send (runs Policies, Spam Linter, Unsubscribe &amp; Tracking)</label>
          <button type="submit" class="btn btn-primary btn-sm">✉️ Create &amp; Queue Draft</button>
        </div>
      </form>
      <div id="em-man-out" style="margin-top:10px"></div>
    </div>

    <div class="card">
      <div class="card-header">
        <h3 class="card-title">Generate AI Outreach Email</h3>
        <span class="badge badge-blue">POST /api/emails/projects/{project_id}/records/{record_id}/emails</span>
      </div>
      <form id="em-gen-form" class="form-grid">
        <div class="form-group" style="grid-column: 1 / -1">
          <label>Quick-Pick Saved Lead</label>
          <select id="em-gen-lead-sel"><option value="">— Loading saved leads… —</option></select>
        </div>
        <div class="form-group">
          <label>Project ID (UUID)*</label>
          <input id="em-gen-pid" type="text" required value="${esc(state.projectId || "00000000-0000-0000-0000-000000000000")}" placeholder="Campaign UUID" />
        </div>
        <div class="form-group">
          <label>Record / Lead ID (UUID)*</label>
          <input id="em-gen-rid" type="text" required placeholder="Lead UUID" />
        </div>
        <div class="form-group">
          <label>Email Type</label>
          <select id="em-gen-type">
            <option value="cold_outreach">cold_outreach</option>
            <option value="follow_up">follow_up</option>
            <option value="re_engagement">re_engagement</option>
            <option value="intro">intro</option>
            <option value="custom">custom</option>
          </select>
        </div>
        <div class="form-group">
          <label>Tone</label>
          <select id="em-gen-tone">
            <option value="professional">professional</option>
            <option value="casual">casual</option>
            <option value="consultative">consultative</option>
            <option value="friendly">friendly</option>
          </select>
        </div>
        <div class="form-group" style="grid-column: 1 / -1">
          <label>Custom Prompt / Instructions</label>
          <input id="em-gen-prompt" type="text" placeholder="Optional guidance for the AI copywriter" />
        </div>
        <div class="form-group" style="grid-column: 1 / -1">
          <label>Body Instruction (for template AI blocks)</label>
          <input id="em-gen-body-instr" type="text" placeholder="Optional global style/tone instruction" />
        </div>
        <div class="actions-row" style="grid-column: 1 / -1">
          <label class="checkbox-row"><input id="em-gen-web" type="checkbox" checked /> Include Website Content</label>
          <label class="checkbox-row"><input id="em-gen-notes" type="checkbox" checked /> Include Activity Notes</label>
          <button type="submit" class="btn btn-primary btn-sm">✨ Generate Draft</button>
        </div>
      </form>
      <div id="em-gen-output" style="margin-top:10px"></div>
    </div>

    <div class="card">
      <div class="card-header">
        <h3 class="card-title">Verify Recipient Email (Pre-Send MX &amp; Hygiene)</h3>
        <span class="badge badge-blue">POST /api/emails/verify-recipient</span>
      </div>
      <div class="actions-row">
        <input id="em-vr-email" type="email" style="max-width:300px" placeholder="lead@company.com" />
        <button id="em-vr-btn" class="btn btn-primary btn-sm">Verify Email</button>
      </div>
      <div id="em-vr-out" style="margin-top:10px"></div>
    </div>

    <div class="card">
      <div class="card-header">
        <h3 class="card-title">Pre-Send Spam Linter (Subject &amp; Body Score)</h3>
        <span class="badge badge-blue">POST /api/emails/spam-check</span>
      </div>
      <div class="form-grid" style="margin-bottom:10px">
        <div class="form-group">
          <label>Subject</label>
          <input id="em-sp-subj" type="text" placeholder="Quick question about Q2 outreach" />
        </div>
        <div class="form-group">
          <label>Recipient Email (Optional)</label>
          <input id="em-sp-rcpt" type="email" placeholder="sukumar.ka86@gmail.com" />
        </div>
        <div class="form-group" style="grid-column: 1 / -1">
          <label>Body</label>
          <textarea id="em-sp-body" rows="4" placeholder="Write or paste email body here to test spam score..."></textarea>
        </div>
      </div>
      <div class="actions-row">
        <button id="em-sp-btn" class="btn btn-primary btn-sm">🛡️ Run Spam Check</button>
        <button id="em-sp-sample-clean" type="button" class="btn btn-xs">Fill Clean Sample</button>
        <button id="em-sp-sample-spam" type="button" class="btn btn-xs btn-warning">Fill Spammy Sample</button>
      </div>
      <div id="em-sp-out" style="margin-top:10px"></div>
    </div>

    <div class="card">
      <div class="card-header">
        <h3 class="card-title">Email Drafts &amp; Sent History</h3>
        <div class="actions-row">
          <select id="em-filter-status" style="width:130px">
            <option value="">All Statuses</option>
            <option value="draft">draft</option>
            <option value="approved">approved</option>
            <option value="sent">sent</option>
            <option value="rejected">rejected</option>
            <option value="bounced">bounced</option>
          </select>
          <select id="em-filter-type" style="width:140px">
            <option value="">All Types</option>
            <option value="cold_outreach">cold_outreach</option>
            <option value="follow_up">follow_up</option>
            <option value="re_engagement">re_engagement</option>
            <option value="intro">intro</option>
            <option value="custom">custom</option>
          </select>
          <input id="em-filter-record" type="text" style="width:180px" placeholder="Optional Record ID" />
          <button id="em-load-btn" class="btn btn-primary btn-sm">Load Emails</button>
        </div>
      </div>
      <div id="em-list" class="empty-state">Click Load Emails to view drafts.</div>
    </div>
  `;

  async function loadEmails() {
    const listEl = document.getElementById("em-list");
    const status = document.getElementById("em-filter-status").value;
    const email_type = document.getElementById("em-filter-type").value;
    const recordId = document.getElementById("em-filter-record").value.trim();

    listEl.innerHTML = `<div class="empty-state">Loading emails…</div>`;
    try {
      let data;
      if (recordId && state.projectId) {
        data = await apiFetch(`/api/emails/projects/${state.projectId}/records/${recordId}/emails`);
      } else if (state.projectId) {
        data = await apiFetch(`/api/emails/project/${state.projectId}${qs({ status, email_type, page: 1, page_size: 50 })}`);
      } else {
        data = await apiFetch(`/api/emails/all${qs({ status, email_type, page: 1, page_size: 50 })}`);
      }

      const emails = data.emails || [];
      if (!emails.length) {
        listEl.innerHTML = `<div class="empty-state">No emails found for this filter.</div>`;
        return;
      }

      listEl.innerHTML = `
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Lead / Recipient</th>
                <th>Subject</th>
                <th>Type / Ver</th>
                <th>Status</th>
                <th>Tracking</th>
                <th>Created / Sent</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody>
              ${emails
                .map(
                  (e) => `<tr>
                    <td>
                      <strong>${esc(e.record_name || e.recipient_name || "Lead")}</strong><br/>
                      <span class="stat-sub">${esc(e.recipient_email || e.record_id)}</span>
                    </td>
                    <td>
                      <div>${esc(e.subject)}</div>
                      ${e.sender_email ? `<div class="stat-sub">From: ${esc(e.sender_email)}</div>` : ""}
                      ${e.ai_metadata?.spam_score !== undefined ? `<div class="stat-sub">Spam Score: ${e.ai_metadata.spam_score} (${esc(e.ai_metadata.spam_risk_level || "low")})</div>` : ""}
                    </td>
                    <td><span class="badge">${esc(e.email_type)}</span> v${e.version ?? 1}</td>
                    <td>
                      ${statusBadge(e.status)}
                      ${e.send_status ? `<div style="margin-top:4px">${statusBadge(e.send_status)}</div>` : ""}
                      ${e.send_error ? `<div class="stat-sub" style="color:var(--danger,#ef4444);max-width:260px;white-space:normal;margin-top:4px">${esc(e.send_error)}</div>` : ""}
                    </td>
                    <td><span title="Opens">👁 ${e.opens ?? 0}</span> &nbsp; <span title="Clicks">🖱 ${e.clicks ?? 0}</span> &nbsp; <span title="Replies">💬 ${e.replies ?? 0}</span></td>
                    <td><span class="stat-sub">${fmtDate(e.sent_at || e.created_at)}</span></td>
                    <td>
                      <div class="actions-row">
                        <button class="btn btn-xs" data-act="view" data-id="${esc(e.id)}">View/Edit</button>
                        <button class="btn btn-xs btn-success" data-act="approve" data-id="${esc(e.id)}">Approve</button>
                        ${e.status === "sent" ? `<button class="btn btn-xs btn-primary" data-act="followup" data-id="${esc(e.id)}" title="Generate AI follow-up email for this lead">+ Follow-Up</button>` : ""}
                        <button class="btn btn-xs btn-warning" data-act="regen" data-id="${esc(e.id)}">Regen</button>
                        <button class="btn btn-xs btn-danger" data-act="del" data-id="${esc(e.id)}">Del</button>
                      </div>
                    </td>
                  </tr>`
                )
                .join("")}
            </tbody>
          </table>
        </div>
      `;

      listEl.querySelectorAll("button[data-act]").forEach((btn) => {
        const id = btn.dataset.id;
        const act = btn.dataset.act;
        const item = emails.find((x) => String(x.id) === id);
        btn.onclick = async () => {
          if (act === "view") openDraftModal(item);
          if (act === "approve") await changeStatus(id, "approved");
          if (act === "followup") await generateFollowUp(item, btn);
          if (act === "regen") await regenerateEmail(item);
          if (act === "del") await deleteEmail(id);
        };
      });
    } catch (err) {
      listEl.innerHTML = `<div class="empty-state">${esc(err.message)}</div>`;
      toast(err.message, "error");
    }
  }

  function _extractReadableEmailText(draft) {
    const snapOrig = draft?.context_snapshot?.original_body;
    if (typeof snapOrig === "string" && snapOrig.trim()) return snapOrig.trim();
    const raw = String(draft?.body || "");
    if (!/<(?:!doctype|html|body|p|div|br)\b/i.test(raw)) return raw;
    try {
      const doc = new DOMParser().parseFromString(raw, "text/html");
      doc.querySelectorAll('img[src*="/t/o/"], img[width="1"][height="1"], script, style').forEach((el) => el.remove());
      doc.querySelectorAll("br").forEach((br) => br.replaceWith("\n"));
      const blocks = Array.from(doc.querySelectorAll("p, li, div")).filter(
        (el) => !el.querySelector("p, div")
      );
      if (blocks.length) {
        return blocks
          .map((el) => (el.textContent || "").trim())
          .filter(Boolean)
          .join("\n\n");
      }
      return (doc.body?.textContent || raw).replace(/\n{3,}/g, "\n\n").trim();
    } catch {
      return raw;
    }
  }

  function openDraftModal(draft) {
    const readableBody = _extractReadableEmailText(draft);
    const isSentOrHtml = draft.status === "sent" || /<(?:!doctype|html|body|p|div|br)\b/i.test(draft.body || "");
    const tid = draft.tracking_id || draft.context_snapshot?.tracking_id || draft.ai_metadata?.tracking_id || "";
    const usesLocalhostPixel =
      String(draft.body || "").includes("localhost") ||
      String(draft.tracking_pixel_base_url || "").includes("localhost");

    const wrap = document.createElement("div");
    wrap.innerHTML = `
      <div class="actions-row" style="justify-content:space-between;align-items:center;margin-bottom:10px;gap:8px;flex-wrap:wrap">
        <div class="actions-row" style="gap:6px">
          <span class="badge">👁 ${draft.opens ?? 0} Opens</span>
          <span class="badge">🖱 ${draft.clicks ?? 0} Clicks</span>
          <span class="badge">💬 ${draft.replies ?? 0} Replies</span>
          ${tid ? `<span class="stat-sub">Track ID: ${esc(String(tid).slice(0, 8))}…</span>` : ""}
        </div>
        <button id="md-toggle-view" type="button" class="btn btn-xs">${isSentOrHtml ? "✎ Edit Text" : "👁 Preview Email"}</button>
      </div>
      ${
        usesLocalhostPixel
          ? `<div class="callout callout-warning" style="margin-bottom:10px;font-size:12px">Tracking pixel points to <code>localhost:8001</code>. Gmail's image proxy cannot reach your local PC, so real opens/clicks stay 0 until <code>BASE_URL</code> uses a public HTTPS domain or tunnel (or simulate events in <strong>Tracking Tester</strong>).</div>`
          : ""
      }
      <div id="md-preview-pane" style="display:${isSentOrHtml ? "block" : "none"};margin-bottom:12px">
        <div class="email-preview-box">
          <div class="email-preview-subject">Subject: ${esc(draft.subject || "(no subject)")}</div>
          <div class="email-preview-body" id="md-preview-body">${esc(readableBody)}</div>
        </div>
      </div>
      <div id="md-edit-pane" style="display:${isSentOrHtml ? "none" : "block"}">
        <div class="form-group" style="margin-bottom:10px">
          <label>Subject</label>
          <input id="md-subj" type="text" value="${esc(draft.subject)}" />
        </div>
        <div class="form-group" style="margin-bottom:10px">
          <label>Body</label>
          <textarea id="md-body" rows="10">${esc(readableBody)}</textarea>
        </div>
      </div>
      <div class="actions-row" style="margin-bottom:12px">
        <button id="md-save" class="btn btn-primary btn-sm">Save Edit</button>
        <button id="md-spam" class="btn btn-sm">🛡️ Spam Check</button>
        <button id="md-approve" class="btn btn-success btn-sm">Mark Approved</button>
        <button id="md-reject" class="btn btn-danger btn-sm">Mark Rejected</button>
        <button id="md-sent" class="btn btn-warning btn-sm">Mark Sent</button>
      </div>
      <div id="md-spam-out" style="margin-bottom:12px"></div>
      <div class="form-group">
        <label>Draft Details &amp; Context</label>
        <div id="md-meta-box">${renderDraftMetadataCard(draft)}</div>
      </div>
    `;
    openModal(`Draft ${String(draft.id).slice(0, 8)} (${draft.status})`, wrap);

    const previewPane = wrap.querySelector("#md-preview-pane");
    const editPane = wrap.querySelector("#md-edit-pane");
    const toggleBtn = wrap.querySelector("#md-toggle-view");
    toggleBtn.onclick = () => {
      const showingPreview = previewPane.style.display !== "none";
      if (showingPreview) {
        previewPane.style.display = "none";
        editPane.style.display = "block";
        toggleBtn.textContent = "👁 Preview Email";
      } else {
        wrap.querySelector(".email-preview-subject").textContent =
          `Subject: ${wrap.querySelector("#md-subj").value || "(no subject)"}`;
        wrap.querySelector("#md-preview-body").textContent = wrap.querySelector("#md-body").value;
        editPane.style.display = "none";
        previewPane.style.display = "block";
        toggleBtn.textContent = "✎ Edit Text";
      }
    };

    wrap.querySelector("#md-save").onclick = async () => {
      try {
        await apiFetch(`/api/emails/${draft.id}`, {
          method: "PATCH",
          body: {
            subject: wrap.querySelector("#md-subj").value,
            body: wrap.querySelector("#md-body").value,
          },
        });
        toast("Draft updated", "success");
        closeModal();
        loadEmails();
      } catch (e) {
        toast(e.message, "error");
      }
    };
    wrap.querySelector("#md-spam").onclick = async () => {
      try {
        const res = await apiFetch("/api/emails/spam-check", {
          method: "POST",
          body: {
            subject: wrap.querySelector("#md-subj").value,
            body: wrap.querySelector("#md-body").value,
            email_type: draft.email_type || "cold_outreach",
            project_id: draft.project_id ? String(draft.project_id) : null,
          },
        });
        wrap.querySelector("#md-spam-out").innerHTML = renderSpamCheckCard(res);
        toast(`Spam score: ${res.spam_score} (${res.risk_level})`, res.passed ? "success" : "warning");
      } catch (e) {
        toast(e.message, "error");
      }
    };
    wrap.querySelector("#md-approve").onclick = async () => { await changeStatus(draft.id, "approved"); closeModal(); };
    wrap.querySelector("#md-reject").onclick = async () => { await changeStatus(draft.id, "rejected"); closeModal(); };
    wrap.querySelector("#md-sent").onclick = async () => { await changeStatus(draft.id, "sent"); closeModal(); };
  }

  async function changeStatus(id, status) {
    try {
      await apiFetch(`/api/emails/${id}/status`, { method: "PATCH", body: { status } });
      toast(`Status updated to ${status}`, "success");
      loadEmails();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function deleteEmail(id) {
    if (!confirm("Delete this email draft?")) return;
    try {
      await apiFetch(`/api/emails/${id}`, { method: "DELETE" });
      toast("Draft deleted", "success");
      loadEmails();
    } catch (err) {
      toast(err.message, "error");
    }
  }

  async function generateFollowUp(item, btn) {
    const pid = item?.project_id || state.projectId || "00000000-0000-0000-0000-000000000000";
    const rid = item?.record_id;
    if (!rid) return toast("Missing lead record ID on this draft", "error");
    const origLabel = btn.textContent;
    btn.disabled = true;
    btn.textContent = "Generating…";
    try {
      const res = await apiFetch(`/api/emails/projects/${pid}/records/${rid}/emails`, {
        method: "POST",
        body: {
          email_type: "follow_up",
          tone: item.tone || "professional",
          include_website_content: true,
          include_activity_notes: true,
        },
      });
      const draft = res.email || res;
      toast(`Follow-up draft created (v${draft.version ?? ""})!`, "success");
      await loadEmails();
    } catch (err) {
      toast(err.message, "error");
      btn.disabled = false;
      btn.textContent = origLabel;
    }
  }

  async function regenerateEmail(item) {
    try {
      const res = await apiFetch(`/api/emails/${item.id}/regenerate`, {
        method: "POST",
        body: { email_type: item.email_type || "cold_outreach", tone: item.tone || "professional" },
      });
      if (res.strategy === "async" && res.job_id) {
        toast(`Regeneration queued (job ${res.job_id.slice(0, 8)}). Polling…`, "info");
        for (let i = 0; i < 20; i++) {
          await new Promise((r) => setTimeout(r, 1500));
          const job = await apiFetch(`/api/emails/regenerate-job/${res.job_id}`);
          if (job.status === "completed") {
            toast("Draft regenerated!", "success");
            loadEmails();
            return;
          }
          if (job.status === "failed") {
            toast(`Regen failed: ${job.error}`, "error");
            return;
          }
        }
      } else {
        toast("Draft regenerated!", "success");
        loadEmails();
      }
    } catch (err) {
      toast(err.message, "error");
    }
  }

  document.getElementById("em-man-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const out = document.getElementById("em-man-out");
    out.innerHTML = `<div class="empty-state">Saving draft &amp; checking spam guardrails…</div>`;
    try {
      const res = await apiFetch("/api/emails/manual-draft", {
        method: "POST",
        body: {
          recipient_email: document.getElementById("em-man-email").value.trim(),
          recipient_name: document.getElementById("em-man-name").value.trim(),
          company_name: document.getElementById("em-man-company").value.trim(),
          country: document.getElementById("em-man-country").value.trim(),
          email_type: document.getElementById("em-man-type").value,
          subject: document.getElementById("em-man-subj").value,
          body: document.getElementById("em-man-body").value,
          project_id: state.projectId || null,
          auto_approve: document.getElementById("em-man-approve").checked,
        },
      });
      toast(`Draft created (${res.email?.status || "draft"}) — Spam score ${res.spam_check?.spam_score ?? 0}`, "success");
      const em = res.email || {};
      const ld = res.lead || {};
      out.innerHTML = renderEmailPreviewCard({
        title: "Manual Draft Created",
        status: em.status || "draft",
        subject: em.subject,
        body: em.body,
        recipientEmail: ld.email || em.context_snapshot?.recipient_email,
        recipientName: ld.name || em.context_snapshot?.recipient_name,
        emailType: em.email_type,
        tone: em.tone,
        spamCheck: res.spam_check,
      });
      loadEmails();
    } catch (err) {
      out.innerHTML = `<div class="empty-state">${esc(err.message)}</div>`;
      toast(err.message, "error");
    }
  };

  document.getElementById("em-gen-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const pid = document.getElementById("em-gen-pid").value.trim();
    const rid = document.getElementById("em-gen-rid").value.trim();
    const out = document.getElementById("em-gen-output");
    out.innerHTML = `<div class="empty-state">Generating with Bedrock AI…</div>`;
    try {
      const res = await apiFetch(`/api/emails/projects/${pid}/records/${rid}/emails`, {
        method: "POST",
        body: {
          email_type: document.getElementById("em-gen-type").value,
          tone: document.getElementById("em-gen-tone").value,
          custom_prompt: document.getElementById("em-gen-prompt").value || null,
          body_instruction: document.getElementById("em-gen-body-instr").value || null,
          include_website_content: document.getElementById("em-gen-web").checked,
          include_activity_notes: document.getElementById("em-gen-notes").checked,
        },
      });
      toast("Email generated!", "success");
      const draft = res.email || res;
      out.innerHTML = renderEmailPreviewCard({
        title: "AI Generated Draft",
        status: draft.status || res.status || "draft",
        subject: draft.subject,
        body: draft.body,
        recipientEmail: draft.recipient_email || draft.context_snapshot?.recipient_email,
        recipientName: draft.recipient_name || draft.context_snapshot?.recipient_name,
        emailType: draft.email_type,
        tone: draft.tone,
        confidenceScore: draft.ai_metadata?.confidence_score,
        notes: draft.ai_metadata?.personalization_notes,
      });
      loadEmails();
    } catch (err) {
      out.innerHTML = "";
      toast(err.message, "error");
    }
  };

  document.getElementById("em-vr-btn").onclick = async () => {
    const email = document.getElementById("em-vr-email").value.trim();
    if (!email) return toast("Enter a recipient email", "warning");
    try {
      const res = await apiFetch("/api/emails/verify-recipient", {
        method: "POST",
        body: { email, project_id: state.projectId || null },
      });
      document.getElementById("em-vr-out").innerHTML = renderVerificationCard(res);
      toast(res.valid ? `Valid (${res.domain})` : `Blocked: ${res.reason}`, res.valid ? "success" : "warning");
    } catch (err) {
      toast(err.message, "error");
    }
  };

  document.getElementById("em-sp-sample-clean").onclick = () => {
    document.getElementById("em-sp-subj").value = "Quick question about Q2 outreach";
    document.getElementById("em-sp-rcpt").value = "sukumar.ka86@gmail.com";
    document.getElementById("em-sp-body").value = "Hi Sukumar,\n\nSaw your recent update and wanted to share a brief note. Open to a quick 10-minute chat next week?";
  };

  document.getElementById("em-sp-sample-spam").onclick = () => {
    document.getElementById("em-sp-subj").value = "ACT NOW!!! FREE 100% GUARANTEED MONEY";
    document.getElementById("em-sp-rcpt").value = "sukumar.ka86@gmail.com";
    document.getElementById("em-sp-body").value = "CLICK HERE NOW TO CLAIM YOUR RISK FREE LIMITED TIME OFFER!!!";
  };

  document.getElementById("em-sp-btn").onclick = async () => {
    const subject = document.getElementById("em-sp-subj").value;
    const body = document.getElementById("em-sp-body").value;
    const recipient_email = document.getElementById("em-sp-rcpt").value.trim() || null;
    if (!subject.trim() && !body.trim()) return toast("Enter a subject or body first", "warning");
    try {
      const res = await apiFetch("/api/emails/spam-check", {
        method: "POST",
        body: { subject, body, recipient_email, email_type: "cold_outreach", project_id: state.projectId || null },
      });
      document.getElementById("em-sp-out").innerHTML = renderSpamCheckCard(res);
      toast(`Spam score: ${res.spam_score} (${res.risk_level}) — ${res.passed ? "PASSED" : "BLOCKED"}`, res.passed ? "success" : "warning");
    } catch (err) {
      toast(err.message, "error");
    }
  };

  async function loadGenLeads() {
    const sel = document.getElementById("em-gen-lead-sel");
    if (!sel || !state.token) return;
    try {
      const ld = await apiFetch("/api/leads/");
      const leads = ld.leads || [];
      const byId = {};
      sel.innerHTML =
        `<option value="">— Pick a saved lead (auto-fills Project &amp; Record ID) —</option>` +
        leads
          .map((l) => {
            byId[l.id] = l;
            return `<option value="${esc(l.id)}">${esc(l.name || l.email)} (${esc(l.email)})</option>`;
          })
          .join("");
      sel.onchange = () => {
        const l = byId[sel.value];
        if (!l) return;
        document.getElementById("em-gen-rid").value = l.id;
        document.getElementById("em-gen-pid").value = l.project_id || state.projectId || "00000000-0000-0000-0000-000000000000";
      };
    } catch (_) {
      sel.innerHTML = `<option value="">— Paste Lead UUID below —</option>`;
    }
  }

  document.getElementById("em-load-btn").onclick = loadEmails;
  if (state.token) {
    await Promise.all([loadGenLeads(), loadEmails()]);
  }
}
