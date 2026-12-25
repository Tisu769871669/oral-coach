// oral-coach v4 · shared UI helpers and components (string templates + event delegation).

import { icon, partnerIcon } from "./icons.js";
import { store, charById } from "./store.js";
import { hub } from "./api/index.js";
import { ENGINE_COPY, ENGINE_STAGES, stageIndex, engineEta, remainingMin, fmtRemain, startEngine, stopEngine, manualConnect, notifyWhenReady, ensureEngine, engineReady } from "./engine_ctl.js";
import { play } from "./audio.js";

export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
export const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
export const reducedMotion = () =>
  document.documentElement.dataset.motion === "reduce" || matchMedia("(prefers-reduced-motion: reduce)").matches;
export { charById, fmtRemain };

// ------------------------------------------------------------------ toast
export function toast(msg, kind = "", ic = kind === "good" ? "check" : kind === "bad" ? "alert" : "info", { action, ms = 2800 } = {}) {
  let host = $(".toasts");
  if (!host) { host = document.createElement("div"); host.className = "toasts"; host.setAttribute("role", "status"); host.setAttribute("aria-live", "polite"); document.body.appendChild(host); }
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.innerHTML = `${icon(ic)}<span>${esc(msg)}</span>`;
  if (action) {
    const b = document.createElement("button");
    b.className = "toast-act";
    b.textContent = action.label;
    b.addEventListener("click", () => { action.run(); el.remove(); });
    el.appendChild(b);
  }
  host.appendChild(el);
  setTimeout(() => { el.style.transition = "opacity .3s"; el.style.opacity = "0"; setTimeout(() => el.remove(), 320); }, action ? Math.max(ms, 8000) : ms);
}

// ------------------------------------------------------------------ sheets / drawer / popover
let layer = null;
export function closeLayer() {
  if (!layer) return;
  const l = layer;
  layer = null;
  l.onClose && l.onClose();
  l.els.forEach((e) => e.remove());
  document.removeEventListener("keydown", l.onKey);
  document.body.classList.remove("has-layer");
  l.restore && l.restore.focus && l.restore.focus({ preventScroll: true });
}
export const layerOpen = () => !!layer;
export function openLayer(html, { kind = "sheet", onClose, label = "", dark = false } = {}) {
  closeLayer();
  const scrim = document.createElement("div");
  scrim.className = "scrim";
  const panel = document.createElement("div");
  panel.className = kind;
  panel.setAttribute("role", "dialog");
  panel.setAttribute("aria-modal", "true");
  if (label) panel.setAttribute("aria-label", label);
  if (dark) panel.dataset.dark = "1";
  panel.innerHTML = (kind === "sheet" ? '<div class="grabber" aria-hidden="true"></div>' : "") + html;
  scrim.addEventListener("click", closeLayer);
  const onKey = (e) => {
    if (e.key === "Escape") { if (pop) closePopover(); else closeLayer(); } // the small card first
    if (e.key === "Tab") trapFocus(panel, e);
  };
  document.addEventListener("keydown", onKey);
  document.body.append(scrim, panel);
  document.body.classList.add("has-layer");
  layer = { els: [scrim, panel], onClose, onKey, restore: document.activeElement };
  panel.tabIndex = -1;
  setTimeout(() => { const f = panel.querySelector("[autofocus]") || panel; f.focus({ preventScroll: true }); }, 30);
  return panel;
}
function trapFocus(panel, e) {
  const f = $$('a[href], button:not([disabled]), input, textarea, select, [tabindex]:not([tabindex="-1"])', panel).filter((x) => x.offsetParent !== null);
  if (!f.length) return;
  const first = f[0], last = f[f.length - 1];
  if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
  else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
}

let pop = null;
export function closePopover() { if (pop) { pop.remove(); pop = null; } }
export function popover(anchor, html, { dark = false } = {}) {
  closePopover();
  const el = document.createElement("div");
  el.className = "popover";
  el.setAttribute("role", "dialog");
  if (dark) el.dataset.dark = "1";
  el.innerHTML = html;
  document.body.appendChild(el);
  const place = () => {
    const r = anchor.getBoundingClientRect();
    const w = el.offsetWidth, h = el.offsetHeight;
    const left = Math.min(Math.max(12, r.left + r.width / 2 - w / 2), innerWidth - w - 12);
    let top = r.top - h - 10;
    let origin = "50% 100%";
    if (top < 12 + 40) { top = Math.min(r.bottom + 10, innerHeight - h - 12); origin = "50% 0%"; }
    el.style.left = `${left}px`;
    el.style.top = `${Math.max(12, top)}px`;
    el.style.setProperty("--origin", origin);
  };
  place();
  el._place = place;
  pop = el;
  setTimeout(() => {
    const off = (e) => { if (!el.contains(e.target) && e.target !== anchor) { closePopover(); document.removeEventListener("pointerdown", off, true); } };
    document.addEventListener("pointerdown", off, true);
  }, 0);
  return el;
}

// ------------------------------------------------------------------ words: tap-to-lookup
export function tappableWords(text, cls = "w") {
  return esc(text).split(/(\s+)/).map((tok) => {
    if (/^\s+$/.test(tok) || !/[A-Za-z]/.test(tok)) return tok;
    const m = tok.match(/^([^A-Za-z']*)([A-Za-z'’-]+)(.*)$/);
    if (!m) return tok;
    return `${m[1]}<span class="${cls}" data-word="${m[2]}" role="button" tabindex="0">${m[2]}</span>${m[3]}`;
  }).join("");
}

function wordCardHtml(d, { loading = false, error = "" } = {}) {
  return `
    <div class="wc">
      <div class="row between">
        <div>
          <div class="wc-word t-en">${esc(d.word)}</div>
          <div class="wc-ipa">${esc(d.ipa || "")} <span class="t-3">${esc(d.pos || "")}</span> ${d.cefr ? `<span class="chip sm outline">${esc(d.cefr)}</span>` : ""}</div>
        </div>
        <button class="icon-btn filled" data-action="say-word" aria-label="朗读">${icon("speaker")}</button>
      </div>
      ${loading ? `<div class="skeleton" style="height:18px;margin-top:10px"></div><div class="skeleton" style="height:14px;width:70%;margin-top:8px"></div>`
        : error ? `<p class="wc-zh t-3">${esc(error)}</p>`
        : `<p class="wc-zh">${esc(d.zh)}</p>${d.ex ? `<p class="wc-ex t-en">${esc(d.ex)}</p>` : ""}`}
      <div class="row wc-actions">
        <button class="btn btn-soft btn-sm" data-action="add-vocab" ${loading || error ? "disabled" : ""}>${icon("bookmark")}加入生词本</button>
        <span class="t-xs t-3 grow" style="text-align:right">离线词典${engineReady() ? "" : " · 引擎未开也能查"}</span>
      </div>
    </div>`;
}

/** Tap-to-lookup card (ECDICT via the hub; cached by the SW so it works offline). */
export function wordPopover(anchor, word, { dark = false, context = "" } = {}) {
  const key = String(word || "").toLowerCase().replace(/[^a-z'-]/g, "");
  const p = popover(anchor, wordCardHtml({ word: key }, { loading: true }), { dark });
  let data = null;
  hub.dict(key).then((d) => {
    data = { word: key, ...d };
    if (p.isConnected) { p.innerHTML = wordCardHtml(data); p._place(); }
  }).catch((e) => {
    if (p.isConnected) { p.innerHTML = wordCardHtml({ word: key }, { error: e.offline ? "离线中，且这个词还没有缓存" : e.status === 404 ? "离线词典里没有这个词" : "查词失败" }); p._place(); }
  });
  p.addEventListener("click", async (ev) => {
    if (ev.target.closest('[data-action="add-vocab"]') && data) {
      closePopover();
      try { await hub.addVocab({ word: data.lemma || key, ipa: data.ipa || undefined, pos: data.pos || undefined, zh: data.zh || undefined, example_en: context || data.ex || undefined, source: "dict" }); toast(`已加入生词本：${key}`, "good", "bookmark"); }
      catch (e) { toast(e.offline ? "离线中，联网后再加入生词本" : `加入失败：${e.message}`, "bad"); }
    }
    if (ev.target.closest('[data-action="say-word"]')) sayText(key, 1.0);
  });
  return p;
}

/** Speak a word/sentence with the engine's TTS (needs the engine). */
export async function sayText(text, speed = 1.0, opts = {}) {
  if (!engineReady()) { toast("朗读需要对话引擎；引擎开着时可以听", "", "lock"); return null; }
  try {
    const eng = await ensureEngine();
    const r = await eng.tts(text, speed);
    return play(r.audio, opts);
  } catch (e) { toast(`朗读失败：${e.message}`, "bad"); return null; }
}

// ------------------------------------------------------------------ diff (word-level LCS) for rewrites
export function diffWords(a, b) {
  const A = String(a || "").split(/\s+/).filter(Boolean), B = String(b || "").split(/\s+/).filter(Boolean);
  const norm = (w) => w.toLowerCase().replace(/[^a-z']/g, "");
  const same = (x, y) => norm(x) === norm(y) && x.replace(/[.,!?]$/, "") === y.replace(/[.,!?]$/, "");
  const n = A.length, m = B.length;
  const L = Array.from({ length: n + 1 }, () => new Array(m + 1).fill(0));
  for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--) L[i][j] = same(A[i], B[j]) ? L[i + 1][j + 1] + 1 : Math.max(L[i + 1][j], L[i][j + 1]);
  const out = [];
  let i = 0, j = 0;
  while (i < n && j < m) {
    if (same(A[i], B[j])) { out.push({ t: "eq", w: B[j] }); i++; j++; }
    else if (L[i + 1][j] >= L[i][j + 1]) out.push({ t: "del", w: A[i++] });
    else out.push({ t: "ins", w: B[j++] });
  }
  while (i < n) out.push({ t: "del", w: A[i++] });
  while (j < m) out.push({ t: "ins", w: B[j++] });
  return out;
}
export function diffHtml(a, b) {
  return diffWords(a, b).map((p) => (p.t === "eq" ? esc(p.w) : p.t === "del" ? `<del>${esc(p.w)}</del>` : `<ins>${esc(p.w)}</ins>`)).join(" ");
}

// ------------------------------------------------------------------ avatar thumbnails
// Avatar thumbnails come from the (private, MB-sized) avatar packs. They never compete with the
// first screen: until releaseThumbs() (hero avatar loaded, or the page went idle) they render
// as `data-src` over the themed glyph, then swap in.
let thumbsReleased = false;
export function releaseThumbs() {
  if (thumbsReleased) return;
  thumbsReleased = true;
  document.querySelectorAll("img[data-thumb-src]").forEach((img) => { img.src = img.dataset.thumbSrc; img.removeAttribute("data-thumb-src"); });
}
addEventListener("load", () => {
  const go = () => setTimeout(releaseThumbs, 2500);
  if ("requestIdleCallback" in self) requestIdleCallback(go, { timeout: 2000 }); else go();
}, { once: true });

export function avatarThumb(id, size = 40, extra = "") {
  const c = charById(id);
  const thumb = c.avatar && c.avatar.thumb;
  const inner = thumb
    ? `<span class="glyph">${partnerIcon(c.id)}</span><img ${thumbsReleased ? "src" : "data-thumb-src"}="${esc(thumb)}" alt="" loading="lazy" decoding="async" fetchpriority="low">`
    : `<span class="glyph">${partnerIcon(c.id)}</span>`;
  return `<span class="avatar ${thumb ? "" : "no-img"}" data-char-theme="${esc(id)}" style="--s:${size}px" ${extra}>${inner}</span>`;
}

// ------------------------------------------------------------------ engine status components
export function engineChip() {
  const e = store.engine;
  const copy = ENGINE_COPY[e.state] || ENGINE_COPY.off;
  let label = copy.chip;
  if (e.state === "starting" || e.state === "warming") label += ` · 约 ${engineEta()} 分钟`;
  if (e.state === "ready" && remainingMin() != null) label += ` · ${fmtRemain(remainingMin())}`;
  return `<button class="engine-chip" data-engine="${e.state}" data-action="engine-sheet" aria-label="对话引擎：${esc(label)}">
    <span class="led"></span><span>${esc(label)}</span></button>`;
}

export function engineStepper() {
  const e = store.engine;
  const cur = stageIndex(e.stage);
  const pct = Math.round((e.progress || 0) * 100);
  return `<div class="stepper" role="list">${ENGINE_STAGES.map((s, i) => {
    const cls = i < cur || e.state === "ready" ? "done" : i === cur ? "active" : "";
    const node = cls === "done" ? icon("check") : cls === "active" ? '<span class="spin" style="width:12px;height:12px;border-width:2px"></span>' : "";
    let detail = "";
    if (cls === "active" && (s.key === "weights" || s.key === "warmup")) {
      detail = `<div class="s-detail">${esc(e.message || s.detail)}${s.key === "warmup" ? ` · ${pct}%` : ""}<div class="bar thin ${s.key === "warmup" ? "striped" : ""}"><i style="--v:${pct}%"></i></div></div>`;
    } else if (cls === "active" && e.message) detail = `<div class="s-detail">${esc(e.message)}</div>`;
    return `<div class="step ${cls}" role="listitem" ${cls === "active" ? 'aria-current="step"' : ""}><span class="node">${node}</span><span class="s-title">${s.label}</span><span class="s-meta">${cls === "done" ? "完成" : cls === "active" ? s.est : ""}</span>${detail}</div>`;
  }).join("")}</div>`;
}

export function engineCard({ compact = false } = {}) {
  const e = store.engine;
  const c = ENGINE_COPY[e.state] || ENGINE_COPY.off;
  let body = "", actions = "", sub = c.sub;
  if (e.state === "off") {
    if (e.error?.code === "vm_lost" && e.error.message) sub = esc(e.error.message);
    actions = `<button class="btn btn-primary" data-action="engine-start">${icon("power")}启动对话引擎</button>
      <button class="btn btn-ghost btn-sm" data-action="engine-manual">${icon("link")}手动填写地址</button>`;
    body = `<div class="ec-caps">
      <span class="chip sm good">${icon("check")}复习错题</span><span class="chip sm good">${icon("check")}进度看板</span>
      <span class="chip sm good">${icon("check")}离线词典</span><span class="chip sm">${icon("lock")}实时对话</span><span class="chip sm">${icon("lock")}发音打分</span></div>`;
  } else if (e.state === "starting" || e.state === "warming") {
    sub = `${c.sub} 预计还要 ${engineEta()} 分钟。`;
    const overall = Math.round(((stageIndex(e.stage) + (e.progress || 0)) / 5) * 100);
    body = compact ? `<div class="bar thin striped" style="margin-top:12px"><i style="--v:${overall}%"></i></div>` : engineStepper();
    actions = `<button class="btn btn-soft btn-sm" data-action="go" data-href="#/practice">${icon("cards")}先去复习</button>
      <button class="btn btn-ghost btn-sm" data-action="engine-notify">${icon("bell")}好了通知我</button>
      ${compact ? `<button class="btn btn-ghost btn-sm" data-action="engine-sheet">查看进度</button>` : `<button class="btn btn-ghost btn-sm" data-action="engine-cancel">取消</button>`}`;
  } else if (e.state === "ready") {
    const bits = [e.gpu, e.latency_ms ? `延迟 ${e.latency_ms} ms` : "", remainingMin() != null ? `本次${fmtRemain(remainingMin())}` : ""].filter(Boolean);
    sub = `${bits.join(" · ")}${bits.length ? "，" : ""}空闲 15 分钟自动复盘并关机；单次最长 2 小时`;
    actions = compact ? "" : `<button class="btn btn-ghost btn-sm" data-action="engine-stop">${icon("power")}结束并关闭引擎</button>`;
  } else if (e.state === "reconnecting") {
    body = `<div class="row t-sm t-2" style="margin-top:10px"><span class="spin" style="color:var(--warn)"></span>${esc(e.message || "正在自动重试")}</div>`;
    actions = `<button class="btn btn-soft btn-sm" data-action="engine-retry">${icon("refresh")}立即重试</button>`;
  } else if (e.state === "busy") {
    sub = `${e.holder ? `「${esc(e.holder)}」正在使用 L4` : "另一项任务正在使用 L4"}${e.eta_s ? `，预计 ${Math.max(1, Math.round(e.eta_s / 60))} 分钟后释放` : ""}。不会抢占它。`;
    actions = `<button class="btn btn-soft btn-sm" data-action="engine-notify">${icon("bell")}空出来时通知我</button>
      <button class="btn btn-ghost btn-sm" data-action="go" data-href="#/practice">${icon("cards")}先去复习</button>`;
  } else if (e.state === "error") {
    sub = (e.error && e.error.message) ? `${e.error.message}。可以重试，或手动填写后端地址。` : c.sub;
    actions = `<button class="btn btn-primary btn-sm" data-action="engine-start">${icon("refresh")}重试</button>
      <button class="btn btn-ghost btn-sm" data-action="engine-manual">${icon("link")}手动填写地址</button>`;
  } else if (e.state === "stopping") {
    body = `<div class="bar thin striped" style="margin-top:12px"><i style="--v:70%"></i></div>`;
  }
  return `<section class="card card-lg engine-card" data-engine="${e.state}" aria-live="polite">
    <div class="ec-head"><span class="ec-ico">${e.state === "starting" || e.state === "warming" ? '<span class="spin"></span>' : icon(c.icon)}</span>
      <div class="grow"><div class="ec-title">${c.title}</div><div class="ec-sub">${sub}</div></div></div>
    ${body}${actions ? `<div class="ec-actions">${actions}</div>` : ""}</section>`;
}

export function engineSheet() {
  return openLayer(`
    <div class="sheet-head"><h3>对话引擎</h3><button class="icon-btn" data-action="close" aria-label="关闭">${icon("close")}</button></div>
    <div data-slot="engine-card">${engineCard()}</div>
    <p class="t-xs t-3" style="margin-top:14px">引擎是按需开启的 Colab L4：只负责实时对话、发音评测和生成复盘。学习数据都存在云端，引擎关了也不会丢。单次最长 2 小时（硬上限），空闲 15 分钟会自动复盘并关机。</p>`, { label: "对话引擎" });
}

export function manualUrlSheet() {
  const p = openLayer(`
    <div class="sheet-head"><h3>手动连接后端</h3><button class="icon-btn" data-action="close" aria-label="关闭">${icon("close")}</button></div>
    <p class="t-sm t-2" style="margin-bottom:16px">一键启动不可用时的兜底：在 Colab 里手动运行笔记本，把它输出的地址和引擎 ID 填到这里。令牌由云端用共享密钥算出，不用贴。</p>
    <form data-manual>
      <div class="field"><label for="manual-url">后端地址</label>
        <input id="manual-url" class="input t-en" inputmode="url" autocomplete="off" placeholder="https://xxxxxxxx.gradio.live" required pattern="https://[a-z0-9](?:[a-z0-9\\-]{0,61}[a-z0-9])?\\.gradio\\.live/?">
        <span class="hint">只接受 https://*.gradio.live；云端会先探活再登记。</span></div>
      <div class="field" style="margin-top:12px"><label for="manual-id">引擎 ID</label>
        <input id="manual-id" class="input t-en" autocomplete="off" placeholder="笔记本输出的 engine_id（26 位）" required pattern="[0-9A-Za-z]{26}">
      </div>
      <div class="row" style="margin-top:20px;justify-content:flex-end"><button class="btn btn-ghost" type="button" data-action="close">取消</button><button class="btn btn-primary" type="submit">${icon("link")}连接</button></div>
    </form>`, { label: "手动连接后端" });
  p.querySelector("form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const url = p.querySelector("#manual-url").value.trim();
    const id = p.querySelector("#manual-id").value.trim().toUpperCase();
    const btn = p.querySelector('[type="submit"]');
    btn.disabled = true;
    try { await manualConnect(url, id); closeLayer(); toast("已登记手动后端，正在探活", "good", "link"); }
    catch (err) {
      const f = p.querySelector("#manual-url").closest(".field");
      f.classList.add("error");
      f.querySelector(".hint").textContent = err.message || "连接失败";
      btn.disabled = false;
    }
  });
  return p;
}

export function wireEngineActions(root = document) {
  root.addEventListener("click", async (ev) => {
    const t = ev.target.closest("[data-action]");
    if (!t) return;
    const a = t.dataset.action;
    if (a === "engine-sheet") engineSheet();
    else if (a === "engine-start") {
      if (store.offline) { toast("离线中，联网后才能启动引擎", "", "wifiOff"); return; }
      t.disabled = true;
      const r = await startEngine();
      t.disabled = false;
      if (r.ok) toast("已发起启动请求，预计 8 分钟", "", "engine");
      else if (r.code === "busy") toast("GPU 正被占用，不会抢占", "", "gpu");
      else toast(r.message || "启动失败", "bad");
    } else if (a === "engine-cancel" || a === "engine-stop") {
      closeLayer();
      const r = await stopEngine();
      toast(r.ok ? (a === "engine-stop" ? "正在复盘并关闭引擎…" : "已取消启动") : `关机请求失败：${r.message}`, r.ok ? "" : "bad", "power");
    } else if (a === "engine-notify") { notifyWhenReady(); toast("好了会推送通知", "good", "bell"); }
    else if (a === "engine-retry") { toast("正在重连…", "", "refresh"); import("./engine_ctl.js").then((m) => m.stopFollowing() || m.followEngine()); }
    else if (a === "engine-manual") manualUrlSheet();
    else if (a === "close") closeLayer();
    else if (a === "go") { closeLayer(); location.hash = t.dataset.href; }
  });
}

/** Refresh any engine card / chip currently on screen (called on store "engine" changes). */
export function refreshEngineSlots(root = document) {
  $$('[data-slot="chip"]', root).forEach((n) => { n.innerHTML = engineChip(); });
  $$('[data-slot="engine-card"]', root).forEach((n) => { n.innerHTML = engineCard(); });
}

/** Static pseudo-waveform bars (deterministic per seed) — decoration for audio buttons. */
/** Real loudness envelope (0–1 per bar) when we have one, else the decorative bars. */
export const waveOf = (peaks, n, seed, cls) => (peaks ? `<span class="${cls}" aria-hidden="true">${peaks.map((v) => `<i style="--h:${Math.round(12 + v * 88)}%"></i>`).join("")}</span>` : waveBars(n, seed, cls));
export function waveBars(n = 40, seed = 1, cls = "wave") {
  let s = (seed * 9973) % 2147483647 || 1;
  const r = () => ((s = (s * 16807) % 2147483647) / 2147483647);
  let html = "";
  for (let i = 0; i < n; i++) {
    const env = Math.sin((i / n) * Math.PI) * 0.7 + 0.3;
    html += `<i style="--h:${Math.round((0.18 + r() * 0.82) * env * 100)}%"></i>`;
  }
  return `<span class="${cls}" aria-hidden="true">${html}</span>`;
}

export function scoreTone(v) { return v >= 80 ? "good" : v >= 65 ? "warn" : "bad"; }

export function ring(value, { size = 64, stroke = 7, label = "", max = 100, cls = "" } = {}) {
  const r = 50 - stroke / 2 - 1;
  const C = 2 * Math.PI * r;
  const off = C * (1 - Math.min(1, Math.max(0, value / (max || 1))));
  return `<div class="ring ${cls}" style="--size:${size}px"><svg viewBox="0 0 100 100" aria-hidden="true"><circle class="track" cx="50" cy="50" r="${r}" fill="none" stroke-width="${stroke}"/>
    <circle class="val" cx="50" cy="50" r="${r}" fill="none" stroke-width="${stroke}" stroke-dasharray="${C.toFixed(1)}" stroke-dashoffset="${off.toFixed(1)}"/></svg>
    <div class="label">${label}</div></div>`;
}

export function emptyArt() {
  return `<svg class="art" viewBox="0 0 132 132" aria-hidden="true"><circle cx="66" cy="66" r="60" fill="var(--accent-soft)"/>
    <path d="M38 50a14 14 0 0 1 14-14h32a14 14 0 0 1 14 14v18a14 14 0 0 1-14 14H64l-14 12V82h0a12 12 0 0 1-12-12z" fill="var(--surface-1)" stroke="currentColor" stroke-width="3"/>
    <path d="M54 58v6M62 53v16M70 56v10M78 59v4" stroke="currentColor" stroke-width="3.5" stroke-linecap="round"/></svg>`;
}

/** Skeleton + error states shared by data pages. */
export const skeleton = (heights = [120, 84, 200]) => `<div class="stack" style="--gap:12px">${heights.map((h) => `<div class="skeleton" style="height:${h}px"></div>`).join("")}</div>`;
export function loadError(e, retryAttr = "data-retry") {
  const off = e && e.offline;
  return `<div class="card card-lg empty">${emptyArt()}<h3>${off ? "离线中，这一页还没有缓存" : "没加载出来"}</h3><p>${off ? "联网后再打开一次，之后离线也能看。" : esc(e && e.message ? e.message : "请稍后重试")}</p><button class="btn btn-primary" ${retryAttr}>${icon("refresh")}重试</button></div>`;
}

/** Relative day label: 今天 / 昨天 / 12 月 9 日 + time. */
export function dayLabel(iso, { time = true } = {}) {
  const d = new Date(iso);
  if (isNaN(d)) return "";
  const today = new Date(); today.setHours(0, 0, 0, 0);
  const that = new Date(d); that.setHours(0, 0, 0, 0);
  const diff = Math.round((today - that) / 864e5);
  const hm = `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
  const day = diff === 0 ? "今天" : diff === 1 ? "昨天" : `${d.getMonth() + 1} 月 ${d.getDate()} 日`;
  return time ? `${day} ${hm}` : day;
}
export function dayGroup(iso) {
  const d = new Date(iso); d.setHours(0, 0, 0, 0);
  const today = new Date(); today.setHours(0, 0, 0, 0);
  const diff = Math.round((today - d) / 864e5);
  return diff === 0 ? "今天" : diff === 1 ? "昨天" : "更早";
}
