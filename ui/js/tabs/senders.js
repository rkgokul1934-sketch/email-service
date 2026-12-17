import { apiFetch, state, qs, toast, esc, statusBadge, openModal, closeModal } from "../api.js";
import { renderDnsHealthReport, renderKvGrid, renderMeter } from "../renderers.js";

export async function renderSenders(container) {
  container.innerHTML = `
    <div class="page-header">
      <div>
        <h1>Senders &amp; Multi-Domain Rotation</h1>
        <p>Manage SMTP/IMAP mailboxes, verify DNS (SPF/DKIM/DMARC/MX), test delivery, and assign senders to campaigns.</p>
      </div>
      <div class="actions-row">
        <button id="snd-presets-btn" class="btn btn-sm">Provider Presets</button>
        <button id="snd-backfill-btn" class="btn btn-sm">Backfill Defaults</button>
        <button id="snd-reload-btn" class="btn btn-primary btn-sm">↻ Reload Senders</button>
      </div>
    </div>

    <div class="grid-2">
      <div class="card">
        <div class="card-header">
          <h3 class="card-title">Add New Sender Identity</h3>
          <span class="badge badge-blue">POST /api/senders/</span>
        </div>
        <form id="snd-create-form" class="form-grid">
          <div class="form-group"><label>Email*</label><input id="sc-email" type="email" autocomplete="off" required placeholder="alex@domain.com" /></div>
          <div class="form-group"><label>Display Name</label><input id="sc-name" type="text" autocomplete="off" placeholder="Alex Rivera" /></div>
          <div class="form-group"><label>SMTP Host*</label><input id="sc-host" type="text" autocomplete="off" required placeholder="smtp.gmail.com" /></div>
          <div class="form-group"><label>SMTP Port</label><input id="sc-port" type="number" value="587" /></div>
          <div class="form-group"><label>SMTP Username*</label><input id="sc-user" type="text" autocomplete="off" required /></div>
          <div class="form-group"><label>SMTP Password*</label><input id="sc-pass" type="text" autocomplete="off" style="-webkit-text-security: disc;" required placeholder="16-char App Password" /></div>
          <div class="form-group">
            <label>Encryption</label>
            <select id="sc-enc"><option value="tls">tls</option><option value="ssl">ssl</option><option value="none">none</option></select>
          </div>
          <div class="form-group"><label>Daily Limit</label><input id="sc-limit" type="number" value="50" /></div>
          <div class="form-group"><label>IMAP Host (Optional)</label><input id="sc-imap-host" type="text" placeholder="imap.gmail.com" /></div>
          <div class="form-group"><label>IMAP Port</label><input id="sc-imap-port" type="number" value="993" /></div>
          <div class="actions-row" style="grid-column: 1 / -1">
            <label class="checkbox-row"><input id="sc-imap-en" type="checkbox" /> Enable IMAP</label>
            <button id="sc-detect-btn" type="button" class="btn btn-sm">Detect Provider</button>
            <button type="submit" class="btn btn-primary btn-sm">+ Create Sender</button>
          </div>
        </form>
      </div>

      <div class="card">
        <div class="card-header">
          <h3 class="card-title">Campaign Assignment &amp; Rotation Stats</h3>
          <span class="badge badge-blue">/api/senders/campaign/{project_id}</span>
        </div>
        <div class="form-grid" style="margin-bottom:10px">
          <div class="form-group">
            <label>Campaign Project ID</label>
            <input id="rot-pid" type="text" value="${esc(state.projectId || "00000000-0000-0000-0000-000000000000")}" placeholder="Project UUID" />
          </div>
          <div class="form-group">
            <label>Sender ID to Assign</label>
            <input id="rot-sid" type="text" placeholder="Click Assign on a sender or paste UUID" />
          </div>
        </div>
        <div class="actions-row" style="margin-bottom:12px">
          <button id="rot-assign-btn" class="btn btn-primary btn-sm">Assign to Campaign</button>
          <button id="rot-unassign-btn" class="btn btn-danger btn-sm">Unassign</button>
          <button id="rot-stats-btn" class="btn btn-sm">Load Rotation Stats</button>
        </div>
        <div id="rot-stats-box" class="empty-state">Enter Project ID and load rotation stats.</div>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        <h3 class="card-title">Configured Senders</h3>
        <label class="checkbox-row"><input id="snd-strict" type="checkbox" /> Strict project filter</label>
      </div>
      <div id="snd-list" class="empty-state">Loading senders…</div>
    </div>
  `;

  async function loadSenders() {
    const box = document.getElementById("snd-list");
    const strict = document.getElementById("snd-strict").checked;
    try {
      const data = await apiFetch(`/api/senders/${qs({ project_id: state.projectId, strict: strict || undefined })}`);
      const senders = data.senders || [];
      if (!senders.length) {
        box.innerHTML = `<div class="empty-state">No senders configured yet.</div>`;
        return;
      }
      box.innerHTML = `
        <div class="table-wrap">
          <table>
            <thead>
              <tr>
                <th>Sender</th>
                <th>SMTP / Provider</th>
                <th>Status / Health</th>
                <th>Warmup</th>
                <th>Daily Limit</th>
                <th>Actions</th>
              </tr>
            </thead>
            <tbody>
              ${senders
                .map(
                  (s) => `<tr>
                    <td>
                      <strong>${esc(s.email)}</strong><br/>
                      <span class="stat-sub">${esc(s.display_name || s.domain)}</span>
                    </td>
                    <td>
                      ${esc(s.smtp_host)}:${s.smtp_port} (${esc(s.smtp_encryption)})<br/>
                      <span class="stat-sub">${esc(s.provider_name || s.provider || "custom")}</span>
                    </td>
                    <td>
                      ${statusBadge(s.smtp_status)} ${s.is_verified ? statusBadge("verified") : statusBadge("unverified")}
                      ${!s.is_active ? statusBadge("inactive") : ""}
                      <div class="stat-sub">Health: ${s.health_score ?? 100}${s.inbox_placement_rate != null ? ` • Inbox: ${s.inbox_placement_rate}%` : ""}</div>
                    </td>
                    <td>${statusBadge(s.warm_up_status)} <span class="stat-sub">Day ${s.warm_up_day ?? 0}</span></td>
                    <td>${s.daily_limit}</td>
                    <td>
                      <div class="actions-row">
                        <button class="btn btn-xs" data-act="verify" data-id="${s.id}">Verify SMTP</button>
                        <button class="btn btn-xs" data-act="test-smtp" data-id="${s.id}">Test Self</button>
                        <button class="btn btn-xs" data-act="send-test" data-id="${s.id}">Send Test</button>
                        <button class="btn btn-xs" data-act="dns" data-id="${s.id}">Check DNS</button>
                        <button class="btn btn-xs" data-act="health" data-id="${s.id}">Health / DNSBL</button>
                        <button class="btn btn-xs" data-act="imap" data-id="${s.id}">IMAP</button>
                        <button class="btn btn-xs btn-primary" data-act="pick" data-id="${s.id}">Use ID</button>
                        ${!s.is_active ? `<button class="btn btn-xs btn-success" data-act="reactivate" data-id="${s.id}">Reactivate</button>` : ""}
                        <button class="btn btn-xs btn-danger" data-act="del" data-id="${s.id}">Delete</button>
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
        const s = senders.find((x) => String(x.id) === id);
        btn.onclick = async () => {
          try {
            if (act === "pick") {
              document.getElementById("rot-sid").value = id;
              toast("Sender ID copied to assignment box", "info");
            } else if (act === "verify") {
              const r = await apiFetch(`/api/senders/${id}/verify-credentials`, { method: "POST" });
              toast(r.message, r.success ? "success" : "error");
              loadSenders();
            } else if (act === "test-smtp") {
              const r = await apiFetch(`/api/senders/${id}/test-smtp`, { method: "POST" });
              toast(r.message, r.success ? "success" : "error");
              loadSenders();
            } else if (act === "dns") {
              const r = await apiFetch(`/api/senders/${id}/verify-dns`, { method: "POST" });
              toast(r.summary || "DNS checked", r.is_verified ? "success" : "warning");
              openModal(`DNS Records — ${s.domain}`, renderDnsHealthReport(r));
              loadSenders();
            } else if (act === "health") {
              const r = await apiFetch(`/api/senders/${id}/check-health`, { method: "POST" });
              toast(r.summary || "Health checked", r.blacklist_status === "clean" ? "success" : "error");
              openModal(`Domain Health & DNSBL — ${s.domain}`, renderDnsHealthReport(r));
              loadSenders();
            } else if (act === "send-test") {
              openSendTestModal(s);
            } else if (act === "imap") {
              openImapModal(s);
            } else if (act === "reactivate") {
              await apiFetch(`/api/senders/${id}/reactivate`, { method: "PATCH" });
              toast("Sender reactivated", "success");
              loadSenders();
            } else if (act === "del") {
              if (!confirm(`Delete sender ${s.email}?`)) return;
              await apiFetch(`/api/senders/${id}`, { method: "DELETE" });
              toast("Sender deleted", "success");
              loadSenders();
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

  function openSendTestModal(sender) {
    const wrap = document.createElement("div");
    wrap.innerHTML = `
      <div class="form-group" style="margin-bottom:10px"><label>To Email</label><input id="st-to" type="email" placeholder="recipient@example.com" /></div>
      <div class="form-group" style="margin-bottom:10px"><label>Subject</label><input id="st-subj" type="text" value="🧪 GTMR — Test Email" /></div>
      <div class="form-group" style="margin-bottom:10px"><label>Body</label><textarea id="st-body" rows="4">Hello from GTMR Email Service test!</textarea></div>
      <button id="st-send" class="btn btn-primary btn-sm">Send Test Email</button>
    `;
    openModal(`Send Test via ${sender.email}`, wrap);
    wrap.querySelector("#st-send").onclick = async () => {
      try {
        const res = await apiFetch(`/api/senders/${sender.id}/send-test`, {
          method: "POST",
          body: {
            to: wrap.querySelector("#st-to").value.trim(),
            subject: wrap.querySelector("#st-subj").value,
            body: wrap.querySelector("#st-body").value,
          },
        });
        toast(res.message, res.success ? "success" : "error");
        if (res.success) closeModal();
      } catch (e) {
        toast(e.message, "error");
      }
    };
  }

  function openImapModal(sender) {
    const wrap = document.createElement("div");
    wrap.innerHTML = `
      <div class="form-grid" style="margin-bottom:12px">
        <div class="form-group"><label>IMAP Host</label><input id="im-host" value="${esc(sender.imap_host || "")}" /></div>
        <div class="form-group"><label>IMAP Port</label><input id="im-port" type="number" value="${sender.imap_port || 993}" /></div>
        <div class="form-group"><label>IMAP Username</label><input id="im-user" value="${esc(sender.smtp_username || "")}" /></div>
        <div class="form-group"><label>IMAP Password (leave blank to keep)</label><input id="im-pass" type="text" autocomplete="off" style="-webkit-text-security: disc;" placeholder="Leave blank to keep saved" /></div>
      </div>
      <label class="checkbox-row" style="margin-bottom:12px"><input id="im-en" type="checkbox" ${sender.imap_enabled ? "checked" : ""} /> IMAP Enabled</label>
      <div class="actions-row">
        <button id="im-save" class="btn btn-primary btn-sm">Save IMAP Config</button>
        <button id="im-test" class="btn btn-success btn-sm">Test IMAP Connection</button>
      </div>
      <div id="im-out" style="margin-top:10px"></div>
    `;
    openModal(`IMAP Settings — ${sender.email}`, wrap);
    wrap.querySelector("#im-save").onclick = async () => {
      try {
        const body = {
          imap_host: wrap.querySelector("#im-host").value.trim() || null,
          imap_port: Number(wrap.querySelector("#im-port").value) || 993,
          imap_username: wrap.querySelector("#im-user").value.trim() || null,
          imap_enabled: wrap.querySelector("#im-en").checked,
        };
        const pw = wrap.querySelector("#im-pass").value;
        if (pw) body.imap_password = pw;
        await apiFetch(`/api/senders/${sender.id}/imap`, { method: "PATCH", body });
        toast("IMAP config saved", "success");
        loadSenders();
      } catch (e) {
        toast(e.message, "error");
      }
    };
    wrap.querySelector("#im-test").onclick = async () => {
      try {
        const res = await apiFetch(`/api/senders/${sender.id}/test-imap`, { method: "POST" });
        wrap.querySelector("#im-out").innerHTML = `
          <div class="result-panel">
            <div class="result-header">
              <strong>IMAP Connection Test</strong>
              ${statusBadge(res.success ? "connected" : "failed")}
            </div>
            <div class="callout ${res.success ? "callout-success" : "callout-danger"}">${esc(res.message || "")}</div>
            ${res.total_messages !== undefined ? renderKvGrid([["Inbox Messages", res.total_messages]]) : ""}
          </div>
        `;
        toast(res.message, res.success ? "success" : "error");
      } catch (e) {
        toast(e.message, "error");
      }
    };
  }

  document.getElementById("snd-create-form").onsubmit = async (ev) => {
    ev.preventDefault();
    try {
      await apiFetch("/api/senders/", {
        method: "POST",
        body: {
          email: document.getElementById("sc-email").value.trim(),
          display_name: document.getElementById("sc-name").value.trim() || null,
          smtp_host: document.getElementById("sc-host").value.trim(),
          smtp_port: Number(document.getElementById("sc-port").value) || 587,
          smtp_username: document.getElementById("sc-user").value.trim(),
          smtp_password: document.getElementById("sc-pass").value,
          smtp_encryption: document.getElementById("sc-enc").value,
          daily_limit: Number(document.getElementById("sc-limit").value) || 50,
          imap_host: document.getElementById("sc-imap-host").value.trim() || null,
          imap_port: Number(document.getElementById("sc-imap-port").value) || 993,
          imap_enabled: document.getElementById("sc-imap-en").checked,
        },
      });
      toast("Sender created!", "success");
      ev.target.reset();
      loadSenders();
    } catch (err) {
      toast(err.message, "error");
    }
  };

  document.getElementById("sc-detect-btn").onclick = async () => {
    const smtp_host = document.getElementById("sc-host").value.trim();
    const email = document.getElementById("sc-email").value.trim();
    if (!smtp_host) return toast("Enter an SMTP host first", "warning");
    try {
      const preset = await apiFetch(`/api/senders/detect-provider${qs({ smtp_host, email })}`);
      document.getElementById("sc-limit").value = preset.daily_limit || 50;
      toast(`Detected: ${preset.display_name} (limit ${preset.daily_limit}/day)`, "success");
    } catch (err) {
      toast(err.message, "error");
    }
  };

  document.getElementById("snd-presets-btn").onclick = async () => {
    try {
      const res = await apiFetch("/api/senders/presets");
      const presets = res.presets || [];
      openModal(
        "SMTP Provider Presets",
        presets.length
          ? `<div class="table-wrap"><table>
              <thead><tr><th>Provider</th><th>Display Name</th><th>Daily Limit</th><th>Hourly Limit</th><th>Min Delay (s)</th></tr></thead>
              <tbody>${presets
                .map(
                  (p) => `<tr>
                    <td><span class="badge badge-blue">${esc(p.provider)}</span></td>
                    <td><strong>${esc(p.display_name || p.provider)}</strong></td>
                    <td>${p.daily_limit ?? "—"}</td>
                    <td>${p.hourly_limit ?? "—"}</td>
                    <td>${p.min_delay_seconds ?? p.min_delay ?? "—"}</td>
                  </tr>`
                )
                .join("")}</tbody></table></div>`
          : `<div class="empty-state">No presets available.</div>`
      );
    } catch (e) { toast(e.message, "error"); }
  };

  document.getElementById("snd-backfill-btn").onclick = async () => {
    try {
      const res = await apiFetch("/api/senders/backfill-provider-defaults", { method: "POST" });
      toast(res.message, "success");
      loadSenders();
    } catch (e) { toast(e.message, "error"); }
  };

  document.getElementById("rot-assign-btn").onclick = async () => {
    const project_id = document.getElementById("rot-pid").value.trim();
    const sender_id = document.getElementById("rot-sid").value.trim();
    if (!project_id || !sender_id) return toast("Project ID and Sender ID required", "warning");
    try {
      await apiFetch("/api/senders/assign", { method: "POST", body: { project_id, sender_id } });
      toast("Sender assigned to campaign", "success");
      document.getElementById("rot-stats-btn").click();
    } catch (e) { toast(e.message, "error"); }
  };

  document.getElementById("rot-unassign-btn").onclick = async () => {
    const project_id = document.getElementById("rot-pid").value.trim();
    const sender_id = document.getElementById("rot-sid").value.trim();
    if (!project_id || !sender_id) return toast("Project ID and Sender ID required", "warning");
    try {
      await apiFetch("/api/senders/unassign", { method: "POST", body: { project_id, sender_id } });
      toast("Sender unassigned", "success");
      document.getElementById("rot-stats-btn").click();
    } catch (e) { toast(e.message, "error"); }
  };

  document.getElementById("rot-stats-btn").onclick = async () => {
    const pid = document.getElementById("rot-pid").value.trim();
    if (!pid) return toast("Enter a Project ID", "warning");
    const box = document.getElementById("rot-stats-box");
    try {
      const stats = await apiFetch(`/api/senders/campaign/${pid}/rotation-stats`);
      const domains = stats.domains || [];
      const rSenders = stats.senders || [];
      box.className = "";
      box.innerHTML = `
        <div class="result-panel">
          ${renderKvGrid([
            ["Active Mailboxes", `${stats.active_in_rotation ?? 0} / ${stats.total_senders ?? 0}`],
            ["Domains", stats.total_domains ?? domains.length],
            ["Sent Today", `${stats.total_sent_today ?? 0} / ${stats.total_daily_capacity ?? 0}`],
            ["Remaining Today", stats.total_remaining_today ?? 0],
          ])}
          ${
            domains.length
              ? `<div><div class="kv-label" style="margin-bottom:4px">Domain Distribution</div>
                  <div class="table-wrap"><table>
                    <thead><tr><th>Domain</th><th>Mailboxes</th><th>Sent / Capacity</th><th>Remaining</th></tr></thead>
                    <tbody>${domains
                      .map(
                        (d) => `<tr>
                          <td><strong>${esc(d.domain)}</strong></td>
                          <td>${d.mailboxes_count}</td>
                          <td>${d.sent_today} / ${d.total_capacity}</td>
                          <td>${d.remaining_today}</td>
                        </tr>`
                      )
                      .join("")}</tbody></table></div></div>`
              : ""
          }
          ${
            rSenders.length
              ? `<div><div class="kv-label" style="margin-bottom:4px">Assigned Mailboxes</div>
                  <div class="table-wrap"><table>
                    <thead><tr><th>Mailbox</th><th>Status</th><th>Sent Today</th><th>Health</th></tr></thead>
                    <tbody>${rSenders
                      .map(
                        (s) => `<tr>
                          <td><strong>${esc(s.email)}</strong> ${s.is_primary ? `<span class="badge badge-blue">Primary</span>` : ""}</td>
                          <td>${statusBadge(s.is_active ? "active" : "paused")}</td>
                          <td>${s.sent_today} / ${s.daily_limit}<div style="margin-top:4px">${renderMeter(s.sent_today, s.daily_limit)}</div></td>
                          <td>${s.health_score ?? 100}%</td>
                        </tr>`
                      )
                      .join("")}</tbody></table></div></div>`
              : `<div class="stat-sub">No senders assigned to this campaign yet.</div>`
          }
        </div>
      `;
    } catch (e) {
      box.innerHTML = `<div class="empty-state">${esc(e.message)}</div>`;
      toast(e.message, "error");
    }
  };

  document.getElementById("snd-reload-btn").onclick = loadSenders;
  document.getElementById("snd-strict").onchange = loadSenders;
  if (state.token) await loadSenders();
}
