import { apiFetch, state, qs, toast, esc, statusBadge, fmtDate, openModal, closeModal } from "../api.js";
import { renderKvGrid } from "../renderers.js";

export async function renderLeads(container) {
  container.innerHTML = `
    <div class="page-header">
      <div>
        <h1>Leads &amp; Contacts (Standalone)</h1>
        <p>Manage recipient contacts locally without an external CRM. Supports country/timezone windows, consent, and reply status.</p>
      </div>
      <div class="actions-row">
        <button id="ld-reload-btn" class="btn btn-primary btn-sm">↻ Reload Leads</button>
      </div>
    </div>

    <div class="grid-2">
      <div class="card">
        <div class="card-header">
          <h3 class="card-title">Add / Update Lead</h3>
          <span class="badge badge-blue">POST /api/leads/</span>
        </div>
        <form id="ld-create-form" class="form-grid">
          <div class="form-group"><label>Email*</label><input id="ld-email" type="email" required placeholder="lead@company.com" /></div>
          <div class="form-group"><label>Name</label><input id="ld-name" type="text" placeholder="Sarah Chen" /></div>
          <div class="form-group"><label>Company</label><input id="ld-company" type="text" placeholder="Acme Corp" /></div>
          <div class="form-group"><label>Country (e.g. USA, UK, IN)</label><input id="ld-country" type="text" placeholder="USA" /></div>
          <div class="form-group"><label>Timezone (Optional)</label><input id="ld-tz" type="text" placeholder="America/New_York" /></div>
          <div class="actions-row" style="align-self:end">
            <label class="checkbox-row"><input id="ld-consent" type="checkbox" checked /> Opt-in Consent</label>
            <button type="submit" class="btn btn-primary btn-sm">+ Save Lead</button>
          </div>
        </form>
      </div>

      <div class="card">
        <div class="card-header">
          <h3 class="card-title">Bulk Import Leads (Excel / CSV)</h3>
          <span class="badge badge-blue">POST /api/leads/import-file</span>
        </div>
        <div class="form-group" style="margin-bottom:10px">
          <label>Upload Excel (.xlsx) or CSV (.csv) File — headers: email, name, company, country (plus optional columns)</label>
          <div class="actions-row">
            <input id="ld-file" type="file" accept=".xlsx,.csv" style="flex:1;min-width:200px" />
            <button id="ld-file-btn" type="button" class="btn btn-primary btn-sm">⬆ Upload &amp; Import</button>
          </div>
        </div>
        <hr class="section-divider" />
        <div class="form-group" style="margin-bottom:10px">
          <label>Or Paste CSV Lines (email, name, company, country)</label>
          <textarea id="ld-bulk-txt" rows="3" placeholder="john@acme.com, John Doe, Acme, USA&#10;anna@ukcorp.co.uk, Anna Smith, UKCorp, UK"></textarea>
        </div>
        <button id="ld-bulk-btn" class="btn btn-sm">Import Pasted Lines</button>
        <div id="ld-import-out" style="margin-top:10px"></div>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        <h3 class="card-title">Saved Leads</h3>
      </div>
      <div id="ld-list" class="empty-state">Loading leads…</div>
    </div>
  `;

  async function loadLeads() {
    const box = document.getElementById("ld-list");
    try {
      const data = await apiFetch(`/api/leads/${qs({ project_id: state.projectId })}`);
      const leads = data.leads || [];
      if (!leads.length) {
        box.innerHTML = `<div class="empty-state">No leads saved yet. Add one above or create a Manual Draft in Emails &amp; AI Gen.</div>`;
        return;
      }
      box.innerHTML = `
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Lead</th>
                <th>Company</th>
                <th>Country / Timezone</th>
                <th>Consent / Reply</th>
                <th>Added</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody>
              ${leads
                .map(
                  (l) => `<tr>
                    <td><strong>${esc(l.name || l.email)}</strong><br/><span class="stat-sub">${esc(l.email)}</span></td>
                    <td>${esc(l.company_name || "—")}</td>
                    <td>${esc(l.country || "—")}<br/><span class="stat-sub">${esc(l.timezone || "Auto")}</span></td>
                    <td>
                      ${l.consent ? statusBadge("verified") : statusBadge("inactive")}
                      ${l.replied ? `<span class="badge badge-green">replied</span>` : ""}
                    </td>
                    <td><span class="stat-sub">${fmtDate(l.created_at)}</span></td>
                    <td>
                      <div class="actions-row">
                        <button class="btn btn-xs" data-act="edit" data-id="${l.id}" title="Edit Lead Details">✎ Edit</button>
                        <button class="btn btn-xs" data-act="toggle-reply" data-id="${l.id}" data-rep="${l.replied}">${l.replied ? "Unmark Replied" : "Mark Replied"}</button>
                        <button class="btn btn-xs btn-danger" data-act="del" data-id="${l.id}">Delete</button>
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
        const lead = leads.find((x) => String(x.id) === id);
        btn.onclick = async () => {
          try {
            if (act === "edit" && lead) {
              openEditLeadModal(lead);
            } else if (act === "toggle-reply") {
              const nextVal = btn.dataset.rep !== "true";
              await apiFetch(`/api/leads/${id}`, { method: "PATCH", body: { replied: nextVal } });
              toast(`Lead marked ${nextVal ? "replied" : "unreplied"}`, "success");
              loadLeads();
            } else if (act === "del") {
              await apiFetch(`/api/leads/${id}`, { method: "DELETE" });
              toast("Lead deleted", "success");
              loadLeads();
            }
          } catch (err) {
            toast(err.message, "error");
          }
        };
      });
    } catch (err) {
      box.innerHTML = `<div class="empty-state">${esc(err.message)}</div>`;
    }
  }

  function openEditLeadModal(lead) {
    const wrap = document.createElement("div");
    wrap.innerHTML = `
      <form id="el-form">
        <div class="form-grid" style="margin-bottom:12px">
          <div class="form-group"><label>Email*</label><input id="el-email" type="email" required value="${esc(lead.email)}" /></div>
          <div class="form-group"><label>Name</label><input id="el-name" type="text" value="${esc(lead.name || "")}" /></div>
          <div class="form-group"><label>Company</label><input id="el-company" type="text" value="${esc(lead.company_name || "")}" /></div>
          <div class="form-group"><label>Country</label><input id="el-country" type="text" value="${esc(lead.country || "")}" /></div>
          <div class="form-group"><label>Timezone</label><input id="el-tz" type="text" placeholder="Auto" value="${esc(lead.timezone || "")}" /></div>
          <div class="actions-row" style="align-self:end">
            <label class="checkbox-row"><input id="el-consent" type="checkbox" ${lead.consent ? "checked" : ""} /> Opt-in Consent</label>
          </div>
        </div>
        <div class="actions-row">
          <button type="submit" class="btn btn-primary btn-sm">Save Changes</button>
          <button type="button" id="el-cancel" class="btn btn-sm">Cancel</button>
        </div>
      </form>
    `;
    openModal(`Edit Lead — ${lead.name || lead.email}`, wrap);
    wrap.querySelector("#el-cancel").onclick = closeModal;
    wrap.querySelector("#el-form").onsubmit = async (ev) => {
      ev.preventDefault();
      try {
        await apiFetch(`/api/leads/${lead.id}`, {
          method: "PATCH",
          body: {
            email: wrap.querySelector("#el-email").value.trim(),
            name: wrap.querySelector("#el-name").value.trim(),
            company_name: wrap.querySelector("#el-company").value.trim(),
            country: wrap.querySelector("#el-country").value.trim(),
            timezone: wrap.querySelector("#el-tz").value.trim(),
            consent: wrap.querySelector("#el-consent").checked,
          },
        });
        toast("Lead updated", "success");
        closeModal();
        loadLeads();
      } catch (err) {
        toast(err.message, "error");
      }
    };
  }

  document.getElementById("ld-create-form").onsubmit = async (e) => {
    e.preventDefault();
    try {
      await apiFetch("/api/leads/", {
        method: "POST",
        body: {
          email: document.getElementById("ld-email").value.trim(),
          name: document.getElementById("ld-name").value.trim(),
          company_name: document.getElementById("ld-company").value.trim(),
          country: document.getElementById("ld-country").value.trim(),
          timezone: document.getElementById("ld-tz").value.trim(),
          consent: document.getElementById("ld-consent").checked,
          project_id: state.projectId || null,
        },
      });
      toast("Lead saved", "success");
      document.getElementById("ld-create-form").reset();
      document.getElementById("ld-consent").checked = true;
      loadLeads();
    } catch (err) {
      toast(err.message, "error");
    }
  };

  function showImportSummary(res, title) {
    document.getElementById("ld-import-out").innerHTML = `
      <div class="result-panel">
        <div class="result-header">
          <strong>${esc(title)}</strong>
          <span class="badge ${res.imported ? "badge-green" : "badge-yellow"}">${res.imported ?? 0} Imported</span>
        </div>
        ${renderKvGrid([
          ["File", res.filename || "Pasted lines"],
          ["Imported / Updated", res.imported ?? 0],
          ["Queued for AI Draft", res.queued ?? 0],
          ["Skipped / Duplicates", res.skipped ?? 0],
          ["Invalid Rows", res.invalid ?? 0],
        ])}
      </div>
    `;
  }

  document.getElementById("ld-file-btn").onclick = async () => {
    const inp = document.getElementById("ld-file");
    if (!inp.files.length) return toast("Select an .xlsx or .csv file first", "warning");
    const fd = new FormData();
    fd.append("file", inp.files[0]);
    if (state.projectId) fd.append("project_id", state.projectId);
    try {
      const res = await apiFetch("/api/leads/import-file", { method: "POST", body: fd, isFormData: true });
      showImportSummary(res, "Spreadsheet Import Complete");
      toast(`Imported ${res.imported} lead(s), queued ${res.queued ?? 0} for AI draft`, "success");
      inp.value = "";
      loadLeads();
    } catch (err) {
      toast(err.message, "error");
    }
  };

  document.getElementById("ld-bulk-btn").onclick = async () => {
    const raw = document.getElementById("ld-bulk-txt").value.trim();
    if (!raw) return toast("Paste CSV lines first", "warning");
    const leads = raw
      .split(/\r?\n/)
      .map((line) => line.split(",").map((s) => s.trim()))
      .filter((parts) => parts[0] && parts[0].includes("@"))
      .map((parts) => ({
        email: parts[0],
        name: parts[1] || "",
        company_name: parts[2] || "",
        country: parts[3] || "",
        consent: true,
      }));
    if (!leads.length) return toast("No valid email rows found", "warning");
    try {
      const res = await apiFetch("/api/leads/import", {
        method: "POST",
        body: { project_id: state.projectId || null, leads },
      });
      showImportSummary(res, "Bulk Paste Import Complete");
      toast(`Imported ${res.imported} lead(s) (skipped ${res.skipped})`, "success");
      document.getElementById("ld-bulk-txt").value = "";
      loadLeads();
    } catch (err) {
      toast(err.message, "error");
    }
  };

  document.getElementById("ld-reload-btn").onclick = loadLeads;
  if (state.token) await loadLeads();
}
