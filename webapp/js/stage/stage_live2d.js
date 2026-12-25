// Live2D avatar stage: pixi.js v8 + untitled-pixi-live2d-engine (Cubism 3/4/5 *.model3.json).
//
// Every script comes from our own origin: pixi + the engine from webapp/vendor/ (MIT, public),
// and the proprietary Live2D Cubism Core from oral-hub behind the login gate
// (/api/vendor/live2dcubismcore.min.js, never in the repository, never on a CDN).
//
// Life: idle motion loop (from the character config), blink, breathing, small random head
// turns, gaze saccades, extra tail sway on top of physics (hair / ears / tail physics are driven
// by the head + breath inputs), audio-energy mouth, and Coach emotion -> action mapping
// (parameter toggles such as blush / tears / sweat, brows, mouth form, gesture motions).

import { prefetch } from "./assets.js";

const PIXI_URL = "vendor/pixi/pixi.min.js";
// pixi.js/unsafe-eval: eval-free shader/uniform sync, so pixi runs under the hub's CSP
// (script-src 'self' 'wasm-unsafe-eval' — no 'unsafe-eval').
const PIXI_NO_EVAL_URL = "vendor/pixi/unsafe-eval.min.js";
const ENGINE_URL = "vendor/untitled-pixi-live2d-engine/cubism.min.js";
const EXTRA_MOTION_GROUP = "OralCoach";
const IDLE_GROUP = "Idle";

function lerp(a, b, t) {
  return a + (b - a) * t;
}
function damp(current, target, rate, dt) {
  return lerp(current, target, 1 - Math.exp(-rate * dt));
}
function rand(a, b) {
  return a + Math.random() * (b - a);
}
function clamp(x, lo, hi) {
  return x < lo ? lo : x > hi ? hi : x;
}
function baseName(path) {
  return String(path || "").split("/").pop();
}

export function isPhoneLike() {
  const ua = navigator.userAgent || "";
  if (navigator.userAgentData && navigator.userAgentData.mobile) return true;
  if (/Android|iPhone|iPad|iPod|Mobile/i.test(ua)) return true;
  const coarse = window.matchMedia && window.matchMedia("(pointer: coarse)").matches;
  return !!coarse && Math.min(screen.width || 9999, screen.height || 9999) < 820;
}

// ------------------------------------------------------------------ libraries

function loadScript(src) {
  return new Promise((resolve, reject) => {
    const el = document.createElement("script");
    el.src = src;
    el.async = false;
    el.onload = () => resolve();
    el.onerror = () => {
      el.remove();
      reject(new Error(`脚本加载失败：${src}`));
    };
    document.head.appendChild(el);
  });
}

/**
 * Cubism Core 6 (Cubism 5.3) replaced `model.drawables.renderOrders` with
 * `model.getRenderOrders()`. The Cubism framework inside the engine still reads the old
 * field, which makes every model invisible. Feature-detected, so older Cores are untouched.
 */
export function installCoreCompat(Core) {
  if (!Core || !Core.Model || Core.Model.__oralCoachCompat) return false;
  const orig = Core.Model.fromMoc;
  if (typeof orig !== "function") return false;
  Core.Model.fromMoc = function patchedFromMoc(moc) {
    const model = orig.call(this, moc);
    const d = model && model.drawables;
    if (d && !("renderOrders" in d) && typeof model.getRenderOrders === "function") {
      Object.defineProperty(d, "renderOrders", { configurable: true, get: () => model.getRenderOrders() });
    }
    if (model && model.offscreens && model.offscreens.count > 0) {
      console.warn("[live2d] 该模型使用了 Cubism 5.3 离屏渲染，当前渲染器不支持，可能显示不完整");
    }
    return model;
  };
  Core.Model.__oralCoachCompat = true;
  return true;
}

let libsPromise = null;
export function ensureLive2DLibs(coreUrl) {
  if (!libsPromise) {
    libsPromise = (async () => {
      if (!window.Live2DCubismCore) await loadScript(coreUrl);
      if (!window.Live2DCubismCore) throw new Error("Live2D Cubism Core 未加载");
      installCoreCompat(window.Live2DCubismCore);
      if (!window.PIXI || !window.PIXI.Application) { await loadScript(PIXI_URL); await loadScript(PIXI_NO_EVAL_URL); }
      if (!window.PIXI.live2d) await loadScript(ENGINE_URL);
      const L = window.PIXI.live2d;
      if (!L || !L.Live2DModel) throw new Error("Live2D 渲染库未加载");
      window.PIXI.extensions.add(L.Live2DPlugin);
      // A large moc3 can be 16 MB; the default 16 MB Cubism heap is too small for it.
      if (L.configureCubismSDK) L.configureCubismSDK({ memorySizeMB: 96 });
      if (L.SoundManager) L.SoundManager.volume = 0; // motion sounds would talk over TTS
      return window.PIXI;
    })().catch((e) => {
      libsPromise = null;
      throw e;
    });
  }
  return libsPromise;
}

// -------------------------------------------------------------------- stage

const DEFAULT_LAYOUT = { top: 0, bottom: 1, x: 0.5, pad_top: 56, pad_bottom: 8 };

export class Live2DStage {
  constructor(host, { meter = null } = {}) {
    this.kind = "live2d";
    this.host = host;
    this.meter = meter;
    this.disposed = false;
    this.app = null;
    this.model = null;
    this.blobUrls = [];
    this.abort = new AbortController();
    this.cfg = null;
    this.motionIndex = new Map(); // file path -> {group, index}
    this.idx = {}; // param id -> index
    this.pmin = [];
    this.pmax = [];
    this.motion = { energy: 1, blink_rate: 1, head_tilt: 0.6 };
    this.defaultEmotion = "neutral";
    this.emotion = "neutral";
    this.emotionUntil = 0;
    this.action = {};
    this.activity = "idle";
    this.elapsed = 0;
    this.fades = new Map(); // param id -> {target, w, goal}
    this.mouthOpen = 0;
    this.lastMouth = 0;
    this.brow = 0;
    this.mouthForm = 0;
    this.head = { x: 0, y: 0, z: 0 };
    this.headGoal = { x: 0, y: 0, z: 0 };
    this.nextHeadMove = 0.5;
    this.gaze = { x: 0, y: 0 };
    this.gazeGoal = { x: 0, y: 0 };
    this.nextSaccade = 0.8;
    this.nextBlink = 1.2;
    this.blinkT = -1;
    this.blinksLeft = 0;
    this.pendingExit = null;
    this.exitAt = Infinity;
    this.textureVariant = "full";
    this.motionLog = [];

    const canvas = document.createElement("canvas");
    canvas.className = "avatar-canvas";
    canvas.dataset.renderer = "live2d";
    host.appendChild(canvas);
    this.canvas = canvas;
  }

  setTheme() {}

  setPersonality({ motion, default_emotion } = {}) {
    this.motion = { energy: 1, blink_rate: 1, head_tilt: 0.6, ...(motion || {}) };
    this.defaultEmotion = default_emotion || "neutral";
  }

  setActivity(activity) {
    this.activity = activity || "idle";
    if (this.activity === "thinking") this.nextHeadMove = 0;
  }

  /**
   * Load the model described by the server's `live2d` payload.
   * opts.preferMobileTextures: use the 2048 copies when the notebook generated them.
   */
  async load(info, { onProgress, preferMobileTextures = false } = {}) {
    this.cfg = info;
    const PIXI = await ensureLive2DLibs(info.core_url);
    if (this.disposed) return null;
    const L = PIXI.live2d;

    const settingsUrl = new URL(info.model_url, window.location.href).href;
    const res = await fetch(settingsUrl, { signal: this.abort.signal });
    if (!res.ok) throw new Error(`读取 model3.json 失败：HTTP ${res.status}`);
    const json = await res.json();
    json.url = settingsUrl;
    const refs = (json.FileReferences = json.FileReferences || {});

    // Motions: drop sounds, register the idle loop and every motion the actions mention.
    const motions = (refs.Motions = refs.Motions || {});
    for (const list of Object.values(motions)) {
      for (const def of list || []) delete def.Sound;
    }
    const files = [];
    for (const act of [...Object.values(info.emotions || {}), info.greeting || {}]) {
      for (const key of ["motion", "exit_motion"]) if (typeof act[key] === "string") files.push(act[key]);
    }
    if (info.idle_motion) {
      const has = Object.values(motions).some((list) => (list || []).some((d) => d.File === info.idle_motion));
      if (!has) motions[IDLE_GROUP] = [...(motions[IDLE_GROUP] || []), { File: info.idle_motion, FadeInTime: 0.5, FadeOutTime: 0.5 }];
    }
    for (const file of files) {
      const known = Object.values(motions).some((list) => (list || []).some((d) => d.File === file));
      if (!known) (motions[EXTRA_MOTION_GROUP] = motions[EXTRA_MOTION_GROUP] || []).push({ File: file, FadeInTime: 0.3, FadeOutTime: 0.3 });
    }
    this.motionIndex.clear();
    for (const [group, list] of Object.entries(motions)) {
      (list || []).forEach((d, index) => {
        this.motionIndex.set(d.File, { group, index });
        if (!this.motionIndex.has(baseName(d.File))) this.motionIndex.set(baseName(d.File), { group, index });
      });
    }
    // Expressions named by actions (path) -> registered under their path.
    const exprs = (refs.Expressions = refs.Expressions || []);
    for (const act of [...Object.values(info.emotions || {}), info.greeting || {}]) {
      if (act.expression && !exprs.some((e) => e.File === act.expression || e.Name === act.expression)) {
        exprs.push({ Name: act.expression, File: act.expression });
      }
    }

    // Phone textures (2048) when available; then prefetch moc + textures with progress.
    const textures = (refs.Textures || []).slice();
    if (preferMobileTextures && info.mobile_textures) {
      this.textureVariant = info.mobile_textures;
      for (let i = 0; i < textures.length; i++) textures[i] = `${info.mobile_textures}/${textures[i]}`;
    }
    const resolve = (p) => new URL(p.split("/").map(encodeURIComponent).join("/"), settingsUrl).href;
    const big = [refs.Moc, ...textures].map(resolve);
    // Warm the caches with progress, then let the engine load the same (immutable, same-origin)
    // URLs — no blob: copies (the hub's CSP has no blob: in connect-src; and it halves memory).
    await prefetch(big, onProgress, this.abort.signal);
    if (this.disposed) return null;
    refs.Moc = big[0];
    refs.Textures = big.slice(1);

    this.app = new PIXI.Application();
    await this.app.init({
      canvas: this.canvas,
      backgroundAlpha: 0,
      antialias: true,
      preference: "webgl",
      resolution: Math.min(window.devicePixelRatio || 1, 2),
      autoDensity: true,
      resizeTo: this.host,
    });
    if (this.disposed) return null;
    const model = await L.Live2DModel.from(json, {
      autoHitTest: false,
      autoFocus: false,
      ticker: this.app.ticker,
    });
    if (this.disposed) {
      model.destroy({ children: true, texture: true, textureSource: true });
      return null;
    }
    this.model = model;
    this.app.stage.addChild(model);
    this._bindModel();
    this._fit();
    this._onResize = () => this._fit();
    this.app.renderer.on("resize", this._onResize);
    this.app.ticker.add(this._tick, this);
    return {
      version: `Live2D Cubism ${window.Live2DCubismCore.Version.csmGetVersion().toString(16)}`,
      name: baseName(info.model_url),
      textures: this.textureVariant,
      parameters: Object.keys(this.idx).length,
    };
  }

  _bindModel() {
    const im = this.model.internalModel;
    const cm = im.coreModel;
    const m = cm.getModel();
    const ids = Array.from(m.parameters.ids);
    this.idx = Object.fromEntries(ids.map((id, i) => [id, i]));
    this.pmin = Array.from(m.parameters.minimumValues);
    this.pmax = Array.from(m.parameters.maximumValues);
    this.pdef = Array.from(m.parameters.defaultValues);
    const partIds = Array.from(m.parts.ids);
    this.hiddenParts = (this.cfg.hide_parts || []).map((id) => partIds.indexOf(id)).filter((i) => i >= 0);
    this.cm = cm;
    // We blink ourselves (the built-in blink stops whenever a motion — e.g. idle — plays) and
    // replace the default sine "breath" with our own inputs.
    im.eyeBlink = undefined;
    im.breath = undefined;
    const before = im.updateNaturalMovements.bind(im);
    im.updateNaturalMovements = (dt, now) => {
      before(dt, now);
      if (!this.disposed) this._drive(dt / 1000);
    };
    // Parameters are restored after every frame (loadParameters), so keep a copy of what was
    // actually rendered for debugState()/paramValue().
    const values = m.parameters.values;
    this.frameValues = new Float32Array(values.length);
    im.on("beforeModelUpdate", () => {
      if (this.disposed) return;
      this._afterPhysics();
      this.frameValues.set(values);
    });
  }

  _p(slot) {
    const params = (this.cfg && this.cfg.params) || {};
    const id = params[slot];
    return id && id in this.idx ? this.idx[id] : -1;
  }

  _set(i, v) {
    if (i >= 0) this.cm.setParameterValueByIndex(i, clamp(v, this.pmin[i], this.pmax[i]));
  }

  _fit() {
    if (!this.model || !this.app) return;
    const W = this.app.screen.width;
    const H = this.app.screen.height;
    const lay = { ...DEFAULT_LAYOUT, ...(this.cfg.layout || {}) };
    const portrait = H > W * 1.05;
    const top = portrait && lay.portrait_top !== undefined ? lay.portrait_top : lay.top;
    const bottom = portrait && lay.portrait_bottom !== undefined ? lay.portrait_bottom : lay.bottom;
    const mw = this.model.internalModel.width;
    const mh = this.model.internalModel.height;
    const regionH = Math.max(0.05, bottom - top) * mh;
    const availH = Math.max(40, H - lay.pad_top - lay.pad_bottom);
    let scale = availH / regionH;
    // Never let the whole model be narrower than ~the stage if the region is very tall.
    if (!portrait) scale = Math.min(scale, (W * 1.6) / mw);
    this.model.scale.set(scale);
    this.model.x = W * (lay.cx ?? 0.5) - lay.x * mw * scale; // cx: stage-relative centre (v4)
    this.model.y = lay.pad_top - top * mh * scale;
  }

  // ------------------------------------------------------------ emotions

  _motionRef(ref) {
    if (!ref) return null;
    if (typeof ref === "object") return ref;
    return this.motionIndex.get(ref) || this.motionIndex.get(baseName(ref)) || null;
  }

  _playMotion(ref) {
    const m = this._motionRef(ref);
    if (!m || !this.model) return false;
    const L = window.PIXI.live2d;
    this.model
      .motion(m.group, m.index, L.MotionPriority ? L.MotionPriority.FORCE : 3, { loop: false })
      .catch(() => {});
    this.lastMotion = `${m.group}#${m.index}`;
    this.motionLog.push(`${this.elapsed.toFixed(2)} ${typeof ref === "string" ? baseName(ref) : this.lastMotion}`);
    if (this.motionLog.length > 20) this.motionLog.shift();
    return true;
  }

  _runExit() {
    this.exitAt = Infinity;
    const exit = this.pendingExit;
    this.pendingExit = null;
    if (exit) this._playMotion(exit);
  }

  _applyAction(action, { holdDefault = 6 } = {}) {
    // Leave the previous gesture first (e.g. put the raised finger back down).
    if (this.pendingExit) this._runExit();
    this.action = action || {};
    const hold = this.action.hold !== undefined ? this.action.hold : holdDefault;
    this.emotionUntil = this.elapsed + hold;
    for (const [id, fade] of this.fades) fade.goal = 0;
    const entries = [
      ...Object.entries(this.action.params || {}).map(([id, v]) => [id, v, false]),
      ...Object.entries(this.action.switches || {}).map(([id, v]) => [id, v, true]),
    ];
    for (const [id, value, step] of entries) {
      if (!(id in this.idx)) continue;
      const fade = this.fades.get(id) || { target: value, w: 0, goal: 1, step };
      fade.target = value;
      fade.goal = 1;
      fade.step = step;
      this.fades.set(id, fade);
    }
    if (this.action.expression && this.model) this.model.expression(this.action.expression).catch(() => {});
    if (this.action.motion) {
      this._playMotion(this.action.motion);
      if (this.action.exit_motion) {
        // Timed on the stage clock (not setTimeout) so slow frames never cut a gesture short.
        this.pendingExit = this.action.exit_motion;
        this.exitAt = this.elapsed + Math.max(1.2, hold);
      }
    }
  }

  setEmotion(emotion, holdSeconds) {
    const map = (this.cfg && this.cfg.emotions) || {};
    this.emotion = emotion in map ? emotion : "neutral";
    this.appliedEmotion = this.emotion;
    this._applyAction(map[this.emotion] || {}, { holdDefault: holdSeconds ?? 6 });
    if (holdSeconds === 0) this.emotionUntil = this.elapsed;
  }

  greet() {
    if (this.cfg && this.cfg.greeting) {
      this.emotion = "greeting";
      this.appliedEmotion = "greeting";
      this._applyAction(this.cfg.greeting, { holdDefault: 3 });
    }
  }

  react(kind) {
    const map = (this.cfg && this.cfg.emotions) || {};
    if (map[kind]) {
      this.emotion = kind;
      this.appliedEmotion = kind;
      this._applyAction(map[kind], { holdDefault: 4 });
    }
  }

  // --------------------------------------------------------------- frame

  _tick(ticker) {
    const dt = Math.min((ticker.deltaMS || 16) / 1000, 0.1);
    this.elapsed += dt;
    const m = this.meter ? this.meter.update(dt) : { volume: 0 };
    this.lastMouth = m.volume || 0;
    this.frames = (this.frames || 0) + 1;
    if (this.pendingExit && this.elapsed >= this.exitAt) this._runExit();
    // Hold the cue, then relax to the resting mood (but not while she is still talking).
    if (this.emotion !== this.defaultEmotion && this.elapsed > this.emotionUntil && this.lastMouth < 0.05) {
      const map = (this.cfg && this.cfg.emotions) || {};
      this.emotion = this.defaultEmotion;
      this._applyAction(map[this.defaultEmotion] || {}, { holdDefault: 1e9 });
    }
  }

  /** Inputs, before physics: head, body, breath, eyes, brows, mouth, action params. */
  _drive(dt) {
    const t = this.elapsed;
    const e = this.motion.energy || 1;
    const vol = this.lastMouth;
    const speaking = vol > 0.05;
    const thinking = this.activity === "thinking" || this.emotion === "thinking";

    // Head: wander to a new small pose every few seconds; nod with the voice.
    if (t >= this.nextHeadMove) {
      if (thinking) {
        this.headGoal = { x: rand(6, 11) * (Math.random() < 0.5 ? -1 : 1), y: rand(4, 8), z: rand(5, 9) };
        this.nextHeadMove = t + rand(1.8, 3);
      } else {
        const amp = (speaking ? 7 : 9) * e;
        this.headGoal = { x: rand(-amp, amp), y: rand(-4, 5), z: rand(-5, 5) * (this.motion.head_tilt ?? 0.6) * 1.4 };
        this.nextHeadMove = t + rand(1.6, 4.2) / Math.max(0.5, e);
      }
    }
    this.head.x = damp(this.head.x, this.headGoal.x, 2.2, dt);
    this.head.y = damp(this.head.y, this.headGoal.y, 2.2, dt);
    this.head.z = damp(this.head.z, this.headGoal.z, 2.0, dt);
    this._nod = damp(this._nod || 0, vol * 7, 10, dt);
    const sway = Math.sin(t * 0.6) * 1.5 * e;
    this._set(this._p("angle_x"), this.head.x + sway);
    this._set(this._p("angle_y"), this.head.y - this._nod + Math.sin(t * 0.8) * 0.8);
    this._set(this._p("angle_z"), this.head.z + Math.sin(t * 0.45) * 1.5);
    this._set(this._p("body_x"), this.head.x * 0.35 + Math.sin(t * 0.35) * 1.2 * e);
    this._set(this._p("body_y"), this.head.y * 0.25 + Math.sin(t * 0.9) * 0.8);
    this._set(this._p("body_z"), this.head.z * 0.4 + Math.sin(t * 0.5 + 1) * 1.2 * e);

    // Breath (physics turns it into hair / chest / tail movement).
    this._set(this._p("breath"), 0.5 + 0.5 * Math.sin((t * 2 * Math.PI) / 3.6));

    // Gaze saccades (eyes only; the head follows slowly above).
    if (t >= this.nextSaccade) {
      if (thinking) this.gazeGoal = { x: rand(0.3, 0.6) * Math.sign(this.headGoal.x || 1), y: rand(0.3, 0.6) };
      else if (this.activity === "listening" || this.activity === "user_speaking") this.gazeGoal = { x: rand(-0.08, 0.08), y: rand(-0.05, 0.08) };
      else this.gazeGoal = Math.random() < 0.3 ? { x: rand(-0.5, 0.5), y: rand(-0.2, 0.3) } : { x: rand(-0.12, 0.12), y: rand(-0.06, 0.1) };
      this.nextSaccade = t + rand(0.8, 3.2);
    }
    this.gaze.x = damp(this.gaze.x, this.gazeGoal.x, 10, dt);
    this.gaze.y = damp(this.gaze.y, this.gazeGoal.y, 10, dt);
    this._set(this._p("eye_ball_x"), this.gaze.x);
    this._set(this._p("eye_ball_y"), this.gaze.y);

    // Blink (occasional double blink).
    const rate = this.motion.blink_rate || 1;
    if (this.blinkT < 0 && t >= this.nextBlink) {
      this.blinkT = 0;
      this.blinksLeft = Math.random() < 0.18 ? 2 : 1;
    }
    let blink = 0;
    if (this.blinkT >= 0) {
      this.blinkT += dt;
      const d = 0.15;
      if (this.blinkT < d) blink = Math.sin((this.blinkT / d) * Math.PI);
      else {
        this.blinkT = -1;
        this.blinksLeft -= 1;
        this.nextBlink = this.blinksLeft > 0 ? t + 0.09 : t + rand(2.2, 5.8) / rate;
      }
    }
    const surprised = this.emotion === "surprised";
    const eyeOpen = (surprised ? 1.15 : 1) * (1 - blink);
    this._set(this._p("eye_l"), eyeOpen);
    this._set(this._p("eye_r"), eyeOpen);

    // Brows + mouth shape follow the current action.
    const a = this.action || {};
    this.brow = damp(this.brow, a.brow || 0, 5, dt);
    this._set(this._p("brow_l"), this.brow);
    this._set(this._p("brow_r"), this.brow);
    const formGoal = (a.mouth_form || 0) + (speaking ? 0.15 : 0);
    this.mouthForm = damp(this.mouthForm, formGoal, 5, dt);
    this._set(this._p("mouth_form"), this.mouthForm);

    // Mouth from voice energy: quick to open, a bit slower to close.
    const gain = (this.cfg && this.cfg.mouth_gain) || 1.6;
    const target = clamp(vol * gain, 0, 1);
    this.mouthOpen = damp(this.mouthOpen, target, target > this.mouthOpen ? 30 : 14, dt);
    this._set(this._p("mouth_open"), this.mouthOpen);

    // Action parameter toggles (blush, tears, sweat...) with smooth fades.
    for (const [id, fade] of this.fades) {
      fade.w = damp(fade.w, fade.goal, 3.2, dt); // ~0.7 s in / out, like a short gesture
      const i = this.idx[id];
      if (fade.goal === 0 && fade.w < 0.01) {
        this.fades.delete(id);
        continue;
      }
      const cur = this.cm.getParameterValueByIndex(i);
      if (fade.step) {
        if (fade.w >= 0.5) this._set(i, fade.target); // art swap: flip half-way, no ghosting
      } else {
        this._set(i, cur + (fade.target - cur) * fade.w);
      }
    }
  }

  /** After physics: gentle extra sway for the tail (and any "swing" params), hidden parts. */
  _afterPhysics() {
    const t = this.elapsed;
    const e = this.motion.energy || 1;
    const params = (this.cfg && this.cfg.params) || {};
    (params.tail || []).forEach((id, k) => {
      const i = this.idx[id];
      if (i === undefined) return;
      const amp = (this.pmax[i] - this.pmin[i]) * 0.07 * e;
      this.cm.addParameterValueByIndex(i, Math.sin(t * 1.3 - k * 0.55) * amp);
    });
    (params.swing || []).forEach((id, k) => {
      const i = this.idx[id];
      if (i === undefined) return;
      const amp = (this.pmax[i] - this.pmin[i]) * 0.06 * e;
      this.cm.addParameterValueByIndex(i, Math.sin(t * 1.7 + k) * amp);
    });
    for (const p of this.hiddenParts || []) this.cm.setPartOpacityByIndex(p, 0);
  }

  // ------------------------------------------------------------- cleanup

  _revokeBlobs() {
    for (const url of this.blobUrls) URL.revokeObjectURL(url);
    this.blobUrls = [];
  }

  /** Stop the ticker, destroy model + textures, lose the WebGL context, drop the meter. */
  dispose() {
    if (this.disposed) return;
    this.disposed = true;
    try {
      this.abort.abort();
    } catch (_) {}
    if (this.app) {
      try {
        this.app.ticker.remove(this._tick, this);
        if (this._onResize) this.app.renderer.off("resize", this._onResize);
      } catch (_) {}
    }
    if (this.model) {
      try {
        if (this.app) this.app.stage.removeChild(this.model);
        this.model.destroy({ children: true, texture: true, textureSource: true });
      } catch (e) {
        console.warn("[live2d] model.destroy", e);
      }
      this.model = null;
    }
    if (this.app) {
      let gl = null;
      try {
        gl = this.app.renderer && this.app.renderer.gl;
      } catch (_) {}
      try {
        this.app.destroy({ removeView: true }, { children: true, texture: true, textureSource: true });
      } catch (e) {
        console.warn("[live2d] app.destroy", e);
      }
      try {
        const ext = gl && gl.getExtension("WEBGL_lose_context");
        if (ext) ext.loseContext();
      } catch (_) {}
      this.app = null;
    }
    this.canvas.remove();
    this._revokeBlobs();
    if (this.meter) this.meter.dispose();
    this.meter = null;
  }

  debugState() {
    const read = (id) => this.paramValue(id);
    const params = (this.cfg && this.cfg.params) || {};
    return {
      kind: this.kind,
      loaded: !!this.model,
      emotion: this.emotion,
      appliedEmotion: this.appliedEmotion || null,
      activity: this.activity,
      textures: this.textureVariant,
      mouthOpen: this.mouthOpen,
      mouthParam: read(params.mouth_open),
      fades: Object.fromEntries([...this.fades].map(([id, f]) => [id, { target: f.target, w: +f.w.toFixed(3) }])),
      lastMotion: this.lastMotion || null,
      motionLog: this.motionLog.slice(),
      elapsed: +this.elapsed.toFixed(2),
      fps: this.elapsed > 0 ? +((this.frames || 0) / this.elapsed).toFixed(1) : 0,
      pendingExit: this.pendingExit,
    };
  }

  /** Current value of a Live2D parameter (for the smoke test / debugging). */
  paramValue(id) {
    return this.model && this.frameValues && id in this.idx ? this.frameValues[this.idx[id]] : null;
  }
}
