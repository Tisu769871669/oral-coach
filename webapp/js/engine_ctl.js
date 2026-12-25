// oral-coach v4 · engine lifecycle as seen from the browser.
// The hub owns the lifecycle (start / stage / ready / stop); we read a snapshot
// (GET /api/engine/status) and follow the hub SSE (GET /api/engine/events). When the engine
// is ready we fetch {engine_url, client_token} and talk to it directly (api/engine.js).

import { hub, engine, openStream, setConnection, clearConnection, connection, ApiError } from "./api/index.js";
import { store, setEngine } from "./store.js";

export const ENGINE_STAGES = [
  { key: "queue", label: "排队", est: "≈ 10 秒" },
  { key: "gpu", label: "申请 L4 GPU", est: "≈ 1 分钟" },
  { key: "deps", label: "安装依赖", est: "≈ 2 分钟" },
  { key: "weights", label: "加载模型权重", est: "≈ 2 分钟", detail: "从 Drive 读取 Qwen3 · Whisper · Kokoro · Moshi" },
  { key: "warmup", label: "模型预热", est: "≈ 2 分钟", detail: "大模型载入显存，首句不再卡顿" },
  { key: "ready", label: "就绪", est: "" },
];
export const stageIndex = (key) => Math.max(0, ENGINE_STAGES.findIndex((s) => s.key === key));

export const ENGINE_COPY = {
  off: { title: "对话引擎未开启", sub: "复习、进度、词典照常可用；实时对话和发音打分需要先启动引擎（约 8 分钟）。", chip: "引擎未开启", icon: "power" },
  starting: { title: "正在启动对话引擎", sub: "可以先去复习错题，好了会通知你。", chip: "启动中", icon: "engine" },
  warming: { title: "模型预热中", sub: "大模型正在载入显存，马上就能开口。", chip: "预热中", icon: "engine" },
  ready: { title: "对话引擎已就绪", sub: "", chip: "引擎就绪", icon: "bolt" },
  reconnecting: { title: "连接中断，正在重连", sub: "网络或 Colab 短暂不可达，会自动重试；对话记录不会丢。", chip: "重连中", icon: "refresh" },
  busy: { title: "GPU 正被其他任务占用", sub: "另一项任务正在使用 L4。不会抢占它。", chip: "GPU 占用中", icon: "gpu" },
  error: { title: "引擎启动失败", sub: "可以重试，或手动填写后端地址。", chip: "启动失败", icon: "alert" },
  stopping: { title: "正在复盘并关机", sub: "复盘生成后会自动保存，引擎随后释放。", chip: "关机中", icon: "power" },
};

const KNOWN_STATES = new Set(Object.keys(ENGINE_COPY));
const listeners = { ready: new Set() };
export function onEngineReady(fn) { listeners.ready.add(fn); return () => listeners.ready.delete(fn); }

/** Normalise a hub snapshot / SSE payload into store.engine. */
function applySnapshot(s) {
  if (!s || typeof s !== "object") return;
  const prev = store.engine.state;
  const first = !store.engine.updatedAt; // first snapshot after load: no “just became ready” toast
  const state = KNOWN_STATES.has(s.state) ? s.state : store.engine.state;
  const patch = { state, hub: "ok", updatedAt: Date.now() };
  for (const k of ["engine_id", "stage", "progress", "eta_s", "message", "gpu", "started_at", "deadline", "idle_s", "idle_shutdown_in_s", "hard_remaining_s", "holder", "error", "latency_ms", "manual"]) {
    if (k in s) patch[k] = s[k];
  }
  if (s.busy) {
    patch.holder = s.busy.holder;
    if (s.busy.eta) patch.eta_s = Math.max(0, (Date.parse(s.busy.eta) - Date.parse(s.server_time || new Date().toISOString())) / 1000);
  } else if ("busy" in s) patch.holder = null;
  if (s.engine_url) patch.engine_url = s.engine_url;
  if (state === "ready") { patch.stage = "ready"; patch.progress = 1; }
  if (state === "off") { patch.stage = "queue"; patch.progress = 0; }
  setEngine(patch);
  if (state !== "ready" && prev === "ready") clearConnection();
  if (state === "ready" && prev !== "ready" && !first) {
    listeners.ready.forEach((fn) => fn());
    if (wantNotify && document.visibilityState === "hidden" && "Notification" in self && Notification.permission === "granted") {
      try { new Notification("对话引擎已就绪", { body: "可以开口了", icon: "icons/app-192.png", tag: "engine-ready" }); } catch (_) {}
    }
    wantNotify = false;
  }
}

let stream = null;
let pollTimer = 0;
let lastPush = 0; // performance.now() of the newest SSE status
/** GET snapshot, dropped if an SSE status arrived while it was in flight (SSE is newer). */
function pollStatus() {
  const t0 = performance.now();
  return hub.engineStatus().then((s) => { if (lastPush <= t0) applySnapshot(s); });
}
let wantNotify = false;
/** Reply to a start / connect request sent at `t0`: dropped if an SSE status about the same
 *  engine overtook it, or a late “queue” would push the progress back. */
function applyReply(t0, s) {
  if (lastPush > t0 && s.engine_id && s.engine_id === store.engine.engine_id) return;
  applySnapshot(s);
}

/** Start following the hub's engine state (after login). Idempotent. */
export function followEngine() {
  if (stream) return;
  pollStatus().catch((e) => { if (e.offline) setEngine({ hub: "offline" }); });
  stream = openStream({
    url: hub.engineEventsUrl,
    onMessage: (msg) => {
      if (msg.type === "stage" || msg.type === "status") { lastPush = performance.now(); applySnapshot(msg); }
      else if (msg.type === "notice") document.dispatchEvent(new CustomEvent("oc:engine-notice", { detail: msg }));
    },
    onState: (st) => {
      if (st === "unauthorized") { stream = null; return; }
      if (st === "retrying") setEngine({ hub: "retrying" });
      if (st === "open") pollStatus().catch(() => {});
    },
  });
  // Belt and braces: a slow poll in case a proxy buffers the SSE stream.
  clearInterval(pollTimer);
  pollTimer = setInterval(() => {
    if (document.visibilityState === "hidden" || store.offline) return;
    pollStatus().catch(() => {});
  }, 30000);
}
export function stopFollowing() {
  if (stream) stream.close();
  stream = null;
  clearInterval(pollTimer);
}

export async function startEngine() {
  try {
    setEngine({ state: "starting", stage: "queue", progress: 0, error: null });
    const t0 = performance.now();
    const r = await hub.engineStart();
    applyReply(t0, { state: "starting", stage: "queue", ...r });
    return { ok: true };
  } catch (e) {
    if (e instanceof ApiError && e.code === "engine_busy") {
      applySnapshot({ state: "busy", holder: e.data?.holder || e.data?.error?.holder, eta_s: e.data?.eta_s ?? e.data?.error?.eta_s });
      return { ok: false, code: "busy" };
    }
    if (e instanceof ApiError && e.code === "approval_required") {
      applySnapshot({ state: "error", error: { code: "approval_required", message: e.message } });
      return { ok: false, code: "approval_required", message: e.message };
    }
    applySnapshot({ state: "error", error: { code: e.code, message: e.message } });
    return { ok: false, code: e.code, message: e.message };
  }
}

export async function stopEngine() {
  setEngine({ state: "stopping" });
  try { await hub.engineStop(); } catch (e) { return { ok: false, message: e.message }; }
  return { ok: true };
}

export async function manualConnect(url, engineId) {
  const t0 = performance.now();
  const r = await hub.engineManual(url, engineId);
  applyReply(t0, { state: "warming", ...r });
  return r;
}

export function notifyWhenReady() {
  wantNotify = true;
  if ("Notification" in self && Notification.permission === "default") Notification.requestPermission().catch(() => {});
}

/** Make sure we hold a valid engine connection (URL + client token) → returns engine client. */
export async function ensureEngine({ check = false } = {}) {
  if (store.engine.state !== "ready") throw new ApiError(0, "engine_not_ready", "对话引擎还没就绪");
  const c = connection();
  const fresh = c.url && c.token && (!c.expiresAt || c.expiresAt - Date.now() > 60000);
  if (!fresh) setConnection(await hub.engineConnection());
  if (check) await engine.health();
  return engine;
}

export const engineReady = () => store.engine.state === "ready";

/** Remaining minutes of the 2 h hard limit, from the hub's deadline. */
export function remainingMin() {
  const e = store.engine;
  // Prefer the server's own countdown (immune to a wrong phone clock), aged since we got it.
  if (e.hard_remaining_s != null && e.updatedAt) return Math.max(0, Math.floor((e.hard_remaining_s - (Date.now() - e.updatedAt) / 1000) / 60));
  if (e.deadline) return Math.max(0, Math.floor((Date.parse(e.deadline) - Date.now()) / 60000));
  return null;
}
export const fmtRemain = (min) => (min == null ? "" : `剩 ${Math.floor(min / 60)}:${String(min % 60).padStart(2, "0")}`);

/** Minutes until ready, from the hub's eta_s (or a stage-based estimate). */
export function engineEta() {
  const e = store.engine;
  if (e.eta_s != null) return Math.max(1, Math.round(e.eta_s / 60));
  const remaining = [0.2, 1, 2, 2, 2];
  let min = 0;
  const i0 = stageIndex(e.stage);
  for (let i = i0; i < remaining.length; i++) min += remaining[i] * (i === i0 ? 1 - (e.progress || 0) : 1);
  return Math.max(1, Math.round(min));
}
