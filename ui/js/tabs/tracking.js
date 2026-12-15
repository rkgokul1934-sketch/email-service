import { apiFetch, state, qs, toast, esc, statusBadge } from "../api.js";
import { renderKvGrid } from "../renderers.js";

export async function renderTracking(container) {
  container.innerHTML = `
    <div class="page-header">
      <div>
        <h1>Tracking &amp; Events Tester</h1>
        <p>Test open pixels, click-redirect URLs, internal event ingestion, and visitor geolocation logging.</p>
      </div>
    </div>

    <div class="grid-2">
      <div class="card">
        <div class="card-header">
          <h3 class="card-title">Simulate Open / Click / Unsubscribe</h3>
          <span class="badge badge-blue">/t/o/*, /t/c/* &amp; /t/u/*</span>
        </div>
        <div class="form-grid" style="margin-bottom:12px">
          <div class="form-group" style="grid-column:1 / -1">
            <label>Tracking ID or Send Job UUID*</label>
            <input id="trk-id" placeholder="e.g. UUID from email_send_jobs.tracking_id" />
          </div>
          <div class="form-group" style="grid-column:1 / -1">
            <label>Destination URL (for click test)</label>
            <input id="trk-url" value="https://www.gtmer.ai/pricing" />
          </div>
        </div>
        <div class="actions-row" style="margin-bottom:10px">
          <button id="trk-open-btn" class="btn btn-primary btn-sm">👁 Trigger Open Pixel</button>
          <button id="trk-click-btn" class="btn btn-sm">🖱 Open Click Redirect ↗</button>
          <button id="trk-unsub-post-btn" class="btn btn-danger btn-sm">🚫 1-Click Unsubscribe (POST)</button>
          <button id="trk-unsub-get-btn" class="btn btn-xs">Open Unsubscribe Page ↗</button>
        </div>
        <div id="trk-sim-out"></div>
      </div>

      <div class="card">
        <div class="card-header">
          <h3 class="card-title">Ingest Internal Tracking Event</h3>
          <span class="badge badge-blue">POST /internal/track-event</span>
        </div>
        <form id="trk-event-form" class="form-grid">
          <div class="form-group"><label>Tracking ID*</label><input id="te-tid" required /></div>
          <div class="form-group">
            <label>Event Type</label>
            <select id="te-type">
              <option value="open">open</option>
              <option value="click">click</option>
              <option value="bounce">bounce</option>
              <option value="unsubscribe">unsubscribe</option>
            </select>
          </div>
          <div class="form-group" style="grid-column:1 / -1"><label>Link URL (optional)</label><input id="te-url" placeholder="https://example.com" /></div>
          <div class="actions-row" style="grid-column:1 / -1">
            <button type="submit" class="btn btn-primary btn-sm">Record Event</button>
          </div>
        </form>
        <div id="te-out" style="margin-top:10px"></div>
      </div>
    </div>

    <div class="card">
      <div class="card-header">
        <h3 class="card-title">Record Visitor Location</h3>
        <span class="badge badge-blue">POST /visitor-location</span>
      </div>
      <form id="trk-loc-form" class="form-grid">
        <div class="form-group"><label>Tracking ID*</label><input id="tl-tid" required /></div>
        <div class="form-group"><label>City</label><input id="tl-city" value="Bengaluru" /></div>
        <div class="form-group"><label>Region</label><input id="tl-region" value="Karnataka" /></div>
        <div class="form-group"><label>Country</label><input id="tl-country" value="India" /></div>
        <div class="form-group"><label>Country Code</label><input id="tl-cc" value="IN" /></div>
        <div class="form-group"><label>IP</label><input id="tl-ip" value="127.0.0.1" /></div>
        <div class="actions-row" style="grid-column:1 / -1">
          <button type="submit" class="btn btn-primary btn-sm">Save Visitor Location</button>
        </div>
      </form>
      <div id="tl-out" style="margin-top:10px"></div>
    </div>
  `;

  document.getElementById("trk-open-btn").onclick = async () => {
    const tid = document.getElementById("trk-id").value.trim();
    if (!tid) return toast("Enter a tracking ID", "warning");
    try {
      const res = await fetch(`${state.baseUrl}/t/o/${tid}.png`);
      document.getElementById("trk-sim-out").innerHTML = `<div class="stat-sub">GET /t/o/${esc(tid)}.png → HTTP ${res.status} (${esc(res.headers.get("content-type"))})</div>`;
      toast(`Pixel fetched (HTTP ${res.status})`, res.ok ? "success" : "error");
    } catch (e) { toast(e.message, "error"); }
  };

  document.getElementById("trk-click-btn").onclick = () => {
    const tid = document.getElementById("trk-id").value.trim();
    const url = document.getElementById("trk-url").value.trim();
    if (!tid || !url) return toast("Enter tracking ID and destination URL", "warning");
    window.open(`${state.baseUrl}/t/c/${encodeURIComponent(tid)}/preview${qs({ url })}`, "_blank");
  };

  document.getElementById("trk-unsub-post-btn").onclick = async () => {
    const tid = document.getElementById("trk-id").value.trim();
    if (!tid) return toast("Enter a tracking ID", "warning");
    try {
      const res = await apiFetch(`/t/u/${encodeURIComponent(tid)}`, { rawRoot: true, auth: false, method: "POST" });
      document.getElementById("trk-sim-out").innerHTML = `
        <div class="result-panel">
          <div class="result-header">
            <strong>1-Click Unsubscribe Result</strong>
            ${statusBadge(res.success ? "active" : "failed")}
          </div>
          ${renderKvGrid([
            ["Status", res.status || (res.success ? "unsubscribed" : "not_found")],
            ["Recipient Email", res.email || "—"],
          ])}
        </div>
      `;
      toast(res.success ? "Unsubscribed & suppressed" : "Tracking ID not found", res.success ? "success" : "warning");
    } catch (e) { toast(e.message, "error"); }
  };

  document.getElementById("trk-unsub-get-btn").onclick = () => {
    const tid = document.getElementById("trk-id").value.trim();
    if (!tid) return toast("Enter a tracking ID", "warning");
    window.open(`${state.baseUrl}/t/u/${encodeURIComponent(tid)}`, "_blank");
  };

  document.getElementById("trk-event-form").onsubmit = async (ev) => {
    ev.preventDefault();
    try {
      const res = await apiFetch("/internal/track-event", {
        rawRoot: true,
        auth: false,
        method: "POST",
        body: {
          tracking_id: document.getElementById("te-tid").value.trim(),
          event_type: document.getElementById("te-type").value,
          link_url: document.getElementById("te-url").value.trim() || null,
        },
      });
      document.getElementById("te-out").innerHTML = `
        <div class="result-panel">
          <div class="result-header">
            <strong>Tracking Event Result</strong>
            <span class="badge ${res.success ? "badge-green" : "badge-yellow"}">${res.success ? "RECORDED" : "IGNORED"}</span>
          </div>
          ${renderKvGrid([
            ["Event ID", res.event_id || "—"],
            ["Outcome", res.success ? "Stored in analytics event log" : res.message || "Deduplicated or send job not found"],
          ])}
        </div>
      `;
      toast(res.success ? "Event recorded" : res.message, res.success ? "success" : "warning");
    } catch (e) { toast(e.message, "error"); }
  };

  document.getElementById("trk-loc-form").onsubmit = async (ev) => {
    ev.preventDefault();
    try {
      const res = await apiFetch("/visitor-location", {
        rawRoot: true,
        auth: false,
        method: "POST",
        body: {
          tracking_id: document.getElementById("tl-tid").value.trim(),
          city: document.getElementById("tl-city").value.trim(),
          region: document.getElementById("tl-region").value.trim(),
          country: document.getElementById("tl-country").value.trim(),
          country_code: document.getElementById("tl-cc").value.trim(),
          ip: document.getElementById("tl-ip").value.trim(),
        },
      });
      document.getElementById("tl-out").innerHTML = `
        <div class="result-panel">
          <div class="result-header">
            <strong>Visitor Location Result</strong>
            <span class="badge ${res.success ? "badge-green" : "badge-red"}">${res.success ? "SAVED" : "FAILED"}</span>
          </div>
          ${renderKvGrid([
            ["Location", [document.getElementById("tl-city").value.trim(), document.getElementById("tl-region").value.trim(), document.getElementById("tl-country").value.trim()].filter(Boolean).join(", ") || "—"],
            ["Status", res.success ? "Attached to send job metadata" : res.message || res.error || "Send job not found"],
          ])}
        </div>
      `;
      toast(res.success ? "Location saved" : res.message || res.error, res.success ? "success" : "warning");
    } catch (e) { toast(e.message, "error"); }
  };
}
