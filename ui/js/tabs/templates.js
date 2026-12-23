import { apiFetch, state, qs, toast, esc, statusBadge, openModal, closeModal } from "../api.js";
import { renderEmailPreviewCard } from "../renderers.js";

const STARTER_PRESETS = [
  {
    key: "insight_cold",
    label: "Insight Cold Outreach",
    sub: "cold_outreach • consultative",
    name: "Cold — Insight Led",
    email_type: "cold_outreach",
    tone: "consultative",
    description: "First-touch cold outreach anchored on company context",
    subject: "{[ai: write a specific question or observation for {{company_name}}]}",
    body: `{{greeting}}

{[ai: write a personalized opening observation about {{company_name}} from their lead profile]}

{[ai: explain our core value proposition tailored to {{company_name}}]}

{[ai: write a soft, low-friction closing question CTA]}

Best,
{{sender_first_name}}`,
    body_instruction: "Write naturally in clear paragraphs like a real person. Avoid hype or spam phrases.",
  },
  {
    key: "detailed_pitch",
    label: "Detailed Solution Pitch",
    sub: "cold_outreach • professional",
    name: "Cold — Detailed Solution",
    email_type: "cold_outreach",
    tone: "professional",
    description: "Full breakdown of problem, solution, and proof points",
    subject: "{[ai: write a clear outcome-focused subject for {{company_name}}]}",
    body: `{{greeting}}

{[ai: reference {{company_name}}'s industry and current workflow challenge]}

{[ai: explain how we solve this step by step and what measurable benefit they get]}

{[ai: include a concrete example or proof point relevant to {{company_name}}]}

{[ai: ask if they'd like a walkthrough or tailored examples]}

Best,
{{sender_first_name}}`,
    body_instruction: "Give a thorough, helpful explanation with concrete value for the recipient.",
  },
  {
    key: "follow_up",
    label: "Follow-Up Check-in",
    sub: "follow_up • friendly",
    name: "Follow-up — New Angle",
    email_type: "follow_up",
    tone: "friendly",
    description: "Follow-up introducing a fresh angle without repeating email 1",
    subject: "{[ai: write a fresh follow-up subject for {{company_name}}]}",
    body: `{{greeting}}

{[ai: write a brief, polite follow-up referencing our prior note without repeating it]}

{[ai: share one additional helpful insight or resource relevant to {{company_name}}]}

{[ai: ask an easy low-pressure reply question]}

Best,
{{sender_first_name}}`,
    body_instruction: "Keep the tone warm and helpful. Bring a new angle compared to the previous email.",
  },
  {
    key: "re_engage",
    label: "Re-engagement Note",
    sub: "re_engagement • casual",
    name: "Re-engagement — Timing Check",
    email_type: "re_engagement",
    tone: "casual",
    description: "Re-open stalled conversations cleanly",
    subject: "Checking back in — {{company_name}}",
    body: `{{greeting}}

{[ai: write a friendly note checking if priorities around our topic have shifted at {{company_name}}]}

{[ai: summarize the key outcome we deliver in plain terms]}

{[ai: ask whether this makes sense to revisit now or later]}

Best,
{{sender_first_name}}`,
    body_instruction: "Friendly and zero-pressure.",
  },
];

const AI_BLOCK_SNIPPETS = [
  { label: "+ AI Hook", snippet: "{[ai: write a personalized opening observation about {{company_name}}]}" },
  { label: "+ AI Value Prop", snippet: "{[ai: explain how our solution helps {{company_name}} solve their challenge]}" },
  { label: "+ AI Case Study", snippet: "{[ai: share a relevant proof point or customer outcome for {{company_name}}]}" },
  { label: "+ AI Follow-Up Angle", snippet: "{[ai: introduce a fresh insight building on our earlier note]}" },
  { label: "+ AI CTA Question", snippet: "{[ai: write a soft, low-friction closing question]}" },
];

const EMAIL_TYPES = ["cold_outreach", "follow_up", "re_engagement", "intro", "custom"];
const TONES = ["professional", "consultative", "friendly", "casual"];

function insertAtCursor(el, text) {
  if (!el) return;
  const start = typeof el.selectionStart === "number" ? el.selectionStart : el.value.length;
  const end = typeof el.selectionEnd === "number" ? el.selectionEnd : el.value.length;
  const before = el.value.slice(0, start);
  const after = el.value.slice(end);
  el.value = before + text + after;
  const pos = start + text.length;
  el.focus();
  el.setSelectionRange?.(pos, pos);
}

export async function renderTemplates(container) {
  let cachedVars = [
    { key: "greeting", label: "Greeting", placeholder: "{{greeting}}" },
    { key: "recipient_first_name", label: "First Name", placeholder: "{{recipient_first_name}}" },
    { key: "company_name", label: "Company", placeholder: "{{company_name}}" },
    { key: "sender_first_name", label: "Sender Name", placeholder: "{{sender_first_name}}" },
    { key: "sender_company", label: "Sender Company", placeholder: "{{sender_company}}" },
    { key: "website_url", label: "Website URL", placeholder: "{{website_url}}" },
  ];
  let cachedDocs = [];

  try {
    const [vRes, dRes] = await Promise.all([
      apiFetch(`/api/templates/variables${qs({ project_id: state.projectId || undefined })}`).catch(() => null),
      apiFetch(`/api/documents/${qs({ active_only: true })}`).catch(() => null),
    ]);
    if (vRes?.variables?.length) {
      const seen = new Set(cachedVars.map((v) => v.key));
      for (const v of vRes.variables) {
        if (v.key && !seen.has(v.key)) {
          seen.add(v.key);
          cachedVars.push(v);
        }
      }
    }
    if (dRes?.documents) cachedDocs = dRes.documents;
  } catch (_) {}

  function builderToolsHtml(prefix, docConfig = {}) {
    const alwaysSet = new Set((docConfig.always_attach || []).map(String));
    const aiSet = new Set((docConfig.ai_pool || []).map(String));
    const aiEnabled = Boolean(docConfig.ai_select_enabled);

    return `
      <div class="tpl-builder-panel" id="${prefix}-builder" style="grid-column:1 / -1">
        <div class="tpl-toolbar-label">AI Blocks — Click to insert into Subject or Body (at cursor)</div>
        <div class="actions-row">
          ${AI_BLOCK_SNIPPETS.map(
            (b, i) => `<button type="button" class="chip-btn chip-ai" data-ai-idx="${i}">${esc(b.label)}</button>`
          ).join("")}
          <button type="button" class="chip-btn chip-ai" id="${prefix}-custom-ai-toggle">+ Custom AI Block…</button>
        </div>
        <div id="${prefix}-custom-ai-box" class="tpl-custom-ai-box hidden">
          <div class="form-group">
            <label>What should AI write?</label>
            <input id="${prefix}-cai-desc" type="text" placeholder="e.g. Explain our audit automation benefit for {{company_name}}" />
          </div>
          <div class="form-group">
            <label>Optional Block Rule</label>
            <input id="${prefix}-cai-rule" type="text" placeholder="e.g. highlight ROI or case study" />
          </div>
          <button type="button" id="${prefix}-cai-insert" class="btn btn-primary btn-sm">Insert AI Block</button>
        </div>

        <div class="tpl-toolbar-label" style="margin-top:4px">Lead &amp; Sender Variables — Click to insert <code>{{var}}</code></div>
        <div class="actions-row">
          ${cachedVars
            .slice(0, 14)
            .map((v) => `<button type="button" class="chip-btn" data-var="${esc(v.placeholder || `{{${v.key}}}`)}" title="${esc(v.label || v.key)}"><code>${esc(v.placeholder || `{{${v.key}}}`)}</code></button>`)
            .join("")}
        </div>
      </div>

      <div class="tpl-builder-panel" style="grid-column:1 / -1">
        <div class="result-header">
          <span class="tpl-toolbar-label">Attached Documents (Optional — sent with emails using this template)</span>
          <label class="checkbox-row" style="font-size:12px"><input id="${prefix}-doc-ai-en" type="checkbox" ${aiEnabled ? "checked" : ""} /> Let AI pick relevant docs</label>
        </div>
        ${
          cachedDocs.length
            ? `<div class="tpl-doc-list">
                ${cachedDocs
                  .map(
                    (d) => `<div class="tpl-doc-row">
                      <div>
                        <strong>${esc(d.name || d.original_filename)}</strong>
                        <span class="stat-sub">(${esc(d.original_filename)})</span>
                      </div>
                      <div class="actions-row">
                        <label class="checkbox-row" style="font-size:11.5px"><input type="checkbox" data-doc-always="${esc(d.id)}" ${alwaysSet.has(String(d.id)) ? "checked" : ""} /> Always Attach</label>
                        <label class="checkbox-row" style="font-size:11.5px"><input type="checkbox" data-doc-pool="${esc(d.id)}" ${aiSet.has(String(d.id)) ? "checked" : ""} /> AI Pool</label>
                      </div>
                    </div>`
                  )
                  .join("")}
              </div>`
            : `<span class="stat-sub">No active documents uploaded yet. Upload PDFs in the <strong>Documents</strong> tab to attach them here.</span>`
        }
      </div>
    `;
  }

  function mountBuilderEvents(rootEl, prefix, subjInput, bodyInput) {
    let activeTarget = bodyInput;
    subjInput.addEventListener("focus", () => { activeTarget = subjInput; });
    bodyInput.addEventListener("focus", () => { activeTarget = bodyInput; });

    rootEl.querySelectorAll(`#${prefix}-builder button[data-ai-idx]`).forEach((btn) => {
      btn.onclick = () => {
        const item = AI_BLOCK_SNIPPETS[Number(btn.dataset.aiIdx)];
        if (item) insertAtCursor(activeTarget, item.snippet);
      };
    });
    rootEl.querySelectorAll(`#${prefix}-builder button[data-var]`).forEach((btn) => {
      btn.onclick = () => insertAtCursor(activeTarget, btn.dataset.var);
    });

    const toggleBtn = rootEl.querySelector(`#${prefix}-custom-ai-toggle`);
    const customBox = rootEl.querySelector(`#${prefix}-custom-ai-box`);
    if (toggleBtn && customBox) {
      toggleBtn.onclick = () => customBox.classList.toggle("hidden");
      rootEl.querySelector(`#${prefix}-cai-insert`).onclick = () => {
        const desc = rootEl.querySelector(`#${prefix}-cai-desc`).value.trim();
        const rule = rootEl.querySelector(`#${prefix}-cai-rule`).value.trim();
        if (!desc) return toast("Enter what AI should write first", "warning");
        const token = rule ? `{[ai: ${desc} || ${rule}]}` : `{[ai: ${desc}]}`;
        insertAtCursor(activeTarget, token);
        rootEl.querySelector(`#${prefix}-cai-desc`).value = "";
        rootEl.querySelector(`#${prefix}-cai-rule`).value = "";
        customBox.classList.add("hidden");
      };
    }
  }

  function collectDocConfig(rootEl, prefix) {
    const always_attach = Array.from(rootEl.querySelectorAll(`input[data-doc-always]:checked`)).map((c) => c.dataset.docAlways);
    const ai_pool = Array.from(rootEl.querySelectorAll(`input[data-doc-pool]:checked`)).map((c) => c.dataset.docPool);
    const ai_select_enabled = Boolean(rootEl.querySelector(`#${prefix}-doc-ai-en`)?.checked);
    return { always_attach, ai_pool, ai_select_enabled, ai_max_attachments: 2 };
  }

  container.innerHTML = `
    <div class="page-header">
      <div>
        <h1>Email Templates</h1>
        <p>Build templates visually with starter cards, clickable <code>{[ai: ...]}</code> blocks, <code>{{variable}}</code> chips, and attached documents.</p>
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

        <div class="tpl-toolbar-label" style="margin-bottom:6px">Quick Starter Cards (Click to load structure)</div>
        <div class="tpl-preset-grid">
          ${STARTER_PRESETS.map(
            (p) => `<button type="button" class="tpl-preset-card" data-preset="${p.key}">
              <strong>${esc(p.label)}</strong>
              <span>${esc(p.sub)}</span>
            </button>`
          ).join("")}
        </div>

        <form id="tpl-form" class="form-grid">
          <div class="form-group"><label>Name*</label><input id="tf-name" required placeholder="Cold — Insight Led" /></div>
          <div class="form-group">
            <label>Email Type</label>
            <select id="tf-type">
              ${EMAIL_TYPES.map((et) => `<option value="${et}">${et}</option>`).join("")}
            </select>
          </div>
          <div class="form-group">
            <label>Tone</label>
            <select id="tf-tone">
              ${TONES.map((tn) => `<option value="${tn}">${tn}</option>`).join("")}
            </select>
          </div>
          <div class="form-group"><label>Project ID (empty = org-wide)</label><input id="tf-pid" value="${esc(state.projectId)}" /></div>
          <div class="form-group"><label>Person Name (Optional — e.g. Gokul)</label><input id="tf-sender-name" placeholder="Leave blank to use default sender" /></div>
          <div class="form-group"><label>Company Name (Optional — e.g. Tech or Automation)</label><input id="tf-company" placeholder="Leave blank to use default Soul company" /></div>
          <div class="form-group" style="grid-column:1 / -1"><label>Description (used by AI selector)</label><input id="tf-desc" placeholder="Best for SaaS / B2B leads..." /></div>
          ${builderToolsHtml("tf")}
          <div class="form-group" style="grid-column:1 / -1"><label>Subject*</label><input id="tf-subj" required value="{[ai: write a specific subject hook]} — {{company_name}}" /></div>
          <div class="form-group" style="grid-column:1 / -1"><label>Body*</label><textarea id="tf-body" rows="7" required>{{greeting}}

{[ai: write a value proposition tailored to {{company_name}}]}

{[ai: write a soft, low-friction CTA]}

Best,
{{sender_first_name}}</textarea></div>
          <div class="form-group" style="grid-column:1 / -1"><label>Global Body Instruction (Optional — no word limit required)</label><input id="tf-instr" placeholder="e.g. Write clearly in natural conversational paragraphs, avoid hype" /></div>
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

  mountBuilderEvents(
    container,
    "tf",
    document.getElementById("tf-subj"),
    document.getElementById("tf-body")
  );

  container.querySelectorAll("button[data-preset]").forEach((btn) => {
    btn.onclick = () => {
      const p = STARTER_PRESETS.find((x) => x.key === btn.dataset.preset);
      if (!p) return;
      document.getElementById("tf-name").value = p.name;
      document.getElementById("tf-type").value = p.email_type;
      document.getElementById("tf-tone").value = p.tone;
      document.getElementById("tf-desc").value = p.description;
      document.getElementById("tf-subj").value = p.subject;
      document.getElementById("tf-body").value = p.body;
      document.getElementById("tf-instr").value = p.body_instruction;
      toast(`Loaded "${p.label}" starter card`, "info");
    };
  });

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
                      ${t.document_config?.sender_name ? `<span class="badge badge-green" style="margin-left:6px">${esc(t.document_config.sender_name)}</span>` : ""}
                      ${t.document_config?.company_name ? `<span class="badge badge-blue" style="margin-left:6px">${esc(t.document_config.company_name)}</span>` : ""}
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
    const docCfg = t.document_config || {};
    const wrap = document.createElement("div");
    wrap.innerHTML = `
      <div class="form-grid" style="margin-bottom:10px">
        <div class="form-group"><label>Name</label><input id="et-name" value="${esc(t.name)}" /></div>
        <div class="form-group">
          <label>Email Type</label>
          <select id="et-type">
            ${EMAIL_TYPES.map((et) => `<option value="${et}" ${t.email_type === et ? "selected" : ""}>${et}</option>`).join("")}
          </select>
        </div>
        <div class="form-group">
          <label>Tone</label>
          <select id="et-tone">
            ${TONES.map((tn) => `<option value="${tn}" ${t.tone === tn ? "selected" : ""}>${tn}</option>`).join("")}
          </select>
        </div>
        <div class="form-group"><label>Person Name (Optional — e.g. Gokul)</label><input id="et-sender-name" value="${esc(docCfg.sender_name || "")}" placeholder="Leave blank to use default sender" /></div>
        <div class="form-group"><label>Company Name (Optional — e.g. Tech or Automation)</label><input id="et-company" value="${esc(docCfg.company_name || "")}" placeholder="Leave blank to use default Soul company" /></div>
        <div class="form-group" style="grid-column:1 / -1"><label>Description (used by AI selector)</label><input id="et-desc" value="${esc(t.description || "")}" /></div>
        ${builderToolsHtml("et", docCfg)}
      </div>
      <div class="form-group" style="margin-bottom:10px"><label>Subject</label><input id="et-subj" value="${esc(t.subject)}" /></div>
      <div class="form-group" style="margin-bottom:10px"><label>Body</label><textarea id="et-body" rows="8">${esc(t.body)}</textarea></div>
      <div class="form-group" style="margin-bottom:10px"><label>Global Body Instruction (Optional — no word limit required)</label><input id="et-instr" value="${esc(docCfg.body_instruction || "")}" /></div>
      <button id="et-save" class="btn btn-primary btn-sm">Save Changes</button>
    `;
    openModal(`Edit Template — ${t.name}`, wrap);
    mountBuilderEvents(wrap, "et", wrap.querySelector("#et-subj"), wrap.querySelector("#et-body"));
    wrap.querySelector("#et-save").onclick = async () => {
      try {
        await apiFetch(`/api/templates/${t.id}`, {
          method: "PUT",
          body: {
            name: wrap.querySelector("#et-name").value,
            email_type: wrap.querySelector("#et-type").value,
            tone: wrap.querySelector("#et-tone").value,
            description: wrap.querySelector("#et-desc").value,
            subject: wrap.querySelector("#et-subj").value,
            body: wrap.querySelector("#et-body").value,
            sender_name: wrap.querySelector("#et-sender-name").value.trim(),
            company_name: wrap.querySelector("#et-company").value.trim(),
            body_instruction: wrap.querySelector("#et-instr").value.trim(),
            document_config: collectDocConfig(wrap, "et"),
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
          sender_name: document.getElementById("tf-sender-name").value.trim(),
          company_name: document.getElementById("tf-company").value.trim(),
          body_instruction: document.getElementById("tf-instr").value.trim(),
          document_config: collectDocConfig(container, "tf"),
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
