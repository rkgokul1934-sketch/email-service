// Shared API client, config state, JWT parser, modal & toast utilities

const STORAGE_KEY = "gtmr_email_ui_config";
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function validUuidOrEmpty(val) {
  const s = (val || "").trim();
  return s && UUID_RE.test(s) ? s : "";
}

function defaultBaseUrl() {
  if (typeof window !== "undefined" && window.location) {
    const { hostname, origin } = window.location;
    if (hostname && hostname !== "localhost" && hostname !== "127.0.0.1") {
      return origin.replace(/\/+$/, "");
    }
  }
  return "http://localhost:8001";
}

export const state = {
  baseUrl: defaultBaseUrl(),
  token: "",
  projectId: "",
  clientId: "",
  activeTab: "overview",
};

export function loadConfig() {
  try {
    const saved = JSON.parse(localStorage.getItem(STORAGE_KEY) || "{}");
    if (saved.baseUrl) {
      const cleaned = saved.baseUrl.replace(/\/+$/, "");
      const isRemotePage =
        typeof window !== "undefined" &&
        window.location?.hostname &&
        window.location.hostname !== "localhost" &&
        window.location.hostname !== "127.0.0.1";
      const isLocalApi = /^https?:\/\/(localhost|127\.0\.0\.1)(:\d+)?$/i.test(cleaned);
      state.baseUrl = isRemotePage && isLocalApi ? defaultBaseUrl() : cleaned;
    }
    if (saved.token) state.token = saved.token;
    state.projectId = validUuidOrEmpty(saved.projectId);
    state.clientId = validUuidOrEmpty(saved.clientId);
  } catch (_) {}
}

export function saveConfig({ baseUrl, token, projectId, clientId }) {
  state.baseUrl = (baseUrl || defaultBaseUrl()).trim().replace(/\/+$/, "");
  state.token = (token || "").trim();
  const rawPid = (projectId || "").trim();
  state.projectId = validUuidOrEmpty(rawPid);
  if (rawPid && !state.projectId) {
    toast("Project ID must be a UUID (ignored invalid value)", "warning");
  }
  const decoded = decodeJwt(state.token);
  state.clientId = validUuidOrEmpty(clientId || decoded?.client_id || "");
  localStorage.setItem(
    STORAGE_KEY,
    JSON.stringify({
      baseUrl: state.baseUrl,
      token: state.token,
      projectId: state.projectId,
      clientId: state.clientId,
    })
  );
  return decoded;
}

export function decodeJwt(token) {
  if (!token || !token.includes(".")) return null;
  try {
    const payload = token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
    return JSON.parse(atob(payload));
  } catch (_) {
    return null;
  }
}

export function apiPrefix() {
  return `${state.baseUrl}/api/v1/email-service`;
}

export function qs(params = {}) {
  const sp = new URLSearchParams();
  Object.entries(params).forEach(([k, v]) => {
    if (v !== undefined && v !== null && v !== "") {
      sp.set(k, String(v));
    }
  });
  const str = sp.toString();
  return str ? `?${str}` : "";
}

export async function apiFetch(path, options = {}) {
  const { method = "GET", body, isFormData = false, rawRoot = false, auth = true } = options;
  const url = rawRoot ? `${state.baseUrl}${path}` : `${apiPrefix()}${path}`;
  const headers = { ...(options.headers || {}) };

  if (auth && state.token) {
    headers["Authorization"] = `Bearer ${state.token}`;
  }
  if (body && !isFormData && !headers["Content-Type"]) {
    headers["Content-Type"] = "application/json";
  }

  const res = await fetch(url, {
    method,
    headers,
    body: body ? (isFormData ? body : JSON.stringify(body)) : undefined,
  });

  const text = await res.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : {};
  } catch (_) {
    data = text;
  }

  if (!res.ok) {
    const detail =
      (data && typeof data === "object" && (data.detail || data.message || data.error)) ||
      (typeof data === "string" && data) ||
      `HTTP ${res.status}`;
    throw new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return data;
}

export function toast(message, type = "info") {
  const container = document.getElementById("toast-container");
  const el = document.createElement("div");
  el.className = `toast ${type}`;
  el.textContent = message;
  container.appendChild(el);
  setTimeout(() => el.remove(), 4200);
}

export function openModal(title, htmlOrNode) {
  document.getElementById("modal-title").textContent = title;
  const body = document.getElementById("modal-body");
  body.innerHTML = "";
  if (typeof htmlOrNode === "string") {
    body.innerHTML = htmlOrNode;
  } else {
    body.appendChild(htmlOrNode);
  }
  document.getElementById("modal-backdrop").classList.remove("hidden");
}

export function closeModal() {
  document.getElementById("modal-backdrop").classList.add("hidden");
}

export function esc(val) {
  return String(val ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

export function statusBadge(status) {
  const s = (status || "unknown").toLowerCase();
  const map = {
    sent: "badge-green",
    approved: "badge-blue",
    draft: "badge-purple",
    queued: "badge-blue",
    sending: "badge-yellow",
    retry: "badge-yellow",
    active: "badge-green",
    warm: "badge-green",
    warming: "badge-yellow",
    paused: "badge-yellow",
    connected: "badge-green",
    healthy: "badge-green",
    closed: "badge-green",
    completed: "badge-green",
    rejected: "badge-red",
    failed: "badge-red",
    bounced: "badge-red",
    disconnected: "badge-red",
    open: "badge-red",
    degraded: "badge-yellow",
    half_open: "badge-yellow",
  };
  return `<span class="badge ${map[s] || ""}">${esc(status || "—")}</span>`;
}

export function fmtDate(iso) {
  if (!iso) return "—";
  try {
    return new Date(iso).toLocaleString();
  } catch (_) {
    return iso;
  }
}

export function todayIso() {
  return new Date().toISOString().slice(0, 10);
}
