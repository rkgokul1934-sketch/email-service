import { esc, statusBadge, fmtDate } from "./api.js";

/**
 * Render a responsive grid of label/value KPI boxes.
 */
export function renderKvGrid(items) {
  const valid = items.filter(([, val]) => val !== undefined && val !== null && val !== "");
  if (!valid.length) return `<div class="stat-sub">No details available.</div>`;
  return `
    <div class="kv-grid">
      ${valid
        .map(
          ([label, val, rawHtml]) => `
        <div class="kv-item">
          <div class="kv-label">${esc(label)}</div>
          <div class="kv-value">${rawHtml ? val : esc(val)}</div>
        </div>`
        )
        .join("")}
    </div>
  `;
}

/**
 * Render a horizontal percentage progress bar.
 */
export function renderMeter(value, max = 100, color = "var(--primary)") {
  const pct = Math.max(0, Math.min(100, Math.round(((Number(value) || 0) / (max || 100)) * 100)));
  return `
    <div class="meter-track">
      <div class="meter-fill" style="width:${pct}%;background:${color}"></div>
    </div>
  `;
}

/**
 * Render SpamCheckerService result without raw JSON.
 */
export function renderSpamCheckCard(res) {
  if (!res) return "";
  const score = Number(res.spam_score ?? 0);
  const maxScore = Number(res.max_score ?? 60);
  const passed = res.passed !== false;
  const risk = (res.risk_level || (passed ? "low" : "high")).toLowerCase();
  const barColor = !passed || risk === "high" ? "var(--danger)" : risk === "medium" ? "var(--warning)" : "var(--success)";
  const m = res.metrics || {};
  const blocks = res.blocking_reasons || [];
  const warns = res.warnings || [];

  return `
    <div class="result-panel">
      <div class="result-header">
        <div>
          <strong>Pre-Send Spam Analysis</strong>
          <div class="stat-sub">Score ${score} / 100 (blocking threshold: ${maxScore})</div>
        </div>
        <div class="actions-row">
          <span class="badge ${risk === "high" ? "badge-red" : risk === "medium" ? "badge-yellow" : "badge-green"}">Risk: ${esc(risk.toUpperCase())}</span>
          <span class="badge ${passed ? "badge-green" : "badge-red"}">${passed ? "PASSED" : "BLOCKED"}</span>
        </div>
      </div>
      ${renderMeter(score, 100, barColor)}
      ${blocks.length ? `<div class="callout callout-danger"><strong>Blocked:</strong> ${blocks.map(esc).join(" • ")}</div>` : ""}
      ${warns.length ? `<div class="callout callout-warning"><strong>Warnings:</strong> ${warns.map(esc).join(" • ")}</div>` : ""}
      ${!blocks.length && !warns.length ? `<div class="callout callout-success">No spam triggers, shouting caps, or link issues detected.</div>` : ""}
      ${renderKvGrid([
        ["Subject Length", `${m.subject_length ?? "—"} chars`],
        ["Word Count", m.word_count ?? "—"],
        ["Links", m.link_count ?? 0],
        ["Images", m.image_count ?? 0],
        ["CAPS Words", m.caps_words_count ?? 0],
        ["Trigger Phrases", m.trigger_phrases_count ?? 0],
      ])}
    </div>
  `;
}

/**
 * Render recipient verification response without raw JSON.
 */
export function renderVerificationCard(res) {
  if (!res) return "";
  const valid = Boolean(res.valid);
  const hosts = res.mx_hosts || [];
  return `
    <div class="result-panel">
      <div class="result-header">
        <div>
          <strong>${esc(res.email || "Recipient")}</strong>
          <div class="stat-sub">Domain: ${esc(res.domain || "—")}</div>
        </div>
        <div class="actions-row">
          <span class="badge ${valid ? "badge-green" : "badge-red"}">${valid ? "VALID" : "BLOCKED"}</span>
          ${res.reason && res.reason !== "ok" ? `<span class="badge badge-yellow">${esc(res.reason)}</span>` : ""}
        </div>
      </div>
      ${renderKvGrid([
        ["Disposable Domain", res.is_disposable ? "Yes (Risk)" : "No"],
        ["Role Account", res.is_role ? "Yes" : "No"],
        ["MX DNS Found", hosts.length ? `Yes (${hosts.length})` : valid ? "Accepted" : "None"],
        ["Cached Result", res.cached ? "Yes" : "Live lookup"],
      ])}
      ${
        hosts.length
          ? `<div><div class="kv-label" style="margin-bottom:4px">MX Mail Servers</div><div class="chip-list">${hosts
              .map((h) => `<span class="badge badge-blue">${esc(h)}</span>`)
              .join("")}</div></div>`
          : ""
      }
    </div>
  `;
}

/**
 * Render a clean email draft or preview card (manual, AI, or template preview).
 */
export function renderEmailPreviewCard(opts) {
  const {
    title = "Email Preview",
    status,
    subject,
    body,
    recipientEmail,
    recipientName,
    tone,
    emailType,
    confidenceScore,
    notes,
    spamCheck,
    extraBadges = [],
  } = opts;

  return `
    <div class="result-panel">
      <div class="result-header">
        <div>
          <strong>${esc(title)}</strong>
          ${
            recipientEmail || recipientName
              ? `<div class="stat-sub">To: ${esc(recipientName || "")}${recipientName && recipientEmail ? " · " : ""}${esc(recipientEmail || "")}</div>`
              : ""
          }
        </div>
        <div class="actions-row">
          ${emailType ? `<span class="badge">${esc(emailType)}</span>` : ""}
          ${tone ? `<span class="badge badge-purple">${esc(tone)}</span>` : ""}
          ${confidenceScore !== undefined && confidenceScore !== null ? `<span class="badge badge-blue">Confidence: ${esc(confidenceScore)}%</span>` : ""}
          ${status ? statusBadge(status) : ""}
          ${extraBadges.map((b) => `<span class="badge ${b.cls || ""}">${esc(b.text)}</span>`).join("")}
        </div>
      </div>
      <div class="email-preview-box">
        <div class="email-preview-subject">Subject: ${esc(subject || "(no subject)")}</div>
        <div class="email-preview-body">${esc(body || "")}</div>
      </div>
      ${notes ? `<div class="callout"><strong>Personalization Notes:</strong> ${esc(notes)}</div>` : ""}
      ${spamCheck ? renderSpamCheckCard(spamCheck) : ""}
    </div>
  `;
}

/**
 * Render structured metadata & visitor geolocation inside the Draft Modal.
 */
export function renderDraftMetadataCard(draft) {
  const ai = draft.ai_metadata || {};
  const ctx = draft.context_snapshot || {};
  const loc = draft.visitor_location || null;

  const aiItems = [
    ["Source", ai.source || (ctx.standalone ? "manual / local" : "ai")],
    ["Confidence", ai.confidence_score !== undefined ? `${ai.confidence_score}%` : "—"],
    ["Tone", draft.tone || ai.tone_used || "—"],
    ["Spam Score", ai.spam_score !== undefined ? `${ai.spam_score} (${ai.spam_risk_level || "low"})` : "—"],
    ["Created By", draft.created_by ? String(draft.created_by).slice(0, 8) + "…" : "—"],
    ["Tracking ID", ctx.tracking_id || ai.tracking_id || "—"],
  ];

  const leadItems = [
    ["Recipient Email", ctx.recipient_email || draft.recipient_email || "—"],
    ["Recipient Name", ctx.recipient_name || draft.recipient_name || "—"],
    ["Company", ctx.company_name || "—"],
    ["Country", ctx.country || "—"],
    ["Timezone", ctx.timezone || "Auto"],
    ["Standalone Mode", ctx.standalone ? "Yes" : "No"],
  ];

  const locHtml = loc
    ? renderKvGrid([
        ["City", loc.city || "—"],
        ["Region", loc.region || "—"],
        ["Country", loc.country || loc.country_code || "—"],
        ["IP", loc.ip || "—"],
        ["Visited At", loc.visited_at ? fmtDate(loc.visited_at) : "—"],
      ])
    : `<div class="stat-sub">No visitor geolocation recorded yet.</div>`;

  return `
    <div class="result-panel">
      <div>
        <div class="kv-label" style="margin-bottom:6px">Generation &amp; Deliverability Info</div>
        ${renderKvGrid(aiItems)}
        ${
          Array.isArray(ai.spam_warnings) && ai.spam_warnings.length
            ? `<div class="callout callout-warning" style="margin-top:8px">Warnings: ${ai.spam_warnings.map(esc).join(" • ")}</div>`
            : ""
        }
      </div>
      <div>
        <div class="kv-label" style="margin-bottom:6px">Recipient Context</div>
        ${renderKvGrid(leadItems)}
      </div>
      <div>
        <div class="kv-label" style="margin-bottom:6px">Visitor Location</div>
        ${locHtml}
      </div>
    </div>
  `;
}

/**
 * Render DNS & DNSBL check modal content visually.
 */
export function renderDnsHealthReport(r) {
  const recs = r.records || {};
  const listed = r.listed_on || [];
  const zones = r.checked_zones || [];
  const dnsRows = [
    ["SPF", r.spf_status, recs.spf?.found, recs.spf?.record || recs.spf?.detail || "—"],
    ["DKIM", r.dkim_status, recs.dkim?.found, recs.dkim?.selector ? `Selector: ${recs.dkim.selector}` : recs.dkim?.record || "—"],
    ["DMARC", r.dmarc_status, recs.dmarc?.found, recs.dmarc?.record || (recs.dmarc?.policy ? `Policy: ${recs.dmarc.policy}` : "—")],
    ["MX", recs.mx?.found ? "pass" : "missing", recs.mx?.found, (recs.mx?.hosts || []).join(", ") || "—"],
  ];

  return `
    <div class="result-panel">
      <div class="result-header">
        <div>
          <strong>${esc(r.domain || "Domain")}</strong>
          <div class="stat-sub">${esc(r.summary || "")}</div>
        </div>
        <div class="actions-row">
          <span class="badge ${r.is_verified ? "badge-green" : "badge-yellow"}">${r.is_verified ? "VERIFIED" : "NEEDS ATTENTION"}</span>
          <span class="badge ${r.blacklist_status === "clean" ? "badge-green" : "badge-red"}">${esc((r.blacklist_status || "unknown").toUpperCase())}</span>
        </div>
      </div>
      ${renderKvGrid([
        ["Health Score", `${r.health_score ?? "—"} / 100`],
        ["24h Bounce Rate", `${r.bounce_rate ?? 0}%`],
        ["24h Complaint Rate", `${r.complaint_rate ?? 0}%`],
        ["Snapshot ID", r.snapshot_id ? String(r.snapshot_id).slice(0, 8) + "…" : "—"],
      ])}
      <div class="table-wrap">
        <table>
          <thead><tr><th>Record</th><th>Status</th><th>Detected Value / Note</th></tr></thead>
          <tbody>
            ${dnsRows
              .map(
                ([name, st, found, val]) => `<tr>
                  <td><strong>${esc(name)}</strong></td>
                  <td>${statusBadge(st === "pass" ? "active" : st === "missing" || st === "fail" ? "failed" : st || (found ? "active" : "paused"))}</td>
                  <td><span class="stat-sub">${esc(val)}</span></td>
                </tr>`
              )
              .join("")}
          </tbody>
        </table>
      </div>
      ${
        listed.length
          ? `<div class="callout callout-danger"><strong>Listed on DNSBLs:</strong> ${listed.map(esc).join(", ")}</div>`
          : `<div class="callout callout-success">Not listed on any checked DNSBL blacklists${zones.length ? ` (${zones.length} checked)` : ""}.</div>`
      }
    </div>
  `;
}
