// oral-coach v4 · playback. Everything we play is M4A (AAC), which iOS Safari handles:
//   * hub audio (recordings, native-speaker clips): plain URL, the hub supports Range;
//   * engine audio (help-me-say, slow replay): inline data: URL or a Bearer fetch → blob: URL.
// One shared <audio> element, optionally routed through LipSync so the avatar's mouth moves.

let el = null;
let current = null;
let lipsync = null;

export function setLipSync(ls) { lipsync = ls; }

function audioEl() {
  if (!el) {
    el = document.createElement("audio");
    el.preload = "auto";
    el.setAttribute("playsinline", "");
    el.id = "clip-audio";
    document.body.appendChild(el);
  }
  return el;
}

/** Stop whatever is playing. */
export function stopAudio() {
  if (current) { const c = current; current = null; c.finish(false); }
}

/**
 * Play `src` (URL / data: / blob:). opts: {rate, onTick(p), onEnd(ok), mouth: bool}.
 * Resolves when playback ends; returns a stop() via the `stop` property on the promise.
 */
export function play(src, { rate = 1, onTick, onEnd, mouth = false } = {}) {
  stopAudio();
  const a = audioEl();
  if (mouth && lipsync) { lipsync.ensureContext(); lipsync.attachElement(a); }
  let raf = 0;
  let done = false;
  const me = {
    finish(ok) {
      if (done) return;
      done = true;
      cancelAnimationFrame(raf);
      a.onended = a.onerror = null;
      try { a.pause(); } catch (_) {}
      if (current === me) current = null;
      onEnd && onEnd(ok);
      me.resolve && me.resolve(ok);
    },
  };
  current = me;
  const p = new Promise((resolve) => { me.resolve = resolve; });
  a.src = src;
  a.playbackRate = rate;
  a.preservesPitch = true;
  a.onended = () => me.finish(true);
  a.onerror = () => me.finish(false);
  const tick = () => {
    if (done) return;
    const d = a.duration;
    if (d && isFinite(d)) onTick && onTick(Math.min(1, a.currentTime / d));
    raf = requestAnimationFrame(tick);
  };
  a.play().then(() => { raf = requestAnimationFrame(tick); }).catch(() => me.finish(false));
  p.stop = () => me.finish(false);
  return p;
}

/** Duration (s) of a media URL without playing it. */
export function probeDuration(src) {
  return new Promise((resolve) => {
    const a = new Audio();
    a.preload = "metadata";
    a.onloadedmetadata = () => resolve(isFinite(a.duration) ? a.duration : 0);
    a.onerror = () => resolve(0);
    a.src = src;
  });
}

// ------------------------------------------------------------------ recording (shadowing / SRS)
export function pickRecorderType() {
  if (!("MediaRecorder" in self)) return "";
  for (const t of ["audio/mp4;codecs=mp4a.40.2", "audio/mp4", "audio/webm;codecs=opus", "audio/ogg;codecs=opus", "audio/webm"]) {
    if (MediaRecorder.isTypeSupported(t)) return t;
  }
  return "";
}

/** Start recording the mic → {stop(): Promise<Blob>, cancel(), stream}. Throws on denial. */
export async function record() {
  if (!navigator.mediaDevices?.getUserMedia) throw Object.assign(new Error("当前浏览器不支持录音（需 HTTPS）"), { code: "mic_unsupported" });
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
  } catch (e) {
    throw Object.assign(new Error("麦克风被拒绝了"), { code: "mic_denied", cause: e });
  }
  const type = pickRecorderType();
  const rec = new MediaRecorder(stream, type ? { mimeType: type } : undefined);
  const chunks = [];
  rec.ondataavailable = (ev) => ev.data && ev.data.size && chunks.push(ev.data);
  rec.start(250);
  const started = performance.now();
  const end = () => stream.getTracks().forEach((t) => t.stop());
  return {
    stream,
    started,
    stop: () => new Promise((resolve) => {
      rec.onstop = () => { end(); resolve(new Blob(chunks, { type: rec.mimeType || type || "audio/webm" })); };
      try { rec.stop(); } catch (_) { end(); resolve(new Blob(chunks, { type: type || "audio/webm" })); }
    }),
    cancel: () => { try { rec.stop(); } catch (_) {} end(); },
  };
}

/**
 * Demo only: a "recording" that is somebody's stored clip. Same shape as record(); it plays the
 * clip aloud, and `ended` resolves when it is over so the page can press stop by itself.
 */
export async function replay(url) {
  const blob = await fetch(url).then((r) => { if (!r.ok) throw new Error("录音取不到"); return r.blob(); });
  const ended = play(url);
  return { ended, stop: async () => { stopAudio(); return blob; }, cancel: () => stopAudio() };
}
