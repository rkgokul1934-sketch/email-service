import { apiFetch, state, decodeJwt, toast, esc, fmtDate } from "../api.js";

const TONES = ["professional", "consultative", "friendly", "casual", "authoritative"];

export async function renderSoul(container) {
  const claims = decodeJwt(state.token);
  const accountLabel = claims?.email || claims?.sub || "Current Login";
  const clientLabel = claims?.client_id || state.clientId || "";

  container.innerHTML = `
    <div class="section-header">
      <div>
        <h2>Soul &amp; Brand Profile</h2>
        <p class="muted">
          Dedicated brand identity for <strong>${esc(accountLabel)}</strong>
          ${clientLabel ? `(<code>${esc(clientLabel)}</code>)` : ""}.
          Paste your website link to analyze your business and personalize all AI emails.
        </p>
      </div>
      <div class="actions-row">
        <span id="soul-status-badge" class="badge badge-yellow">Loading…</span>
        <button id="soul-reload-btn" class="btn btn-sm">↻ Reload</button>
      </div>
    </div>

    <div class="card" style="margin-bottom:16px">
      <div class="card-header">
        <h3 class="card-title">1. Analyze Website Link</h3>
        <span class="badge badge-blue">POST /api/soul/analyze</span>
      </div>
      <form id="soul-analyze-form" class="form-grid">
        <div class="form-group" style="grid-column:1 / -1">
          <label for="soul-analyze-url">Your Company Website Link*</label>
          <div style="display:flex;gap:8px;flex-wrap:wrap">
            <input id="soul-analyze-url" type="url" required placeholder="https://annulartek.com" style="flex:1;min-width:260px" />
            <button id="soul-analyze-btn" type="submit" class="btn btn-primary">🔍 Analyze Link &amp; Auto-Fill Soul</button>
          </div>
          <small class="muted">Crawls your homepage, services, products, and portfolio/case-study pages, extracts what your company offers, and saves your Brand Soul for this login.</small>
        </div>
      </form>
      <div id="soul-extract-meta" class="muted" style="font-size:12px;margin-top:8px"></div>
    </div>

    <div class="card">
      <div class="card-header">
        <h3 class="card-title">2. Brand Soul Used in Emails</h3>
        <span class="badge badge-blue">PUT /api/soul/</span>
      </div>
      <form id="soul-save-form" class="form-grid">
        <div class="form-group">
          <label for="sf-company">Company Name*</label>
          <input id="sf-company" required placeholder="Annular Technologies" />
        </div>
        <div class="form-group">
          <label for="sf-website">Website URL</label>
          <input id="sf-website" type="url" placeholder="https://annulartek.com" />
        </div>
        <div class="form-group">
          <label for="sf-tagline">Tagline / Positioning</label>
          <input id="sf-tagline" placeholder="Custom software & digital transformation solutions" />
        </div>
        <div class="form-group">
          <label for="sf-tone">Default Brand Tone</label>
          <select id="sf-tone">
            ${TONES.map((t) => `<option value="${t}">${t}</option>`).join("")}
          </select>
        </div>

        <div class="form-group" style="grid-column:1 / -1">
          <label for="sf-summary">Company Summary (What we do)</label>
          <textarea id="sf-summary" rows="3" placeholder="Explain clearly what your company builds or delivers..."></textarea>
        </div>
        <div class="form-group" style="grid-column:1 / -1">
          <label for="sf-services">Services / Products Offered</label>
          <textarea id="sf-services" rows="2" placeholder="Web & mobile development, cloud automation, enterprise workflows..."></textarea>
        </div>
        <div class="form-group" style="grid-column:1 / -1">
          <label for="sf-value">Value Proposition (How we help clients)</label>
          <textarea id="sf-value" rows="2" placeholder="Why clients choose your team and what real operational problems you solve..."></textarea>
        </div>
        <div class="form-group" style="grid-column:1 / -1">
          <label for="sf-audience">Target Audience</label>
          <input id="sf-audience" placeholder="Growing B2B teams, clinics, consulting firms, enterprise operations..." />
        </div>

        <div class="form-group">
          <label for="sf-about-url">About Page URL (Optional)</label>
          <input id="sf-about-url" type="url" placeholder="https://annulartek.com/about" />
        </div>
        <div class="form-group">
          <label for="sf-demo-url">Demo Page URL (Optional)</label>
          <input id="sf-demo-url" type="url" placeholder="https://annulartek.com/demo" />
        </div>
        <div class="form-group">
          <label for="sf-pricing-url">Pricing URL (Optional)</label>
          <input id="sf-pricing-url" type="url" placeholder="https://annulartek.com/pricing" />
        </div>
        <div class="form-group">
          <label for="sf-booking-url">Booking / Call URL (Optional)</label>
          <input id="sf-booking-url" type="url" placeholder="https://cal.com/..." />
        </div>

        <div class="form-group" style="grid-column:1 / -1;margin-top:8px">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;gap:8px;flex-wrap:wrap">
            <div>
              <label style="margin:0">Discovered Services, Products &amp; Case Studies</label>
              <small class="muted" style="display:block">Auto-extracted from your site and matched against each lead&apos;s website pages (70% email focus).</small>
            </div>
            <button type="button" id="soul-add-catalog-btn" class="btn btn-sm">+ Add Service / Product / Case Study</button>
          </div>
          <div id="soul-catalog-list" style="display:flex;flex-direction:column;gap:8px"></div>
        </div>

        <div class="actions-row" style="grid-column:1 / -1;justify-content:space-between">
          <div style="display:flex;gap:8px">
            <button type="submit" class="btn btn-primary btn-sm">💾 Save Soul</button>
            <button type="button" id="soul-reset-btn" class="btn btn-danger btn-sm">Reset Soul</button>
          </div>
          <span id="soul-updated-at" class="muted" style="font-size:12px"></span>
        </div>
      </form>
    </div>
  `;

  function populateForm(data) {
    const urls = data.company_urls || {};
    document.getElementById("soul-analyze-url").value = data.website_url || urls.website || "";
    document.getElementById("sf-company").value = data.company_name || "";
    document.getElementById("sf-website").value = data.website_url || urls.website || "";
    document.getElementById("sf-tagline").value = data.tagline || "";
    document.getElementById("sf-tone").value = TONES.includes(data.tone) ? data.tone : "professional";
    document.getElementById("sf-summary").value = data.summary || "";
    document.getElementById("sf-services").value = data.services || "";
    document.getElementById("sf-value").value = data.value_proposition || "";
    document.getElementById("sf-audience").value = data.target_audience || "";
    document.getElementById("sf-about-url").value = urls.about || "";
    document.getElementById("sf-demo-url").value = urls.demo || "";
    document.getElementById("sf-pricing-url").value = urls.pricing || "";
    document.getElementById("sf-booking-url").value = urls.booking || "";

    const badge = document.getElementById("soul-status-badge");
    if (data.exists && data.company_name) {
      badge.className = "badge badge-green";
      badge.textContent = `Active: ${data.company_name}`;
    } else {
      badge.className = "badge badge-yellow";
      badge.textContent = "Not configured yet";
    }

    document.getElementById("soul-updated-at").textContent = data.updated_at
      ? `Last saved: ${fmtDate(data.updated_at)}`
      : "";

    const ext = data.extracted_data || {};
    const catalog = Array.isArray(data.catalog_items)
      ? data.catalog_items
      : (Array.isArray(ext.catalog_items) ? ext.catalog_items : []);
    renderCatalogRows(catalog);

    const metaEl = document.getElementById("soul-extract-meta");
    if (ext.analyzed_url) {
      const pages = Array.isArray(ext.pages_fetched) ? ext.pages_fetched.length : 1;
      metaEl.innerHTML = `Analyzed <strong>${esc(ext.analyzed_url)}</strong> (${pages} page${pages > 1 ? "s" : ""}) • Found <strong>${catalog.length}</strong> offering(s) • Title: <em>${esc(ext.page_title || "—")}</em>`;
    } else {
      metaEl.textContent = "";
    }
  }

  function collectCatalogRows() {
    const rows = Array.from(document.querySelectorAll("#soul-catalog-list .catalog-row"));
    return rows.map((row) => ({
      name: row.querySelector(".cat-name")?.value.trim() || "",
      category: row.querySelector(".cat-category")?.value || "service",
      url: row.querySelector(".cat-url")?.value.trim() || "",
      short_description: row.querySelector(".cat-desc")?.value.trim() || "",
      best_for: row.querySelector(".cat-best")?.value.trim() || "",
    })).filter((x) => x.name);
  }

  function renderCatalogRows(items) {
    const listEl = document.getElementById("soul-catalog-list");
    if (!items || !items.length) {
      listEl.innerHTML = `<div class="muted" style="font-size:12px;padding:10px;border:1px dashed var(--border);border-radius:8px">No products or case studies extracted yet. Click <strong>Analyze Link &amp; Auto-Fill Soul</strong> above or <strong>+ Add Service / Product / Case Study</strong>.</div>`;
      return;
    }
    listEl.innerHTML = items.map((item) => {
      const cat = ["product", "service", "case_study"].includes(item.category) ? item.category : "service";
      return `
        <div class="catalog-row" style="padding:10px;border:1px solid var(--border);border-radius:8px;background:rgba(255,255,255,0.02)">
          <div style="display:grid;grid-template-columns:1.2fr 140px 1.3fr auto;gap:8px;align-items:center;margin-bottom:6px">
            <input class="cat-name" placeholder="Name (e.g. Prani, Autonest)" value="${esc(item.name || "")}" />
            <select class="cat-category">
              <option value="service" ${cat === "service" ? "selected" : ""}>Service</option>
              <option value="product" ${cat === "product" ? "selected" : ""}>Product</option>
              <option value="case_study" ${cat === "case_study" ? "selected" : ""}>Case Study</option>
            </select>
            <input class="cat-url" type="url" placeholder="https://..." value="${esc(item.url || "")}" />
            <button type="button" class="btn btn-sm btn-danger cat-remove-btn" title="Remove">✕</button>
          </div>
          <div style="display:grid;grid-template-columns:1.5fr 1fr;gap:8px">
            <input class="cat-desc" placeholder="Short description of what it does / delivers" value="${esc(item.short_description || item.description || "")}" />
            <input class="cat-best" placeholder="Best matching topics (e.g. animal welfare, AI QA testing)" value="${esc(item.best_for || "")}" />
          </div>
        </div>
      `;
    }).join("");
    listEl.querySelectorAll(".cat-remove-btn").forEach((btn) => {
      btn.onclick = () => {
        btn.closest(".catalog-row")?.remove();
        if (!document.querySelectorAll("#soul-catalog-list .catalog-row").length) renderCatalogRows([]);
      };
    });
  }

  document.getElementById("soul-add-catalog-btn").onclick = () => {
    const current = collectCatalogRows();
    current.push({ name: "", category: "product", url: "", short_description: "", best_for: "" });
    renderCatalogRows(current);
  };

  async function loadSoul() {
    try {
      const data = await apiFetch("/api/soul/");
      populateForm(data);
    } catch (err) {
      toast(`Failed to load Soul: ${err.message}`, "error");
    }
  }

  document.getElementById("soul-reload-btn").onclick = loadSoul;

  document.getElementById("soul-analyze-form").onsubmit = async (e) => {
    e.preventDefault();
    const btn = document.getElementById("soul-analyze-btn");
    const rawUrl = document.getElementById("soul-analyze-url").value.trim();
    if (!rawUrl) return toast("Enter your website URL first", "warning");

    btn.disabled = true;
    btn.textContent = "Analyzing website…";
    try {
      const data = await apiFetch("/api/soul/analyze", {
        method: "POST",
        body: { website_url: rawUrl, save: true },
      });
      populateForm(data);
      toast(`Website analyzed & Soul saved for ${data.company_name || rawUrl}`, "success");
    } catch (err) {
      toast(err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "🔍 Analyze Link & Auto-Fill Soul";
    }
  };

  document.getElementById("soul-save-form").onsubmit = async (e) => {
    e.preventDefault();
    const websiteUrl = document.getElementById("sf-website").value.trim();
    const companyUrls = {
      ...(websiteUrl ? { website: websiteUrl } : {}),
      ...(document.getElementById("sf-about-url").value.trim() ? { about: document.getElementById("sf-about-url").value.trim() } : {}),
      ...(document.getElementById("sf-demo-url").value.trim() ? { demo: document.getElementById("sf-demo-url").value.trim() } : {}),
      ...(document.getElementById("sf-pricing-url").value.trim() ? { pricing: document.getElementById("sf-pricing-url").value.trim() } : {}),
      ...(document.getElementById("sf-booking-url").value.trim() ? { booking: document.getElementById("sf-booking-url").value.trim() } : {}),
    };
    try {
      const data = await apiFetch("/api/soul/", {
        method: "PUT",
        body: {
          company_name: document.getElementById("sf-company").value.trim(),
          website_url: websiteUrl,
          tagline: document.getElementById("sf-tagline").value.trim(),
          tone: document.getElementById("sf-tone").value,
          summary: document.getElementById("sf-summary").value.trim(),
          services: document.getElementById("sf-services").value.trim(),
          value_proposition: document.getElementById("sf-value").value.trim(),
          target_audience: document.getElementById("sf-audience").value.trim(),
          company_urls: companyUrls,
          catalog_items: collectCatalogRows(),
        },
      });
      populateForm(data);
      toast("Brand Soul saved for your account", "success");
    } catch (err) {
      toast(err.message, "error");
    }
  };

  document.getElementById("soul-reset-btn").onclick = async () => {
    if (!confirm("Reset Brand Soul for this login?")) return;
    try {
      await apiFetch("/api/soul/", { method: "DELETE" });
      await loadSoul();
      toast("Soul cleared for this account", "info");
    } catch (err) {
      toast(err.message, "error");
    }
  };

  await loadSoul();
}
