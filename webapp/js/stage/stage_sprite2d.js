// 2D chibi sprite stage (小枫 / 阿青 / 小鸢): Canvas 2D, no WebGL, no libraries.
//
// The pack (see oral_coach/sprite2d.py) is a set of same-sized, pixel-aligned frames that only
// differ inside face_box. Each frame we draw: body (base, or base_without_parts when there are
// floating parts) -> the current face frame clipped to face_box (expression / blink / mouth)
// -> optional base-blink overlay clipped to eye_box -> optional base-mouth overlay clipped to an
// ellipse in mouth_box -> swaying parts. Idle: breathing (scale + bob), blink half→closed→half.
// Speech: audio energy -> closed / half / a / i / o with a minimum hold time (no flicker).

import { fetchAsBlobUrls, loadImage } from "./assets.js";

function rand(a, b) {
  return a + Math.random() * (b - a);
}
function damp(current, target, rate, dt) {
  return current + (target - current) * (1 - Math.exp(-rate * dt));
}

const BLINK_SEQ = [
  ["half", 0.05],
  ["closed", 0.08],
  ["half", 0.05],
];
const MOUTH_MIN_HOLD = 0.075; // seconds a mouth shape stays before it may change

export class Sprite2DStage {
  constructor(host, { meter = null } = {}) {
    this.kind = "sprite2d";
    this.host = host;
    this.meter = meter;
    this.disposed = false;
    this.info = null;
    this.m = null; // public manifest (URLs)
    this.img = null; // decoded images, same shape as the manifest
    this.blobUrls = [];
    this.abort = new AbortController();
    this.motion = { energy: 1, blink_rate: 1 };
    this.defaultEmotion = "neutral";
    this.emotion = "neutral";
    this.expression = ""; // pack expression name, "" = base face
    this.emotionUntil = 0;
    this.activity = "idle";
    this.t = 0;
    this.nextBlink = 1.2;
    this.blinkT = -1;
    this.blink = "open";
    this.mouth = "closed";
    this.mouthSince = 0;
    this.vol = 0;
    this.prevFace = null;
    this.faceFade = 1;
    this.frame = {};
    this.frames = 0;
    this.blinkLog = []; // o / h / c transitions, for the smoke test

    const canvas = document.createElement("canvas");
    canvas.className = "avatar-canvas";
    canvas.dataset.renderer = "sprite2d";
    host.appendChild(canvas);
    this.canvas = canvas;
    this.ctx = canvas.getContext("2d");
    this._resize = this._resize.bind(this);
    if (window.ResizeObserver) {
      this._ro = new ResizeObserver(this._resize);
      this._ro.observe(host);
    }
    window.addEventListener("resize", this._resize);
    this._resize();
  }

  setTheme() {}

  setPersonality({ motion, default_emotion } = {}) {
    this.motion = { energy: 1, blink_rate: 1, ...(motion || {}) };
    this.defaultEmotion = default_emotion || "neutral";
  }

  setActivity(activity) {
    this.activity = activity || "idle";
  }

  /** Download + decode every frame (with progress), then start drawing. */
  async load(info, { onProgress } = {}) {
    this.info = info;
    const m = info.manifest;
    if (!m || !m.base) throw new Error("素材包 manifest 不可用");
    this.m = m;
    // Collect every URL once, keeping where each one goes.
    const jobs = [];
    const want = (url, put) => url && jobs.push({ url, put });
    const img = { blink: {}, mouth: {}, expressions: {}, parts: [] };
    want(m.base, (v) => (img.base = v));
    for (const [k, u] of Object.entries(m.blink || {})) want(u, (v) => (img.blink[k] = v));
    for (const [k, u] of Object.entries(m.mouth || {})) want(u, (v) => (img.mouth[k] = v));
    for (const [name, e] of Object.entries(m.expressions || {})) {
      const slot = (img.expressions[name] = { blink: {}, mouth: {} });
      want(e.image, (v) => (slot.image = v));
      for (const [k, u] of Object.entries(e.blink || {})) want(u, (v) => (slot.blink[k] = v));
      for (const [k, u] of Object.entries(e.mouth || {})) want(u, (v) => (slot.mouth[k] = v));
    }
    if (m.parts) {
      want(m.parts.base_without_parts, (v) => (img.partsBase = v));
      m.parts.items.forEach((p, i) => want(p.file, (v) => (img.parts[i] = { ...p, img: v })));
    }
    const blobs = await fetchAsBlobUrls(jobs.map((j) => j.url), onProgress, this.abort.signal);
    this.blobUrls = blobs;
    if (this.disposed) return this._revoke(), null;
    const decoded = await Promise.all(blobs.map(loadImage));
    if (this.disposed) return this._revoke(), null;
    jobs.forEach((j, i) => j.put(decoded[i]));
    img.parts = img.parts.filter(Boolean).sort((a, b) => (a.z_index || 0) - (b.z_index || 0));
    // Frames only differ from base inside the face/eye/mouth boxes: keep just that crop of
    // every face frame (≈0.3 MB instead of ≈5.8 MB decoded per 900×1600 frame — matters on phones).
    this.crop = this._cropRect();
    const crop = (image) => this._crop(image);
    img.baseFace = crop(img.base);
    for (const k of Object.keys(img.blink)) img.blink[k] = crop(img.blink[k]);
    for (const k of Object.keys(img.mouth)) img.mouth[k] = crop(img.mouth[k]);
    for (const e of Object.values(img.expressions)) {
      e.image = crop(e.image);
      for (const k of Object.keys(e.blink)) e.blink[k] = crop(e.blink[k]);
      for (const k of Object.keys(e.mouth)) e.mouth[k] = crop(e.mouth[k]);
    }
    const keep = new Set([img.base, img.partsBase, ...img.parts.map((p) => p.img)]);
    decoded.forEach((d, i) => {
      if (!keep.has(d)) {
        d.src = "";
        URL.revokeObjectURL(blobs[i]);
      }
    });
    this.img = img;
    this.bbox = this._contentBox(img.base);
    this._resize();
    this._raf = requestAnimationFrame((now) => this._loop(now));
    return {
      version: `sprite2d manifest v${m.version}`,
      name: m.display_name || m.id,
      frames: jobs.length,
      bytes: m.total_bytes || 0,
      parts: img.parts.length,
    };
  }

  /** Union of face_box / eye_box / mouth_box: the only area where frames differ. */
  _cropRect() {
    const boxes = [this.m.face_box, this.m.eye_box, this.m.mouth_box].filter(Boolean);
    const x0 = Math.min(...boxes.map((b) => b.x));
    const y0 = Math.min(...boxes.map((b) => b.y));
    const x1 = Math.max(...boxes.map((b) => b.x + b.width));
    const y1 = Math.max(...boxes.map((b) => b.y + b.height));
    return { x: x0, y: y0, width: x1 - x0, height: y1 - y0 };
  }

  _crop(image) {
    const r = this.crop;
    const c = document.createElement("canvas");
    c.width = r.width;
    c.height = r.height;
    c.getContext("2d").drawImage(image, r.x, r.y, r.width, r.height, 0, 0, r.width, r.height);
    return c;
  }

  /** Bounding box of the non-transparent pixels of `image` (downsampled scan). */
  _contentBox(image) {
    const W = this.m.canvas.width;
    const H = this.m.canvas.height;
    try {
      const s = Math.min(1, 256 / Math.max(W, H));
      const w = Math.max(1, Math.round(W * s));
      const h = Math.max(1, Math.round(H * s));
      const c = document.createElement("canvas");
      c.width = w;
      c.height = h;
      const g = c.getContext("2d", { willReadFrequently: true });
      g.drawImage(image, 0, 0, w, h);
      const data = g.getImageData(0, 0, w, h).data;
      let x0 = w;
      let y0 = h;
      let x1 = -1;
      let y1 = -1;
      for (let y = 0; y < h; y++) {
        for (let x = 0; x < w; x++) {
          if (data[(y * w + x) * 4 + 3] > 12) {
            if (x < x0) x0 = x;
            if (x > x1) x1 = x;
            if (y < y0) y0 = y;
            if (y > y1) y1 = y;
          }
        }
      }
      if (x1 < 0) throw new Error("empty");
      return { x: x0 / s, y: y0 / s, w: (x1 - x0 + 1) / s, h: (y1 - y0 + 1) / s };
    } catch (_) {
      return { x: 0, y: 0, w: W, h: H };
    }
  }

  _resize() {
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const w = Math.max(1, this.host.clientWidth);
    const h = Math.max(1, this.host.clientHeight);
    this.cssW = w;
    this.cssH = h;
    this.dpr = dpr;
    this.canvas.width = Math.round(w * dpr);
    this.canvas.height = Math.round(h * dpr);
    this._layout();
  }

  /** Full body centred, feet above the subtitle area (portrait leaves more room below). */
  _layout() {
    if (!this.m || !this.bbox) return;
    const W = this.cssW;
    const H = this.cssH;
    const lay = (this.info && this.info.layout) || {};
    const portrait = H > W * 1.05;
    const padTop = lay.pad_top ?? 64;
    const padBottom = portrait
      ? lay.portrait_pad_bottom ?? Math.min(190, Math.max(110, H * 0.2))
      : lay.pad_bottom ?? Math.max(48, H * 0.12);
    const availH = Math.max(60, H - padTop - padBottom);
    const availW = W * (portrait ? 0.94 : 0.8);
    const b = this.bbox;
    const scale = Math.min(availW / b.w, availH / b.h) * (lay.scale ?? 1);
    const cx = W * (lay.x ?? 0.5);
    this.view = {
      scale,
      // canvas point (px, py) -> CSS px: ox + px * scale, oy + py * scale
      ox: cx - (b.x + b.w / 2) * scale,
      oy: H - padBottom - (b.y + b.h) * scale,
    };
  }

  // ------------------------------------------------------------ emotions

  setEmotion(emotion, holdSeconds) {
    const map = (this.info && this.info.emotions) || {};
    const expr = map[emotion] ?? "";
    this.emotion = emotion in map ? emotion : "neutral";
    this._setExpression(expr && this.img && this.img.expressions[expr] ? expr : "");
    const hold = holdSeconds ?? (this.info && this.info.hold) ?? 6;
    this.emotionUntil = this.t + hold;
  }

  _setExpression(expr) {
    if (expr === this.expression) return;
    this.prevFace = this.frame.face || null;
    this.faceFade = 0;
    this.expression = expr;
  }

  greet() {
    this.setEmotion("happy", 2.5);
  }

  react(kind) {
    this.setEmotion(kind, 4);
  }

  // --------------------------------------------------------------- frame

  _loop(now) {
    if (this.disposed) return;
    const dt = this._last ? Math.min(0.1, Math.max(0.001, (now - this._last) / 1000)) : 1 / 60;
    this._last = now;
    this.t += dt;
    this.frames++;
    this._update(dt);
    this._draw();
    this._raf = requestAnimationFrame((n) => this._loop(n));
  }

  _update(dt) {
    const t = this.t;
    const mtr = this.meter ? this.meter.update(dt) : { volume: 0 };
    this.vol = mtr.volume || 0;

    // Mouth shape from voice energy + rough vowel colour, with a minimum hold time.
    let target = "closed";
    if (this.vol > 0.07) {
      if (this.vol < 0.26) target = "half";
      else {
        const round = (mtr.oh || 0) + (mtr.ou || 0);
        const spread = (mtr.ih || 0) + (mtr.ee || 0);
        const open = mtr.aa || 0;
        target = round > Math.max(open * 0.55, spread) ? "o" : spread > open * 0.5 ? "i" : "a";
      }
    }
    if (target !== this.mouth && t - this.mouthSince >= MOUTH_MIN_HOLD) {
      this.mouth = target;
      this.mouthSince = t;
    }

    // Expression hold -> back to the resting mood (not while she is still talking).
    if (this.emotion !== this.defaultEmotion && t > this.emotionUntil && this.vol < 0.05) {
      const map = (this.info && this.info.emotions) || {};
      this.emotion = this.defaultEmotion;
      const expr = map[this.defaultEmotion] ?? "";
      this._setExpression(expr && this.img.expressions[expr] ? expr : "");
    }

    // Blink: half -> closed -> half, every 2–6 s (occasional double blink).
    const rate = this.motion.blink_rate || 1;
    if (this.blinkT < 0 && t >= this.nextBlink) {
      this.blinkT = 0;
      this.blinkTwice = Math.random() < 0.15;
    }
    // Step through the sequence one state per frame at most, so even at a low frame rate
    // every blink really shows half -> closed -> half.
    if (this.blinkT >= 0) {
      if (this.blinkStep === undefined || this.blinkT === 0) {
        this.blinkStep = 0;
        this.blinkStepT = 0;
      } else {
        this.blinkStepT += dt;
        if (this.blinkStepT >= BLINK_SEQ[this.blinkStep][1]) {
          this.blinkStep += 1;
          this.blinkStepT = 0;
        }
      }
      this.blinkT += dt;
      if (this.blinkStep < BLINK_SEQ.length) {
        this.blink = BLINK_SEQ[this.blinkStep][0];
      } else {
        this.blink = "open";
        this.blinkT = -1;
        this.blinkStep = undefined;
        this.nextBlink = this.blinkTwice ? t + 0.12 : t + rand(2.2, 5.8) / rate;
        this.blinkTwice = false;
      }
    } else {
      this.blink = "open";
    }
    if (this.blink !== this._lastBlink) {
      this.blinkLog.push(this.blink[0]);
      if (this.blinkLog.length > 24) this.blinkLog.shift();
      this._lastBlink = this.blink;
    }
    this.faceFade = Math.min(1, this.faceFade + dt / 0.16);
  }

  /** Pick the images for this frame (pure, so the smoke test can read them back). */
  _compose() {
    const img = this.img;
    const m = this.m;
    const caps = (m.expression_capabilities || {})[this.expression] || {};
    const speaking = this.mouth !== "closed";
    let face = null; // full-canvas frame drawn inside face_box
    let eyeOverlay = null; // base blink frame clipped to eye_box
    let mouthOverlay = null; // base mouth frame clipped to the mouth ellipse
    let blink = this.blink;
    const names = { face: "base", eye: null, mouth: null };

    if (this.expression) {
      const e = img.expressions[this.expression];
      face = e.image;
      names.face = `expr:${this.expression}`;
      if (blink !== "open") {
        if (caps.has_blink && e.blink[blink]) {
          face = e.blink[blink];
          names.face = `expr:${this.expression}:blink_${blink}`;
        } else if (caps.allow_base_blink === false) {
          blink = "open"; // e.g. happy closed-eye smile: no blinking on top
        } else if (img.blink[blink]) {
          eyeOverlay = img.blink[blink];
          names.eye = `blink_${blink}`;
        }
      }
      if (speaking) {
        if (caps.has_mouth && e.mouth[this.mouth]) {
          face = e.mouth[this.mouth];
          names.face = `expr:${this.expression}:mouth_${this.mouth}`;
        } else if (caps.fallback_mouth_to_base !== false && img.mouth[this.mouth]) {
          if ((this.info.speak_mode || "overlay") === "overlay" && m.mouth_box) {
            mouthOverlay = img.mouth[this.mouth];
            names.mouth = `mouth_${this.mouth}`;
          } else {
            face = img.mouth[this.mouth]; // base face while talking
            names.face = `mouth_${this.mouth}`;
            eyeOverlay = blink !== "open" && img.blink[blink] ? img.blink[blink] : null;
            names.eye = eyeOverlay ? `blink_${blink}` : null;
          }
        }
      }
    } else {
      if (blink !== "open" && img.blink[blink]) {
        face = img.blink[blink];
        names.face = `blink_${blink}`;
        if (speaking && img.mouth[this.mouth]) {
          if (m.mouth_box) {
            mouthOverlay = img.mouth[this.mouth];
            names.mouth = `mouth_${this.mouth}`;
          } else {
            face = img.mouth[this.mouth];
            names.face = `mouth_${this.mouth}`;
          }
        }
      } else if (speaking && img.mouth[this.mouth]) {
        face = img.mouth[this.mouth];
        names.face = `mouth_${this.mouth}`;
      }
    }
    return { face, eyeOverlay, mouthOverlay, blink, names };
  }

  _draw() {
    const ctx = this.ctx;
    const m = this.m;
    const img = this.img;
    if (!ctx || !m || !img || !this.view) return;
    const W = this.cssW;
    const H = this.cssH;
    const t = this.t;
    const e = this.motion.energy || 1;
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.clearRect(0, 0, this.canvas.width, this.canvas.height);

    const comp = this._compose();
    this.frame = { face: comp.face };
    this.frameNames = { ...comp.names, blink: comp.blink };

    // Breathing: a slow scale around the feet + a tiny bob; talking adds a little bounce.
    const breath = Math.sin(t * ((2 * Math.PI) / 3.4));
    const v = this.view;
    const ax = m.anchor.x * m.canvas.width;
    const ay = m.anchor.y * m.canvas.height;
    const bob = Math.sin(t * ((2 * Math.PI) / 3.4) + 0.6) * 1.6 * e;
    const talk = this.vol * 0.006 * Math.sin(t * 17);
    const sx = v.scale * (1 - breath * 0.004 * e);
    const sy = v.scale * (1 + breath * 0.011 * e + talk);
    const sway = Math.sin(t * 0.9) * 0.006 * e;
    ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
    ctx.translate(v.ox + ax * v.scale, v.oy + ay * v.scale + bob);
    ctx.rotate(sway);
    ctx.scale(sx, sy);
    ctx.translate(-ax, -ay);
    ctx.imageSmoothingEnabled = true;
    ctx.imageSmoothingQuality = "high";

    const useParts = !!(img.partsBase && img.parts.length);
    const drawParts = (front) => {
      if (!useParts) return;
      for (const p of img.parts) {
        if (((p.z_index || 0) >= 0) !== front) continue;
        const phase = (t / (p.period_s || 3.2)) * Math.PI * 2;
        const ang = (((p.sway_deg || 4) * Math.PI) / 180) * Math.sin(phase);
        const dy = (p.bob_px || 5) * Math.cos(phase * 0.85);
        const [px, py] = p.pivot;
        ctx.save();
        ctx.translate(px, py + dy);
        ctx.rotate(ang);
        ctx.translate(-px, -py);
        ctx.drawImage(p.img, 0, 0);
        ctx.restore();
      }
    };
    const clipped = (image, box, ellipse = false, alpha = 1) => {
      if (!image || !box) return;
      ctx.save();
      ctx.globalAlpha = alpha;
      ctx.beginPath();
      if (ellipse) ctx.ellipse(box.x + box.width / 2, box.y + box.height / 2, box.width * 0.48, box.height * 0.48, 0, 0, Math.PI * 2);
      else ctx.rect(box.x, box.y, box.width, box.height);
      ctx.clip();
      ctx.drawImage(image, this.crop.x, this.crop.y); // face-region crop, see load()
      ctx.restore();
    };

    drawParts(false);
    ctx.drawImage(useParts ? img.partsBase : img.base, 0, 0);
    const fb = m.face_box;
    if (this.faceFade < 1 && this.prevFace) clipped(this.prevFace, fb, false, 1);
    if (comp.face) clipped(comp.face, fb, false, this.faceFade < 1 && this.prevFace ? this.faceFade : 1);
    else if (this.faceFade < 1 && this.prevFace) clipped(img.baseFace, fb, false, this.faceFade);
    if (comp.eyeOverlay) clipped(comp.eyeOverlay, m.eye_box || fb);
    if (comp.mouthOverlay) clipped(comp.mouthOverlay, m.mouth_box, true);
    drawParts(true);
  }

  // ------------------------------------------------------------- cleanup

  _revoke() {
    for (const url of this.blobUrls) URL.revokeObjectURL(url);
    this.blobUrls = [];
  }

  dispose() {
    if (this.disposed) return;
    this.disposed = true;
    try {
      this.abort.abort();
    } catch (_) {}
    if (this._raf) cancelAnimationFrame(this._raf);
    if (this._ro) this._ro.disconnect();
    window.removeEventListener("resize", this._resize);
    this._revoke();
    this.img = null;
    this.canvas.width = 0; // free the backing store right away (iOS keeps it otherwise)
    this.canvas.height = 0;
    this.canvas.remove();
    if (this.meter) this.meter.dispose();
    this.meter = null;
  }

  /** What was drawn last frame, e.g. {face: "expr:happy", eye: null, mouth: "mouth_a", blink: "open"}. */
  debugState() {
    const names = this.frameNames || {};
    return {
      kind: this.kind,
      loaded: !!this.img,
      emotion: this.emotion,
      appliedEmotion: this.emotion,
      expression: this.expression,
      activity: this.activity,
      blink: names.blink || "open",
      mouth: this.mouth,
      layers: { face: names.face || "base", eye: names.eye || null, mouth: names.mouth || null },
      fade: +this.faceFade.toFixed(2), // 1 = expression cross-fade finished
      blinkLog: this.blinkLog.join(""),
      view: this.view ? { ...this.view, dpr: this.dpr } : null,
      fps: this.t > 0 ? +(this.frames / this.t).toFixed(1) : 0,
    };
  }
}
