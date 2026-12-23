import { state, loadConfig, saveConfig, decodeJwt, apiFetch, closeModal, toast } from "./api.js";
import { renderOverview } from "./tabs/overview.js";
import { renderEmails } from "./tabs/emails.js";
import { renderReplies } from "./tabs/replies.js";
import { renderLeads } from "./tabs/leads.js";
import { renderSenders } from "./tabs/senders.js";
import { renderWarmup } from "./tabs/warmup.js";
import { renderTemplates } from "./tabs/templates.js";
import { renderSoul } from "./tabs/soul.js";
import { renderDocuments } from "./tabs/documents.js";
import { renderPolicy } from "./tabs/policy.js";
import { renderQueues } from "./tabs/queues.js";
import { renderTracking } from "./tabs/tracking.js";

const TABS = {
  overview: renderOverview,
  emails: renderEmails,
  replies: renderReplies,
  leads: renderLeads,
  senders: renderSenders,
  warmup: renderWarmup,
  soul: renderSoul,
  templates: renderTemplates,
  documents: renderDocuments,
  policy: renderPolicy,
  queues: renderQueues,
  tracking: renderTracking,
};

function syncTopBar() {
  document.getElementById("cfg-base-url").value = state.baseUrl;
  document.getElementById("cfg-project-id").value = state.projectId;
  document.getElementById("swagger-link").href = `${state.baseUrl}/docs`;

  const appShell = document.querySelector(".app-shell");
  const banner = document.getElementById("jwt-banner");
  const authScreen = document.getElementById("auth-screen");
  const tabContent = document.getElementById("tab-content");
  const userPill = document.getElementById("auth-user-pill");
  const btnOpenAuth = document.getElementById("btn-open-auth");
  const btnLogout = document.getElementById("btn-logout");

  const claims = decodeJwt(state.token);
  if (claims) {
    appShell?.classList.remove("auth-locked");
    authScreen.classList.add("hidden");
    tabContent.classList.remove("hidden");
    userPill.classList.remove("hidden");
    userPill.textContent = `${claims.email || claims.sub}`;
    btnOpenAuth.classList.add("hidden");
    btnLogout.classList.remove("hidden");

    banner.classList.remove("hidden");
    banner.innerHTML = `
      <span>Signed in as <strong>${claims.email || claims.sub}</strong> • Role: <strong>${claims.role || "member"}</strong> • Client: <code>${claims.client_id}</code></span>
      <span>Session active</span>
    `;
  } else {
    appShell?.classList.add("auth-locked");
    authScreen.classList.remove("hidden");
    tabContent.classList.add("hidden");
    userPill.classList.add("hidden");
    btnOpenAuth.classList.remove("hidden");
    btnLogout.classList.add("hidden");
    banner.classList.add("hidden");
  }
}

async function checkHealth() {
  const pill = document.getElementById("health-pill");
  const txt = document.getElementById("health-text");
  try {
    const h = await apiFetch("/health", { auth: false });
    pill.className = `health-pill ${h.status === "healthy" ? "online" : "degraded"}`;
    txt.textContent = h.status === "healthy" ? "API Online" : `API ${h.status}`;
  } catch (_) {
    pill.className = "health-pill offline";
    txt.textContent = "API Offline";
  }
}

async function openTab(tabName) {
  state.activeTab = tabName;
  document.querySelectorAll(".nav-btn").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tabName);
  });
  if (!decodeJwt(state.token)) {
    return;
  }
  const container = document.getElementById("tab-content");
  container.innerHTML = `<div class="empty-state">Loading…</div>`;
  const renderer = TABS[tabName] || renderOverview;
  await renderer(container);
}

function switchAuthMode(mode) {
  const isLogin = mode === "login";
  document.getElementById("auth-tab-login").classList.toggle("active", isLogin);
  document.getElementById("auth-tab-register").classList.toggle("active", !isLogin);
  document.getElementById("auth-login-form").classList.toggle("hidden", !isLogin);
  document.getElementById("auth-register-form").classList.toggle("hidden", isLogin);
}

function init() {
  loadConfig();
  syncTopBar();
  checkHealth();

  document.getElementById("nav-tabs").addEventListener("click", (e) => {
    const btn = e.target.closest(".nav-btn");
    if (!btn) return;
    if (!decodeJwt(state.token)) {
      toast("Please sign in or create an account first", "warning");
      return;
    }
    openTab(btn.dataset.tab);
  });

  document.getElementById("btn-save-cfg").onclick = async () => {
    saveConfig({
      baseUrl: document.getElementById("cfg-base-url").value,
      token: state.token,
      projectId: document.getElementById("cfg-project-id").value,
      clientId: state.clientId,
    });
    syncTopBar();
    await checkHealth();
    toast("Context settings saved", "success");
    if (decodeJwt(state.token)) openTab(state.activeTab);
  };

  document.getElementById("btn-open-auth").onclick = () => {
    document.getElementById("auth-screen").classList.remove("hidden");
    document.getElementById("login-email").focus();
  };

  document.getElementById("btn-logout").onclick = () => {
    saveConfig({
      baseUrl: state.baseUrl,
      token: "",
      projectId: "",
      clientId: "",
    });
    syncTopBar();
    toast("Signed out", "info");
  };

  document.getElementById("auth-tab-login").onclick = () => switchAuthMode("login");
  document.getElementById("auth-tab-register").onclick = () => switchAuthMode("register");

  document.querySelectorAll("[data-toggle-password]").forEach((btn) => {
    btn.onclick = () => {
      const input = document.getElementById(btn.dataset.togglePassword);
      if (!input) return;
      const showing = input.type === "text";
      input.type = showing ? "password" : "text";
      btn.querySelector(".icon-eye")?.classList.toggle("hidden", !showing);
      btn.querySelector(".icon-eye-off")?.classList.toggle("hidden", showing);
      const label = showing ? "Show password" : "Hide password";
      btn.setAttribute("aria-label", label);
      btn.setAttribute("title", label);
    };
  });

  const _nextProjectIdForSession = (prevClientId, nextToken, nextClientId) => {
    const claims = decodeJwt(nextToken);
    const resolvedClientId = nextClientId || claims?.client_id || "";
    if (prevClientId && resolvedClientId && prevClientId !== resolvedClientId) {
      return "";
    }
    return document.getElementById("cfg-project-id").value;
  };

  document.getElementById("auth-login-form").onsubmit = async (e) => {
    e.preventDefault();
    try {
      const prevClientId = state.clientId || decodeJwt(state.token)?.client_id || "";
      saveConfig({
        baseUrl: document.getElementById("cfg-base-url").value,
        token: "",
        projectId: document.getElementById("cfg-project-id").value,
        clientId: "",
      });
      const email = document.getElementById("login-email").value.trim();
      const password = document.getElementById("login-password").value;
      const res = await apiFetch("/api/auth/login", {
        method: "POST",
        auth: false,
        body: { email, password },
      });
      saveConfig({
        baseUrl: state.baseUrl,
        token: res.access_token,
        projectId: _nextProjectIdForSession(prevClientId, res.access_token, res.user?.client_id),
        clientId: res.user?.client_id || "",
      });
      syncTopBar();
      await checkHealth();
      toast(`Signed in as ${res.user?.email || email}`, "success");
      openTab(state.activeTab);
    } catch (err) {
      toast(err.message, "error");
    }
  };

  document.getElementById("auth-register-form").onsubmit = async (e) => {
    e.preventDefault();
    try {
      const prevClientId = state.clientId || decodeJwt(state.token)?.client_id || "";
      saveConfig({
        baseUrl: document.getElementById("cfg-base-url").value,
        token: "",
        projectId: "",
        clientId: "",
      });
      const name = document.getElementById("reg-name").value.trim();
      const email = document.getElementById("reg-email").value.trim();
      const password = document.getElementById("reg-password").value;
      const res = await apiFetch("/api/auth/register", {
        method: "POST",
        auth: false,
        body: { name, email, password },
      });
      saveConfig({
        baseUrl: state.baseUrl,
        token: res.access_token,
        projectId: _nextProjectIdForSession(prevClientId, res.access_token, res.user?.client_id),
        clientId: res.user?.client_id || "",
      });
      syncTopBar();
      await checkHealth();
      toast(`Account created for ${res.user?.email || email}`, "success");
      openTab(state.activeTab);
    } catch (err) {
      toast(err.message, "error");
    }
  };

  document.getElementById("auth-jwt-form").onsubmit = async (e) => {
    e.preventDefault();
    const token = document.getElementById("ext-jwt-input").value.trim();
    if (!decodeJwt(token)) {
      return toast("Invalid JWT format", "error");
    }
    const prevClientId = state.clientId || decodeJwt(state.token)?.client_id || "";
    saveConfig({
      baseUrl: document.getElementById("cfg-base-url").value,
      token,
      projectId: _nextProjectIdForSession(prevClientId, token, ""),
      clientId: "",
    });
    syncTopBar();
    await checkHealth();
    toast("Connected using external JWT", "success");
    openTab(state.activeTab);
  };

  document.getElementById("btn-refresh-tab").onclick = () => openTab(state.activeTab);
  document.getElementById("modal-close").onclick = closeModal;
  document.getElementById("modal-backdrop").onclick = (e) => {
    if (e.target.id === "modal-backdrop") closeModal();
  };

  if (decodeJwt(state.token)) {
    openTab("overview");
  }
}

init();
