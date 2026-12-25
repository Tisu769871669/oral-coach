// oral-coach v4 · app bootstrap: hash router, shell (side rail / tab bar), login gate,
// engine follow, offline state, service worker. The shell is public (no private data in it);
// whether we are logged in comes from GET /api/me (docs/hub-api.md §1).

import { icon, brandMark } from "./icons.js";
import { store, set, subscribe, applyRoot, setSettings } from "./store.js";
import { $, wireEngineActions, closeLayer, closePopover, toast, esc } from "./ui.js";
import { hub, setHubHooks, setEngineHooks, installReviewSync, onQueueChange, clearPrivateCaches, clearConnection } from "./api/index.js";
import { followEngine, stopFollowing, onEngineReady } from "./engine_ctl.js";
import * as home from "./pages/home.js";
import * as login from "./pages/login.js";

// Pages other than home / login load on first visit (keeps the first paint small on 4G).
const lazy = (load) => { let p = null; return () => (p ||= load()); };
const ROUTES = {
  home: { mod: () => Promise.resolve(home), shell: true, tab: "home", title: "练习" },
  login: { mod: () => Promise.resolve(login), shell: false, title: "登录", public: true },
  setup: { mod: lazy(() => import("./pages/setup.js")), shell: false, title: "设置口令", public: true },
  call: { mod: lazy(() => import("./pages/call.js")), shell: false, title: "通话" },
  review: { mod: lazy(() => import("./pages/review.js")), shell: true, tab: "history", title: "复盘" },
  practice: { mod: lazy(() => import("./pages/practice.js")), shell: true, tab: "practice", title: "复习" },
  progress: { mod: lazy(() => import("./pages/progress.js")), shell: true, tab: "progress", title: "进度" },
  history: { mod: lazy(() => import("./pages/history.js")), shell: true, tab: "history", title: "记录" },
  demo: { mod: lazy(() => import("./pages/demo.js")), shell: true, tab: "demo", title: "跟读演示" },
};
const loadSettings = lazy(() => import("./settings.js"));

/** Set by the demo hub only (node demo/start.mjs): recorded audio and scores, no model. */
const demo = () => store.me?.features?.demo || null;
const DEMO_TAB = { key: "demo", href: "#/demo", label: "演示", ic: "mic" };
const tabs = () => (demo() ? [DEMO_TAB, ...TABS] : TABS);

const TABS = [
  { key: "home", href: "#/home", label: "练习", ic: "home" },
  { key: "practice", href: "#/practice", label: "复习", ic: "cards", badge: () => store.dueCount || 0 },
  { key: "progress", href: "#/progress", label: "进度", ic: "chart" },
  { key: "history", href: "#/history", label: "记录", ic: "history" },
];

function parseHash() {
  // Opened at the hub's /setup URL (first run) without a hash → the setup page.
  const raw = location.hash.replace(/^#\/?/, "") || (/\/setup\/?$/.test(location.pathname) ? "setup" : "home");
  // Deploy link https://…/setup#code=<one-time code> (DEPLOY.md §2): the setup page with the code filled in.
  if (/^code=/.test(raw)) return { name: "setup", parts: [], params: Object.fromEntries(new URLSearchParams(raw)) };
  const [path, query = ""] = raw.split("?");
  const parts = path.split("/").filter(Boolean);
  return { name: parts[0] || "home", parts: parts.slice(1), params: Object.fromEntries(new URLSearchParams(query)) };
}

const demoText = () => {
  const real = current && (current.name === "demo" || (current.name === "review" && current.parts[0] === demo().session_id));
  return real ? "演示用的是录好的结果，没有现场跑模型" : "这一页的学习数据是假的，只用来看界面";
};
const bannerHtml = () => (demo()
  ? `<div class="global-banner demo-banner" role="note">${icon("info")}<span>${demoText()}</span></div>`
  : store.offline
  ? `<div class="global-banner" role="status">${icon("wifiOff")}<span>离线中 · 可以复习已缓存的错题和生词，联网后自动同步${store.pendingReviews ? `（${store.pendingReviews} 条待同步）` : ""}</span></div>`
  : "");

function shellHtml(tab) {
  return `
    <div data-slot="global-banner">${bannerHtml()}</div>
    <div class="shell">
      <nav class="rail" aria-label="主导航">
        <a class="brand" href="#/home">${brandMark()}<span class="brand-name">开口<small>oral-coach</small></span></a>
        ${tabs().map((t) => `<a class="rail-link" href="${t.href}" data-tab="${t.key}" ${t.key === tab ? 'aria-current="page"' : ""}>${icon(t.ic)}${t.label}<span class="count" data-badge="${t.key}" ${t.badge && t.badge() ? "" : "hidden"}>${t.badge ? t.badge() : ""}</span></a>`).join("")}
        <div class="rail-foot">
          <button class="rail-link" data-action="settings">${icon("settings")}设置</button>
        </div>
      </nav>
      <main class="shell-main" id="main" tabindex="-1"></main>
    </div>
    <nav class="tabbar" aria-label="主导航" style="--tabs:${tabs().length}">
      ${tabs().map((t) => `<a class="tab" href="${t.href}" data-tab="${t.key}" ${t.key === tab ? 'aria-current="page"' : ""}>${icon(t.ic)}<span>${t.label}</span><span class="dot-badge" data-badge="${t.key}" ${t.badge && t.badge() ? "" : "hidden"}>${t.badge ? t.badge() : ""}</span></a>`).join("")}
    </nav>`;
}

let cleanup = null;
let current = null;
let renderSeq = 0;

async function render() {
  const seq = ++renderSeq;
  closeLayer();
  closePopover();
  let r = parseHash();
  if (r.name === "demo" && store.authChecked && !demo()) r = { name: "home", parts: [], params: {} };
  if (r.name === "settings") { history.replaceState(null, "", "#/home"); r = { name: "home", parts: [], params: {} }; setTimeout(openSettings, 0); }
  if (!ROUTES[r.name]) r = { name: "home", parts: [], params: {} };
  if (store.setupRequired && r.name !== "setup") {
    history.replaceState(null, "", "#/setup");
    r = { name: "setup", parts: [], params: {} };
  } else if (!store.setupRequired && r.name === "setup" && store.authChecked) r = { name: store.loggedIn ? "home" : "login", parts: [], params: {} };
  if (!store.loggedIn && !ROUTES[r.name].public) {
    store.afterLogin = location.hash && !location.hash.startsWith("#/login") ? location.hash : "#/home";
    r = { name: "login", parts: [], params: {} };
  } else if (store.loggedIn && r.name === "login") r = { name: "home", parts: [], params: {} };
  const route = ROUTES[r.name];
  let mod;
  try { mod = await route.mod(); } catch (e) {
    console.error(e);
    if (seq === renderSeq) $("#app").innerHTML = `<div class="page"><div class="card card-lg empty"><h3>页面没加载出来</h3><p>${store.offline ? "离线中，这一页还没缓存。" : "网络不稳定，稍后重试。"}</p><button class="btn btn-primary" data-reload>重试</button></div></div>`;
    return;
  }
  if (seq !== renderSeq) return; // a newer navigation won
  if (cleanup) { try { cleanup(); } catch (e) { console.error(e); } cleanup = null; }
  current = { ...r, route };
  const tab = demo() && r.name === "review" && r.parts[0] === demo().session_id ? "demo" : route.tab;
  const app = $("#app");
  document.body.dataset.page = r.name;
  document.title = `${route.title} · 开口`;
  const opts = { onLoggedIn, toLogin };
  if (route.shell) {
    if (!app.querySelector(".shell")) app.innerHTML = shellHtml(tab);
    else {
      app.querySelectorAll("[data-tab]").forEach((a) => { if (a.dataset.tab === tab) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current"); });
      refreshShell();
    }
    // Pages attach listeners to their root: every mount gets a fresh element so listeners of
    // the previous page (or a previous mount of the same page) can never fire twice.
    const old = $("#main");
    const main = old.cloneNode(false);
    old.replaceWith(main);
    cleanup = mod.mount(main, r, opts);
  } else {
    app.innerHTML = "";
    const host = document.createElement("div");
    host.className = "page-host";
    app.appendChild(host);
    cleanup = mod.mount(host, r, opts);
  }
  window.scrollTo(0, 0);
}

function refreshShell() {
  const b = document.querySelector('[data-slot="global-banner"]');
  if (b) b.innerHTML = bannerHtml();
  TABS.forEach((t) => {
    if (!t.badge) return;
    const n = t.badge();
    document.querySelectorAll(`[data-badge="${t.key}"]`).forEach((el) => { el.textContent = n > 99 ? "99+" : n; el.hidden = !n; });
  });
}

async function openSettings() {
  const m = await loadSettings();
  m.openSettings();
}

// ------------------------------------------------------------------ session (login state)
let booted = false;
async function loadPrivate() {
  // Catalog + settings drive theme, characters and scenarios; cached in localStorage for the
  // next instant paint. Each failure is tolerated (offline → keep the cached copy).
  const [cat, st, custom] = await Promise.allSettled([hub.catalog(), hub.settings(), hub.customScenarios()]);
  if (cat.status === "fulfilled") set({ catalog: cat.value }, "catalog");
  if (custom.status === "fulfilled") set({ customScenarios: custom.value }, "catalog");
  if (st.status === "fulfilled") {
    const local = { hd_textures: store.settings.hd_textures };
    setSettings({ ...st.value, ...local });
  }
  hub.srsSummary().then((s) => { set({ dueCount: s.due.total || s.due.error + s.due.vocab }, "badge"); }).catch(() => {});
}

function onLoggedIn() {
  set({ loggedIn: true, authChecked: true, setupRequired: false });
  // Setup may have been opened at the hub's /setup URL (it 303s every page there): back to "/".
  if (/\/setup\/?$/.test(location.pathname)) history.replaceState(null, "", location.pathname.replace(/setup\/?$/, "") + location.hash);
  startSession();
  const to = store.afterLogin || "#/home";
  store.afterLogin = null;
  if (location.hash === to) render(); else location.hash = to;
}

function toLogin() {
  set({ setupRequired: false });
  if (location.hash === "#/login") render(); else location.hash = "#/login";
}

/** The hub has no passphrase yet (docs/hub-api.md §1 “待设置”): only the setup page makes sense. */
function onSetupRequired() {
  if (store.setupRequired) return;
  set({ setupRequired: true, loggedIn: false, authChecked: true });
  booted = false;
  stopFollowing();
  render();
}

function startSession() {
  if (booted) return;
  booted = true;
  loadPrivate();
  followEngine();
  installReviewSync();
}

function onUnauthorized() {
  if (!store.loggedIn && store.authChecked) return;
  booted = false;
  stopFollowing();
  clearConnection();
  set({ loggedIn: false, authChecked: true, dueCount: 0 });
  clearPrivateCaches();
  if (!location.hash.startsWith("#/login")) { toast("登录已过期，请重新输入口令", "", "lock"); render(); }
}

setHubHooks({
  unauthorized: onUnauthorized,
  cacheState: (path, cached) => { if (cached !== store.dataCached) store.dataCached = cached; },
  setupRequired: onSetupRequired,
});
setEngineHooks({ unauthorized: () => { clearConnection(); } });
document.addEventListener("oc:logged-out", () => {
  booted = false;
  stopFollowing();
  clearConnection();
  set({ loggedIn: false, dueCount: 0 });
  toast("已退出登录", "", "lock");
  location.hash = "#/login";
});

async function checkAuth() {
  try {
    const me = await hub.me();
    set({ me, loggedIn: true, authChecked: true });
    if (demo()) {
      $("#app").innerHTML = ""; // whatever was drawn before we knew has no demo banner and tab
      if (!location.hash) store.afterLogin = "#/demo";
      if (current?.name !== "login") { if (store.afterLogin) location.hash = store.afterLogin; else render(); store.afterLogin = null; }
    }
    startSession();
    if (current && current.name === "login") {
      // Valid cookie but no local state (new device / cleared storage): leave the login page.
      const to = store.afterLogin || "#/home";
      store.afterLogin = null;
      if (location.hash === to) render(); else location.hash = to;
    }
  } catch (e) {
    if (e.code === "setup_required") return; // onSetupRequired already routed to #/setup
    if (e.status === 401) {
      const was = store.loggedIn;
      set({ loggedIn: false, authChecked: true });
      clearPrivateCaches();
      if (was || (current && current.name !== "login")) render();
    } else {
      // Offline / hub down: keep the optimistic state so cached pages (review queue) still work.
      set({ authChecked: true });
      if (store.loggedIn) { installReviewSync(); }
    }
  }
}

// ------------------------------------------------------------------ global events
subscribe((st, kind) => {
  if (kind === "badge" || kind === "state" || kind === "pending") refreshShell();
});
onQueueChange((n) => { store.pendingReviews = n; refreshShell(); });
onEngineReady(() => {
  if (current && current.name === "call") return;
  toast("对话引擎已就绪，可以开口了", "good", "bolt", { action: { label: "开始通话", run: () => { location.hash = "#/call?fresh=1"; } } });
});
document.addEventListener("oc:engine-notice", (e) => {
  const n = e.detail || {};
  if (n.code === "ready") return; // handled by onEngineReady
  if (n.message && (current?.name !== "call" || !["idle_warning", "max_duration_warning"].includes(n.code))) {
    toast(n.message, n.level === "error" ? "bad" : "", n.code === "stopped" ? "power" : n.code === "outbox_imported" ? "cloud" : "info");
  }
  if (n.code === "outbox_imported") hub.srsSummary().then((s) => set({ dueCount: s.due.total }, "badge")).catch(() => {});
});
document.addEventListener("oc:due-count", (e) => set({ dueCount: e.detail }, "badge"));
document.addEventListener("oc:review-ready", () => { hub.srsSummary().then((s) => set({ dueCount: s.due.total }, "badge")).catch(() => {}); });

wireEngineActions(document);
// Broken thumbnails fall back to the themed glyph (no inline handlers: CSP script-src 'self').
document.addEventListener("error", (e) => { const t = e.target; if (t && t.tagName === "IMG" && t.closest(".avatar")) { t.closest(".avatar").classList.add("no-img"); t.remove(); } }, true);
document.addEventListener("click", (e) => {
  if (e.target.closest('[data-action="settings"]')) openSettings();
  if (e.target.closest("[data-reload]")) location.reload();
});
window.addEventListener("hashchange", render);
const setOnline = (on) => {
  if (store.offline === !on) return;
  set({ offline: !on }, "state");
  if (on) {
    toast("已恢复联网，正在同步", "good", "cloud");
    if (store.loggedIn && !booted) checkAuth();
  }
};
window.addEventListener("online", () => setOnline(true));
window.addEventListener("offline", () => setOnline(false));
matchMedia("(prefers-color-scheme: dark)").addEventListener?.("change", applyRoot);

// ------------------------------------------------------------------ boot
applyRoot();
render();
checkAuth();

// PWA: same-origin service worker. Updates: the new worker waits until every tab is closed,
// unless the user accepts the toast (then we reload once it takes over).
if ("serviceWorker" in navigator && !store.shot && location.protocol !== "file:" && !new URLSearchParams(location.search).has("nosw")) {
  navigator.serviceWorker.register("sw.js", { scope: "./" }).then((reg) => {
    const offer = (w) => toast("开口有新版本", "", "refresh", { action: { label: "刷新", run: () => { window.__ocSwUpdate = true; w.postMessage({ type: "skip-waiting" }); } }, ms: 10000 });
    if (reg.waiting && navigator.serviceWorker.controller) offer(reg.waiting);
    reg.addEventListener("updatefound", () => {
      const w = reg.installing;
      w && w.addEventListener("statechange", () => { if (w.state === "installed" && navigator.serviceWorker.controller) offer(w); });
    });
  }).catch((e) => console.warn("[sw]", e));
  let reloading = false;
  navigator.serviceWorker.addEventListener("controllerchange", () => { if (reloading || !window.__ocSwUpdate) return; reloading = true; location.reload(); });
}

// Debug handle (no secrets: the engine token lives only inside api/engine.js).
window.__oc = { store, render, esc };
