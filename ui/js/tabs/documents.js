import { apiFetch, apiPrefix, state, qs, toast, esc, statusBadge, openModal, closeModal } from "../api.js";

export async function renderDocuments(container) {
  container.innerHTML = `
    <div class="page-header">
      <div>
        <h1>Documents &amp; AI Attachments</h1>
        <p>Upload sales collateral (PDF, DOCX, XLSX, CSV, images), set <code>use_when</code> rules, and test AI attachment matching.</p>
      </div>
      <div class="actions-row">
        <button id="doc-reload-btn" class="btn btn-primary btn-sm">↻ Reload</button>
      </div>
    </div>

    <div class="grid-2">
      <div class="card">
        <div class="card-header">
          <h3 class="card-title">Upload Document</h3>
          <span class="badge badge-blue">POST /api/documents/upload</span>
        </div>
        <form id="doc-upload-form" class="form-grid">
          <div class="form-group"><label>Name*</label><input id="du-name" required placeholder="Enterprise Case Study" /></div>
          <div class="form-group"><label>Tags (comma-separated)</label><input id="du-tags" placeholder="saas, healthcare, enterprise" /></div>
          <div class="form-group" style="grid-column:1 / -1"><label>Description</label><input id="du-desc" placeholder="2-page ROI breakdown for enterprise teams" /></div>
          <div class="form-group" style="grid-column:1 / -1"><label>Use When (AI instruction)</label><input id="du-when" placeholder="Attach when prospect is in healthcare or enterprise tier" /></div>
          <div class="form-group"><label>Project IDs (comma-separated, blank = org-wide)</label><input id="du-pids" value="${esc(state.projectId)}" /></div>
          <div class="form-group"><label>Template ID (optional)</label><input id="du-tid" /></div>
          <div class="form-group" style="grid-column:1 / -1"><label>Local File Upload (max 10MB)</label><input id="du-file" type="file" /></div>
          <div class="actions-row" style="grid-column:1 / -1">
            <button type="submit" class="btn btn-primary btn-sm">⬆ Upload Document</button>
          </div>
        </form>
      </div>

      <div class="card">
        <div class="card-header">
          <h3 class="card-title">Test AI Attachment Selection</h3>
          <span class="badge badge-blue">POST /api/documents/ai-select</span>
        </div>
        <form id="doc-ai-form" class="form-grid">
          <div class="form-group" style="grid-column:1 / -1"><label>Email Subject</label><input id="da-subj" value="Scaling healthcare operations" /></div>
          <div class="form-group" style="grid-column:1 / -1"><label>Email Body</label><textarea id="da-body" rows="3">Hi Sarah, we help healthcare enterprises streamline patient workflows.</textarea></div>
          <div class="form-group" style="grid-column:1 / -1"><label>Recipient Data (JSON)</label><textarea id="da-recip" class="mono" rows="3">{"industry": "healthcare", "company_size": "enterprise"}</textarea></div>
          <div class="form-group"><label>Max Attachments</label><input id="da-max" type="number" value="2" min="1" max="5" /></div>
          <div class="actions-row" style="align-self:end">
            <button type="submit" class="btn btn-primary btn-sm">🤖 Run Selection</button>
          </div>
        </form>
        <div id="da-out" style="margin-top:10px"></div>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        <h3 class="card-title">Uploaded Documents</h3>
        <input id="doc-filter-tid" type="text" style="width:220px" placeholder="Filter by Template ID (optional)" />
      </div>
      <div id="doc-list" class="empty-state">Loading documents…</div>
    </div>
  `;

  async function loadDocs() {
    const box = document.getElementById("doc-list");
    const template_id = document.getElementById("doc-filter-tid").value.trim();
    try {
      const res = await apiFetch(`/api/documents${qs({ project_id: state.projectId, template_id })}`);
      const docs = res.documents || [];
      if (!docs.length) {
        box.innerHTML = `<div class="empty-state">No documents uploaded yet.</div>`;
        return;
      }
      box.innerHTML = `
        <div class="table-wrap">
          <table>
            <thead><tr><th>Name / File</th><th>Tags &amp; Use When</th><th>Scope</th><th>AI</th><th>Actions</th></tr></thead>
            <tbody>
              ${docs
                .map(
                  (d) => `<tr>
                    <td>
                      <strong>${esc(d.name)}</strong><br/>
                      <span class="stat-sub">${esc(d.original_filename)} (${Math.round((d.file_size || 0) / 1024)} KB)</span>
                    </td>
                    <td>
                      <div>${(d.tags || []).map((t) => `<span class="badge">${esc(t)}</span>`).join(" ") || "—"}</div>
                      <div class="stat-sub">${esc(d.use_when || d.description || "")}</div>
                    </td>
                    <td>${(d.project_ids || []).length ? `${d.project_ids.length} project(s)` : "Org-wide"}</td>
                    <td>${d.ai_selectable ? statusBadge("active") : statusBadge("paused")}</td>
                    <td>
                      <div class="actions-row">
                        <button class="btn btn-xs" data-act="dl" data-id="${d.id}">Download</button>
                        <button class="btn btn-xs" data-act="edit" data-id="${d.id}">Edit</button>
                        <button class="btn btn-xs btn-danger" data-act="del" data-id="${d.id}">Del</button>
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
        const d = docs.find((x) => String(x.id) === id);
        btn.onclick = async () => {
          if (act === "dl") await downloadDoc(d);
          if (act === "edit") openEditDoc(d);
          if (act === "del") {
            if (!confirm(`Delete "${d.name}"?`)) return;
            await apiFetch(`/api/documents/${id}`, { method: "DELETE" });
            toast("Document deleted", "success");
            loadDocs();
          }
        };
      });
    } catch (e) {
      box.innerHTML = `<div class="empty-state">${esc(e.message)}</div>`;
    }
  }

  async function downloadDoc(d) {
    try {
      const res = await fetch(`${apiPrefix()}/api/documents/${d.id}/download`, {
        headers: state.token ? { Authorization: `Bearer ${state.token}` } : {},
      });
      if (!res.ok) throw new Error(`Download failed (HTTP ${res.status})`);
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = d.original_filename || d.name;
      a.click();
      URL.revokeObjectURL(url);
    } catch (e) { toast(e.message, "error"); }
  }

  function openEditDoc(d) {
    const wrap = document.createElement("div");
    wrap.innerHTML = `
      <div class="form-group" style="margin-bottom:10px"><label>Name</label><input id="ed-name" value="${esc(d.name)}" /></div>
      <div class="form-group" style="margin-bottom:10px"><label>Description</label><input id="ed-desc" value="${esc(d.description || "")}" /></div>
      <div class="form-group" style="margin-bottom:10px"><label>Tags (comma-separated)</label><input id="ed-tags" value="${esc((d.tags || []).join(", "))}" /></div>
      <div class="form-group" style="margin-bottom:10px"><label>Use When</label><textarea id="ed-when" rows="3">${esc(d.use_when || "")}</textarea></div>
      <label class="checkbox-row" style="margin-bottom:12px"><input id="ed-ai" type="checkbox" ${d.ai_selectable ? "checked" : ""} /> AI Selectable</label>
      <button id="ed-save" class="btn btn-primary btn-sm">Save Document</button>
    `;
    openModal(`Edit Document — ${d.name}`, wrap);
    wrap.querySelector("#ed-save").onclick = async () => {
      try {
        await apiFetch(`/api/documents/${d.id}`, {
          method: "PUT",
          body: {
            name: wrap.querySelector("#ed-name").value,
            description: wrap.querySelector("#ed-desc").value,
            tags: wrap.querySelector("#ed-tags").value.split(",").map((s) => s.trim()).filter(Boolean),
            use_when: wrap.querySelector("#ed-when").value,
            ai_selectable: wrap.querySelector("#ed-ai").checked,
          },
        });
        toast("Document updated", "success");
        closeModal();
        loadDocs();
      } catch (e) { toast(e.message, "error"); }
    };
  }

  document.getElementById("doc-upload-form").onsubmit = async (ev) => {
    ev.preventDefault();
    const fileInput = document.getElementById("du-file");
    if (!fileInput.files.length) return toast("Select a file to upload", "warning");
    const fd = new FormData();
    fd.append("file", fileInput.files[0]);
    fd.append("name", document.getElementById("du-name").value.trim());
    fd.append("description", document.getElementById("du-desc").value.trim());
    fd.append("tags", document.getElementById("du-tags").value.trim());
    fd.append("use_when", document.getElementById("du-when").value.trim());
    fd.append("project_ids", document.getElementById("du-pids").value.trim());
    const tid = document.getElementById("du-tid").value.trim();
    if (tid) fd.append("template_id", tid);

    try {
      await apiFetch("/api/documents/upload", { method: "POST", body: fd, isFormData: true });
      toast("Document uploaded!", "success");
      ev.target.reset();
      loadDocs();
    } catch (e) { toast(e.message, "error"); }
  };

  document.getElementById("doc-ai-form").onsubmit = async (ev) => {
    ev.preventDefault();
    try {
      const recipient_data = JSON.parse(document.getElementById("da-recip").value || "{}");
      const res = await apiFetch("/api/documents/ai-select", {
        method: "POST",
        body: {
          email_subject: document.getElementById("da-subj").value,
          email_body: document.getElementById("da-body").value,
          recipient_data,
          max_attachments: Number(document.getElementById("da-max").value) || 2,
        },
      });
      document.getElementById("da-out").innerHTML = `<pre class="json-box">${esc(JSON.stringify(res, null, 2))}</pre>`;
    } catch (e) { toast(e.message, "error"); }
  };

  document.getElementById("doc-reload-btn").onclick = loadDocs;
  document.getElementById("doc-filter-tid").onchange = loadDocs;
  if (state.token) await loadDocs();
}
