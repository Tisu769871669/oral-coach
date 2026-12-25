// oral-coach v4 · the live call (singleton). Lives outside the page so “返回（通话在后台保持）”
// keeps audio + events running while the user looks at other pages.
//
//   hub  GET /api/engine/connection → engine URL + client token  (engine_ctl.ensureEngine)
//   eng  GET /avatar/api/config, SSE /avatar/api/events (Bearer, fetch stream)
//   eng  POST /avatar/api/session/start → session_id
//   eng  POST /avatar/{coach|duplex}/webrtc/offer (FastRTC) — mic up, her voice down
//   eng  POST /avatar/api/session/finish {shutdown} → review_ready (SSE) → hub has the review
//
// v3 lessons kept: remote WebRTC audio is *played* by an <audio> element and only *analysed*
// by WebAudio (Chrome renders remote audio into WebAudio only when it is also attached to a
// media element); subtitles/emotions are anchored to the first audible output of each reply.

import { engine as engineApi, hub } from "../api/index.js";
import { ensureEngine, remainingMin } from "../engine_ctl.js";
import { store, scenarioByKey } from "../store.js";
import { lipsync } from "../stage/avatar.js";
import { RtcSession } from "./rtc.js";
import { play, setLipSync } from "../audio.js";

setLipSync(lipsync);

class ReplyScheduler {
  constructor() { this.reply = null; }
  begin(id) { this.reply = { id, items: [], anchor: null, started: performance.now() }; }
  add(id, t, fn) {
    if (!this.reply || this.reply.id !== id) this.begin(id);
    this.reply.items.push({ t: t || 0, fn });
    this.reply.items.sort((a, b) => a.t - b.t);
  }
  anchorNow() { if (this.reply && this.reply.anchor === null) this.reply.anchor = performance.now(); }
  clear() { if (this.reply) this.reply.items.forEach((it) => { try { it.fn(); } catch (_) {} }); this.reply = null; }
  drop() { this.reply = null; }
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
      const it = r.items.shift();
      try { it.fn(); } catch (e) { console.error(e); }
    }
  }
}

const words = (t) => (String(t || "").match(/[A-Za-z'’-]+/g) || []).length;
let seq = 0;
const nextId = (p) => `${p}${++seq}`;

export class CallSession {
  constructor() {
    this.subs = new Set();
    this.reset();
  }
  reset() {
    this.phase = "idle"; // idle | connecting | live | ending | ended | error
    this.conv = "listening"; // listening | user_speaking | thinking | speaking | interrupted | duplex
    this.mode = "coach";
    this.character = null;
    this.scenario = null;
    this.sessionId = null;
    this.startedAt = 0;
    this.messages = [];
    this.targets = [];
    this.notes = 0;
    this.userWords = 0;
    this.error = null;
    this.textMode = false;
    this.muted = false;
    this.idleWarning = null;
    this.maxWarning = null;
    this.rt = null;
    this.caps = {};
    this.lastShutdown = null;
    this.her = { replyId: null };
    this.turnIndex = -1;
    this.openerAsked = false;
  }
  subscribe(fn) { this.subs.add(fn); return () => this.subs.delete(fn); }
  emit(kind, data) { this.subs.forEach((fn) => { try { fn(kind, data, this); } catch (e) { console.error(e); } }); }
  get active() { return this.phase === "connecting" || this.phase === "live"; }
  get duplex() { return this.mode === "duplex"; }
  get elapsedS() { return this.startedAt ? Math.round((Date.now() - this.startedAt) / 1000) : 0; }

  setConv(s) {
    if (this.conv === s) return;
    this.conv = s;
    this.emit("conv", s);
  }

  // ---------------------------------------------------------------- start
  async start({ mode, character, scenario, level, speed, autoTranslate = false }) {
    if (this.active) return;
    this.stopMedia();
    this.reset();
    Object.assign(this, { mode, character, scenario, phase: "connecting", startedAt: Date.now() });
    this.conv = mode === "duplex" ? "duplex" : "listening";
    this.emit("phase", "connecting");
    lipsync.ensureContext();
    try {
      const eng = await ensureEngine();
      this.engine = eng;
      const cfg = await eng.config().catch(() => ({}));
      this.caps = cfg.capabilities || {};
      this.limits = cfg.limits || {};
      this.openEvents();
      // Targets from the error book (fallback: the engine asks the hub itself).
      let targets = [];
      try { targets = (await hub.srsTargets(3)).map((t) => ({ item_id: t.item_id, expression: t.expression, prompt_zh: t.prompt_zh })); } catch (_) {}
      const sc = scenarioByKey(scenario);
      const started = await eng.sessionStart({
        character, scenario: sc.custom ? "custom" : scenario, level, speed, mode,
        custom_prompt: sc.custom ? sc.prompt : null, auto_translate: !!autoTranslate,
        targets: targets.length ? targets : undefined,
      });
      this.sessionId = started.session_id;
      this.targets = (started.targets || targets).map((t) => ({ expression: t.expression, used: false }));
      this.emit("targets");
      await this.connectRtc();
      this.phase = "live";
      this.emit("phase", "live");
      if (mode === "coach") this.opener();
    } catch (e) {
      console.warn("[call] start failed", e);
      this.fail(e);
    }
  }

  fail(e) {
    const code = e.code || "error";
    this.error = { code, message: e.message || String(e) };
    // Mic / WebRTC problems keep the session usable through the text channel (Coach).
    if ((code === "mic_denied" || code === "mic_unsupported" || code === "rtc_offer" || code === "rtc_busy") && this.sessionId) {
      this.phase = "live";
    } else {
      this.phase = "error";
    }
    this.emit("error", this.error);
    this.emit("phase", this.phase);
  }

  async connectRtc() {
    const eng = this.engine;
    const rtcConfig = await eng.rtcConfig().catch(() => ({}));
    const remote = this.remoteAudio();
    const session = new RtcSession({
      offerUrl: eng.offerUrl(this.mode),
      rtcConfig,
      headers: () => eng.authHeaders(),
      onTrack: (stream) => {
        remote.srcObject = stream;
        remote.play().catch(() => {});
        lipsync.attachStream(stream);
      },
      onMessage: (m) => this.onRtcMessage(m),
      onState: (s) => {
        this.emit("rtc", s);
        if (["failed", "disconnected", "closed"].includes(s) && this.rtc === session && !session.closed && this.phase === "live") {
          this.error = { code: "rtc_lost", message: s === "failed" ? "WebRTC 连接失败：可能被网络拦截，可改用文字聊" : "通话已断开" };
          this.emit("error", this.error);
        }
      },
    });
    this.rtc = session;
    await session.start();
    this.micMeter = this.makeMicMeter(session.localStream);
    this.error = null;
    this.emit("error", null);
  }

  remoteAudio() {
    let a = document.getElementById("remote-audio");
    if (!a) {
      a = document.createElement("audio");
      a.id = "remote-audio";
      a.autoplay = true;
      a.setAttribute("playsinline", "");
      document.body.appendChild(a);
    }
    return a;
  }

  makeMicMeter(stream) {
    const ctx = lipsync.ensureContext();
    if (!ctx || !stream) return null;
    const src = ctx.createMediaStreamSource(stream);
    const an = ctx.createAnalyser();
    an.fftSize = 512;
    src.connect(an);
    const buf = new Float32Array(an.fftSize);
    let v = 0;
    return {
      level: () => {
        an.getFloatTimeDomainData(buf);
        let acc = 0;
        for (let i = 0; i < buf.length; i++) acc += buf[i] * buf[i];
        const target = Math.min(1, Math.max(0, (Math.sqrt(acc / buf.length) - 0.01) * 8));
        v += (target - v) * 0.35;
        return this.muted ? 0 : v;
      },
      dispose: () => { try { src.disconnect(); } catch (_) {} },
    };
  }

  openEvents() {
    if (this.events) this.events.close();
    this.events = this.engine.events({
      onMessage: (ev) => this.onEvent(ev),
      onState: (s) => this.emit("sse", s),
    });
  }

  // ---------------------------------------------------------------- engine events
  onRtcMessage(msg) {
    if (!msg || typeof msg !== "object") return;
    if (msg.type === "log") {
      if (msg.data === "started_talking") this.userStarted();
      else if (msg.data === "pause_detected") this.setConv("thinking");
      else if (msg.data === "response_starting") this.setConv("speaking");
    } else if (msg.type === "error") this.emit("toast", { msg: String(msg.data), kind: "bad" });
    else if (msg.type === "warning") this.emit("toast", { msg: String(msg.data) });
  }

  userStarted() {
    if (this.duplex) return;
    const wasSpeaking = this.conv === "speaking";
    if (wasSpeaking) this.cutCurrentReply();
    this.setConv(wasSpeaking ? "interrupted" : "user_speaking");
    if (!this.messages.some((m) => m.partial)) { this.messages.push({ id: nextId("p"), role: "user", text: "", partial: true }); this.emit("messages"); }
  }

  cutCurrentReply() {
    const m = this.messages.findLast((x) => x.role === "ai" && x.replyId === this.her.replyId);
    if (m && !m.cut) { m.cut = true; m.live = false; this.scheduler.drop(); this.emit("messages"); }
  }

  scheduler = new ReplyScheduler();

  /** Her previous replies are finished: show them fully (no karaoke highlight / live ring). */
  settleReplies({ keepScheduled = false } = {}) {
    let changed = false;
    for (const m of this.messages) if (m.role === "ai" && m.live && !m.thinking) {
      const scheduled = this.scheduler.reply && this.scheduler.reply.id === m.replyId && this.scheduler.reply.items.length;
      if (scheduled && keepScheduled) continue; // her audio is still playing: the scheduler settles it
      if (scheduled) this.scheduler.clear(); // flush pending sentences first
      m.live = false; changed = true;
    }
    if (changed) this.emit("messages");
  }

  onEvent(ev) {
    switch (ev.type) {
      case "session_started": if (ev.session_id) this.sessionId = ev.session_id; break;
      case "state": {
        const s = ev.state;
        if (this.duplex) { if (s === "duplex_live") this.setConv("duplex"); break; }
        if (s === "listening" || s === "idle") { this.settleReplies({ keepScheduled: true }); if (this.conv !== "interrupted") this.setConv("listening"); }
        else if (s === "transcribing" || s === "thinking") this.setConv("thinking");
        else if (s === "speaking") this.setConv("speaking");
        else if (s === "interrupted") { this.cutCurrentReply(); this.setConv("interrupted"); }
        break;
      }
      case "user_partial": {
        let m = this.messages.find((x) => x.partial);
        if (!m) { m = { id: nextId("p"), role: "user", partial: true, text: "" }; this.messages.push(m); }
        m.text = ev.text || "";
        this.emit("messages");
        break;
      }
      case "user_text": {
        // A typed line is shown right away (sendText); the engine's echo confirms it.
        const m = this.messages.find((x) => x.partial) || this.messages.find((x) => x.typed && x.turnIndex == null && x.text === String(ev.text || "").trim())
          || { id: nextId("u"), role: "user" };
        Object.assign(m, { text: ev.text || "", partial: false, turnIndex: ev.turn_index ?? ++this.turnIndex });
        if (ev.turn_index != null) this.turnIndex = ev.turn_index;
        if (!this.messages.includes(m)) this.messages.push(m);
        this.userWords += words(ev.text);
        if (this.conv === "user_speaking") this.setConv("thinking");
        this.emit("messages");
        break;
      }
      case "silent_note": {
        const m = this.messages.find((x) => x.role === "user" && x.turnIndex === ev.turn_index) || this.messages.findLast((x) => x.role === "user" && !x.partial);
        if (m) { m.logged = ev.count; this.emit("messages"); }
        this.notes = this.messages.reduce((a, x) => a + (x.logged || 0), 0);
        break;
      }
      case "reply_start": {
        this.settleReplies();
        this.her.replyId = ev.reply_id;
        this.scheduler.begin(ev.reply_id);
        this.messages = this.messages.filter((x) => !(x.partial && !x.text));
        this.messages.push({ id: nextId("a"), role: "ai", replyId: ev.reply_id, sentences: [], thinking: true });
        if (this.conv !== "speaking") this.setConv("thinking");
        this.emit("messages");
        break;
      }
      case "assistant_sentence": {
        const add = () => {
          let m = this.messages.findLast((x) => x.role === "ai" && x.replyId === ev.reply_id);
          if (!m) { m = { id: nextId("a"), role: "ai", replyId: ev.reply_id, sentences: [] }; this.messages.push(m); }
          if (m.cut) return;
          m.thinking = false;
          m.live = true;
          m.sentences.push({ idx: ev.sentence_index ?? m.sentences.length, text: ev.text, zh: ev.zh || null, at: performance.now() });
          if (ev.target) m.target = ev.target;
          this.emit("messages");
          this.emit("sentence", { msg: m, text: ev.text });
        };
        {
          const m0 = this.messages.findLast((x) => x.role === "ai" && x.replyId === ev.reply_id);
          if (m0) m0.endT = Math.max(m0.endT || 0, (ev.t_audio || 0) + words(ev.text) * 0.36 + 0.4);
        }
        if (this.duplex) add(); else this.scheduler.add(ev.reply_id, ev.t_audio, add);
        break;
      }
      case "translation": {
        const m = this.messages.findLast((x) => x.role === "ai" && x.replyId === ev.reply_id);
        const s = m && m.sentences.find((x) => x.idx === ev.sentence_index);
        if (s) { s.zh = ev.zh; this.emit("messages"); }
        break;
      }
      case "emotion":
        this.scheduler.add(ev.reply_id, ev.t_audio, () => this.emit("emotion", ev.emotion));
        break;
      case "reply_end": {
        const m = this.messages.findLast((x) => x.role === "ai" && x.replyId === ev.reply_id);
        if (ev.interrupted) { this.cutCurrentReply(); this.setConv("interrupted"); setTimeout(() => { if (this.conv === "interrupted") this.setConv("listening"); }, 2200); }
        // Settle when her audio should be over: last sentence start + its spoken length.
        else this.scheduler.add(ev.reply_id, (m && m.endT) || 0, () => { if (m) { m.live = false; this.emit("messages"); } });
        if (m && !m.sentences.length && !ev.interrupted) { this.messages = this.messages.filter((x) => x !== m); this.emit("messages"); }
        break;
      }
      case "duplex_text": {
        const now = performance.now();
        let m = this.messages.at(-1);
        const role = ev.role === "user" ? "user" : "ai";
        if (!m || m.role !== role || now - (m.at || 0) > 2500) {
          m = role === "ai" ? { id: nextId("d"), role, sentences: [{ idx: 0, text: "" }], live: true } : { id: nextId("du"), role, text: "", overlap: !!ev.overlap };
          this.messages.forEach((x) => { x.live = false; });
          this.messages.push(m);
        }
        m.at = now;
        if (role === "ai") m.sentences[0].text = (m.sentences[0].text + ev.text).replace(/\s+/g, " ").trimStart();
        else m.text = (m.text + ev.text).replace(/\s+/g, " ").trimStart();
        this.emit("messages");
        break;
      }
      case "duplex_perf": {
        const p = ev.perf || ev;
        const rtf = p.rtf ?? (p.mean_ms && p.budget_ms ? p.mean_ms / p.budget_ms : null);
        this.rt = { rtf, latency: p.latency_ms ?? null, mean: p.mean_ms, budget: p.budget_ms, over: p.over_budget_ratio, status: rtf == null ? "warming" : rtf < 0.9 ? "ok" : rtf <= 1.0 ? "warn" : "bad" };
        this.emit("rt", this.rt);
        break;
      }
      case "target_used": {
        const t = this.targets.find((x) => x.expression === ev.expression);
        if (t) { t.used = true; this.emit("targets"); }
        break;
      }
      case "idle_warning": this.idleWarning = { shutdown_in_s: ev.shutdown_in_s ?? 120, at: Date.now(), message: ev.message }; this.emit("banner"); break;
      case "idle_cleared": this.idleWarning = null; this.emit("banner"); break;
      case "max_duration_warning": this.maxWarning = { shutdown_in_s: ev.shutdown_in_s ?? 120, at: Date.now(), message: ev.message }; this.emit("banner"); break;
      case "shutdown":
        this.lastShutdown = ev.reason || "user";
        this.emit("shutdown", ev);
        if (this.active) this.endLocal("shutdown");
        break;
      case "review_ready": this.emit("review_ready", ev); document.dispatchEvent(new CustomEvent("oc:review-ready", { detail: ev })); break;
      case "error":
        this.emit("toast", { msg: ev.message || "引擎出错了", kind: "bad", code: ev.code });
        if (ev.code === "mic") this.fail({ code: "mic_denied", message: ev.message });
        break;
      default: break;
    }
  }

  /** Called every animation frame by the page (or the background loop). */
  tick() {
    const v = lipsync.ctx ? this.herMeter().update(1 / 60).volume : 0;
    this.scheduler.tick(v);
    return v;
  }
  herMeter() { if (!this._her || this._her.disposed) this._her = lipsync.createMeter(); return this._her; }
  micLevel() { return this.micMeter ? this.micMeter.level() : 0; }

  // ---------------------------------------------------------------- actions
  async opener() {
    if (this.openerAsked) return;
    this.openerAsked = true;
    try {
      const r = await this.engine.coachOpener();
      if (r && r.audio) this.playReply(r.audio);
    } catch (_) { /* she just waits for the user */ }
  }

  playReply(src) {
    play(src, { mouth: true }).then(() => {});
    // Anchor subtitles when the clip actually starts (volume threshold also anchors).
    setTimeout(() => this.scheduler.anchorNow(), 120);
  }

  async sendText(text) {
    if (!text.trim()) return;
    if (this.duplex) { this.emit("toast", { msg: "文字通道只在 Coach 模式可用" }); return; }
    this.messages.push({ id: nextId("t"), role: "user", text: text.trim(), typed: true });
    this.emit("messages");
    try {
      this.setConv("thinking");
      const r = await this.engine.coachText(text.trim());
      if (r && r.audio) this.playReply(r.audio);
    } catch (e) { this.emit("toast", { msg: `发送失败：${e.message}`, kind: "bad" }); this.setConv("listening"); }
  }

  setMuted(m) {
    this.muted = !!m;
    if (this.rtc) this.rtc.setMuted(this.muted);
    this.emit("muted", this.muted);
  }

  /** Local barge-in: duck her voice right away; speaking is what really interrupts (VAD). */
  interrupt() {
    if (this.conv !== "speaking") return false;
    const a = document.getElementById("remote-audio");
    if (a) { a.muted = true; setTimeout(() => { a.muted = false; }, 1800); }
    this.cutCurrentReply();
    this.setConv("interrupted");
    setTimeout(() => { if (this.conv === "interrupted") this.setConv("listening"); }, 2200);
    return true;
  }

  async keepalive() {
    const r = await this.engine.keepalive();
    this.idleWarning = null;
    this.emit("banner");
    return r;
  }

  async retryRtc() {
    try { this.stopRtc(); await this.connectRtc(); this.textMode = false; this.emit("phase", this.phase); }
    catch (e) { this.fail(e); }
  }
  useText() {
    this.textMode = true; this.error = null; this.emit("error", null); this.emit("phase", this.phase);
    // WebRTC failed before her opener: she opens over the text channel instead.
    if (this.mode === "coach" && this.sessionId && !this.messages.some((m) => m.role === "ai")) this.opener();
  }

  /** Hang up. shutdown=true → “结束并关闭引擎”. Resolves {sessionId, reviewStatus}. */
  async finish({ shutdown = false } = {}) {
    const sid = this.sessionId;
    this.phase = "ending";
    this.emit("phase", "ending");
    let status = "generating";
    try {
      if (sid) status = (await this.engine.sessionFinish(sid, shutdown)).review_status || "generating";
      else if (shutdown) await this.engine.shutdown();
    } catch (e) {
      if (e.code !== "session_not_active") this.emit("toast", { msg: `结束请求失败：${e.message}`, kind: "bad" });
    }
    this.endLocal("user");
    return { sessionId: sid, reviewStatus: status };
  }

  endLocal(reason) {
    this.stopMedia({ keepEvents: true });
    this.phase = "ended";
    this.endedReason = reason;
    this.emit("phase", "ended");
    // Keep the engine SSE a little longer so review_ready can still arrive.
    clearTimeout(this._evTimer);
    this._evTimer = setTimeout(() => { if (!this.active && this.events) { this.events.close(); this.events = null; } }, 180000);
  }

  stopRtc() {
    if (this.rtc) this.rtc.stop();
    this.rtc = null;
    if (this.micMeter) this.micMeter.dispose();
    this.micMeter = null;
    const a = document.getElementById("remote-audio");
    if (a) a.srcObject = null;
    lipsync.attachStream(null);
  }

  stopMedia({ keepEvents = false } = {}) {
    this.stopRtc();
    if (!keepEvents && this.events) { this.events.close(); this.events = null; }
    this.scheduler.drop();
  }

  /** Client-side fallback for the 1:58 warning (the engine sends max_duration_warning too). */
  checkDeadline() {
    const min = remainingMin();
    if (min != null && min <= 2 && !this.maxWarning && this.active) {
      this.maxWarning = { shutdown_in_s: Math.max(0, min * 60), at: Date.now(), local: true };
      this.emit("banner");
    }
  }
}

export const call = new CallSession();
export { engineApi };
