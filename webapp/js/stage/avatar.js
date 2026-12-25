// oral-coach v4 · avatar stage = v3 renderers behind one small interface.
//   * 小汐: Live2D (stage_live2d.js) — pixi + engine from webapp/vendor/, Cubism
//     Core + model from the hub behind login. Phones get the 2048 textures (v3 Colab lesson:
//     the 4096 set is ~46 MB), unless the user turned on HD textures.
//   * 小枫 / 阿青 / 小鸢: Canvas 2D sprite (stage_sprite2d.js).
//   * Missing pack / failed load: a themed character card (“纯语音模式”), never a blank stage.
// Renderers are imported lazily (first use) and dispose() frees canvas, WebGL context,
// blob: URLs and the analyser node, so switching characters does not leak.

import { icon, partnerIcon } from "../icons.js";
import { charById, store } from "../store.js";
import { hub } from "../api/index.js";
import { LipSync } from "./lipsync.js";
import { esc } from "../ui.js";

export const lipsync = new LipSync();

const SPRITE_DEFAULTS = {
  emotions: { neutral: "", relaxed: "", happy: "happy", thinking: "thinking", surprised: "surprised", sad: "sad", embarrassed: "embarrassed", speechless: "speechless", error: "embarrassed" },
  speak_mode: "overlay",
  hold: 6,
};

export function isPhoneLike() {
  const ua = navigator.userAgent || "";
  if (navigator.userAgentData && navigator.userAgentData.mobile) return true;
  if (/Android|iPhone|iPad|iPod|Mobile/i.test(ua)) return true;
  const coarse = matchMedia && matchMedia("(pointer: coarse)").matches;
  return !!coarse && Math.min(screen.width || 9999, screen.height || 9999) < 820;
}

const abs = (u, base) => (u ? new URL(u, base).href : u);

/** Fetch + resolve a character's avatar manifest (URLs relative to the manifest). */
async function loadManifest(c) {
  const a = c.avatar || {};
  if (!a.available || !a.version) throw new Error("");
  const url = new URL(a.manifest || hub.avatarManifestUrl(c.id), location.href).href;
  try {
    return { m: await hub.avatarManifest(c.id, url), url };
  } catch (e) {
    throw new Error(e.status === 404 ? "" : e.status === 401 ? "需要登录" : `素材包取不到（${e.message}）`);
  }
}

function spriteInfo(m, base, layout) {
  const u = (f) => abs(f, base);
  const map = (o) => Object.fromEntries(Object.entries(o || {}).map(([k, v]) => [k, u(v)]));
  const out = { ...m, base: u(m.base), blink: map(m.blink), mouth: map(m.mouth), expressions: {} };
  for (const [k, v] of Object.entries(m.expressions || {})) {
    out.expressions[k] = typeof v === "string" ? { image: u(v) } : { ...v, image: u(v.image), blink: map(v.blink), mouth: map(v.mouth) };
  }
  if (m.parts) out.parts = { ...m.parts, base_without_parts: u(m.parts.base_without_parts), items: m.parts.items.map((p) => ({ ...p, file: u(p.file) })) };
  const stage = m.stage || {};
  return { manifest: out, emotions: stage.emotions || SPRITE_DEFAULTS.emotions, speak_mode: stage.speak_mode || "overlay", hold: stage.hold || 6, layout: { ...(stage.layout || {}), ...layout }, credit: m.credit || "" };
}

/** Sprite-style layout (pad_top, portrait_pad_bottom, x = stage fraction) → Live2D keys. */
function l2dLayout(lay) {
  const o = {};
  if (lay.pad_top != null) o.pad_top = lay.pad_top;
  const portrait = innerHeight > innerWidth * 1.05;
  const pb = portrait && lay.portrait_pad_bottom != null ? lay.portrait_pad_bottom : lay.pad_bottom;
  if (pb != null) o.pad_bottom = pb;
  if (lay.x != null) o.cx = lay.x;
  return o;
}

function live2dInfo(m, base, layout) {
  return { ...m, model_url: abs(m.model_url, base), core_url: abs(m.core_url || (store.catalog && store.catalog.vendor && store.catalog.vendor.cubism_core_url), base), layout: { ...(m.layout || {}), ...l2dLayout(layout) } };
}

export class AvatarStage {
  /**
   * host: element the canvas goes into. opts: {layout, onProgress(got,total), meter: bool,
   * deferMs: delay before downloading (keeps first paint fast on 4G)}
   */
  constructor(host, charId, { layout = {}, onProgress, deferMs = 0 } = {}) {
    this.host = host;
    this.charId = charId;
    this.c = charById(charId);
    this.stage = null;
    this.card = null;
    this.kind = null;
    this.layout = layout;
    this.credit = "";
    this.disposed = false;
    this.talkingFake = false;
    this.ready = (deferMs ? new Promise((r) => setTimeout(r, deferMs)) : Promise.resolve()).then(() => this._init(onProgress));
  }

  async _init(onProgress) {
    if (this.disposed) return "disposed";
    const c = this.c;
    let man;
    try { man = await loadManifest(c); } catch (err) { return this._showCard("missing", err.message); }
    if (this.disposed) return "disposed";
    const kind = man.m.kind || (c.renderer === "live2d" ? "live2d" : "sprite2d");
    const meter = lipsync.createMeter(kind === "live2d" ? { gain: (man.m.mouth_gain || 1) * 9 } : {});
    this._meter = meter;
    try {
      let info;
      if (kind === "live2d") {
        const { Live2DStage } = await import("./stage_live2d.js");
        if (this.disposed) return meter.dispose(), "disposed";
        this.stage = new Live2DStage(this.host, { meter });
        info = live2dInfo(man.m, man.url, this.layout);
        this.stage.setPersonality({ motion: c.motion, default_emotion: c.default_emotion || "relaxed" });
        const res = await this.stage.load(info, { onProgress, preferMobileTextures: isPhoneLike() && !store.settings.hd_textures });
        if (!res) return "disposed";
        this.stage.greet && this.stage.greet();
      } else {
        const { Sprite2DStage } = await import("./stage_sprite2d.js");
        if (this.disposed) return meter.dispose(), "disposed";
        this.stage = new Sprite2DStage(this.host, { meter });
        info = spriteInfo(man.m, man.url, this.layout);
        this.stage.setPersonality({ motion: c.motion || { energy: c.id === "iris" ? 1.3 : 1, blink_rate: 1 }, default_emotion: c.default_emotion || "neutral" });
        const res = await this.stage.load(info, { onProgress });
        if (!res) return "disposed";
      }
      this.kind = kind;
      this.credit = man.m.credit || info.credit || "";
      return kind;
    } catch (err) {
      if (!this.disposed) console.warn("[avatar]", err); // aborted by dispose() is not a failure
      if (this.stage) { try { this.stage.dispose(); } catch (_) {} this.stage = null; }
      else meter.dispose();
      if (this.disposed) return "disposed";
      return this._showCard("failed", `形象加载失败：${err.message || err}`);
    }
  }

  _showCard(why, reason = "") {
    const c = this.c;
    const el = document.createElement("div");
    el.className = `stage-card ${why}`;
    el.innerHTML = `<div class="sc-orb">${partnerIcon(c.id)}</div>
      <div class="sc-name">${esc(c.name)}</div>
      <div class="sc-tag">${icon("speaker")}纯语音模式 · 对练、字幕、复盘照常</div>
      ${reason ? `<div class="sc-reason">${esc(reason)}</div>` : ""}`;
    this.host.appendChild(el);
    this.card = el;
    this.kind = "card";
    return "card";
  }

  /** Activity drives gaze / head (listening, thinking, speaking…). */
  setActivity(a) { if (this.stage && this.stage.setActivity) this.stage.setActivity(a); }
  setEmotion(e, hold) { if (this.stage) this.stage.setEmotion(e, hold); if (this.card) this.card.dataset.emotion = e; }
  /** Card fallback has no audio analyser: pulse it while she talks. */
  setTalking(on) { if (this.card) this.card.classList.toggle("talking", !!on); }
  greet() { if (this.stage && this.stage.greet) this.stage.greet(); }
  relayout(layout) {
    this.layout = { ...this.layout, ...layout };
    if (!this.stage) return;
    if (this.kind === "sprite2d" && this.stage.info) { this.stage.info.layout = { ...this.stage.info.layout, ...layout }; this.stage._layout(); }
    if (this.kind === "live2d" && this.stage.cfg) { this.stage.cfg.layout = { ...this.stage.cfg.layout, ...l2dLayout(layout) }; this.stage._fit(); }
  }
  get mouth() { return this._meter ? this._meter.volume : 0; }
  dispose() {
    this.disposed = true;
    if (this.stage) { try { this.stage.dispose(); } catch (_) {} }
    else if (this._meter) this._meter.dispose();
    if (this.card) this.card.remove();
    this.stage = null;
    this.card = null;
  }
}
