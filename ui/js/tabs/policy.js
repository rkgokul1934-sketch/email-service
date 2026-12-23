import { apiFetch, state, qs, toast, esc, fmtDate, statusBadge } from "../api.js";

const COMMON_TIMEZONES = [
  "Asia/Dubai",
  "Asia/Kolkata",
  "Asia/Riyadh",
  "Asia/Qatar",
  "Asia/Muscat",
  "Asia/Kuwait",
  "Asia/Bahrain",
  "Asia/Singapore",
  "Asia/Tokyo",
  "Europe/London",
  "Europe/Berlin",
  "Europe/Paris",
  "America/New_York",
  "America/Chicago",
  "America/Denver",
  "America/Los_Angeles",
  "Australia/Sydney",
  "UTC",
];

function getAllTimezones() {
  try {
    if (typeof Intl !== "undefined" && typeof Intl.supportedValuesOf === "function") {
      const all = Intl.supportedValuesOf("timeZone");
      if (Array.isArray(all) && all.length) return Array.from(new Set([...all, "UTC"]));
    }
  } catch (_) {}
  return COMMON_TIMEZONES;
}

const SUNDAY_TO_THURSDAY_ZONES = new Set([
  "Asia/Riyadh",
  "Asia/Qatar",
  "Asia/Kuwait",
  "Asia/Bahrain",
  "Asia/Muscat",
]);

function getRegionalWorkingHours(tz) {
  const z = String(tz || "Asia/Kolkata").trim();
  if (SUNDAY_TO_THURSDAY_ZONES.has(z)) {
    return {
      start: "08:00",
      end: "17:00",
      days: ["sun", "mon", "tue", "wed", "thu"],
    };
  }
  if (z === "Asia/Dubai" || z === "Asia/Kolkata" || z === "Asia/Singapore" || z === "Asia/Tokyo") {
    return {
      start: "09:00",
      end: "18:00",
      days: ["mon", "tue", "wed", "thu", "fri"],
    };
  }
  if (z === "Europe/London") {
    return {
      start: "09:00",
      end: "17:30",
      days: ["mon", "tue", "wed", "thu", "fri"],
    };
  }
  if (z.startsWith("Europe/")) {
    return {
      start: "08:30",
      end: "17:30",
      days: ["mon", "tue", "wed", "thu", "fri"],
    };
  }
  if (z.startsWith("America/") || z.startsWith("Australia/") || z.startsWith("Pacific/")) {
    return {
      start: "09:00",
      end: "17:00",
      days: ["mon", "tue", "wed", "thu", "fri"],
    };
  }
  return {
    start: "09:00",
    end: "18:00",
    days: ["mon", "tue", "wed", "thu", "fri"],
  };
}

function getTzOffsetLabel(tz) {
  try {
    const parts = new Intl.DateTimeFormat("en-US", {
      timeZone: tz,
      timeZoneName: "shortOffset",
    }).formatToParts(new Date());
    const offset = parts.find((p) => p.type === "timeZoneName")?.value || "";
    return offset ? `${tz} (${offset})` : tz;
  } catch (_) {
    return tz;
  }
}

function formatHHMM(val, fallbackHour) {
  const s = String(val || "").trim();
  const m = s.match(/^(\d{1,2}):(\d{2})$/);
  if (m) {
    const hh = Math.min(23, Math.max(0, Number(m[1])));
    const mm = Math.min(59, Math.max(0, Number(m[2])));
    return `${String(hh).padStart(2, "0")}:${String(mm).padStart(2, "0")}`;
  }
  const h = Number.isFinite(Number(fallbackHour)) ? Math.min(23, Math.max(0, Number(fallbackHour))) : 9;
  return `${String(h).padStart(2, "0")}:00`;
}

function getTzOffsetMinutes(tz, refDate = new Date()) {
  try {
    const dtf = new Intl.DateTimeFormat("en-US", {
      timeZone: tz,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    });
    const parts = Object.fromEntries(dtf.formatToParts(refDate).map((p) => [p.type, p.value]));
    const hr = Number(parts.hour === "24" ? 0 : parts.hour);
    const asUtc = Date.UTC(Number(parts.year), Number(parts.month) - 1, Number(parts.day), hr, Number(parts.minute));
    const refUtc = Date.UTC(
      refDate.getUTCFullYear(),
      refDate.getUTCMonth(),
      refDate.getUTCDate(),
      refDate.getUTCHours(),
      refDate.getUTCMinutes()
    );
    return Math.round((asUtc - refUtc) / 60000);
  } catch (_) {
    return null;
  }
}

function shiftHHMM(hhmm, deltaMins) {
  const [h, m] = hhmm.split(":").map(Number);
  const total = (((h * 60 + m + deltaMins) % 1440) + 1440) % 1440;
  return `${String(Math.floor(total / 60)).padStart(2, "0")}:${String(total % 60).padStart(2, "0")}`;
}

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
        <button id="pol-save-visual" class="btn btn-primary btn-sm">Save Policy Settings</button>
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
        <label class="checkbox-row"><input id="pd-auto-pause" type="checkbox" /> Auto-Pause Sender on Breach</label>
        <div class="form-group"><label>Breach Cooldown (Hours)</label><input id="pd-cooldown-h" type="number" min="1" value="24" /></div>
        <label class="checkbox-row"><input id="pd-auto-sup-bounce" type="checkbox" /> Auto-Suppress Hard Bounces</label>
        <label class="checkbox-row"><input id="pd-pause-auth" type="checkbox" /> Pause Sender on Auth Failure</label>
        <div class="form-group"><label>Max Follow-Ups per Lead</label><input id="pd-max-fu" type="number" min="0" value="3" /></div>
        <label class="checkbox-row"><input id="pd-stop-reply" type="checkbox" /> Stop Follow-Ups on Reply</label>
        <label class="checkbox-row"><input id="pd-req-consent" type="checkbox" /> Require Opt-In Consent</label>
        <label class="checkbox-row"><input id="pd-recip-tz" type="checkbox" /> Use Recipient Timezone Window</label>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        <h3 class="card-title">Campaign Rules &amp; Automation Policy (${state.projectId ? `Campaign ${state.projectId.slice(0, 8)}` : "Org-Wide"})</h3>
        <div class="actions-row">
          <label class="checkbox-row"><input id="pol-strict" type="checkbox" /> Strict Campaign Override Only</label>
          <button id="pol-save-btn" class="btn btn-success btn-sm">Save All Policy Rules</button>
        </div>
      </div>

      <h4 class="policy-section-title">Auto-Approve Rules</h4>
      <div class="form-grid">
        <label class="checkbox-row"><input id="pa-en" type="checkbox" /> Enable Auto-Approve</label>
        <div class="form-group">
          <label>Approval Mode</label>
          <select id="pa-mode">
            <option value="ai_review">ai_review (confidence check)</option>
            <option value="always">always (auto-approve all valid)</option>
          </select>
        </div>
        <div class="form-group"><label>Cold Min Confidence (0–100)</label><input id="pa-conf" type="number" min="0" max="100" value="75" /></div>
        <div class="form-group"><label>Follow-Up Min Confidence (0 = off)</label><input id="pa-conf-fu" type="number" min="0" max="100" value="0" /></div>
        <div class="form-group"><label>Max Auto-Approvals / Day</label><input id="pa-max-day" type="number" min="0" value="50" /></div>
        <label class="checkbox-row"><input id="pa-req-sum" type="checkbox" /> Require Lead Summary</label>
        <div class="form-group" style="grid-column:1 / -1">
          <label>Excluded Email Types from Auto-Approve</label>
          <div class="actions-row" id="pa-excl-wrap">
            ${["cold_outreach", "follow_up", "re_engagement", "intro", "custom"]
              .map((t) => `<label class="checkbox-row"><input type="checkbox" data-excl-type="${t}" /> ${t}</label>`)
              .join("")}
          </div>
        </div>
      </div>

      <hr class="section-divider" />
      <h4 class="policy-section-title">Follow-Up Sequence &amp; Reply Rules</h4>
      <div class="form-grid">
        <label class="checkbox-row"><input id="pf-en" type="checkbox" /> Enable Automated Follow-Up Sequence</label>
        <div class="form-group"><label>Follow-Up After Click (Days)</label><input id="pf-click-d" type="number" min="0" step="0.5" value="1" /></div>
        <div class="form-group"><label>Follow-Up After Open (Days)</label><input id="pf-open-d" type="number" min="0" step="0.5" value="2" /></div>
        <div class="form-group"><label>Follow-Up If Unopened (Days)</label><input id="pf-noopen-d" type="number" min="0" step="0.5" value="3" /></div>
        <div class="form-group"><label>Re-Engagement After (Days)</label><input id="pf-reeng-d" type="number" min="1" step="1" value="14" /></div>
        <label class="checkbox-row"><input id="pf-neg-close" type="checkbox" /> Send 1 Closing Mail on Soft Negative, Then Stop</label>
        <label class="checkbox-row"><input id="pf-re-click" type="checkbox" /> Re-Engage Stopped Lead on Link Click</label>
        <label class="checkbox-row"><input id="pf-re-reply" type="checkbox" /> Re-Engage Stopped Lead on Positive Reply</label>
      </div>

      <hr class="section-divider" />
      <h4 class="policy-section-title">Sending Window &amp; Rate Limits</h4>
      <div class="form-grid">
        <label class="checkbox-row"><input id="pw-en" type="checkbox" /> Enforce Sending Window</label>
        <div class="form-group">
          <label>Timezone</label>
          <select id="pw-tz"></select>
        </div>
        <div class="form-group"><label>Start Time</label><input id="pw-start" type="time" value="09:00" step="60" /></div>
        <div class="form-group"><label>End Time</label><input id="pw-end" type="time" value="18:00" step="60" /></div>
        <label class="checkbox-row" style="grid-column:1 / -1">
          <input id="pw-auto-ref" type="checkbox" />
          Convert from Indian Time (IST) instead of using the selected region's corporate working hours
        </label>
        <div class="form-group"><label>IST Reference Start (Asia/Kolkata)</label><input id="pw-ref-start" type="time" value="09:00" step="60" /></div>
        <div class="form-group"><label>IST Reference End (Asia/Kolkata)</label><input id="pw-ref-end" type="time" value="18:00" step="60" /></div>
        <div class="form-group">
          <label>Quick IST Presets</label>
          <div class="actions-row">
            <button id="pw-preset-96" type="button" class="btn btn-sm">9–6 IST</button>
            <button id="pw-preset-126" type="button" class="btn btn-sm">12–6 IST</button>
          </div>
        </div>
        <div id="pw-tz-preview" class="stat-sub" style="grid-column:1 / -1"></div>
        <div class="form-group" style="grid-column:1 / -1">
          <label>Allowed Sending Days</label>
          <div class="actions-row" id="pw-days-wrap">
            ${["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
              .map((d) => `<label class="checkbox-row"><input type="checkbox" data-win-day="${d}" /> ${d.toUpperCase()}</label>`)
              .join("")}
          </div>
        </div>
        <div class="form-group" style="grid-column:1 / -1"><label>Excluded Dates (comma-separated YYYY-MM-DD)</label><input id="pw-excl-dates" type="text" placeholder="2026-12-25, 2027-01-01" /></div>
        <div class="form-group"><label>Max Emails / Day (0 = unlimited)</label><input id="pr-day" type="number" min="0" value="0" /></div>
        <div class="form-group"><label>Max Emails / Hour (0 = unlimited)</label><input id="pr-hour" type="number" min="0" value="0" /></div>
        <div class="form-group"><label>Max / Mailbox / Day (0 = sender limit)</label><input id="pr-mb-day" type="number" min="0" value="0" /></div>
        <div class="form-group"><label>Min Delay Between Sends (sec)</label><input id="pr-min-d" type="number" min="0" value="10" /></div>
        <div class="form-group"><label>Max Delay Between Sends (sec)</label><input id="pr-max-d" type="number" min="0" value="30" /></div>
        <div class="form-group"><label>Max / Recipient / Week</label><input id="pr-rcp-wk" type="number" min="1" value="2" /></div>
        <div class="form-group"><label>Min Days Between Recipient Emails</label><input id="pr-rcp-days" type="number" min="0" value="2" /></div>
      </div>

      <hr class="section-divider" />
      <h4 class="policy-section-title">Tracking, Content Rules, Rotation &amp; AI Defaults</h4>
      <div class="form-grid">
        <label class="checkbox-row"><input id="pt-open" type="checkbox" /> Track Email Opens (Pixel)</label>
        <label class="checkbox-row"><input id="pt-click" type="checkbox" /> Track Link Clicks</label>
        <label class="checkbox-row"><input id="pc-req-plain" type="checkbox" /> Include Plain-Text Part</label>
        <label class="checkbox-row"><input id="pc-req-unsub" type="checkbox" /> Require Unsubscribe in Linter</label>
        <div class="form-group"><label>Max Links per Email (0 = no limit)</label><input id="pc-links" type="number" min="0" value="0" /></div>
        <div class="form-group"><label>Max Images per Email (0 = no limit)</label><input id="pc-imgs" type="number" min="0" value="0" /></div>
        <div class="form-group" style="grid-column:1 / -1"><label>Forbidden Words (comma-separated)</label><input id="pc-forbid" type="text" placeholder="guaranteed, risk-free, act now" /></div>
        <div class="form-group">
          <label>Sender Rotation Strategy</label>
          <select id="prot-strat">
            <option value="domain_balanced">domain_balanced</option>
            <option value="round_robin">round_robin</option>
            <option value="capacity_weighted">capacity_weighted</option>
            <option value="health_based">health_based</option>
          </select>
        </div>
        <div class="form-group"><label>Same-Domain Cooldown (sec)</label><input id="prot-cool" type="number" min="0" value="60" /></div>
        <label class="checkbox-row"><input id="prot-stick" type="checkbox" /> Follow-Up Thread Stickiness</label>
        <label class="checkbox-row"><input id="pai-en" type="checkbox" /> AI Personalization Enabled</label>
        <div class="form-group">
          <label>Default AI Tone</label>
          <select id="pai-tone">
            <option value="professional">professional</option>
            <option value="casual">casual</option>
            <option value="consultative">consultative</option>
            <option value="friendly">friendly</option>
          </select>
        </div>
        <div class="form-group" style="grid-column:1 / -1"><label>Campaign AI Custom Prompt</label><input id="pai-prompt" type="text" placeholder="Optional campaign-wide writing instructions..." /></div>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        <h3 class="card-title">Domain Health Snapshots</h3>
        <span class="badge badge-blue">GET /api/policy/health</span>
      </div>
      <div id="pol-health" class="empty-state">Loading snapshots…</div>
    </div>
  `;

  const allTimezones = getAllTimezones();
  const tzSel = document.getElementById("pw-tz");
  const commonSet = new Set(COMMON_TIMEZONES);
  const otherZones = allTimezones.filter((z) => !commonSet.has(z));
  tzSel.innerHTML =
    `<optgroup label="Common Timezones">${Array.from(commonSet)
      .map((z) => `<option value="${esc(z)}">${esc(getTzOffsetLabel(z))}</option>`)
      .join("")}</optgroup>` +
    `<optgroup label="All Timezones (IANA)">${otherZones
      .map((z) => `<option value="${esc(z)}">${esc(getTzOffsetLabel(z))}</option>`)
      .join("")}</optgroup>`;

  function setTimezoneValue(rawTz) {
    const target = String(rawTz || "Asia/Kolkata").trim();
    const match = Array.from(tzSel.options).find((o) => o.value.toLowerCase() === target.toLowerCase());
    if (match) {
      tzSel.value = match.value;
    } else if (target) {
      const opt = document.createElement("option");
      opt.value = target;
      opt.textContent = target;
      tzSel.appendChild(opt);
      tzSel.value = target;
    }
  }

  function applyRegionalWorkingHours(rawTz) {
    const reg = getRegionalWorkingHours(rawTz);
    document.getElementById("pw-start").value = reg.start;
    document.getElementById("pw-end").value = reg.end;
    const daySet = new Set(reg.days);
    document.querySelectorAll("input[data-win-day]").forEach((cb) => {
      cb.checked = daySet.has(cb.dataset.winDay);
    });
    updateWindowPreview();
  }

  function applyReferenceToSelectedTimezone() {
    const tz = tzSel.value || "Asia/Kolkata";
    const refStart = formatHHMM(document.getElementById("pw-ref-start").value, 9);
    const refEnd = formatHHMM(document.getElementById("pw-ref-end").value, 18);
    const selOff = getTzOffsetMinutes(tz);
    const istOff = getTzOffsetMinutes("Asia/Kolkata");
    if (selOff !== null && istOff !== null) {
      const diff = selOff - istOff;
      document.getElementById("pw-start").value = shiftHHMM(refStart, diff);
      document.getElementById("pw-end").value = shiftHHMM(refEnd, diff);
    }
    updateWindowPreview();
  }

  function updateWindowPreview() {
    const el = document.getElementById("pw-tz-preview");
    if (!el) return;
    const tz = tzSel.value || "Asia/Kolkata";
    const startStr = formatHHMM(document.getElementById("pw-start").value, 9);
    const endStr = formatHHMM(document.getElementById("pw-end").value, 18);
    const overnight = startStr > endStr ? " (overnight — continues next day)" : "";
    const rcptTzEl = document.getElementById("pd-recip-tz");
    const rcptNote = rcptTzEl && rcptTzEl.checked
      ? ' · Note: "Use Recipient Timezone Window" is ON (multi-country leads evaluate these hours in each lead\'s timezone; uncheck it to enforce this exact shift globally).'
      : " · Fixed global shift (independent of server location).";
    try {
      const nowInTz = new Intl.DateTimeFormat("en-GB", {
        timeZone: tz,
        weekday: "short",
        hour: "2-digit",
        minute: "2-digit",
        hour12: false,
      }).format(new Date());
      const selOff = getTzOffsetMinutes(tz);
      const istOff = getTzOffsetMinutes("Asia/Kolkata");
      let istText = "";
      if (selOff !== null && istOff !== null && tz !== "Asia/Kolkata") {
        const diff = istOff - selOff;
        istText = ` (= ${shiftHHMM(startStr, diff)} – ${shiftHHMM(endStr, diff)} IST)`;
      }
      el.textContent = `Current time in ${tz}: ${nowInTz} · Active window: ${startStr} – ${endStr}${overnight}${istText}${rcptNote}`;
    } catch (_) {
      el.textContent = `Active window: ${startStr} – ${endStr}${overnight} (${tz})${rcptNote}`;
    }
  }

  tzSel.addEventListener("change", () => {
    if (document.getElementById("pw-auto-ref").checked) {
      applyReferenceToSelectedTimezone();
    } else {
      applyRegionalWorkingHours(tzSel.value);
    }
  });
  document.getElementById("pw-auto-ref").addEventListener("change", () => {
    if (document.getElementById("pw-auto-ref").checked) {
      applyReferenceToSelectedTimezone();
    } else {
      applyRegionalWorkingHours(tzSel.value);
    }
  });
  document.getElementById("pw-ref-start").addEventListener("input", () => {
    if (document.getElementById("pw-auto-ref").checked) applyReferenceToSelectedTimezone();
  });
  document.getElementById("pw-ref-end").addEventListener("input", () => {
    if (document.getElementById("pw-auto-ref").checked) applyReferenceToSelectedTimezone();
  });
  document.getElementById("pw-preset-96").addEventListener("click", () => {
    document.getElementById("pw-ref-start").value = "09:00";
    document.getElementById("pw-ref-end").value = "18:00";
    applyReferenceToSelectedTimezone();
  });
  document.getElementById("pw-preset-126").addEventListener("click", () => {
    document.getElementById("pw-ref-start").value = "12:00";
    document.getElementById("pw-ref-end").value = "18:00";
    applyReferenceToSelectedTimezone();
  });
  document.getElementById("pw-start").addEventListener("input", updateWindowPreview);
  document.getElementById("pw-end").addEventListener("input", updateWindowPreview);
  document.getElementById("pd-recip-tz").addEventListener("change", updateWindowPreview);

  let currentPolicy = {};

  function populatePolicyForm(policy) {
    currentPolicy = JSON.parse(JSON.stringify(policy || {}));
    const cr = policy.content_rules || {};
    const tr = policy.tracking || {};
    const dg = policy.deliverability_guardrails || {};
    const aa = policy.auto_approve || {};
    const sw = policy.sending_window || {};
    const sws = policy.sending_windows || {};
    const rl = policy.rate_limits || {};
    const rot = policy.rotation || {};
    const ai = policy.ai_customization || {};
    const fua = policy.follow_up_automation || {};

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
    document.getElementById("pd-auto-pause").checked = dg.auto_pause_on_breach !== false;
    document.getElementById("pd-cooldown-h").value = dg.cooldown_hours ?? 24;
    document.getElementById("pd-auto-sup-bounce").checked = dg.auto_suppress_on_bounce !== false;
    document.getElementById("pd-pause-auth").checked = Boolean(dg.pause_sender_on_auth_fail);
    document.getElementById("pd-max-fu").value = dg.max_follow_ups ?? 3;
    document.getElementById("pd-stop-reply").checked = dg.stop_on_reply !== false;
    document.getElementById("pd-req-consent").checked = Boolean(dg.require_recipient_consent);
    document.getElementById("pd-recip-tz").checked = dg.use_recipient_timezone !== false;

    document.getElementById("pa-en").checked = Boolean(aa.enabled);
    document.getElementById("pa-mode").value = aa.mode || "ai_review";
    document.getElementById("pa-conf").value = aa.min_confidence_score ?? 75;
    document.getElementById("pa-conf-fu").value = aa.min_confidence_score_follow_up ?? 0;
    document.getElementById("pa-max-day").value = aa.max_auto_approvals_per_day ?? 50;
    document.getElementById("pa-req-sum").checked = aa.require_lead_summary !== false;
    const excl = new Set(aa.excluded_email_types || []);
    document.querySelectorAll("input[data-excl-type]").forEach((cb) => {
      cb.checked = excl.has(cb.dataset.exclType);
    });

    const win0 = Array.isArray(sws.windows) && sws.windows.length ? sws.windows[0] : {};
    const baseRef = sws.base_reference || {};
    document.getElementById("pw-en").checked = Boolean(sw.enabled || sws.enabled);
    setTimezoneValue(sws.timezone || sw.timezone || "Asia/Kolkata");
    document.getElementById("pw-auto-ref").checked = baseRef.mode === "ist_convert";
    document.getElementById("pw-ref-start").value = formatHHMM(baseRef.start, 9);
    document.getElementById("pw-ref-end").value = formatHHMM(baseRef.end, 18);
    document.getElementById("pw-start").value = formatHHMM(win0.start, sw.start_hour ?? 9);
    document.getElementById("pw-end").value = formatHHMM(win0.end, sw.end_hour ?? 18);
    updateWindowPreview();
    const activeDays = new Set(win0.days || sw.days || ["mon", "tue", "wed", "thu", "fri"]);
    document.querySelectorAll("input[data-win-day]").forEach((cb) => {
      cb.checked = activeDays.has(cb.dataset.winDay);
    });
    document.getElementById("pw-excl-dates").value = (sws.excluded_dates || []).join(", ");

    document.getElementById("pr-day").value = rl.max_emails_per_day ?? rl.max_per_day ?? 0;
    document.getElementById("pr-hour").value = rl.max_emails_per_hour ?? 0;
    document.getElementById("pr-mb-day").value = rl.max_emails_per_mailbox_per_day ?? 0;
    document.getElementById("pr-min-d").value = rl.min_delay_between_emails_seconds ?? 10;
    document.getElementById("pr-max-d").value = rl.max_delay_between_emails_seconds ?? 30;
    document.getElementById("pr-rcp-wk").value = rl.max_emails_per_recipient_per_week ?? 2;
    document.getElementById("pr-rcp-days").value = rl.min_days_between_recipient_emails ?? 2;

    document.getElementById("pt-open").checked = tr.open_tracking !== false;
    document.getElementById("pt-click").checked = tr.click_tracking !== false;
    document.getElementById("pc-req-plain").checked = Boolean(cr.require_plain_text_version);
    document.getElementById("pc-req-unsub").checked = Boolean(cr.require_unsubscribe);
    document.getElementById("pc-links").value = cr.max_links_per_email ?? 0;
    document.getElementById("pc-imgs").value = cr.max_image_count ?? 0;
    document.getElementById("pc-forbid").value = (cr.forbidden_words || []).join(", ");

    document.getElementById("prot-strat").value = rot.strategy || policy.sender_rotation || "domain_balanced";
    document.getElementById("prot-cool").value = rot.domain_cooldown_seconds ?? 60;
    document.getElementById("prot-stick").checked = rot.thread_stickiness !== false;
    document.getElementById("pai-en").checked = ai.enabled !== false;
    document.getElementById("pai-tone").value = ai.default_tone || "professional";
    document.getElementById("pai-prompt").value = ai.custom_prompt || "";

    document.getElementById("pf-en").checked = fua.enabled !== false;
    document.getElementById("pf-click-d").value = fua.after_click_days ?? 1;
    document.getElementById("pf-open-d").value = fua.after_open_days ?? 2;
    document.getElementById("pf-noopen-d").value = fua.after_no_open_days ?? 3;
    document.getElementById("pf-reeng-d").value = fua.re_engagement_days ?? 14;
    document.getElementById("pf-neg-close").checked = fua.negative_closure_enabled !== false;
    document.getElementById("pf-re-click").checked = fua.reengage_on_click !== false;
    document.getElementById("pf-re-reply").checked = fua.reengage_on_positive_reply !== false;
  }

  function collectPolicyFromForm() {
    const base = JSON.parse(JSON.stringify(currentPolicy || {}));
    const winDays = Array.from(document.querySelectorAll("input[data-win-day]:checked")).map((c) => c.dataset.winDay);
    const exclTypes = Array.from(document.querySelectorAll("input[data-excl-type]:checked")).map((c) => c.dataset.exclType);
    const exclDates = document.getElementById("pw-excl-dates").value.split(",").map((s) => s.trim()).filter(Boolean);
    const startStr = formatHHMM(document.getElementById("pw-start").value, 9);
    const endStr = formatHHMM(document.getElementById("pw-end").value, 18);
    const [startH, startM] = startStr.split(":").map(Number);
    const [endH, endM] = endStr.split(":").map(Number);
    const tz = document.getElementById("pw-tz").value.trim() || "Asia/Kolkata";
    const winEn = document.getElementById("pw-en").checked;
    const rotStrat = document.getElementById("prot-strat").value;
    const openTrk = document.getElementById("pt-open").checked;
    const clickTrk = document.getElementById("pt-click").checked;

    base.content_rules = {
      ...(base.content_rules || {}),
      spam_check_enabled: document.getElementById("pd-spam-en").checked,
      max_spam_score: Number(document.getElementById("pd-spam-max").value) || 60,
      plain_text_only: document.getElementById("pd-plain").checked,
      require_plain_text_version: document.getElementById("pc-req-plain").checked,
      require_unsubscribe: document.getElementById("pc-req-unsub").checked,
      max_links_per_email: Number(document.getElementById("pc-links").value) || 0,
      max_image_count: Number(document.getElementById("pc-imgs").value) || 0,
      forbidden_words: document.getElementById("pc-forbid").value.split(",").map((s) => s.trim()).filter(Boolean),
    };
    base.tracking = {
      ...(base.tracking || {}),
      open_tracking: openTrk,
      inject_pixel: openTrk,
      click_tracking: clickTrk,
      rewrite_links: clickTrk,
      unsubscribe_link: document.getElementById("pd-unsub").checked,
      require_aligned_tracking_domain: document.getElementById("pd-align").checked,
      tracking_domain: document.getElementById("pd-track-dom").value.trim(),
    };
    base.deliverability_guardrails = {
      ...(base.deliverability_guardrails || {}),
      require_dns_verification: document.getElementById("pd-req-dns").checked,
      blacklist_check_enabled: document.getElementById("pd-bl-chk").checked,
      max_bounce_rate_percent: Number(document.getElementById("pd-max-bounce").value) || 5,
      max_complaint_rate_percent: Number(document.getElementById("pd-max-comp").value) || 0.1,
      verify_recipient_mx: document.getElementById("pd-verify-mx").checked,
      block_disposable_emails: document.getElementById("pd-block-disp").checked,
      block_role_emails: document.getElementById("pd-block-role").checked,
      auto_pause_on_breach: document.getElementById("pd-auto-pause").checked,
      cooldown_hours: Number(document.getElementById("pd-cooldown-h").value) || 24,
      auto_suppress_on_bounce: document.getElementById("pd-auto-sup-bounce").checked,
      pause_sender_on_auth_fail: document.getElementById("pd-pause-auth").checked,
      max_follow_ups: Number(document.getElementById("pd-max-fu").value) || 0,
      stop_on_reply: document.getElementById("pd-stop-reply").checked,
      require_recipient_consent: document.getElementById("pd-req-consent").checked,
      use_recipient_timezone: document.getElementById("pd-recip-tz").checked,
    };
    base.auto_approve = {
      ...(base.auto_approve || {}),
      enabled: document.getElementById("pa-en").checked,
      mode: document.getElementById("pa-mode").value,
      min_confidence_score: Number(document.getElementById("pa-conf").value) || 0,
      min_confidence_score_follow_up: Number(document.getElementById("pa-conf-fu").value) || 0,
      max_auto_approvals_per_day: Number(document.getElementById("pa-max-day").value) || 0,
      require_lead_summary: document.getElementById("pa-req-sum").checked,
      excluded_email_types: exclTypes,
    };
    base.sending_window = {
      ...(base.sending_window || {}),
      enabled: winEn,
      timezone: tz,
      start_hour: startH,
      start_minute: startM,
      end_hour: endH,
      end_minute: endM,
      days: winDays,
    };
    base.sending_windows = {
      ...(base.sending_windows || {}),
      enabled: winEn,
      timezone: tz,
      excluded_dates: exclDates,
      windows: [{ days: winDays, start: startStr, end: endStr }],
      base_reference: {
        auto_convert: document.getElementById("pw-auto-ref").checked,
        mode: document.getElementById("pw-auto-ref").checked ? "ist_convert" : "regional_hours",
        timezone: "Asia/Kolkata",
        start: formatHHMM(document.getElementById("pw-ref-start").value, 9),
        end: formatHHMM(document.getElementById("pw-ref-end").value, 18),
      },
    };
    base.rate_limits = {
      ...(base.rate_limits || {}),
      max_emails_per_day: Number(document.getElementById("pr-day").value) || 0,
      max_emails_per_hour: Number(document.getElementById("pr-hour").value) || 0,
      max_emails_per_mailbox_per_day: Number(document.getElementById("pr-mb-day").value) || 0,
      min_delay_between_emails_seconds: Number(document.getElementById("pr-min-d").value) || 0,
      max_delay_between_emails_seconds: Number(document.getElementById("pr-max-d").value) || 0,
      max_emails_per_recipient_per_week: Number(document.getElementById("pr-rcp-wk").value) || 1,
      min_days_between_recipient_emails: Number(document.getElementById("pr-rcp-days").value) || 0,
    };
    base.sender_rotation = rotStrat;
    base.rotation = {
      ...(base.rotation || {}),
      strategy: rotStrat,
      domain_cooldown_seconds: Number(document.getElementById("prot-cool").value) || 0,
      thread_stickiness: document.getElementById("prot-stick").checked,
    };
    base.ai_customization = {
      ...(base.ai_customization || {}),
      enabled: document.getElementById("pai-en").checked,
      default_tone: document.getElementById("pai-tone").value,
      custom_prompt: document.getElementById("pai-prompt").value.trim(),
    };
    base.follow_up_automation = {
      ...(base.follow_up_automation || {}),
      enabled: document.getElementById("pf-en").checked,
      after_click_days: Math.max(0, Number(document.getElementById("pf-click-d").value) || 0),
      after_open_days: Math.max(0, Number(document.getElementById("pf-open-d").value) || 0),
      after_no_open_days: Math.max(0, Number(document.getElementById("pf-noopen-d").value) || 0),
      re_engagement_days: Math.max(1, Number(document.getElementById("pf-reeng-d").value) || 14),
      negative_closure_enabled: document.getElementById("pf-neg-close").checked,
      reengage_on_click: document.getElementById("pf-re-click").checked,
      reengage_on_positive_reply: document.getElementById("pf-re-reply").checked,
    };
    return base;
  }

  async function savePolicyFromForm(successMsg) {
    try {
      const body = collectPolicyFromForm();
      currentPolicy = body;
      await apiFetch(`/api/policy/${qs({ project_id: state.projectId })}`, { method: "PUT", body });
      toast(successMsg, "success");
    } catch (e) { toast(e.message, "error"); }
  }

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

      populatePolicyForm(policy);

      document.getElementById("pol-preset-sel").innerHTML = (presets.presets || [])
        .map((p) => `<option value="${esc(p.id)}">${esc(p.label)} — ${esc(p.description)}</option>`)
        .join("");

      const supRows = sups.suppressions || [];
      document.getElementById("sup-list").innerHTML = supRows.length
        ? `<div class="table-wrap"><table>
            <thead><tr><th>Email</th><th>Reason</th><th>Details / Source</th><th>Scope</th><th>Created</th><th></th></tr></thead>
            <tbody>${supRows
              .map(
                (s) => `<tr>
                  <td>${esc(s.email)}</td>
                  <td><span class="badge badge-red">${esc(s.reason)}</span></td>
                  <td style="max-width:340px;white-space:normal">
                    ${s.source ? `<div class="stat-sub"><strong>${esc(s.source)}</strong></div>` : ""}
                    ${s.notes ? `<div class="stat-sub">${esc(s.notes)}</div>` : (!s.source ? `<span class="stat-sub">—</span>` : "")}
                  </td>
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

  document.getElementById("pol-save-visual").onclick = () => savePolicyFromForm("Policy settings saved!");
  document.getElementById("pol-save-btn").onclick = () => savePolicyFromForm("All policy rules saved!");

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
