import { apiFetch, state, qs, toast, esc, fmtDate, statusBadge } from "../api.js";

export async function renderPolicy(container) {
  container.innerHTML = `
    <div class="page-header">
      <div>
        <h1>Policy, Suppressions &amp; Domain Health</h1>
        <p>Configure campaign/org policies (auto-approve, windows, rate limits, rotation, tracking, guardrails), apply presets, and manage suppressions.</p>
      </div>
      <div class="actions-row">
        <button id="pol-load-btn" class="btn btn-primary btn-sm">↻ Reload Policy</button>
      </div>
    </div>

    <div class="grid-2">
      <div class="card">
        <div class="card-header">
          <h3 class="card-title">Presets &amp; Copy Policy</h3>
          <span class="badge badge-blue">/api/policy/presets</span>
        </div>
        <div class="form-grid" style="margin-bottom:10px">
          <div class="form-group">
            <label>Preset</label>
            <select id="pol-preset-sel"></select>
          </div>
          <div class="form-group">
            <label>Target Project ID*</label>
            <input id="pol-preset-pid" value="${esc(state.projectId)}" placeholder="Campaign UUID" />
          </div>
        </div>
        <div class="actions-row" style="margin-bottom:14px">
          <button id="pol-apply-preset" class="btn btn-primary btn-sm">Apply Preset to Campaign</button>
        </div>
        <hr style="border:none;border-top:1px solid var(--border);margin:12px 0" />
        <div class="form-grid" style="margin-bottom:10px">
          <div class="form-group"><label>Copy From Project ID</label><input id="pol-copy-src" placeholder="Source UUID" /></div>
          <div class="form-group"><label>Copy To Project ID</label><input id="pol-copy-dst" value="${esc(state.projectId)}" placeholder="Target UUID" /></div>
        </div>
        <button id="pol-copy-btn" class="btn btn-sm">Copy Campaign Policy</button>
      </div>

      <div class="card">
        <div class="card-header">
          <h3 class="card-title">Suppression List (Bounces / Opt-Outs)</h3>
          <span class="badge badge-blue">/api/policy/suppressions</span>
        </div>
        <form id="sup-form" class="form-grid" style="margin-bottom:12px">
          <div class="form-group"><label>Email*</label><input id="sup-email" type="email" required placeholder="blocked@domain.com" /></div>
          <div class="form-group">
            <label>Reason</label>
            <select id="sup-reason">
              <option value="manual">manual</option>
              <option value="unsubscribe">unsubscribe</option>
              <option value="bounce">bounce</option>
              <option value="complaint">complaint</option>
            </select>
          </div>
          <div class="actions-row" style="align-self:end">
            <button type="submit" class="btn btn-danger btn-sm">+ Suppress Email</button>
          </div>
        </form>
        <div id="sup-list" class="empty-state">Loading suppressions…</div>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        <h3 class="card-title">Deliverability &amp; Anti-Spam Controls (Phases 1–5)</h3>
        <button id="pol-save-visual" class="btn btn-primary btn-sm">Save Deliverability Settings</button>
      </div>
      <div class="form-grid">
        <label class="checkbox-row"><input id="pd-spam-en" type="checkbox" /> Pre-Send Spam Linter (Phase 1)</label>
        <div class="form-group"><label>Max Spam Score (0–100)</label><input id="pd-spam-max" type="number" min="10" max="100" value="60" /></div>
        <label class="checkbox-row"><input id="pd-unsub" type="checkbox" /> RFC 8058 Unsubscribe Link &amp; Header (Phase 2)</label>
        <label class="checkbox-row"><input id="pd-req-dns" type="checkbox" /> Require DNS Verification (Phase 3)</label>
        <label class="checkbox-row"><input id="pd-bl-chk" type="checkbox" /> Block Blacklisted Domains (Phase 3)</label>
        <div class="form-group"><label>Max Bounce Rate %</label><input id="pd-max-bounce" type="number" step="0.5" value="5" /></div>
        <div class="form-group"><label>Max Complaint Rate %</label><input id="pd-max-comp" type="number" step="0.05" value="0.1" /></div>
        <label class="checkbox-row"><input id="pd-verify-mx" type="checkbox" /> Verify Recipient MX (Phase 4)</label>
        <label class="checkbox-row"><input id="pd-block-disp" type="checkbox" /> Block Disposable Domains (Phase 4)</label>
        <label class="checkbox-row"><input id="pd-block-role" type="checkbox" /> Block Role Emails (info@/sales@)</label>
        <label class="checkbox-row"><input id="pd-plain" type="checkbox" /> Plain-Text Cold Mode (Phase 5)</label>
        <label class="checkbox-row"><input id="pd-align" type="checkbox" /> Require Aligned Tracking Domain (Phase 5)</label>
        <div class="form-group"><label>Custom Tracking Domain</label><input id="pd-track-dom" type="text" placeholder="https://track.yourdomain.com" /></div>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        <h3 class="card-title">Effective Policy JSON (${state.projectId ? `Campaign ${state.projectId.slice(0, 8)}` : "Org-Wide"})</h3>
        <div class="actions-row">
          <label class="checkbox-row"><input id="pol-strict" type="checkbox" /> Strict mode</label>
          <button id="pol-save-btn" class="btn btn-success btn-sm">Save Policy JSON</button>
        </div>
      </div>
      <textarea id="pol-json" class="mono" rows="18"></textarea>
    </div>

    <div class="card">
      <div class="card-header">
        <h3 class="card-title">Domain Health Snapshots</h3>
        <span class="badge badge-blue">GET /api/policy/health</span>
      </div>
      <div id="pol-health" class="empty-state">Loading snapshots…</div>
    </div>
  `;

  async function loadAll() {
    if (!state.token) return;
    try {
      const strict = document.getElementById("pol-strict").checked;
      const [policy, presets, sups, health] = await Promise.all([
        apiFetch(`/api/policy/${qs({ project_id: state.projectId })}`, {
          headers: strict ? { "x-strict-mode": "true" } : {},
        }),
        apiFetch("/api/policy/presets"),
        apiFetch(`/api/policy/suppressions${qs({ project_id: state.projectId })}`),
        apiFetch("/api/policy/health"),
      ]);

      document.getElementById("pol-json").value = JSON.stringify(policy, null, 2);
      const cr = policy.content_rules || {};
      const tr = policy.tracking || {};
      const dg = policy.deliverability_guardrails || {};
      document.getElementById("pd-spam-en").checked = cr.spam_check_enabled !== false;
      document.getElementById("pd-spam-max").value = cr.max_spam_score ?? 60;
      document.getElementById("pd-unsub").checked = tr.unsubscribe_link !== false;
      document.getElementById("pd-req-dns").checked = Boolean(dg.require_dns_verification);
      document.getElementById("pd-bl-chk").checked = dg.blacklist_check_enabled !== false;
      document.getElementById("pd-max-bounce").value = dg.max_bounce_rate_percent ?? 5;
      document.getElementById("pd-max-comp").value = dg.max_complaint_rate_percent ?? 0.1;
      document.getElementById("pd-verify-mx").checked = dg.verify_recipient_mx !== false;
      document.getElementById("pd-block-disp").checked = dg.block_disposable_emails !== false;
      document.getElementById("pd-block-role").checked = Boolean(dg.block_role_emails);
      document.getElementById("pd-plain").checked = Boolean(cr.plain_text_only);
      document.getElementById("pd-align").checked = Boolean(tr.require_aligned_tracking_domain);
      document.getElementById("pd-track-dom").value = tr.tracking_domain || "";

      document.getElementById("pol-preset-sel").innerHTML = (presets.presets || [])
        .map((p) => `<option value="${esc(p.id)}">${esc(p.label)} — ${esc(p.description)}</option>`)
        .join("");

      const supRows = sups.suppressions || [];
      document.getElementById("sup-list").innerHTML = supRows.length
        ? `<div class="table-wrap"><table>
            <thead><tr><th>Email</th><th>Reason</th><th>Scope</th><th>Created</th><th></th></tr></thead>
            <tbody>${supRows
              .map(
                (s) => `<tr>
                  <td>${esc(s.email)}</td>
                  <td><span class="badge badge-red">${esc(s.reason)}</span></td>
                  <td>${esc(s.scope)}</td>
                  <td><span class="stat-sub">${fmtDate(s.created_at)}</span></td>
                  <td><button class="btn btn-xs btn-danger" data-del-sup="${s.id}">Remove</button></td>
                </tr>`
              )
              .join("")}</tbody></table></div>`
        : `<div class="empty-state">No suppressed emails.</div>`;

      document.querySelectorAll("button[data-del-sup]").forEach((btn) => {
        btn.onclick = async () => {
          await apiFetch(`/api/policy/suppressions/${btn.dataset.delSup}`, { method: "DELETE" });
          toast("Suppression removed", "success");
          loadAll();
        };
      });

      const snaps = health.snapshots || [];
      document.getElementById("pol-health").innerHTML = snaps.length
        ? `<div class="table-wrap"><table>
            <thead><tr><th>Domain</th><th>Score</th><th>SPF</th><th>DKIM</th><th>DMARC</th><th>Blacklist</th><th>Bounce %</th><th>Complaint %</th><th>At</th></tr></thead>
            <tbody>${snaps
              .map(
                (h) => `<tr>
                  <td><strong>${esc(h.domain)}</strong></td>
                  <td>${h.health_score}</td>
                  <td>${esc(h.spf_status)}</td>
                  <td>${esc(h.dkim_status)}</td>
                  <td>${esc(h.dmarc_status)}</td>
                  <td>${statusBadge(h.blacklist_status === "blacklisted" ? "failed" : "active")} <span class="stat-sub">${esc(h.blacklist_status || "clean")}</span></td>
                  <td>${h.bounce_rate}%</td>
                  <td>${h.complaint_rate}%</td>
                  <td><span class="stat-sub">${fmtDate(h.created_at)}</span></td>
                </tr>`
              )
              .join("")}</tbody></table></div>`
        : `<div class="empty-state">No domain health snapshots recorded yet.</div>`;
    } catch (e) { toast(e.message, "error"); }
  }

  document.getElementById("pol-save-visual").onclick = async () => {
    try {
      const parsed = JSON.parse(document.getElementById("pol-json").value || "{}");
      parsed.content_rules = {
        ...(parsed.content_rules || {}),
        spam_check_enabled: document.getElementById("pd-spam-en").checked,
        max_spam_score: Number(document.getElementById("pd-spam-max").value) || 60,
        plain_text_only: document.getElementById("pd-plain").checked,
      };
      parsed.tracking = {
        ...(parsed.tracking || {}),
        unsubscribe_link: document.getElementById("pd-unsub").checked,
        require_aligned_tracking_domain: document.getElementById("pd-align").checked,
        tracking_domain: document.getElementById("pd-track-dom").value.trim(),
      };
      parsed.deliverability_guardrails = {
        ...(parsed.deliverability_guardrails || {}),
        require_dns_verification: document.getElementById("pd-req-dns").checked,
        blacklist_check_enabled: document.getElementById("pd-bl-chk").checked,
        max_bounce_rate_percent: Number(document.getElementById("pd-max-bounce").value) || 5,
        max_complaint_rate_percent: Number(document.getElementById("pd-max-comp").value) || 0.1,
        verify_recipient_mx: document.getElementById("pd-verify-mx").checked,
        block_disposable_emails: document.getElementById("pd-block-disp").checked,
        block_role_emails: document.getElementById("pd-block-role").checked,
      };
      document.getElementById("pol-json").value = JSON.stringify(parsed, null, 2);
      await apiFetch(`/api/policy/${qs({ project_id: state.projectId })}`, { method: "PUT", body: parsed });
      toast("Deliverability settings saved!", "success");
    } catch (e) { toast(e.message, "error"); }
  };

  document.getElementById("pol-save-btn").onclick = async () => {
    try {
      const parsed = JSON.parse(document.getElementById("pol-json").value);
      await apiFetch(`/api/policy/${qs({ project_id: state.projectId })}`, { method: "PUT", body: parsed });
      toast("Policy saved!", "success");
    } catch (e) { toast(e.message, "error"); }
  };

  document.getElementById("pol-apply-preset").onclick = async () => {
    const project_id = document.getElementById("pol-preset-pid").value.trim();
    const preset_id = document.getElementById("pol-preset-sel").value;
    if (!project_id) return toast("Target Project ID is required", "warning");
    try {
      await apiFetch("/api/policy/apply-preset", { method: "POST", body: { preset_id, project_id, overrides: {} } });
      toast(`Applied preset '${preset_id}'`, "success");
      loadAll();
    } catch (e) { toast(e.message, "error"); }
  };

  document.getElementById("pol-copy-btn").onclick = async () => {
    const source_project_id = document.getElementById("pol-copy-src").value.trim();
    const target_project_id = document.getElementById("pol-copy-dst").value.trim();
    if (!source_project_id || !target_project_id) return toast("Both Source & Target Project IDs required", "warning");
    try {
      await apiFetch("/api/policy/copy-campaign", {
        method: "POST",
        body: { source_project_id, target_project_id, copy_sender_assignment: true },
      });
      toast("Policy copied!", "success");
      loadAll();
    } catch (e) { toast(e.message, "error"); }
  };

  document.getElementById("sup-form").onsubmit = async (ev) => {
    ev.preventDefault();
    try {
      await apiFetch("/api/policy/suppressions", {
        method: "POST",
        body: {
          email: document.getElementById("sup-email").value.trim(),
          reason: document.getElementById("sup-reason").value,
          project_id: state.projectId || null,
        },
      });
      toast("Email suppressed", "success");
      ev.target.reset();
      loadAll();
    } catch (e) { toast(e.message, "error"); }
  };

  document.getElementById("pol-load-btn").onclick = loadAll;
  document.getElementById("pol-strict").onchange = loadAll;
  await loadAll();
}
