import { apiFetch, state, qs, toast, esc, statusBadge, openModal, closeModal } from "../api.js";
import { renderEmailPreviewCard } from "../renderers.js";

export async function renderTemplates(container) {
  container.innerHTML = `
    <div class="page-header">
      <div>
        <h1>Email Templates</h1>
        <p>Create templates with <code>{{variable}}</code> placeholders and <code>{[ai: ...]}</code> blocks, discover campaign variables, and run AI previews.</p>
      </div>
      <div class="actions-row">
        <button id="tpl-vars-btn" class="btn btn-sm">Discover Campaign Variables</button>
        <button id="tpl-copy-btn" class="btn btn-sm">Copy Templates</button>
        <button id="tpl-reload-btn" class="btn btn-primary btn-sm">↻ Reload</button>
      </div>
    </div>

    <div class="grid-2">
      <div class="card">
        <div class="card-header">
          <h3 class="card-title">Create Template</h3>
          <span class="badge badge-blue">POST /api/templates/</span>
        </div>
        <form id="tpl-form" class="form-grid">
          <div class="form-group"><label>Name*</label><input id="tf-name" required placeholder="Cold — Insight Led" /></div>
          <div class="form-group">
            <label>Email Type</label>
            <select id="tf-type">
              <option value="cold_outreach">cold_outreach</option>
              <option value="follow_up">follow_up</option>
              <option value="re_engagement">re_engagement</option>
              <option value="intro">intro</option>
              <option value="custom">custom</option>
            </select>
          </div>
          <div class="form-group">
            <label>Tone</label>
            <select id="tf-tone">
              <option value="professional">professional</option>
              <option value="casual">casual</option>
              <option value="consultative">consultative</option>
              <option value="friendly">friendly</option>
            </select>
          </div>
          <div class="form-group"><label>Project ID (empty = org-wide)</label><input id="tf-pid" value="${esc(state.projectId)}" /></div>
          <div class="form-group" style="grid-column:1 / -1"><label>Description (used by AI selector)</label><input id="tf-desc" placeholder="Best for SaaS leads..." /></div>
          <div class="form-group" style="grid-column:1 / -1"><label>Subject*</label><input id="tf-subj" required value="{[ai: write a specific subject hook]} — {{company_name}}" /></div>
          <div class="form-group" style="grid-column:1 / -1"><label>Body*</label><textarea id="tf-body" rows="6" required>{{greeting}}

{[ai: write 1-2 sentence value proposition for {{company_name}}]}

{[ai: write a soft, low-friction CTA]}

Best,
{{sender_first_name}}</textarea></div>
          <div class="form-group" style="grid-column:1 / -1"><label>Global Body Instruction</label><input id="tf-instr" placeholder="Optional instruction for all AI blocks" /></div>
          <div class="actions-row" style="grid-column:1 / -1">
            <button type="submit" class="btn btn-primary btn-sm">+ Create Template</button>
          </div>
        </form>
      </div>

      <div class="card">
        <div class="card-header">
          <h3 class="card-title">Template List</h3>
          <label class="checkbox-row"><input id="tpl-inc-inactive" type="checkbox" /> Show inactive</label>
        </div>
        <div id="tpl-list" class="empty-state">Loading templates…</div>
      </div>
    </div>
  `;

  async function loadTemplates() {
    const box = document.getElementById("tpl-list");
    const include_inactive = document.getElementById("tpl-inc-inactive").checked;
    try {
      const res = await apiFetch(`/api/templates/${qs({ project_id: state.projectId, include_inactive })}`);
      const items = res.templates || [];
      if (!items.length) {
        box.innerHTML = `<div class="empty-state">No templates found.</div>`;
        return;
      }
      box.innerHTML = `
        <div class="table-wrap">
          <table>
            <thead><tr><th>Name</th><th>Type / Scope</th><th>Active</th><th>Actions</th></tr></thead>
            <tbody>
              ${items
                .map(
                  (t) => `<tr>
                    <td>
                      <strong>${esc(t.name)}</strong>
                      <div class="stat-sub">${esc(t.description || "")}</div>
                    </td>
                    <td>
                      <span class="badge">${esc(t.email_type)}</span>
                      <div class="stat-sub">${t.project_id ? `Campaign ${String(t.project_id).slice(0, 8)}` : "Org-wide"}</div>
                    </td>
                    <td>${t.is_active ? statusBadge("active") : statusBadge("paused")}</td>
                    <td>
                      <div class="actions-row">
                        <button class="btn btn-xs" data-act="edit" data-id="${t.id}">Edit</button>
                        <button class="btn btn-xs btn-primary" data-act="preview" data-id="${t.id}">Preview</button>
                        <button class="btn btn-xs" data-act="toggle" data-id="${t.id}">Toggle</button>
                        <button class="btn btn-xs btn-danger" data-act="del" data-id="${t.id}">Del</button>
                      </div>
                    </td>
                  </tr>`
                )
                .join("")}
            </tbody>
          </table>
        </div>
      `;

      box.querySelectorAll("button[data-act]").forEach((btn) => {
        const id = btn.dataset.id;
        const act = btn.dataset.act;
        const t = items.find((x) => String(x.id) === id);
        btn.onclick = async () => {
          if (act === "edit") openEditModal(t);
          if (act === "preview") openPreviewModal(t);
          if (act === "toggle") {
            await apiFetch(`/api/templates/${id}/toggle`, { method: "PATCH" });
            toast("Template toggled", "success");
            loadTemplates();
          }
          if (act === "del") {
            if (!confirm(`Delete template "${t.name}"?`)) return;
            await apiFetch(`/api/templates/${id}`, { method: "DELETE" });
            toast("Template deleted", "success");
            loadTemplates();
          }
        };
      });
    } catch (e) {
      box.innerHTML = `<div class="empty-state">${esc(e.message)}</div>`;
    }
  }

  function openEditModal(t) {
    const wrap = document.createElement("div");
    wrap.innerHTML = `
      <div class="form-grid" style="margin-bottom:10px">
        <div class="form-group"><label>Name</label><input id="et-name" value="${esc(t.name)}" /></div>
        <div class="form-group"><label>Tone</label><input id="et-tone" value="${esc(t.tone)}" /></div>
      </div>
      <div class="form-group" style="margin-bottom:10px"><label>Description</label><input id="et-desc" value="${esc(t.description || "")}" /></div>
      <div class="form-group" style="margin-bottom:10px"><label>Subject</label><input id="et-subj" value="${esc(t.subject)}" /></div>
      <div class="form-group" style="margin-bottom:10px"><label>Body</label><textarea id="et-body" rows="8">${esc(t.body)}</textarea></div>
      <button id="et-save" class="btn btn-primary btn-sm">Save Changes</button>
    `;
    openModal(`Edit Template — ${t.name}`, wrap);
    wrap.querySelector("#et-save").onclick = async () => {
      try {
        await apiFetch(`/api/templates/${t.id}`, {
          method: "PUT",
          body: {
            name: wrap.querySelector("#et-name").value,
            tone: wrap.querySelector("#et-tone").value,
            description: wrap.querySelector("#et-desc").value,
            subject: wrap.querySelector("#et-subj").value,
            body: wrap.querySelector("#et-body").value,
          },
        });
        toast("Template updated", "success");
        closeModal();
        loadTemplates();
      } catch (e) { toast(e.message, "error"); }
    };
  }

  async function openPreviewModal(t) {
    const defaultPid = state.projectId || t.project_id || "00000000-0000-0000-0000-000000000000";
    let leadOpts = `<option value="">— Paste Lead UUID or pick saved lead —</option>`;
    let leadsMap = {};
    try {
      const ld = await apiFetch("/api/leads/");
      for (const l of ld.leads || []) {
        leadsMap[l.id] = l;
        leadOpts += `<option value="${esc(l.id)}">${esc(l.name || l.email)} (${esc(l.email)})</option>`;
      }
    } catch (_) {}

    const wrap = document.createElement("div");
    wrap.innerHTML = `
      <div class="form-grid" style="margin-bottom:10px">
        <div class="form-group" style="grid-column: 1 / -1">
          <label>Quick-Pick Saved Lead</label>
          <select id="pv-lead-sel">${leadOpts}</select>
        </div>
        <div class="form-group"><label>Project ID*</label><input id="pv-pid" value="${esc(defaultPid)}" /></div>
        <div class="form-group"><label>Record ID*</label><input id="pv-rid" placeholder="Lead UUID" /></div>
      </div>
      <div class="actions-row" style="margin-bottom:12px">
        <button id="pv-static" class="btn btn-sm">Static {{var}} Preview</button>
        <button id="pv-ai" class="btn btn-primary btn-sm">✨ AI Generate Preview</button>
      </div>
      <div id="pv-out"></div>
    `;
    openModal(`Preview — ${t.name}`, wrap);

    wrap.querySelector("#pv-lead-sel").onchange = (ev) => {
      const l = leadsMap[ev.target.value];
      if (l) {
        wrap.querySelector("#pv-rid").value = l.id;
        if (l.project_id) wrap.querySelector("#pv-pid").value = l.project_id;
      }
    };

    wrap.querySelector("#pv-static").onclick = async () => {
      try {
        const res = await apiFetch(`/api/templates/${t.id}/preview`, {
          method: "POST",
          body: { project_id: wrap.querySelector("#pv-pid").value.trim(), record_id: wrap.querySelector("#pv-rid").value.trim() },
        });
        const missing = res.missing_variables || [];
        wrap.querySelector("#pv-out").innerHTML =
          renderEmailPreviewCard({
            title: "Static Variable Preview",
            subject: res.rendered_subject || res.subject,
            body: res.rendered_body || res.body,
            extraBadges: [{ text: missing.length ? `${missing.length} unfilled var(s)` : "All vars filled", cls: missing.length ? "badge-yellow" : "badge-green" }],
          }) +
          (missing.length
            ? `<div class="callout callout-warning" style="margin-top:8px"><strong>Missing Variables:</strong> ${missing.map((v) => `<code>{{${esc(v)}}}</code>`).join(", ")}</div>`
            : "");
      } catch (e) { toast(e.message, "error"); }
    };

    wrap.querySelector("#pv-ai").onclick = async () => {
      const out = wrap.querySelector("#pv-out");
      out.innerHTML = `<div class="empty-state">Running AI preview…</div>`;
      try {
        const res = await apiFetch(`/api/templates/${t.id}/generate-preview`, {
          method: "POST",
          body: { project_id: wrap.querySelector("#pv-pid").value.trim(), record_id: wrap.querySelector("#pv-rid").value.trim() },
        });
        const renderAiResult = (payload) => {
          if (payload?.status === "failed" || payload?.error) {
            out.innerHTML = `<div class="callout callout-danger"><strong>Preview Failed:</strong> ${esc(payload.error || "Unknown error")}</div>`;
            return;
          }
          const r = payload?.result || payload;
          out.innerHTML = renderEmailPreviewCard({
            title: "AI Generated Preview",
            status: payload?.status || "completed",
            subject: r.rendered_subject || r.subject,
            body: r.rendered_body || r.body,
            tone: r.tone_used || r.tone,
            confidenceScore: r.confidence_score,
            notes: r.personalization_notes,
          });
        };

        if (res.strategy === "async" && res.job_id) {
          for (let i = 0; i < 20; i++) {
            await new Promise((r) => setTimeout(r, 1500));
            const job = await apiFetch(`/api/templates/preview-job/${res.job_id}`);
            if (job.status !== "processing") {
              renderAiResult(job);
              return;
            }
          }
        }
        renderAiResult(res);
      } catch (e) {
        out.innerHTML = "";
        toast(e.message, "error");
      }
    };
  }

  document.getElementById("tpl-form").onsubmit = async (ev) => {
    ev.preventDefault();
    try {
      await apiFetch("/api/templates/", {
        method: "POST",
        body: {
          name: document.getElementById("tf-name").value.trim(),
          description: document.getElementById("tf-desc").value.trim(),
          email_type: document.getElementById("tf-type").value,
          tone: document.getElementById("tf-tone").value,
          project_id: document.getElementById("tf-pid").value.trim() || null,
          subject: document.getElementById("tf-subj").value,
          body: document.getElementById("tf-body").value,
          body_instruction: document.getElementById("tf-instr").value.trim(),
        },
      });
      toast("Template created!", "success");
      loadTemplates();
    } catch (e) { toast(e.message, "error"); }
  };

  document.getElementById("tpl-vars-btn").onclick = async () => {
    try {
      const res = await apiFetch(`/api/templates/variables${qs({ project_id: state.projectId || undefined })}`);
      const vars = res.variables || [];
      const wrap = document.createElement("div");
      wrap.innerHTML = vars.length
        ? `<p class="stat-sub" style="margin:0 0 10px">Click any variable placeholder below to copy it for use in template Subjects or Bodies (${res.project_id ? `Campaign ${esc(String(res.project_id).slice(0, 8))}` : "Local / Org-wide"}).</p>
           <div class="table-wrap"><table>
             <thead><tr><th>Variable Label</th><th>Placeholder (Click to Copy)</th><th>Type</th></tr></thead>
             <tbody>${vars
               .map(
                 (v) => `<tr>
                   <td><strong>${esc(v.label || v.key)}</strong></td>
                   <td><button type="button" class="chip-btn" data-copy="${esc(v.placeholder || `{{${v.key}}}`)}"><code>${esc(v.placeholder || `{{${v.key}}}`)}</code></button></td>
                   <td><span class="badge">${esc(v.type || "text")}</span></td>
                 </tr>`
               )
               .join("")}</tbody></table></div>`
        : `<div class="empty-state">No variables discovered yet.</div>`;
      wrap.querySelectorAll("button[data-copy]").forEach((btn) => {
        btn.onclick = () => {
          navigator.clipboard?.writeText(btn.dataset.copy);
          toast(`Copied ${btn.dataset.copy}`, "success");
        };
      });
      openModal("Campaign Template Variables", wrap);
    } catch (e) { toast(e.message, "error"); }
  };

  document.getElementById("tpl-copy-btn").onclick = () => {
    const wrap = document.createElement("div");
    wrap.innerHTML = `
      <div class="form-grid" style="margin-bottom:10px">
        <div class="form-group"><label>Source Project ID (blank = org-wide)</label><input id="cp-src" /></div>
        <div class="form-group"><label>Target Project ID*</label><input id="cp-dst" value="${esc(state.projectId)}" /></div>
      </div>
      <button id="cp-go" class="btn btn-primary btn-sm">Copy Active Templates</button>
    `;
    openModal("Copy Templates Across Campaigns", wrap);
    wrap.querySelector("#cp-go").onclick = async () => {
      try {
        const res = await apiFetch("/api/templates/copy", {
          method: "POST",
          body: {
            source_project_id: wrap.querySelector("#cp-src").value.trim() || null,
            target_project_id: wrap.querySelector("#cp-dst").value.trim(),
          },
        });
        toast(`Copied ${res.templates_copied} template(s)`, "success");
        closeModal();
        loadTemplates();
      } catch (e) { toast(e.message, "error"); }
    };
  };

  document.getElementById("tpl-reload-btn").onclick = loadTemplates;
  document.getElementById("tpl-inc-inactive").onchange = loadTemplates;
  if (state.token) await loadTemplates();
}
