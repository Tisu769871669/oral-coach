// oral-coach avatar page: character switching, Live2D / 2D sprite (/ legacy VRM) renderers, FastRTC call,
// SSE subtitles/emotions, reviews. All libraries are local (static/vendor/) and loaded lazily,
// so voice practice keeps working even if a renderer fails to start.

import { LipSync } from "./lipsync.js";
import { RtcSession } from "./rtc.js";

const $ = (sel) => document.querySelector(sel);
const debug = (window.__ORAL_COACH__ = {
  ready: false,
  vrmLoaded: false,
  live2dLoaded: false,
  sprite2dLoaded: false,
  stageReady: false, // a renderer finished loading, or the voice-only card is shown
  renderer: null,
  stageInfo: null,
  errors: [],
  events: [],
});

const ui = {
  host: $("#avatar-host"),
  rendererSwitch: $("#renderer-switch"),
  textureToggle: $("#texture-toggle"),
  warmup: $("#warmup"),
  avatarCard: $("#avatar-card"),
  credit: $("#credit"),
  overlay: $("#stage-overlay"),
  overlayText: $("#stage-overlay-text"),
  charEmoji: $("#char-emoji"),
  charName: $("#char-name"),
  charTagline: $("#char-tagline"),
  placeholderBadge: $("#placeholder-badge"),
  status: $("#status-pill"),
  subAi: $("#sub-ai"),
  subUser: $("#sub-user"),
  cards: $("#char-cards"),
  modeSeg: $("#mode-seg"),
  scenario: $("#scenario-select"),
  callBtn: $("#call-btn"),
  muteBtn: $("#mute-btn"),
  openerBtn: $("#opener-btn"),
  finishBtn: $("#finish-btn"),
  resetBtn: $("#reset-btn"),
  historyBtn: $("#history-btn"),
  textForm: $("#text-form"),
  textInput: $("#text-input"),
  hint: $("#hint"),
  drawer: $("#drawer"),
  drawerTitle: $("#drawer-title"),
  drawerClose: $("#drawer-close"),
  historyList: $("#history-list"),
  reportView: $("#report-view"),
  toast: $("#toast"),
  remoteAudio: $("#remote-audio"),
  clipAudio: $("#clip-audio"),
};

const STATE_LABELS = {
  idle: "待机",
  connecting: "连接中…",
  listening: "在听你说",
  user_speaking: "你在说…",
  transcribing: "听写中…",
  thinking: "思考中…",
  speaking: "说话中",
  duplex_live: "全双工通话中",
  reviewing: "生成复盘中…",
  error: "出错了",
  disconnected: "未连接",
};

const app = {
  config: null,
  characters: new Map(),
  character: null,
  mode: "coach",
  call: null,
  muted: false,
  stage: null,
  stageKey: "",
  stageToken: 0,
  lipsync: new LipSync(),
  meter: null, // subtitle scheduler + debug meter (stages get their own)
  busy: false,
};
app.meter = app.lipsync.createMeter();

// ------------------------------------------------------------------ helpers
async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
  const res = await fetch(path, opts);
  const ct = res.headers.get("content-type") || "";
  const data = ct.includes("application/json") ? await res.json() : await res.text();
  if (!res.ok) {
    const msg = (data && (data.error || data.detail)) || `HTTP ${res.status}`;
    throw new Error(msg);
  }
  return data;
}

let toastTimer = null;
function toast(msg, ms = 3200) {
  ui.toast.textContent = msg;
  ui.toast.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (ui.toast.hidden = true), ms);
}

function setStatus(state, label) {
  ui.status.dataset.state = state;
  ui.status.textContent = label || STATE_LABELS[state] || state;
  if (app.stage) app.stage.setActivity(state);
}

function setOverlay(text, { error = false, hidden = false } = {}) {
  ui.overlayText.textContent = text || "";
  ui.overlay.classList.toggle("error", error);
  ui.overlay.classList.toggle("hidden", hidden);
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
}

function ensureAudio() {
  app.lipsync.ensureContext();
  app.lipsync.attachElement(ui.clipAudio);
}

// --------------------------------------------------------------- subtitles
// Events carry t_audio (seconds into the reply's audio). We anchor t=0 at the first audible
// output after reply_start, so subtitles and expressions land with the voice, not the LLM.
class ReplyScheduler {
  constructor() {
    this.reply = null;
  }
  begin(id) {
    this.reply = { id, items: [], anchor: null, started: performance.now() };
  }
  add(id, t, fn) {
    if (!this.reply || this.reply.id !== id) this.begin(id);
    this.reply.items.push({ t: t || 0, fn });
    this.reply.items.sort((a, b) => a.t - b.t);
  }
  anchorNow() {
    if (this.reply && this.reply.anchor === null) this.reply.anchor = performance.now();
  }
  clear() {
    this.reply = null;
  }
  tick(volume) {
    const r = this.reply;
    if (!r) return;
    const now = performance.now();
    if (r.anchor === null) {
      if (volume > 0.06 || now - r.started > 8000) r.anchor = now;
      else return;
    }
    const elapsed = (now - r.anchor) / 1000;
    while (r.items.length && r.items[0].t <= elapsed + 0.05) {
      const item = r.items.shift();
      try {
        item.fn();
      } catch (e) {
        console.error(e);
      }
    }
  }
}
const scheduler = new ReplyScheduler();

let aiLineReply = null;
function showAiSentence(replyId, text) {
  if (aiLineReply !== replyId) {
    ui.subAi.textContent = "";
    aiLineReply = replyId;
  }
  const joined = (ui.subAi.textContent + " " + text).trim();
  // Keep the caption short: show the last ~2 sentences.
  ui.subAi.textContent = joined.length > 220 ? "…" + joined.slice(-210) : joined;
  ui.subAi.hidden = false;
}

function showUserText(text) {
  if (app.mode !== "coach") return;
  ui.subUser.textContent = text;
  ui.subUser.hidden = !text;
}

function showDuplexPerf(perf) {
  const el = document.querySelector("#perf");
  if (!el || !perf) return;
  el.dataset.status = perf.status || "warming";
  if (perf.status === "warming" || !perf.mean_ms) {
    el.textContent = `实时性：测量中…（已处理 ${perf.frames || 0} 帧）`;
    return;
  }
  const pct = Math.round((perf.over_budget_ratio || 0) * 100);
  el.textContent =
    perf.status === "ok"
      ? `实时性：正常 · 平均 ${perf.mean_ms} ms/帧（预算 ${perf.budget_ms} ms）`
      : `实时性：跟不上 · 平均 ${perf.mean_ms} ms/帧，${pct}% 帧超时（约慢 ${perf.rtf}x）——建议换 A100/H100 再练 Duplex`;
  debug.duplexPerf = perf;
}

let duplexLastAt = 0;
function appendDuplexText(piece) {
  const now = performance.now();
  if (now - duplexLastAt > 2500) ui.subAi.textContent = "";
  duplexLastAt = now;
  let txt = (ui.subAi.textContent + piece).replace(/\s+/g, " ");
  if (txt.length > 180) txt = "…" + txt.slice(-170);
  ui.subAi.textContent = txt.trimStart();
  ui.subAi.hidden = false;
}

// ---------------------------------------------------------------- SSE events
function handleEvent(ev) {
  debug.events.push(ev);
  if (debug.events.length > 200) debug.events.shift();
  switch (ev.type) {
    case "user_text":
      showUserText(ev.text);
      break;
    case "reply_start":
      scheduler.begin(ev.reply_id);
      if (app.stage) app.stage.setActivity("thinking");
      break;
    case "emotion":
      scheduler.add(ev.reply_id, ev.t_audio, () => app.stage && app.stage.setEmotion(ev.emotion));
      break;
    case "assistant_sentence":
      scheduler.add(ev.reply_id, ev.t_audio, () => showAiSentence(ev.reply_id, ev.text));
      break;
    case "reply_end":
      if (ev.interrupted) {
        scheduler.clear();
      }
      break;
    case "duplex_perf":
      showDuplexPerf(ev.perf);
      break;
    case "duplex_text":
      appendDuplexText(ev.text);
      break;
    case "state":
      if (!app.call && (ev.state === "listening" || ev.state === "duplex_live" || ev.state === "idle")) {
        setStatus("idle", "未连接");
      } else {
        setStatus(ev.state);
      }
      break;
    case "character":
      if (ev.character && (!app.character || ev.character.id !== app.character.id)) {
        app.characters.set(ev.character.id, ev.character);
        applyCharacter(ev.character, { remote: true });
      }
      break;
    case "scenario":
      ui.scenario.value = ev.scenario;
      break;
    case "error":
      toast(`⚠️ ${ev.message}`, 6000);
      debug.errors.push(ev.message);
      if (app.stage && app.stage.react) app.stage.react("error");
      break;
    case "warmup":
      updateWarmup(ev.warmup);
      break;
    case "review_ready":
      if (ev.name) toast(`✅ 复盘已保存：${ev.name}`);
      break;
    default:
      break;
  }
}

function connectEvents() {
  const es = new EventSource("api/events");
  es.addEventListener("message", (msg) => {
    try {
      handleEvent(JSON.parse(msg.data));
    } catch (e) {
      console.error("bad event", e);
    }
  });
  es.addEventListener("error", () => {
    // EventSource reconnects by itself and resends Last-Event-ID; nothing to do.
  });
  return es;
}

// ------------------------------------------------------------- characters
function themeVars(theme) {
  const root = document.documentElement.style;
  root.setProperty("--primary", theme.primary);
  root.setProperty("--secondary", theme.secondary);
  root.setProperty("--text", theme.text);
  const g = theme.stage_gradient && theme.stage_gradient.length ? theme.stage_gradient : [theme.secondary, theme.primary];
  const stops = g.length === 1 ? [g[0], g[0]] : g;
  root.setProperty("--stage-bg", `linear-gradient(165deg, ${stops.join(", ")})`);
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", theme.primary);
}

function renderCards() {
  ui.cards.innerHTML = "";
  for (const c of app.characters.values()) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "card";
    btn.dataset.id = c.id;
    btn.setAttribute("role", "tab");
    btn.style.setProperty("--card-color", c.theme.primary);
    const g = c.theme.stage_gradient || [c.theme.secondary, c.theme.primary];
    btn.style.setProperty("--card-bg", `linear-gradient(135deg, ${g.join(", ")})`);
    btn.innerHTML = `
      <span class="vrm-tag">${cardTag(c)}</span>
      <div class="avatar-dot">${escapeHtml(c.emoji || "★")}</div>
      <div class="name">${escapeHtml(c.display_name)}</div>
      <div class="nick">${escapeHtml(c.nickname || c.name_en || "")}</div>`;
    btn.title = c.tagline_zh || "";
    btn.addEventListener("click", () => selectCharacter(c.id));
    ui.cards.appendChild(btn);
  }
}

function cardTag(c) {
  const r = (c.renderer || {}).effective;
  if (r === "live2d") return "Live2D";
  if (r === "sprite2d") return "2D";
  if (r === "vrm") return c.vrm && c.vrm.is_placeholder ? "" : "VRM";
  return "语音";
}

// --------------------------------------------------------------- renderers
const RENDERER_PREF_KEY = "oral-coach.renderer.";

function rendererOptions(c) {
  return (c.renderer && c.renderer.options) || [];
}

function chooseRenderer(c) {
  const opts = rendererOptions(c);
  let saved = null;
  try {
    saved = localStorage.getItem(RENDERER_PREF_KEY + c.id);
  } catch (_) {}
  const ok = (id) => opts.some((o) => o.id === id && o.available);
  if (saved && ok(saved)) return saved;
  const eff = c.renderer && c.renderer.effective;
  return eff && ok(eff) ? eff : "none";
}

/** No usable renderer: show the character card and keep voice practice running. */
function showCard(c, reason) {
  disposeStage();
  ui.avatarCard.hidden = false;
  ui.avatarCard.innerHTML = `
    <div class="card-dot">${escapeHtml(c.emoji || "★")}</div>
    <div class="card-name">${escapeHtml(c.display_name)}${c.nickname ? `（${escapeHtml(c.nickname)}）` : ""}</div>
    <div class="card-tag">${escapeHtml(c.tagline_zh || "")}</div>
    <div class="card-mode">🎧 纯语音模式：形象没加载，对练、字幕和复盘照常</div>
    ${reason ? `<div class="card-reason">${escapeHtml(reason)}</div>` : ""}`;
  setOverlay("", { hidden: true });
  debug.renderer = "none";
  debug.stageReady = true;
  debug.cardReason = reason || "";
}

function hideCard() {
  ui.avatarCard.hidden = true;
}

function creditFor(c, kind) {
  if (kind === "live2d") return (c.live2d && c.live2d.credit) || "";
  if (kind === "sprite2d") return (c.sprite2d && c.sprite2d.credit) || "";
  return "";
}

function renderRendererSwitch(c, active) {
  const opts = rendererOptions(c);
  ui.rendererSwitch.innerHTML = "";
  ui.rendererSwitch.hidden = opts.length < 2;
  for (const o of opts) {
    const b = document.createElement("button");
    b.type = "button";
    b.dataset.renderer = o.id;
    b.textContent = o.label;
    b.disabled = !o.available;
    b.title = o.available ? `切换到${o.label}` : o.reason || "不可用";
    b.classList.toggle("active", o.id === active);
    b.setAttribute("role", "tab");
    b.setAttribute("aria-selected", o.id === active ? "true" : "false");
    b.addEventListener("click", () => switchRenderer(o.id));
    ui.rendererSwitch.appendChild(b);
  }
}

async function switchRenderer(kind) {
  const c = app.character;
  if (!c || (app.stage && app.stage.kind === kind && app.stageKey.startsWith(`${c.id}:`))) return;
  try {
    localStorage.setItem(RENDERER_PREF_KEY + c.id, kind);
  } catch (_) {}
  ensureAudio();
  await mountStage(c, kind);
}

function disposeStage() {
  if (app.stage) {
    try {
      app.stage.dispose();
    } catch (e) {
      console.error("dispose stage", e);
    }
  }
  app.stage = null;
  app.stageKey = "";
  debug.renderer = null;
  debug.vrmLoaded = false;
  debug.live2dLoaded = false;
  debug.sprite2dLoaded = false;
  debug.stageReady = false;
}

let vrmModule = null;
async function createStage(kind) {
  const meter = app.lipsync.createMeter();
  try {
    if (kind === "live2d") {
      const { Live2DStage } = await import("./stage_live2d.js");
      return new Live2DStage(ui.host, { meter });
    }
    if (kind === "sprite2d") {
      const { Sprite2DStage } = await import("./stage_sprite2d.js");
      return new Sprite2DStage(ui.host, { meter });
    }
    vrmModule = vrmModule || (await import("./avatar.js"));
    return new vrmModule.AvatarStage(ui.host, { meter });
  } catch (e) {
    meter.dispose();
    throw e;
  }
}

// Live2D textures: the notebook's 2048 copies are the default everywhere (≈5 MB instead of
// ≈46 MB through the share link); the "4K" toggle (remembered) or ?tex=full loads the 4096 ones.
const HD_TEXTURES_KEY = "oral-coach.hdTextures";

function wantHdTextures() {
  const q = new URLSearchParams(window.location.search).get("tex");
  if (q === "full") return true;
  if (q === "mobile") return false;
  try {
    return localStorage.getItem(HD_TEXTURES_KEY) === "1";
  } catch (_) {
    return false;
  }
}

function renderTextureToggle(info) {
  const t = ui.textureToggle;
  const hasMobile = !!(app.character && app.character.live2d && app.character.live2d.mobile_textures);
  t.hidden = !(info && hasMobile);
  if (t.hidden) return;
  const hd = info.textures === "full";
  t.textContent = hd ? "4K 高清" : "2K";
  t.classList.toggle("on", hd);
  t.title = hd
    ? "正在用 4096 高清贴图（约 46 MB）。点一下换回 2048 省流贴图，加载更快"
    : "正在用 2048 省流贴图（约 5 MB）。点一下换 4096 高清贴图（约 46 MB，经分享链接加载会慢很多）";
}

async function toggleHdTextures() {
  const next = !wantHdTextures();
  try {
    localStorage.setItem(HD_TEXTURES_KEY, next ? "1" : "0");
  } catch (_) {}
  if (app.character && app.stage && app.stage.kind === "live2d") {
    toast(next ? "切换到 4096 高清贴图，重新加载中…" : "切换到 2048 省流贴图，重新加载中…");
    await mountStage(app.character, "live2d", { force: true });
  }
}

function mb(bytes) {
  return (bytes / 1048576).toFixed(bytes > 10485760 ? 0 : 1);
}

/** Show character `c` with renderer `kind`, disposing the previous stage if needed. */
async function mountStage(c, kind, { tried = [], force = false } = {}) {
  const token = ++app.stageToken;
  renderRendererSwitch(c, kind);
  ui.credit.textContent = creditFor(c, kind);
  if (kind === "none") {
    showCard(c, (c.renderer && c.renderer.fallback_reason) || "这个角色还没有可用的形象资源");
    return false;
  }
  hideCard();
  const vrmUrl = c.vrm ? c.vrm.url : "";
  const key = kind === "vrm" ? `${c.id}:vrm:${c.vrm && c.vrm.is_placeholder ? "placeholder" : vrmUrl}` : `${c.id}:live2d`;
  // Same placeholder VRM for several characters: keep the loaded model, only re-theme.
  const sharedPlaceholder =
    kind === "vrm" && app.stage && app.stage.kind === "vrm" && c.vrm && c.vrm.is_placeholder && app.stageKey.includes(":vrm:placeholder");
  if (!force && app.stage && (app.stageKey === key || sharedPlaceholder)) {
    app.stageKey = key;
    configureStage(c);
    setOverlay("", { hidden: true });
    return true;
  }
  disposeStage();
  ui.placeholderBadge.hidden = !(kind === "vrm" && c.vrm && c.vrm.is_placeholder);
  ui.textureToggle.hidden = true;
  const label = kind === "live2d" ? `${c.display_name} 的 Live2D 形象` : kind === "sprite2d" ? `${c.display_name} 的立绘` : `${c.display_name} 的形象`;
  setOverlay(`正在加载 ${label}…`);
  let stage = null;
  try {
    stage = await createStage(kind);
    if (token !== app.stageToken) {
      stage.dispose();
      return false;
    }
    app.stage = stage;
    app.stageKey = key;
    debug.renderer = kind;
    configureStage(c);
    let info;
    if (kind === "live2d") {
      const mobile = !wantHdTextures();
      info = await stage.load(c.live2d, {
        preferMobileTextures: mobile,
        onProgress: (got, total) => {
          if (token !== app.stageToken) return;
          const pct = total ? Math.round((got / total) * 100) : 0;
          setOverlay(`正在加载 ${label}… ${pct}%（${mb(got)} / ${total ? mb(total) : "?"} MB）`);
          debug.live2dProgress = { got, total };
        },
      });
    } else if (kind === "sprite2d") {
      info = await stage.load(c.sprite2d, {
        onProgress: (got, total) => {
          if (token !== app.stageToken) return;
          const pct = total ? Math.round((got / total) * 100) : 0;
          setOverlay(`正在加载 ${label}… ${pct}%（${mb(got)} / ${total ? mb(total) : "?"} MB）`);
          debug.sprite2dProgress = { got, total };
        },
      });
    } else {
      if (!vrmUrl) throw new Error("没有可用的 VRM 模型");
      info = await stage.load(`${vrmUrl}?v=${encodeURIComponent(c.vrm.source)}`, (p) => {
        if (token === app.stageToken) setOverlay(`正在加载 ${label}… ${Math.round(p * 100)}%`);
      });
    }
    if (!info || token !== app.stageToken) return false;
    debug.stageInfo = info;
    if (kind === "live2d") {
      debug.live2dLoaded = true;
      renderTextureToggle(info);
      stage.greet(); // she says hi when she shows up
    } else if (kind === "sprite2d") {
      debug.sprite2dLoaded = true;
    } else {
      debug.vrmLoaded = true;
      debug.vrmInfo = info;
    }
    debug.stageReady = true;
    setOverlay("", { hidden: true });
    return true;
  } catch (e) {
    console.error(e);
    debug.errors.push(`${kind}: ${e && e.message ? e.message : e}`);
    if (token !== app.stageToken) return false;
    disposeStage();
    // Try the character's next renderer, else the voice-only card (never a blank stage).
    const done = [...tried, kind];
    const next = rendererOptions(c).find((o) => o.available && !done.includes(o.id));
    const why = `形象加载失败：${e.message || e}`;
    if (next) {
      toast(`${why}，改用${next.label}`, 6000);
      return mountStage(c, next.id, { tried: done });
    }
    showCard(c, why);
    return false;
  }
}

function configureStage(c) {
  if (!app.stage) return;
  app.stage.setTheme(c.theme);
  app.stage.setPersonality(c);
  app.stage.setEmotion(c.default_emotion || "neutral", 0);
  app.stage.setActivity(ui.status.dataset.state || "idle");
}

async function applyCharacter(c, { remote = false } = {}) {
  app.character = c;
  themeVars(c.theme);
  ui.charEmoji.textContent = c.emoji || "★";
  ui.charName.textContent = c.nickname ? `${c.display_name}（${c.nickname}）` : c.display_name;
  ui.charTagline.textContent = c.tagline_zh || "";
  for (const el of ui.cards.querySelectorAll(".card")) {
    el.classList.toggle("active", el.dataset.id === c.id);
    el.setAttribute("aria-selected", el.dataset.id === c.id ? "true" : "false");
  }
  const r = c.renderer || {};
  if (r.fallback_reason && r.effective !== "none" && !remote) toast(`ℹ️ ${c.display_name}：${r.fallback_reason}`, 6000);
  await mountStage(c, chooseRenderer(c));
}

async function selectCharacter(id) {
  if (app.character && app.character.id === id) return;
  ensureAudio();
  const c = app.characters.get(id);
  if (!c) return;
  applyCharacter(c);
  try {
    await api("api/character", { id });
    if (app.mode === "duplex" && app.call) toast("Duplex 的声音由 Moshi 决定，切换角色只换形象与主题");
  } catch (e) {
    toast(`切换角色失败：${e.message}`);
  }
}

// ------------------------------------------------------------------ calls
// ------------------------------------------------------- Coach LLM warm-up
// The notebook loads the 9 GB GGUF in the background; until it is ready the first Coach
// reply would just wait, so say so instead of letting the page look frozen.
function warmupLoading() {
  const w = app.warmup;
  return !!(w && w.state === "loading");
}

function warmupLabel(w) {
  const pct = Math.round((w.progress || 0) * 100);
  return `${pct}%`;
}

function updateWarmup(w) {
  const was = app.warmup && app.warmup.state;
  app.warmup = w || null;
  debug.warmup = app.warmup;
  if (!w || w.state === "idle" || w.state === "ready" || w.state === "skipped") {
    ui.warmup.hidden = true;
    if (was === "loading" && w && w.state === "ready") toast("✅ 大模型已就绪，可以开始对话了");
  } else {
    ui.warmup.hidden = false;
    ui.warmup.dataset.state = w.state;
    const pct = Math.round((w.progress || 0) * 100);
    ui.warmup.querySelector(".warmup-text").textContent =
      w.state === "error"
        ? `⚠️ ${w.message || "大模型预加载失败"}（开始对话时会再试一次）`
        : `⏳ 模型加载中 ${pct}% · ${w.message || "正在准备大模型…"}（首次约 2–3 分钟，之后很快）`;
    ui.warmup.querySelector(".warmup-bar span").style.width = `${w.state === "error" ? 100 : pct}%`;
  }
  updateCallButtons();
}

function warmupNotice() {
  if (app.mode !== "coach" || !warmupLoading()) return false;
  toast(`⏳ 大模型还在加载（${warmupLabel(app.warmup)}），现在开始也可以，但第一句回复要等它加载完`, 6000);
  return true;
}

function updateCallButtons() {
  const live = !!app.call;
  ui.callBtn.classList.toggle("live", live);
  const coachIdle = app.mode === "duplex" ? "⚡ 开始全双工通话" : warmupLoading() ? `🎙️ 开始对话（模型加载中 ${warmupLabel(app.warmup)}）` : "🎙️ 开始对话";
  ui.callBtn.textContent = live ? "⏹️ 挂断" : coachIdle;
  ui.callBtn.classList.toggle("waiting", !live && app.mode === "coach" && warmupLoading());
  ui.muteBtn.disabled = !live;
  ui.muteBtn.textContent = app.muted ? "🎤 取消静音" : "🔇 麦克风静音";
}

function onRtcMessage(msg) {
  if (!msg || typeof msg !== "object") return;
  if (msg.type === "log") {
    if (msg.data === "started_talking") {
      setStatus("user_speaking");
      ui.subUser.hidden = true;
    } else if (msg.data === "pause_detected") setStatus("transcribing");
    else if (msg.data === "response_starting") setStatus("speaking");
  } else if (msg.type === "error") {
    toast(`⚠️ ${msg.data}`, 6000);
  } else if (msg.type === "warning") {
    toast(String(msg.data));
  }
}

async function startCall() {
  ensureAudio();
  warmupNotice();
  if (app.mode === "duplex" && !app.config.duplex.enabled) {
    toast(app.config.duplex.reason || "当前 GPU 不支持 Duplex");
    return;
  }
  setStatus("connecting");
  ui.callBtn.disabled = true;
  try {
    const rtcConfig = await api("api/rtc-config");
    const session = new RtcSession({
      offerUrl: app.mode === "duplex" ? "duplex/webrtc/offer" : "coach/webrtc/offer",
      rtcConfig,
      onTrack: (stream) => {
        ui.remoteAudio.srcObject = stream;
        ui.remoteAudio.play().catch(() => {});
        app.lipsync.attachStream(stream);
      },
      onMessage: onRtcMessage,
      onState: (state) => {
        if (state === "connected") {
          setStatus(app.mode === "duplex" ? "duplex_live" : "listening");
          if (app.stage && app.stage.greet) app.stage.greet();
          ui.hint.textContent =
            app.mode === "duplex"
              ? "全双工：像打电话一样直接说，随时可以插话。首次连接会加载 Moshi，需要十几秒。"
              : "说完一句自然停顿，她就会回答；她说话时你可以直接开口打断。";
        } else if (["failed", "disconnected", "closed"].includes(state) && app.call === session && !session.closed) {
          toast(state === "failed" ? "WebRTC 连接失败：可能被网络拦截，可改用下方文本输入" : "通话已断开");
          stopCall();
        }
      },
    });
    app.call = session;
    await session.start();
  } catch (e) {
    console.error(e);
    toast(`无法开始通话：${e.message || e}`, 6000);
    stopCall();
  } finally {
    ui.callBtn.disabled = false;
    updateCallButtons();
  }
}

function stopCall() {
  if (app.call) app.call.stop();
  app.call = null;
  app.muted = false;
  ui.remoteAudio.srcObject = null;
  app.lipsync.attachStream(null);
  setStatus("idle", "未连接");
  updateCallButtons();
}

// ------------------------------------------------------------- REST turns
async function playClip(dataUrl) {
  if (!dataUrl) return;
  ensureAudio();
  ui.clipAudio.src = dataUrl;
  ui.clipAudio.onplaying = () => scheduler.anchorNow();
  try {
    await ui.clipAudio.play();
  } catch (e) {
    toast("浏览器阻止了自动播放，请再点一次");
  }
}

async function withBusy(btn, fn) {
  if (app.busy) return;
  app.busy = true;
  const old = btn ? btn.disabled : false;
  if (btn) btn.disabled = true;
  try {
    return await fn();
  } finally {
    app.busy = false;
    if (btn) btn.disabled = old;
  }
}

async function opener() {
  ensureAudio();
  warmupNotice();
  await withBusy(ui.openerBtn, async () => {
    if (app.stage && app.stage.greet) app.stage.greet();
    setStatus("thinking");
    try {
      const res = await api("api/coach/opener", {});
      await playClip(res.audio);
    } catch (e) {
      toast(`开场失败：${e.message}`);
    } finally {
      setStatus(app.call ? "listening" : "idle", app.call ? undefined : "未连接");
    }
  });
}

async function sendText(text) {
  ensureAudio();
  warmupNotice();
  await withBusy(null, async () => {
    try {
      const res = await api("api/coach/text", { text });
      await playClip(res.audio);
    } catch (e) {
      toast(`发送失败：${e.message}`);
    }
  });
}

// ---------------------------------------------------------------- reviews
async function renderMarkdown(md) {
  const safe = String(md || "").replace(/</g, "&lt;");
  try {
    const { marked } = await import("marked");
    return marked.parse(safe);
  } catch (_) {
    return `<pre>${escapeHtml(md || "")}</pre>`;
  }
}

async function showReport(title, markdown) {
  ui.drawerTitle.textContent = title;
  ui.reportView.innerHTML = await renderMarkdown(markdown);
  ui.drawer.hidden = false;
}

async function finishAndReview() {
  if (!confirm("结束本次练习并生成复盘报告？")) return;
  if (app.call) stopCall();
  await withBusy(ui.finishBtn, async () => {
    setStatus("reviewing");
    toast("正在生成复盘（LLM 运行中，通常需要十几秒到一分钟）…", 8000);
    try {
      const res = await api(app.mode === "duplex" ? "api/duplex/finish" : "api/coach/finish", {});
      if (res.ok === false) {
        toast(res.error || "复盘失败");
        return;
      }
      await loadHistory(res.name);
      await showReport(`本次复盘 ${res.name || ""}`, res.markdown);
      ui.subAi.hidden = true;
      ui.subUser.hidden = true;
    } catch (e) {
      toast(`复盘失败：${e.message}`, 6000);
    } finally {
      setStatus("idle", "未连接");
    }
  });
}

async function resetSession() {
  if (!confirm("开启新会话？（当前未复盘的对话不会保存）")) return;
  try {
    await api(app.mode === "duplex" ? "api/duplex/reset" : "api/coach/reset", {});
    ui.subAi.hidden = true;
    ui.subUser.hidden = true;
    scheduler.clear();
    toast("已开启新会话");
  } catch (e) {
    toast(`重置失败：${e.message}`);
  }
}

async function loadHistory(activeName) {
  const { sessions } = await api("api/sessions");
  ui.historyList.innerHTML = "";
  if (!sessions.length) {
    ui.historyList.innerHTML = '<li class="empty">还没有复盘记录</li>';
    return sessions;
  }
  for (const s of sessions) {
    const li = document.createElement("li");
    li.textContent = `${s.mode === "duplex" ? "⚡" : "🗣️"} ${s.label}`;
    li.dataset.name = s.name;
    if (s.name === activeName) li.classList.add("active");
    li.addEventListener("click", async () => {
      for (const el of ui.historyList.children) el.classList.toggle("active", el === li);
      try {
        const md = await api(`api/sessions/${encodeURIComponent(s.name)}`);
        ui.reportView.innerHTML = await renderMarkdown(md);
      } catch (e) {
        ui.reportView.textContent = `读取失败：${e.message}`;
      }
    });
    ui.historyList.appendChild(li);
  }
  return sessions;
}

async function openHistory() {
  ui.drawerTitle.textContent = "历史复盘";
  ui.reportView.innerHTML = "<p>选择左侧（手机在上方）的一份报告查看。</p>";
  ui.drawer.hidden = false;
  try {
    const sessions = await loadHistory();
    if (sessions.length) ui.historyList.firstChild.click();
  } catch (e) {
    ui.reportView.textContent = `读取历史失败：${e.message}`;
  }
}

// ------------------------------------------------------------------- mode
async function setMode(mode) {
  if (mode === app.mode) return;
  if (mode === "duplex" && !app.config.duplex.enabled) {
    toast(`Duplex 不可用：${app.config.duplex.reason || "当前 GPU 不支持"}`, 6000);
    return;
  }
  if (app.call) stopCall();
  try {
    const res = await api("api/mode", { mode });
    if (res.ok === false) {
      toast(res.error);
      return;
    }
  } catch (e) {
    toast(`切换模式失败：${e.message}`);
    return;
  }
  app.mode = mode;
  document.body.classList.toggle("mode-duplex", mode === "duplex");
  for (const b of ui.modeSeg.querySelectorAll("button")) b.classList.toggle("active", b.dataset.mode === mode);
  ui.subAi.hidden = true;
  ui.subUser.hidden = true;
  ui.hint.textContent =
    mode === "duplex"
      ? "Duplex（Moshi 全双工）：练临场反应，没有文字情绪，只有待机动作 + 口型；结束后用 Whisper + LLM 复盘。" +
        (app.config.duplex.realtime_note ? `\n⚠️ ${app.config.duplex.realtime_note}` : "")
      : "Coach：说完停顿即回复，可打断；对话中不纠错，点「结束并复盘」统一看。";
  updateCallButtons();
}

// ------------------------------------------------------------------- boot
function startSchedulerLoop() {
  // Subtitles / emotion cues are anchored to the first audible output of each reply.
  let last = performance.now();
  const loop = (now) => {
    const dt = Math.min(0.1, Math.max(0.001, (now - last) / 1000));
    last = now;
    debug.mouth = app.meter.update(dt).volume;
    scheduler.tick(debug.mouth);
    requestAnimationFrame(loop);
  };
  requestAnimationFrame(loop);
}

debug.stageDebug = () => (app.stage ? app.stage.debugState() : null);
debug.stageParam = (id) => (app.stage && app.stage.paramValue ? app.stage.paramValue(id) : null);
debug.counts = () => ({
  canvases: ui.host.querySelectorAll("canvas").length,
  meters: app.lipsync.meters.size,
  stage: app.stage ? app.stage.kind : null,
});
debug.setEmotion = (emo, hold) => app.stage && app.stage.setEmotion(emo, hold);

async function boot() {
  wireUi();
  startSchedulerLoop();
  try {
    app.config = await api("api/config");
  } catch (e) {
    setOverlay(`无法连接后端：${e.message}`, { error: true });
    setStatus("error");
    return;
  }
  const cfg = app.config;
  for (const c of cfg.characters) app.characters.set(c.id, c);
  renderCards();
  ui.scenario.innerHTML = cfg.scenarios
    .map((s) => `<option value="${escapeHtml(s.key)}">${escapeHtml(s.label)}</option>`)
    .join("");
  ui.scenario.value = cfg.current_scenario;
  if (!cfg.duplex.enabled) {
    const btn = ui.modeSeg.querySelector('[data-mode="duplex"]');
    btn.title = `不可用：${cfg.duplex.reason}`;
    btn.classList.add("disabled");
  }
  for (const w of cfg.warnings || []) toast(`⚠️ ${w}`, 6000);
  updateWarmup(cfg.warmup);
  connectEvents();
  setStatus("idle", "未连接");
  updateCallButtons();
  ui.hint.textContent = "点「开始对话」并允许麦克风；或先点「让她先开场」。";
  await applyCharacter(app.characters.get(cfg.current_character) || cfg.characters[0]);
  try {
    const { turns } = await api("api/transcript");
    const lastUser = [...turns].reverse().find((t) => t.role === "user");
    const lastAi = [...turns].reverse().find((t) => t.role === "assistant");
    if (lastAi) showAiSentence("restore", lastAi.text);
    if (lastUser) showUserText(lastUser.text);
  } catch (_) {}
  debug.ready = true;
}

function wireUi() {
  ui.callBtn.addEventListener("click", () => (app.call ? stopCall() : startCall()));
  ui.muteBtn.addEventListener("click", () => {
    app.muted = !app.muted;
    if (app.call) app.call.setMuted(app.muted);
    updateCallButtons();
  });
  ui.openerBtn.addEventListener("click", opener);
  ui.textureToggle.addEventListener("click", toggleHdTextures);
  ui.finishBtn.addEventListener("click", finishAndReview);
  ui.resetBtn.addEventListener("click", resetSession);
  ui.historyBtn.addEventListener("click", openHistory);
  ui.drawerClose.addEventListener("click", () => (ui.drawer.hidden = true));
  ui.drawer.addEventListener("click", (e) => {
    if (e.target === ui.drawer) ui.drawer.hidden = true;
  });
  ui.modeSeg.addEventListener("click", (e) => {
    const b = e.target.closest("button[data-mode]");
    if (b) setMode(b.dataset.mode);
  });
  ui.scenario.addEventListener("change", async () => {
    try {
      const res = await api("api/scenario", { key: ui.scenario.value });
      if (!res.applied_now) toast("场景会在「新会话」后生效（当前会话已有对话）");
    } catch (e) {
      toast(`切换场景失败：${e.message}`);
    }
  });
  ui.textForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const text = ui.textInput.value.trim();
    if (!text) return;
    ui.textInput.value = "";
    sendText(text);
  });
  document.addEventListener("pointerdown", () => ensureAudio(), { once: true });
}

boot();
