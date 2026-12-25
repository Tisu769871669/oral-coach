#!/usr/bin/env node
// Dev-only fake oral-hub + fake Colab engine for local preview and the Playwright smoke tests.
// Zero dependencies (node ≥ 18). Data comes from dev/fake_data.json (hand-written sample data,
// js/data.js) reshaped into the real wire formats: docs/hub-api.md (hub) and
// docs/protocol.md §5–§7 (engine). Two origins on purpose, like production:
//
//   hub     http://127.0.0.1:8790   static webapp/ + /api/*  (cookie session, CSRF checks, CSP)
//   engine  http://127.0.0.1:8792   /avatar/api/*            (Bearer client_token, CORS = hub only)
//
//   node webapp/dev/fake_hub.mjs [--hub-port 8790] [--engine-port 8792] [--fast]
//   webapp/dev/dev.sh start|stop|status       (PID file in webapp/dev/.run/)
//
// Dev password: "oral". Test hooks (fake only): POST /__dev/reset, /__dev/engine, and on the
// engine POST /__dev/emit {events:[…]} to push SSE events. No WebRTC: the offer answers 503,
// so the app exercises its designed fallback (文字备用通道) and SSE-driven states.
//
// --engine-only (integration test against the REAL oral-hub, webapp/integration/): no fake hub;
// the engine plays the Colab side of docs/protocol.md §4 against the hub at --hub-port. The hub's mock
// runner POSTs /__dev/boot {engine_id, session_token, client_token, hub_url} (what the real engine
// reads from oral_engine.env); the engine then reports stage → register → ready, sends heartbeats,
// pushes ingest/turn per turn and ingest/blob + ingest/session at hang-up (Bearer session_token),
// and stage stopping → stopped on shutdown. POST /__dev/kill = the VM disappears.

import http from "node:http";
import { readFileSync, existsSync, statSync, writeFileSync, mkdirSync, unlinkSync } from "node:fs";
import { join, resolve, dirname, extname, normalize } from "node:path";
import { fileURLToPath } from "node:url";
import { createHash, randomBytes } from "node:crypto";

const HERE = dirname(fileURLToPath(import.meta.url));
const WEBAPP = resolve(HERE, "..");
const REPO = resolve(WEBAPP, "..");
const arg = (k, d) => { const i = process.argv.indexOf(k); return i > 0 ? process.argv[i + 1] : d; };
const HUB_PORT = Number(arg("--hub-port", process.env.OC_HUB_PORT || 8790));
const ENGINE_PORT = Number(arg("--engine-port", process.env.OC_ENGINE_PORT || 8792));
const HOST = "127.0.0.1";
const HUB_ORIGIN = `http://${HOST}:${HUB_PORT}`;
const ENGINE_ORIGIN = `http://${HOST}:${ENGINE_PORT}`;
const AVATAR_DIR = process.env.OC_AVATAR_DIR || join(HERE, "avatars");
const AVATAR_PACK = process.env.OC_AVATAR_PACK || ""; // one sprite pack used for every 2D partner (tests)
const packDir = (id) => AVATAR_PACK || join(AVATAR_DIR, id);
const LIVE2D_DIR = process.env.OC_LIVE2D_DIR || ""; // folder with model.model3.json (+ _mobile_2048/)
const CUBISM_CORE = process.env.OC_CUBISM_CORE || ""; // path to live2dcubismcore.min.js
const PASSWORD = process.env.OC_DEV_PASSWORD || "oral";
const SETUP_CODE = process.env.OC_DEV_SETUP_CODE || "dev-setup-code";
const MIN_PW = 12;
const FAST = process.argv.includes("--fast");
const ENGINE_ONLY = process.argv.includes("--engine-only");
// --demo (node demo/start.mjs): no login, and one read-aloud session whose audio and scores are
// recorded (demo/data/clips.json, made by tools/build_demo.py). Everything else stays fake.
const DEMO_DIR = process.argv.includes("--demo") ? join(REPO, "demo") : "";
const CLIPS = DEMO_DIR ? JSON.parse(readFileSync(join(DEMO_DIR, "data/clips.json"), "utf8")).clips : [];
const DEMO_ID = "0DEM0SPEECH0CEAN7620000001";
const D = JSON.parse(readFileSync(join(HERE, "fake_data.json"), "utf8"));

// ------------------------------------------------------------------ helpers
const CROCK = "0123456789ABCDEFGHJKMNPQRSTVWXYZ";
function ulid(t = Date.now()) {
  let s = ""; let x = t;
  for (let i = 0; i < 10; i++) { s = CROCK[x % 32] + s; x = Math.floor(x / 32); }
  const b = randomBytes(16); for (let i = 0; i < 16; i++) s += CROCK[b[i] % 32];
  return s;
}
const iso = (d) => new Date(d).toISOString().replace(/\.\d{3}Z$/, "Z");
const NOW = () => Date.now();
const dayMs = 864e5;
const localDate = (t) => { const d = new Date(t + 8 * 3600e3); return d.toISOString().slice(0, 10); }; // Asia/Shanghai
const sha = (s) => createHash("sha256").update(s).digest("hex");

function send(res, status, body, headers = {}) {
  const isBuf = Buffer.isBuffer(body);
  const data = isBuf ? body : typeof body === "string" ? body : JSON.stringify(body);
  res.writeHead(status, {
    "Content-Type": isBuf ? "application/octet-stream" : typeof body === "string" ? "text/plain; charset=utf-8" : "application/json; charset=utf-8",
    "Cache-Control": "no-store",
    ...headers,
  });
  res.end(data);
}
const err = (res, status, code, message, extra = {}, headers = {}) => send(res, status, { error: { code, message, ...extra } }, headers);
function readBody(req, limit = 4e6) {
  return new Promise((ok, bad) => {
    const chunks = []; let n = 0;
    req.on("data", (c) => { n += c.length; if (n > limit) { bad(new Error("too_large")); req.destroy(); } else chunks.push(c); });
    req.on("end", () => ok(Buffer.concat(chunks)));
    req.on("error", bad);
  });
}
async function readJson(req) { const b = await readBody(req); try { return b.length ? JSON.parse(b.toString("utf8")) : {}; } catch (_) { return null; } }
/** Minimal multipart parser: {fields: {name: string}, files: {name: {type, size}}}. */
function parseMultipart(buf, ctype) {
  const m = /boundary=(?:"([^"]+)"|([^;]+))/.exec(ctype || "");
  if (!m) return null;
  const boundary = Buffer.from(`--${m[1] || m[2]}`);
  const out = { fields: {}, files: {} };
  let pos = buf.indexOf(boundary);
  while (pos >= 0) {
    const next = buf.indexOf(boundary, pos + boundary.length);
    if (next < 0) break;
    const part = buf.slice(pos + boundary.length + 2, next - 2);
    const sep = part.indexOf("\r\n\r\n");
    const head = part.slice(0, sep).toString("utf8");
    const body = part.slice(sep + 4);
    const name = /name="([^"]+)"/.exec(head)?.[1];
    const filename = /filename="([^"]*)"/.exec(head)?.[1];
    const type = /Content-Type:\s*([^\r\n]+)/i.exec(head)?.[1] || "";
    if (name) { if (filename !== undefined) out.files[name] = { type, size: body.length, filename }; else out.fields[name] = body.toString("utf8"); }
    pos = next;
  }
  return out;
}

/** A short "speech-like" WAV (mono 16 kHz) so playback, waveforms and lip sync have audio. */
function speechWav(seconds = 2, seed = 1) {
  const sr = 16000, n = Math.round(sr * seconds);
  const buf = Buffer.alloc(44 + n * 2);
  buf.write("RIFF", 0); buf.writeUInt32LE(36 + n * 2, 4); buf.write("WAVE", 8); buf.write("fmt ", 12);
  buf.writeUInt32LE(16, 16); buf.writeUInt16LE(1, 20); buf.writeUInt16LE(1, 22); buf.writeUInt32LE(sr, 24);
  buf.writeUInt32LE(sr * 2, 28); buf.writeUInt16LE(2, 32); buf.writeUInt16LE(16, 34); buf.write("data", 36); buf.writeUInt32LE(n * 2, 40);
  let s = seed * 9973 + 7;
  const rnd = () => ((s = (s * 16807) % 2147483647) / 2147483647);
  const syll = []; let t = 0.08;
  while (t < seconds - 0.1) { const d = 0.12 + rnd() * 0.16; syll.push([t, d, 150 + rnd() * 70]); t += d + 0.03 + rnd() * (rnd() < 0.15 ? 0.3 : 0.06); }
  for (let i = 0; i < n; i++) {
    const tt = i / sr; let v = 0;
    for (const [a, d, f] of syll) {
      if (tt < a || tt > a + d) continue;
      const env = Math.sin(((tt - a) / d) * Math.PI) ** 1.5;
      v += env * (0.5 * Math.sin(2 * Math.PI * f * tt) + 0.25 * Math.sin(2 * Math.PI * f * 2 * tt) + 0.12 * Math.sin(2 * Math.PI * f * 3.1 * tt));
    }
    buf.writeInt16LE(Math.max(-32767, Math.min(32767, Math.round(v * 9000))), 44 + i * 2);
  }
  return buf;
}
const wavDataUrl = (sec, seed) => `data:audio/wav;base64,${speechWav(sec, seed).toString("base64")}`;

// ------------------------------------------------------------------ catalog
const THEMES = {
  maple: { primary: "#C4633F", secondary: "#F0B89A", text: "#3B2418", stage_gradient: ["#FFF6EF", "#F7DCC8", "#E9A98A"] },
  sage: { primary: "#3F8F74", secondary: "#7FD3BC", text: "#0F3D33", stage_gradient: ["#F5F5F5", "#D9D9D9", "#0F3D33"] },
  iris: { primary: "#8A63D2", secondary: "#F28DC0", text: "#2B2260", stage_gradient: ["#6FA0F8", "#A88BEF", "#F6B3D3"] },
  tide: { primary: "#2F7FB8", secondary: "#8CC0E0", text: "#1B2C7A", stage_gradient: ["#CFE0FF", "#6F8CFF", "#1B2C7A"] },
};
const SCENARIO_ICON = Object.fromEntries(D.SCENARIOS.map((s) => [s.key, s.icon]));
function avatarVersion(id) {
  if (id === "tide") return LIVE2D_DIR && existsSync(LIVE2D_DIR) ? sha(LIVE2D_DIR).slice(0, 12) : null;
  const f = join(packDir(id), "manifest.json");
  return existsSync(f) ? sha(readFileSync(f)).slice(0, 12) : null;
}
function catalog() {
  return {
    characters: D.CHARACTERS.map((c) => {
      const v = avatarVersion(c.id);
      return {
        id: c.id, display_name: c.name, name_en: c.nameEn, nickname: c.nameEn, tagline_zh: c.tagline, traits: c.traits, emoji: "",
        theme: THEMES[c.id], renderer: c.renderer, renderer_config: {},
        avatar: { available: !!v, version: v, manifest_url: `/api/avatars/${c.id}/manifest.json`,
          ...(v && c.id !== "tide" ? { thumb_url: `/api/avatars/${c.id}/${v}/${JSON.parse(readFileSync(join(packDir(c.id), "manifest.json"), "utf8")).base}` } : {}) },
      };
    }),
    scenarios: D.SCENARIOS.map((s) => ({ key: s.key, title: s.title, en: s.en, sub: s.sub, icon: s.icon, timed: !!s.timed, is_new: !!s.isNew })),
    levels: D.LEVELS.map((l) => ({ key: l.key, hint: l.hint })),
    modes: [{ key: "coach", title: "Coach 分段" }, { key: "duplex", title: "Duplex 全双工" }],
    vendor: { cubism_core_url: CUBISM_CORE ? `/api/vendor/${sha(CUBISM_CORE).slice(0, 10)}/live2dcubismcore.min.js` : null },
    limits: { engine_hard_limit_s: 7200, engine_idle_timeout_s: 900, recording_local_days: 90 },
  };
}

// ------------------------------------------------------------------ learning data (mutable state)
let S; // whole fake state; reset() rebuilds it
function minutesAgo(m) { return NOW() - m * 60000; }
function buildReview(src, id, startedAt, { pron = false } = {}) {
  const ielts = src.band != null;
  const base = D.REVIEW;
  const R = {
    schema: "oral-coach.review.v1", session_id: id, engine_id: "01JF8Z6Q3W8K2M5N7P9R1T3V5X",
    character: src.character, scenario: src.scenario, level: src.level, mode: src.mode,
    started_at: iso(startedAt), ended_at: iso(startedAt + (base.durationMin || 14) * 60000),
    duration_s: (base.durationMin || 14) * 60, words: base.words, turns: base.turns,
    scores: { overall: base.overall, pron: pron ? base.scores[0].value : null, fluency: pron ? base.scores[1].value : null, grammar: base.scores[2].value, vocab: base.scores[3].value, cefr: base.cefr },
    scores_estimated: { grammar: true, vocab: true, cefr: true },
    pron_validated: pron, fluency_validated: pron,
    ielts: ielts ? { band: src.band, fc: src.bands[0].value, lr: src.bands[1].value, gra: src.bands[2].value, p: src.bands[3].value } : null,
    fluency: { wpm: base.fluency.wpm, articulation_wpm: 131, pauses_gt1s: base.fluency.pauses, avg_pause_s: base.fluency.avgPause, longest_run: base.fluency.longestRun, fillers: base.fluency.fillers, repetitions: 3, self_corrections: 2 },
    summary_zh: base.summary,
    sentences: base.sentences.map((s, i) => ({
      id: s.id, turn_index: s.turn, original: s.original, natural: s.natural,
      prompt_zh: (D.SRS_ERRORS.find((e) => e.yourSaid && s.original.startsWith(e.yourSaid.slice(0, 12))) || {}).prompt || null,
      categories: s.category, explanation_zh: s.explain,
      words: pron ? s.words.map(([w, score], k) => ({ w, start: k * 0.32, end: k * 0.32 + 0.28, score, phonemes: s.phonemes[w.toLowerCase()] ? [{ ipa: s.phonemes[w.toLowerCase()].ipa.replace(/\//g, ""), heard: s.phonemes[w.toLowerCase()].heard.replace(/\//g, ""), score: Math.min(score, 40) }] : [] })) : [],
      pron_tips: pron ? Object.fromEntries(Object.entries(s.phonemes).map(([w, p]) => [w, p.tip])) : {},
      user_audio: `${id.slice(0, 20)}U${String(i).padStart(5, "0")}`, native_audio: `${id.slice(0, 20)}N${String(i).padStart(5, "0")}`,
    })),
    targets: D.TODAY.targetExpressions.map((t, i) => ({ item_id: S.items[i] ? S.items[i].id : null, expression: t.text, used: !!t.used, turn_index: t.used ? 6 : null })),
    tips_zh: base.tips || ["说过去的事先想时间：this morning / yesterday → 过去式。", "“很喜欢”说 really like，别说 very like。", "think / this 的齿间音每天对镜子练 2 分钟。"],
    transcript: D.CALL_SCRIPT.map((m, k) => ({ role: m.role === "ai" ? "ai" : "user", text: m.text, zh: m.zh || null, t: k * 6.2, turn_index: m.role === "ai" ? undefined : k })),
    legacy_markdown: "# 口语复盘（假数据）",
  };
  return R;
}

/** The demo's review: only numbers from clips.json; no summary, grammar or vocabulary scores. */
function demoReview() {
  const mean = (f) => Math.round(CLIPS.reduce((a, c) => a + f(c), 0) / CLIPS.length);
  return {
    schema: "oral-coach.review.v1", kind: "read_aloud", session_id: DEMO_ID, character: "maple", scenario: "free_talk", mode: "coach", level: "",
    started_at: iso(NOW()), duration_s: Math.round(CLIPS.reduce((a, c) => a + c.audio_s, 0)), words: CLIPS.reduce((a, c) => a + c.result.words.length, 0), turns: CLIPS.length,
    scores: { overall: mean((c) => c.result.overall), pron: mean((c) => c.result.accuracy), fluency: mean((c) => c.result.fluency) },
    pron_validated: true, fluency_validated: true, fluency: null, targets: [], tips_zh: [], transcript: [],
    summary_zh: "第 3 句：have 的 v 读成了 d，机器和专家听到的一样。第 5 句：thing 的 th 读成了 s，机器也听到了，但只扣到 66 分，偏松；never 读错了，机器没发现。第 6 句：put 和 back 专家都只给 3 分（满分 10），机器给了 90 多分，完全漏掉。",
    sentences: CLIPS.map((c, i) => ({
      id: c.id, turn_index: i, original: c.text, natural: c.text, categories: [], words: c.result.words, result: c.result, expert: c.expert,
      speaker: { id: c.speaker, label: `${c.age} 岁` }, user_audio: c.audio, native_audio: c.reference_audio, wave: c.wave, item_id: null,
    })),
  };
}

function reset(opts = {}) {
  const now = NOW();
  const empty = !!opts.empty;
  S = {
    opts, empty,
    sessions: new Map(), // id → {id, status, review, created}
    items: [], reviews: new Map(), vocabWords: new Set(), shadows: new Map(),
    settings: { character: opts.char || "maple", scenario: "free_talk", mode: "coach", level: "B1", speed: 1.0, view: "bubbles", auto_translate: true, zh_triggers_help: true, guide_targets: true, daily_goal_min: 20, reminder_time: null, theme: "system", reduce_motion: false, ready_notify: true, custom_scenario_id: null },
    custom: [],
    deletedRecordings: false,
    loginFails: 0, lockUntil: 0,
    // First-run “待设置” state (docs/hub-api.md §1): POST /__dev/reset {setup: true}. Code: SETUP_CODE.
    setup: !!opts.setup, password: opts.setup ? null : PASSWORD, passwordEnv: !!opts.password_env, setupFails: 0,
    tokens: new Set(),
    engine: null,
    pron: opts.pron !== false,
  };
  if (!empty) {
    // SRS cards (errors + vocab)
    const mk = (x, k) => {
      const isErr = x.type === "error";
      return {
        id: ulid(now - (k + 1) * 3600e3), item_type: isErr ? "error" : "vocab",
        prompt_zh: isErr ? x.prompt : null, original: isErr ? x.yourSaid : null, natural: isErr ? x.answer : null,
        expression: null, categories: isErr ? [x.category] : [], explanation_zh: isErr ? x.explain : null,
        native_audio_url: null,
        word: isErr ? null : x.word, ipa: isErr ? null : x.ipa, pos: isErr ? null : x.pos, zh: isErr ? null : x.zh, example_en: isErr ? null : x.ex, example_zh: null,
        source: { session_id: null, scenario: "free_talk", date_local: localDate(now - k * dayMs) },
        state: x.state || "new", due_at: iso(now - 600e3), reps: x.reps || 0, lapses: 0, interval_days: 1, last_reviewed_at: null,
        preview: { again: 60, hard: 86400, good: 259200, easy: 604800 },
      };
    };
    S.items = [...D.SRS_ERRORS.map(mk), ...D.SRS_VOCAB.map((x, k) => mk(x, k + 5))];
    D.SRS_VOCAB.forEach((v) => S.vocabWords.add(v.word.toLowerCase()));
    // sessions (newest first in the design data)
    D.SESSIONS.forEach((s, i) => {
      const ago = [12, 21 * 60 + 27, 31 * 60, 2 * 1440 + 30, 3 * 1440, 5 * 1440][i] ?? (i + 1) * 1440;
      const id = ulid(now - ago * 60000);
      const ieltsSrc = s.id === D.REVIEW_IELTS.id || s.band != null;
      const src = ieltsSrc ? { ...D.REVIEW_IELTS, band: s.band ?? D.REVIEW_IELTS.band } : { ...D.REVIEW, character: s.char, mode: s.mode, scenario: D.SCENARIOS.find((x) => x.title === s.scenario)?.key || "free_talk" };
      const review = buildReview(src, id, now - ago * 60000, { pron: S.pron });
      review.duration_s = (s.min || 10) * 60;
      review.scores.overall = s.score ?? review.scores.overall;
      S.sessions.set(id, { id, status: i === 4 ? "partial" : "finalized", review, error_count: s.errors ?? review.sentences.length, legacyId: s.id });
    });
    const first = [...S.sessions.values()][0];
    if (first) first.review.sentences.forEach((s, k) => { s.item_id = S.items[k] ? S.items[k].id : null; if (S.items[k]) { S.items[k].native_audio_url = `/api/sessions/${first.id}/audio/${s.native_audio}`; S.items[k].source.session_id = first.id; } });
  }
  if (DEMO_DIR) S.sessions.set(DEMO_ID, { id: DEMO_ID, status: "finalized", review: demoReview(), error_count: 0 });
  S.engine = engineState(opts.engine || "off", opts);
}

// ------------------------------------------------------------------ engine lifecycle (hub view)
const STAGES = ["queue", "gpu", "deps", "weights", "warmup", "ready"];
const STAGE_S = FAST ? [1, 1, 1, 2, 2] : [3, 6, 8, 10, 8];
function engineState(state, o = {}) {
  const e = {
    engine_id: state === "off" ? null : ulid(), mode: state === "off" ? null : "auto", state, stage: null, progress: 0, message: "",
    eta_s: null, gpu: null, engine_url: null, started_at: null, deadline: null, expires_at: null,
    idle_s: null, idle_shutdown_in_s: null, hard_remaining_s: null, conversation_state: null, active_session: null,
    capabilities: null, error: null, busy: null, last_heartbeat_at: null,
    client_token: null, timer: null, stageIdx: 0, stageStart: NOW(), pinned: !!o.pinned,
  };
  if (state === "starting" || state === "warming") {
    e.stageIdx = o.stage != null ? Math.max(0, STAGES.indexOf(o.stage)) : state === "warming" ? 4 : 0;
    e.progress = o.progress ?? 0;
    e.started_at = iso(NOW());
  }
  if (state === "ready" || state === "reconnecting") readyUp(e, o);
  if (state === "busy") e.busy = { holder: "other-job", eta: iso(NOW() + 18 * 60000) };
  if (state === "off" && o.code === "vm_lost") e.error = { code: o.code, message: o.message };
  if (state === "error") e.error = { code: o.code || "start_failed", message: o.message || "Colab 申请 L4 超时（排队 25 分钟没拿到卡）", reasons: o.reasons || [] };
  return e;
}
function readyUp(e, o = {}) {
  e.state = o.state === "reconnecting" ? "reconnecting" : "ready";
  e.stageIdx = 5; e.progress = 1; e.gpu = "NVIDIA L4";
  e.started_at = e.started_at || iso(NOW() - (o.elapsed_min ?? 18) * 60000);
  const started = Date.parse(e.started_at);
  e.deadline = iso(started + 7200e3); e.expires_at = iso(started + 7200e3 + 3600e3);
  e.engine_url = ENGINE_ORIGIN; e.client_token = e.client_token || randomBytes(32).toString("base64url");
  S && S.tokens.add(e.client_token);
  e.capabilities = { coach: true, duplex: true, assess: true, help: true, translate: true, tts: true };
  e.idle_s = 0;
}
function snapshot() {
  const e = S.engine;
  const idx = e.stageIdx;
  const stage = e.state === "off" ? null : e.state === "busy" || e.state === "error" ? (e.state === "busy" ? "queue" : "error") : e.state === "stopping" ? "stopping" : STAGES[idx];
  const remainingStages = STAGE_S.slice(idx).reduce((a, b) => a + b, 0) * (FAST ? 1 : 30);
  const hard = e.deadline ? Math.max(0, Math.round((Date.parse(e.deadline) - NOW()) / 1000)) : null;
  return {
    engine_id: e.engine_id, mode: e.mode, state: e.state, stage,
    progress: Math.round((e.progress || 0) * 100) / 100,
    message: e.message || (stage === "weights" ? `下载 Qwen3-14B 权重 ${(8.4 * e.progress).toFixed(1)} / 8.4 GB` : stage === "warmup" ? "大模型载入显存" : ""),
    eta_s: e.state === "starting" || e.state === "warming" ? Math.round(remainingStages * (1 - (e.progress || 0) * 0.2)) : null,
    stages: STAGES.slice(0, 5).map((st, i) => ({ stage: st, status: i < idx || e.state === "ready" ? "done" : i === idx ? "active" : "pending", ...(i === idx ? { progress: e.progress } : {}) })),
    gpu: e.gpu, engine_url: e.engine_url, started_at: e.started_at, deadline: e.deadline, expires_at: e.expires_at,
    idle_s: e.idle_s, idle_shutdown_in_s: e.idle_s != null ? 900 - e.idle_s : null, hard_remaining_s: hard,
    conversation_state: e.conversation_state, active_session: e.active_session, last_heartbeat_at: e.state === "ready" ? iso(NOW() - 5000) : null,
    capabilities: e.capabilities, error: e.error, busy: e.busy,
    can_start: ["off", "error", "busy"].includes(e.state), can_stop: !["off", "stopping"].includes(e.state),
    server_time: iso(NOW()),
  };
}
const hubStreams = new Set();
let hubSeq = 0;
function hubPush(obj) {
  const frame = `id: ${++hubSeq}\nevent: message\ndata: ${JSON.stringify(obj)}\n\n`;
  for (const r of hubStreams) r.write(frame);
}
const pushStatus = () => hubPush({ type: "status", ...snapshot() });
function tickEngine() {
  const e = S.engine;
  if (e.pinned) return;
  if (e.state === "starting" || e.state === "warming") {
    const dur = STAGE_S[e.stageIdx] * 1000;
    e.progress = Math.min(1, (NOW() - e.stageStart) / dur);
    if (e.progress >= 1) {
      e.stageIdx++; e.stageStart = NOW(); e.progress = 0;
      if (e.stageIdx === 4) e.state = "warming";
      if (e.stageIdx >= 5) {
        readyUp(e);
        pushStatus();
        hubPush({ type: "notice", level: "info", code: "ready", message: "对话引擎已就绪" });
        return;
      }
    }
    pushStatus();
  } else if (e.state === "stopping" && NOW() - e.stageStart > (FAST ? 1500 : 4000)) {
    for (const t of [e.client_token]) S.tokens.delete(t);
    S.engine = engineState("off");
    pushStatus();
    hubPush({ type: "notice", level: "info", code: "stopped", message: "对话引擎已关闭" });
  }
}
setInterval(() => { if (S && !ENGINE_ONLY) tickEngine(); }, 500); // --engine-only: the real hub runs the lifecycle

// ------------------------------------------------------------------ hub HTTP
const sessions = new Map(); // cookie → expires
const COOKIE = "oral_session_dev";
function cookieOf(req) {
  const c = (req.headers.cookie || "").split(/;\s*/).find((x) => x.startsWith(`${COOKIE}=`));
  return c ? c.slice(COOKIE.length + 1) : null;
}
function loggedIn(req) {
  const exp = sessions.get(cookieOf(req));
  return !!exp && exp > NOW();
}
function newSession(remember) {
  const sid = randomBytes(24).toString("base64url");
  const ttl = remember ? 30 * dayMs : 12 * 3600e3;
  sessions.set(sid, NOW() + ttl);
  return `${COOKIE}=${sid}; HttpOnly; SameSite=Lax; Path=/${remember ? `; Max-Age=${ttl / 1000}` : ""}`;
}
function newPasswordError(a, b) {
  if (typeof a !== "string" || typeof b !== "string") return "请输入两遍新口令";
  if (a !== b) return "两次输入的口令不一致";
  if (a.length < MIN_PW) return `口令至少 ${MIN_PW} 个字符`;
  return null;
}
function csrfOk(req) {
  return req.headers.origin === HUB_ORIGIN && req.headers["x-requested-with"] === "oral-hub" && (!req.headers["sec-fetch-site"] || req.headers["sec-fetch-site"] === "same-origin");
}
const CSP = `default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; media-src 'self' blob: data:; connect-src 'self' ${ENGINE_ORIGIN} https://*.gradio.live wss://*.gradio.live; worker-src 'self' blob:; font-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'`;
const SEC = { "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY" };
const MIME = { ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8", ".json": "application/json", ".webmanifest": "application/manifest+json", ".svg": "image/svg+xml", ".png": "image/png", ".webp": "image/webp", ".woff2": "font/woff2", ".txt": "text/plain; charset=utf-8", ".moc3": "application/octet-stream", ".wav": "audio/wav", ".m4a": "audio/mp4" };
const NO_SHIP = /^\/(dev|tests|tools|screenshots|node_modules|test-results|playwright-report)(\/|$)|^\/(package(-lock)?\.json|playwright\.config\.mjs)$/;

function serveFile(res, file, { cache = "no-cache", extra = {} } = {}) {
  if (!existsSync(file) || !statSync(file).isFile()) return false;
  const ext = extname(file);
  const h = { "Content-Type": MIME[ext] || "application/octet-stream", "Cache-Control": cache, ...SEC, ...extra };
  if (ext === ".html") h["Content-Security-Policy"] = CSP;
  res.writeHead(200, h);
  res.end(readFileSync(file));
  return true;
}

function sessionListItem(s) {
  const R = s.review;
  return {
    id: s.id, character: R.character, scenario: R.scenario, custom_title: null, mode: R.mode, level: R.level,
    started_at: R.started_at, date_local: localDate(Date.parse(R.started_at)), duration_s: R.duration_s, words: R.words, turns: R.turns,
    status: s.status, error_count: s.error_count, overall: R.ielts ? null : R.scores.overall, ielts_band: R.ielts ? R.ielts.band : null,
    pron_validated: R.pron_validated, has_review: s.status === "finalized",
  };
}
const sortedSessions = () => [...S.sessions.values()].sort((a, b) => Date.parse(b.review.started_at) - Date.parse(a.review.started_at));
const dueItems = (type) => S.items.filter((x) => !x.deleted && Date.parse(x.due_at) <= NOW() + 3600e3 && (type === "all" || !type || x.item_type === type));
const settingsResp = () => ({ settings: S.settings, updated_at: iso(NOW()) });

function weekDays() {
  const goal = S.settings.daily_goal_min;
  const mins = S.empty ? [0, 0, 0, 0, 0, 0, 0] : D.TODAY.week.map((v) => Math.round(v * goal));
  if (!S.empty) mins[6] = D.TODAY.doneMin;
  return mins.map((m, i) => ({ date: localDate(NOW() - (6 - i) * dayMs), practice_s: m * 60, met: m >= goal }));
}
function homePayload() {
  const sess = sortedSessions();
  const errs = dueItems("error"), vocab = dueItems("vocab");
  const preview = errs[0];
  return {
    today: { date: localDate(NOW()), goal_min: S.settings.daily_goal_min, practice_s: S.empty ? 0 : D.TODAY.doneMin * 60, sessions: S.empty ? 0 : 1, reviews: 0, goal_met: false },
    streak: S.empty ? { current: 0, longest: 0 } : { current: D.TODAY.streak, longest: D.TODAY.bestStreak },
    week: weekDays(),
    srs: { due_error: errs.length, due_vocab: vocab.length, preview: preview ? { id: preview.id, item_type: "error", original: preview.original, natural: preview.natural, prompt_zh: preview.prompt_zh } : null },
    targets: S.empty ? [] : D.TODAY.targetExpressions.map((t, i) => ({ item_id: S.items[i]?.id, expression: t.text, natural: t.text, prompt_zh: null, category: "collocation" })),
    recent_sessions: sess.slice(0, 3).map(sessionListItem),
    pending_sync: { sessions: sess.filter((s) => s.status === "partial").length, message: null },
  };
}
function srsSummary() {
  const by = { error: { new: 0, learning: 0, review: 0, mastered: 0 }, vocab: { new: 0, learning: 0, review: 0, mastered: 0 } };
  const live = S.items.filter((x) => !x.deleted);
  for (const x of live) by[x.item_type][x.state] = (by[x.item_type][x.state] || 0) + 1;
  if (!S.empty) { by.error.mastered += 6; by.error.review += 4; by.vocab.mastered += 2; } // older, already-learned cards
  const de = dueItems("error").length, dv = dueItems("vocab").length;
  const states = {}; for (const t of ["new", "learning", "review", "mastered"]) states[t] = by.error[t] + by.vocab[t];
  return { due: { error: de, vocab: dv, total: de + dv }, est_minutes: Math.max(de || dv ? 1 : 0, Math.round(de * 0.5 + dv * 0.25)), states, by_type: by, tomorrow_due: S.empty ? 0 : 6, recent: live.slice(0, 5) };
}
function stats(kind, q) {
  const P = D.PROGRESS;
  if (kind === "overview") {
    if (S.empty) return { range: q.get("range") || "30d", practice_s: 0, practice_s_prev: 0, practice_change_pct: null, words: 0, words_prev: 0, sessions: 0, reviews: 0, streak: { current: 0, longest: 0 }, cefr: { estimate: null, estimated: true } };
    const r = q.get("range") || "30d";
    const k = r === "7d" ? 1 : r === "all" ? 18 : 4;
    return { range: r, practice_s: P.week.minutes * 60 * k, practice_s_prev: r === "all" ? null : Math.round(P.week.minutes * 60 * k / 1.18), practice_change_pct: r === "all" ? null : P.week.minutesDelta, words: P.week.words * k, words_prev: r === "all" ? null : Math.round(P.week.words * k / 1.11), sessions: P.week.sessions * k, reviews: 80, streak: { current: P.streak, longest: P.bestStreak }, cefr: { estimate: P.cefr.now, estimated: true } };
  }
  if (kind === "daily") {
    const n = Number(q.get("days") || 14);
    return { goal_min: S.settings.daily_goal_min, days: Array.from({ length: n }, (_, i) => ({ date: localDate(NOW() - (n - 1 - i) * dayMs), practice_s: S.empty ? 0 : (P.daily[P.daily.length - n + i]?.m ?? 0) * 60, words: 0, sessions: 0, reviews: 0 })) };
  }
  if (kind === "calendar") {
    const weeks = Number(q.get("weeks") || 18);
    const today = new Date(NOW() + 8 * 3600e3); const dow = (today.getUTCDay() + 6) % 7;
    const startMs = NOW() - (dow + (weeks - 1) * 7) * dayMs;
    const n = dow + 1 + (weeks - 1) * 7;
    const goal = S.settings.daily_goal_min;
    const cal = P.calendar;
    return { start: localDate(startMs), end: localDate(NOW()), goal_min: goal, days: Array.from({ length: n }, (_, i) => {
      const m = S.empty ? 0 : (cal[cal.length - n + i]?.m ?? 0);
      return { date: localDate(startMs + i * dayMs), practice_s: m * 60, reviews: 0, level: m === 0 ? 0 : m < goal / 2 ? 1 : m < goal ? 2 : m < goal * 2 ? 3 : 4 };
    }) };
  }
  if (kind === "errors") {
    const cats = ["tense", "article", "collocation", "chinglish", "preposition", "agreement", "word_order", "fluency", "other"];
    const tr = P.errorTrend;
    return { categories: cats, weeks: tr.weeks.map((w, i) => ({ week_start: localDate(NOW() - (tr.weeks.length - 1 - i) * 7 * dayMs), words: 2100, per100: Object.fromEntries(cats.map((c) => [c, S.empty ? 0 : (tr.series.find((s) => s.key === c)?.values[i] ?? (c === "preposition" ? 0.6 : 0.2))])) })) };
  }
  if (kind === "cefr") return S.empty ? { current: null, estimated: true, history: [] } : { current: P.cefr.now, estimated: true, history: P.cefr.history.map(([m, v], i) => ({ month: `2026-${String(9 + i).padStart(2, "0")}`, cefr: v >= 2.75 ? "B1+" : v >= 2.5 ? "B1" : v >= 2.25 ? "A2+" : "A2" })) };
  if (kind === "fluency") return { weeks: P.wpm.map((w, i) => ({ week_start: localDate(NOW() - (P.wpm.length - 1 - i) * 7 * dayMs), wpm: S.empty ? null : w, fillers_per100: S.empty ? null : P.fillers[i] / 5, pauses_gt1s_per_min: 1, sessions: S.empty ? 0 : 3 })) };
  return null;
}

async function hubApi(req, res, url) {
  const p = url.pathname;
  const m = req.method;
  const q = url.searchParams;
  if (m !== "GET" && m !== "HEAD" && !csrfOk(req)) return err(res, 403, "csrf_failed", "请求来源校验失败");

  // ---- first-run setup (public) — while no passphrase exists everything else is 503
  if (p === "/api/setup/status") return send(res, 200, { setup_required: S.setup, code_expires_at: S.setup ? iso(NOW() + 20 * 3600e3) : null, min_length: MIN_PW });
  if (p === "/api/setup" && m === "POST") {
    if (!S.setup) return err(res, 409, "already_set", "口令已经设置过了，请直接登录");
    const b = (await readJson(req)) || {};
    if (b.code !== SETUP_CODE) { S.setupFails++; return err(res, 401, "bad_code", "设置码不对", { remaining: Math.max(0, 5 - S.setupFails) }); }
    const bad = newPasswordError(b.password, b.password2);
    if (bad) return err(res, 400, "invalid_password", bad);
    S.setup = false; S.password = b.password;
    return send(res, 200, { ok: true, expires_at: iso(NOW() + 30 * dayMs) }, { "Set-Cookie": newSession(true) });
  }
  if (S.setup) return err(res, 503, "setup_required", "还没有设置口令，请先打开 /setup");

  // ---- auth (public)
  if (p === "/api/auth/login" && m === "POST") {
    const b = await readJson(req);
    if (NOW() < S.lockUntil) return err(res, 429, "rate_limited", "尝试太频繁，请 5 分钟后再试", { retry_after: Math.ceil((S.lockUntil - NOW()) / 1000) }, { "Retry-After": String(Math.ceil((S.lockUntil - NOW()) / 1000)) });
    if (!b || b.password !== S.password) {
      S.loginFails++;
      if (S.loginFails >= 5) { S.lockUntil = NOW() + 300e3; S.loginFails = 0; return err(res, 429, "rate_limited", "尝试太频繁，请 5 分钟后再试", { retry_after: 300 }, { "Retry-After": "300" }); }
      return err(res, 401, "bad_password", "口令不对", { remaining: 5 - S.loginFails });
    }
    S.loginFails = 0;
    const ttl = b.remember ? 30 * dayMs : 12 * 3600e3;
    return send(res, 200, { ok: true, expires_at: iso(NOW() + ttl) }, { "Set-Cookie": newSession(!!b.remember) });
  }
  if (p === "/api/auth/logout" && m === "POST") {
    const c = (req.headers.cookie || "").split(/;\s*/).find((x) => x.startsWith(`${COOKIE}=`));
    if (c) sessions.delete(c.slice(COOKIE.length + 1));
    return send(res, 200, { ok: true }, { "Set-Cookie": `${COOKIE}=; Max-Age=0; Path=/` });
  }
  if (!DEMO_DIR && !loggedIn(req)) return err(res, 401, "unauthorized", "请先登录");

  if (p === "/api/me") return send(res, 200, { ok: true, user: { name: "我" }, timezone: "Asia/Shanghai", today: localDate(NOW()), server_time: iso(NOW()), session_expires_at: iso(NOW() + 30 * dayMs), features: { demo: DEMO_DIR ? { session_id: DEMO_ID } : undefined, engine_auto: true, engine_manual: true, dict: true, password_change: !S.passwordEnv } });
  if (p === "/api/auth/password" && m === "POST") {
    if (S.passwordEnv) return err(res, 409, "password_managed_by_env", "口令写在服务器的配置文件里，只能在服务器上用 hash_password.py 修改");
    const b = (await readJson(req)) || {};
    if (b.current !== S.password) { S.loginFails++; return err(res, 401, "bad_password", "当前口令不对", { remaining: Math.max(0, 5 - S.loginFails) }); }
    const bad = newPasswordError(b.password, b.password2);
    if (bad) return err(res, 400, "invalid_password", bad);
    S.password = b.password;
    const keep = cookieOf(req);
    let others = 0;
    for (const k of [...sessions.keys()]) if (k !== keep) { sessions.delete(k); others++; }
    return send(res, 200, { ok: true, signed_out_sessions: others });
  }
  if (p === "/api/catalog") return send(res, 200, catalog());
  if (p === "/api/settings" && m === "GET") return send(res, 200, settingsResp());
  if (p === "/api/settings" && m === "PUT") {
    const b = await readJson(req);
    const allowed = Object.keys(S.settings);
    for (const k of Object.keys(b || {})) if (!allowed.includes(k)) return err(res, 400, "invalid_setting", `未知设置 ${k}`, { field: k });
    if (b.speed != null && (b.speed < 0.7 || b.speed > 1.2)) return err(res, 400, "invalid_setting", "语速超出范围", { field: "speed" });
    Object.assign(S.settings, b);
    return send(res, 200, settingsResp());
  }
  if (p === "/api/scenarios/custom" && m === "GET") return send(res, 200, { items: S.custom });
  if (p === "/api/scenarios/custom" && m === "POST") {
    const b = await readJson(req);
    if (!b || !b.title || !b.prompt_zh) return err(res, 400, "invalid_request", "名字和描述都要填");
    const it = { id: ulid(), title: String(b.title).slice(0, 40), prompt_zh: String(b.prompt_zh).slice(0, 500), level: b.level || null, created_at: iso(NOW()), updated_at: iso(NOW()) };
    S.custom.push(it);
    return send(res, 201, it);
  }
  let mm;
  if ((mm = p.match(/^\/api\/scenarios\/custom\/([^/]+)$/))) {
    const i = S.custom.findIndex((x) => x.id === mm[1]);
    if (i < 0) return err(res, 404, "not_found", "没有这个场景");
    if (m === "DELETE") { S.custom.splice(i, 1); return send(res, 200, { ok: true }); }
    if (m === "PUT") { Object.assign(S.custom[i], await readJson(req), { updated_at: iso(NOW()) }); return send(res, 200, S.custom[i]); }
  }
  if (p === "/api/me/home") return send(res, 200, homePayload());

  if (p === "/api/sessions" && m === "GET") {
    const all = sortedSessions();
    const limit = Number(q.get("limit") || 20);
    const start = Number(q.get("cursor") || 0);
    return send(res, 200, { items: all.slice(start, start + limit).map(sessionListItem), next_cursor: start + limit < all.length ? String(start + limit) : null });
  }
  if ((mm = p.match(/^\/api\/sessions\/([^/]+)$/))) {
    const s = S.sessions.get(mm[1]) || [...S.sessions.values()].find((x) => x.legacyId === mm[1]);
    if (!s || s.pending) return err(res, 404, "not_found", "没有这次复盘");
    if (m === "DELETE") { S.sessions.delete(s.id); return send(res, 200, { ok: true }); }
    const audio = {};
    s.review.sentences.forEach((x) => {
      if (x.user_audio) audio[x.user_audio] = { url: `/api/sessions/${s.id}/audio/${x.user_audio}`, kind: "user", duration_s: 2.6, available: !S.deletedRecordings };
      if (x.native_audio) audio[x.native_audio] = { url: `/api/sessions/${s.id}/audio/${x.native_audio}`, kind: "native", duration_s: 2.2, available: true };
    });
    return send(res, 200, { id: s.id, status: s.status, source: "hub", custom_title: s.id === DEMO_ID ? "跟读演示" : null, review: s.status === "partial" ? { ...s.review, summary_zh: "", sentences: [] } : s.review, audio, shadows: [...(S.shadows.get(s.id) || [])], review_error: null });
  }
  if ((mm = p.match(/^\/api\/sessions\/([^/]+)\/audio\/([^/]+)$/))) {
    const clip = DEMO_DIR && mm[1] === DEMO_ID && CLIPS.flatMap((c) => [c.audio, c.reference_audio]).find((f) => f === mm[2]);
    const user = /U\d{5}$/.test(mm[2]);
    if (user && S.deletedRecordings) return err(res, 404, "not_found", "录音已删除");
    const wav = clip ? readFileSync(join(DEMO_DIR, "audio", clip)) : speechWav(user ? 2.6 : 2.2, mm[2].length + (user ? 3 : 7));
    const range = req.headers.range;
    const base = { "Content-Type": "audio/wav", "Accept-Ranges": "bytes", "Cache-Control": "private, max-age=31536000, immutable" };
    if (range) {
      const r = /bytes=(\d*)-(\d*)/.exec(range);
      const a = Number(r[1] || 0), b = r[2] ? Math.min(Number(r[2]), wav.length - 1) : wav.length - 1;
      res.writeHead(206, { ...base, "Content-Range": `bytes ${a}-${b}/${wav.length}`, "Content-Length": b - a + 1 });
      return res.end(wav.slice(a, b + 1));
    }
    res.writeHead(200, { ...base, "Content-Length": wav.length });
    return res.end(wav);
  }
  if ((mm = p.match(/^\/api\/sessions\/([^/]+)\/shadow$/)) && m === "POST") {
    const body = await readBody(req);
    const mp = parseMultipart(body, req.headers["content-type"]);
    if (!mp || !mp.fields.meta) return err(res, 400, "invalid_request", "缺少 meta");
    const meta = JSON.parse(mp.fields.meta);
    const list = S.shadows.get(mm[1]) || [];
    const dup = list.find((x) => x.review_id === meta.review_id);
    if (dup) return send(res, 200, dup.resp);
    const sc = meta.scores || null;
    const applied = !!(sc && sc.validated && sc.overall >= 80 && meta.item_id);
    const resp = { ok: true, clip_id: ulid(), srs: { applied, item_id: meta.item_id, rating: applied ? "good" : null, reason: applied ? null : !sc ? "no_scores" : !sc.validated ? "not_validated" : "below_threshold" } };
    list.push({ review_id: meta.review_id, sentence_id: meta.sentence_id, scores: sc, audio: mp.files.audio || null, resp });
    S.shadows.set(mm[1], list);
    if (applied) { const it = S.items.find((x) => x.id === meta.item_id); if (it) { it.due_at = iso(NOW() + 3 * dayMs); it.state = "review"; } }
    return send(res, 200, resp);
  }

  // ---- SRS
  if (p === "/api/srs/summary") return send(res, 200, srsSummary());
  if (p === "/api/srs/due") { const items = dueItems(q.get("type") || "all").slice(0, Number(q.get("limit") || 50)); return send(res, 200, { items, total_due: items.length, server_time: iso(NOW()) }); }
  if (p === "/api/srs/items" && m === "GET") { const t = q.get("type"); return send(res, 200, { items: S.items.filter((x) => !x.deleted && (!t || x.item_type === t)), next_cursor: null }); }
  if (p === "/api/srs/targets") return send(res, 200, { targets: S.empty ? [] : D.TODAY.targetExpressions.slice(0, Number(q.get("limit") || 3)).map((t, i) => ({ item_id: S.items[i]?.id, expression: t.text, natural: t.text, prompt_zh: S.items[i]?.prompt_zh || null, category: "collocation" })) });
  if (p === "/api/srs/reviews" && m === "POST") {
    const b = await readJson(req);
    if (!b || !Array.isArray(b.reviews)) return err(res, 400, "invalid_request", "reviews 必须是数组");
    const results = []; let applied = 0, duplicate = 0, rejected = 0;
    for (const r of b.reviews) {
      if (S.reviews.has(r.review_id)) { duplicate++; results.push({ review_id: r.review_id, status: "duplicate" }); continue; }
      const it = S.items.find((x) => x.id === r.item_id && !x.deleted);
      if (!it) { rejected++; results.push({ review_id: r.review_id, status: "rejected", error: "item_not_found" }); continue; }
      S.reviews.set(r.review_id, r);
      const sec = { again: 60, hard: 86400, good: 3 * 86400, easy: 7 * 86400 }[r.rating] || 86400;
      it.due_at = iso(NOW() + sec * 1000); it.reps++; it.state = r.rating === "again" ? "learning" : "review";
      applied++; results.push({ review_id: r.review_id, status: "applied", item: { id: it.id, state: it.state, due_at: it.due_at } });
    }
    return send(res, 200, { applied, duplicate, rejected, results });
  }
  if (p === "/api/vocab" && m === "POST") {
    const b = await readJson(req);
    if (!b || !b.word) return err(res, 400, "invalid_request", "缺少 word");
    const w = String(b.word).toLowerCase();
    const existing = S.items.find((x) => x.item_type === "vocab" && (x.word || "").toLowerCase() === w && !x.deleted);
    if (existing) return send(res, 200, { ...existing, existing: true });
    const dct = D.DICT[w] || {};
    const it = { id: ulid(), item_type: "vocab", prompt_zh: null, original: null, natural: null, expression: null, categories: [], explanation_zh: null, native_audio_url: null, word: b.word, ipa: b.ipa || dct.ipa || null, pos: b.pos || dct.pos || null, zh: b.zh || dct.zh || null, example_en: b.example_en || dct.ex || null, example_zh: null, source: { session_id: b.source_session_id || null, scenario: null, date_local: localDate(NOW()) }, state: "new", due_at: iso(NOW() + dayMs), reps: 0, lapses: 0, interval_days: 0, last_reviewed_at: null, preview: {} };
    S.items.push(it);
    return send(res, 201, it);
  }
  if ((mm = p.match(/^\/api\/srs\/items\/([^/]+)$/)) && m === "DELETE") { const it = S.items.find((x) => x.id === mm[1]); if (it) it.deleted = true; return send(res, 200, { ok: true }); }

  // ---- stats, dict, recordings, export, sync
  if ((mm = p.match(/^\/api\/stats\/(overview|daily|calendar|errors|cefr|fluency)$/))) return send(res, 200, stats(mm[1], q));
  if ((mm = p.match(/^\/api\/dict\/([^/]+)$/))) {
    const w = decodeURIComponent(mm[1]).toLowerCase().replace(/[^a-z'-]/g, "");
    const lemma = D.DICT[w] ? w : D.DICT[w.replace(/(ed|s|ing)$/, "")] ? w.replace(/(ed|s|ing)$/, "") : null;
    const e = lemma ? D.DICT[lemma] : w.length > 2 ? { ipa: `/${w}/`, pos: "", zh: "（假词典：示例释义）", ex: "" } : null;
    if (!e) return err(res, 404, "not_found", "词典里没有这个词");
    return send(res, 200, { word: w, lemma: lemma || w, ipa: e.ipa, pos: e.pos ? [e.pos] : [], zh: [e.zh], en: [], tags: ["cet6", "ielts"], collins: 2, oxford: false, frq: 12034, cefr: e.cefr || null, forms: {}, examples: e.ex ? [{ en: e.ex, session_id: null }] : [], in_vocab: S.vocabWords.has(w), vocab_item_id: null }, { "Cache-Control": "private, max-age=86400" });
  }
  if (p === "/api/recordings/usage") return send(res, 200, { user: { count: S.deletedRecordings ? 0 : 412, bytes: S.deletedRecordings ? 0 : 9123000 }, shadow: { count: 38, bytes: 812000 }, native: { count: 120, bytes: 2400000 }, local_days: 90, drive_archived: 520 });
  if (p === "/api/recordings" && m === "DELETE") { S.deletedRecordings = true; return send(res, 200, { ok: true, deleted: { count: 450, bytes: 9935000 }, drive_pending: 0 }); }
  if (p === "/api/export") return send(res, 200, { exported_at: iso(NOW()), schema_version: 1, settings: S.settings, sessions: [] }, { "Content-Disposition": `attachment; filename="oral-coach-export-${localDate(NOW()).replace(/-/g, "")}.json"` });
  if (p === "/api/sync" && m === "GET") return send(res, 200, { outbox: { last_scan_at: iso(NOW() - 600e3), last_imported_at: iso(NOW() - 3600e3), pending_runs: 0 }, partial_sessions: [...S.sessions.values()].filter((s) => s.status === "partial").length, backup: { last_ok_at: iso(NOW() - 9 * 3600e3) } });
  if (p === "/api/sync/outbox" && m === "POST") return send(res, 202, { ok: true, queued: true });

  // ---- avatars & vendor (behind login)
  if ((mm = p.match(/^\/api\/avatars\/([a-z]+)\/manifest\.json$/))) {
    const id = mm[1];
    const v = avatarVersion(id);
    if (!v) return err(res, 404, "avatar_unavailable", "这个角色的形象素材还没同步到服务器");
    const base = `/api/avatars/${id}/${v}/`;
    if (id === "tide") {
      return send(res, 200, { character: id, renderer: "live2d", version: v, base_url: base, live2d: { model_url: `${base}${encodeURIComponent("model.model3.json")}`, mobile_textures: "_mobile_2048", core_url: catalog().vendor.cubism_core_url }, credit: "", files: [] }, { "Cache-Control": "private, no-cache", Vary: "Cookie" });
    }
    const m3 = JSON.parse(readFileSync(join(packDir(id), "manifest.json"), "utf8"));
    const abs = (f) => (typeof f === "string" && !/^(https?:|\/)/.test(f) ? base + f : f);
    const mapObj = (o) => Object.fromEntries(Object.entries(o || {}).map(([k, x]) => [k, abs(x)]));
    const sprite = { ...m3, base: abs(m3.base), blink: mapObj(m3.blink), mouth: mapObj(m3.mouth), expressions: Object.fromEntries(Object.entries(m3.expressions || {}).map(([k, x]) => [k, typeof x === "string" ? abs(x) : { ...x, image: abs(x.image), blink: mapObj(x.blink), mouth: mapObj(x.mouth) }])) };
    if (m3.parts) sprite.parts = { ...m3.parts, base_without_parts: abs(m3.parts.base_without_parts), items: (m3.parts.items || []).map((x) => ({ ...x, file: abs(x.file) })) };
    const a = m3.attribution || {};
    return send(res, 200, { character: id, renderer: "sprite2d", version: v, base_url: base, total_bytes: 5312000, sprite2d: sprite, credit: [a.artist, a.license].filter(Boolean).join(" · "), files: [] }, { "Cache-Control": "private, no-cache", Vary: "Cookie" });
  }
  if ((mm = p.match(/^\/api\/avatars\/([a-z]+)\/([0-9a-f]+)\/(.+)$/))) {
    const [, id, ver, rest] = mm;
    if (ver !== avatarVersion(id)) return err(res, 404, "not_found", "版本不对");
    const root = id === "tide" ? LIVE2D_DIR : packDir(id);
    const f = normalize(join(root, decodeURIComponent(rest)));
    if (!f.startsWith(root) || !/\.(json|moc3|png|webp|js|txt|md)$/.test(f)) return err(res, 404, "not_found", "没有这个文件");
    if (serveFile(res, f, { cache: "private, max-age=31536000, immutable", extra: { Vary: "Cookie, Accept-Encoding" } })) return;
    return err(res, 404, "not_found", "没有这个文件");
  }
  if ((mm = p.match(/^\/api\/vendor\/([^/]+)\/live2dcubismcore\.min\.js$/))) {
    if (CUBISM_CORE && serveFile(res, CUBISM_CORE, { cache: "private, max-age=31536000, immutable", extra: { Vary: "Cookie" } })) return;
    return err(res, 404, "not_found", "服务器上没有 Cubism Core");
  }

  // ---- engine control
  if (p === "/api/engine/status") return send(res, 200, snapshot());
  if (p === "/api/engine/events") {
    res.writeHead(200, { "Content-Type": "text/event-stream; charset=utf-8", "Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no", Connection: "keep-alive" });
    res.write(`id: ${++hubSeq}\nevent: message\ndata: ${JSON.stringify({ type: "status", ...snapshot() })}\n\n`);
    hubStreams.add(res);
    const ka = setInterval(() => res.write(": keepalive\n\n"), 15000);
    req.on("close", () => { clearInterval(ka); hubStreams.delete(res); });
    return;
  }
  if (p === "/api/engine/start" && m === "POST") {
    const e = S.engine;
    if (["starting", "warming", "ready", "reconnecting"].includes(e.state)) return send(res, 200, { ok: true, engine_id: e.engine_id, state: e.state, stage: snapshot().stage, existing: true });
    if (e.state === "stopping") return err(res, 409, "engine_stopping", "上一台引擎正在关机，请稍等");
    if (S.opts.startOutcome === "busy") { S.engine = engineState("busy"); pushStatus(); return send(res, 202, { ok: true, engine_id: S.engine.engine_id, state: "busy", stage: "queue", existing: false }); }
    S.engine = engineState("starting");
    pushStatus();
    return send(res, 202, { ok: true, engine_id: S.engine.engine_id, state: "starting", stage: "queue", existing: false });
  }
  if (p === "/api/engine/stop" && m === "POST") {
    if (S.engine.state === "off") return send(res, 200, { ok: true, state: "off" });
    S.engine.state = "stopping"; S.engine.stageStart = NOW(); S.engine.pinned = false;
    pushStatus();
    return send(res, 202, { ok: true, state: "stopping" });
  }
  if (p === "/api/engine/connection") {
    const e = S.engine;
    if (!["ready", "warming", "reconnecting"].includes(e.state) || !e.client_token) return err(res, 409, "engine_not_ready", "引擎还没就绪");
    return send(res, 200, { engine_id: e.engine_id, engine_url: e.engine_url, client_token: e.client_token, expires_at: e.expires_at, mode: e.mode, capabilities: e.capabilities });
  }
  if (p === "/api/engine/manual" && m === "POST") {
    const b = await readJson(req);
    if (!b || !/^https:\/\/[a-z0-9]+\.gradio\.live\/?$/.test(b.engine_url || "")) return err(res, 400, "invalid_engine_url", "只接受 https://*.gradio.live 地址");
    if (!/^[0-9A-HJKMNP-TV-Z]{26}$/.test(b.engine_id || "")) return err(res, 400, "invalid_engine_id", "引擎 ID 是 26 位");
    return err(res, 502, "probe_failed", "连不上这个地址，或者 engine_id 不对");
  }
  return err(res, 404, "not_found", "没有这个接口");
}

async function devApi(req, res, url) {
  const b = (await readJson(req)) || {};
  if (url.pathname === "/__dev/reset") { reset(b); pushStatus(); return send(res, 200, { ok: true }); }
  if (url.pathname === "/__dev/engine") {
    const { client_token: keepToken, engine_id: sameId } = S.engine;
    S.engine = engineState(b.state || "off", { ...b, pinned: b.pinned !== false });
    if (sameId && S.engine.engine_id) S.engine.engine_id = sameId; // the same engine moving on, like the real hub
    if (keepToken && S.engine.client_token == null && (b.state === "ready")) S.engine.client_token = keepToken;
    pushStatus();
    return send(res, 200, snapshot());
  }
  if (url.pathname === "/__dev/state") return send(res, 200, { reviews: [...S.reviews.values()], shadows: Object.fromEntries(S.shadows), engine: snapshot(), sessions: sortedSessions().map((s) => s.id), settings: S.settings });
  return err(res, 404, "not_found", "");
}

const hubServer = http.createServer(async (req, res) => {
  try {
    const url = new URL(req.url, HUB_ORIGIN);
    if (url.pathname.startsWith("/__dev/")) return devApi(req, res, url);
    if (url.pathname === "/healthz") return send(res, 200, { ok: true });
    if (url.pathname.startsWith("/api/")) return hubApi(req, res, url);
    // static webapp (SPA fallback for extension-less paths)
    const pth = decodeURIComponent(url.pathname);
    // Setup mode, like the real hub: "/" and /setup serve the app's shell (the app shows #/setup),
    // every other page 303s to /setup.
    if (S.setup && req.method === "GET" && !extname(pth) && pth !== "/setup" && pth !== "/") { res.writeHead(303, { Location: "/setup", "Cache-Control": "no-store" }); return res.end(); }
    if (NO_SHIP.test(pth)) return send(res, 404, "not found");
    let f = normalize(join(WEBAPP, pth));
    if (!f.startsWith(WEBAPP)) return send(res, 404, "not found");
    if (existsSync(f) && statSync(f).isDirectory()) f = join(f, "index.html");
    const noCache = /\/(index\.html|sw\.js|manifest\.webmanifest)$/.test(f);
    if (serveFile(res, f, { cache: noCache ? "no-cache" : "public, max-age=3600" })) return;
    if (!extname(pth)) return serveFile(res, join(WEBAPP, "index.html"));
    return send(res, 404, "not found");
  } catch (e) {
    console.error(e);
    if (!res.headersSent) err(res, 500, "internal", String(e.message || e));
  }
});

// ------------------------------------------------------------------ fake engine
const engStreams = new Set();
let engSeq = 0;
const engLog = []; // [{id, frame}] for Last-Event-ID replay
function engPush(obj) {
  const id = ++engSeq;
  const frame = `id: ${id}\nevent: message\ndata: ${JSON.stringify(obj)}\n\n`;
  engLog.push({ id, frame }); if (engLog.length > 200) engLog.shift();
  for (const r of engStreams) r.write(frame);
}
const E = { session: null, replyN: 0, turn: -1, busy: false };
function cors(req) {
  const o = req.headers.origin;
  return o === HUB_ORIGIN ? { "Access-Control-Allow-Origin": o, Vary: "Origin" } : {};
}
function bearerOk(req) {
  const h = req.headers.authorization || "";
  const t = h.startsWith("Bearer ") ? h.slice(7) : "";
  return !!t && S.engine.client_token === t && ["ready", "warming", "reconnecting"].includes(S.engine.state);
}
const SCRIPT_REPLIES = [
  { sentences: ["Oh, that sounds like a really productive morning!", "What did your boss like most about the idea?"], zh: ["哦，听起来是个很有成效的早上！", "你老板最喜欢这个点子的哪一点？"], emotion: "happy" },
  { sentences: ["Making the app faster for older users is a thoughtful goal.", "How are you planning to measure it?"], zh: ["让应用对年长用户更快，是个很体贴的目标。", "你打算怎么衡量效果？"], emotion: "relaxed", target: "look forward to doing" },
  { sentences: ["That makes sense.", "Is the loading screen the main bottleneck right now?"], zh: ["有道理。", "现在加载页面是主要瓶颈吗？"], emotion: "thinking" },
];
async function engineReply(text, { delayMs = 700 } = {}) {
  const turn = ++E.turn;
  engPush({ type: "state", state: "transcribing" });
  engPush({ type: "user_text", text, turn_index: turn });
  if (/very like|have a meeting/.test(text)) setTimeout(() => engPush({ type: "silent_note", session_id: E.session, turn_index: turn, count: 2 }), 300);
  if (/look forward/.test(text)) setTimeout(() => engPush({ type: "target_used", expression: "look forward to doing", turn_index: turn }), 300);
  engPush({ type: "state", state: "thinking" });
  await new Promise((r) => setTimeout(r, delayMs));
  const R = SCRIPT_REPLIES[E.replyN++ % SCRIPT_REPLIES.length];
  const reply_id = `r${E.replyN}`;
  engPush({ type: "reply_start", reply_id });
  engPush({ type: "state", state: "speaking" });
  engPush({ type: "emotion", reply_id, emotion: R.emotion, t_audio: 0 });
  let t = 0;
  R.sentences.forEach((s, i) => {
    engPush({ type: "assistant_sentence", reply_id, sentence_index: i, text: s, t_audio: t, ...(i === 0 && R.target ? { target: R.target } : {}) });
    setTimeout(() => engPush({ type: "translation", reply_id, sentence_index: i, zh: R.zh[i] }), 500 + i * 200);
    t += s.split(/\s+/).length * 0.34;
  });
  return { reply_id, seconds: t + 0.6, R };
}

// ------------------------------------------------------------------ --engine-only: talk to the real hub
const X = { boot: null, hb: null, log: [], targetsUsed: new Set(), turnT: 0, stopping: false };
async function hubCall(path, { json, raw, type, query } = {}) {
  if (!X.boot) throw new Error("not booted");
  const u = new URL(path, X.boot.hub_url);
  for (const [k, v] of Object.entries(query || {})) if (v != null) u.searchParams.set(k, String(v));
  const headers = { Authorization: `Bearer ${X.boot.session_token}`, "X-Engine-Id": X.boot.engine_id };
  let body;
  if (json !== undefined) { headers["Content-Type"] = "application/json"; body = JSON.stringify(json); }
  if (raw !== undefined) { headers["Content-Type"] = type; headers["X-Content-SHA256"] = sha(raw); body = raw; }
  const r = await fetch(u, { method: json !== undefined || raw !== undefined ? "POST" : "GET", headers, body, redirect: "manual" });
  const text = await r.text();
  let data = null; try { data = text ? JSON.parse(text) : null; } catch (_) { data = text; }
  if (!r.ok) console.error(`hub ${path} → ${r.status} ${text.slice(0, 200)}`);
  return { status: r.status, data };
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function bootEngine() {
  const e = S.engine;
  const step = FAST ? 450 : 1500;
  const stages = [["gpu", "已拿到 L4，引擎进程启动"], ["deps", "安装依赖"], ["weights", "下载模型权重"], ["warmup", "大模型载入显存"]];
  for (const [stage, message] of stages) {
    for (const progress of [0, 0.5, 1]) {
      if (X.boot !== e.boot) return; // killed / rebooted meanwhile
      await hubCall("/api/engine/stage", { json: { protocol: 1, engine_id: X.boot.engine_id, stage, progress, message, detail: {} } });
      await sleep(step);
    }
  }
  const caps = e.capabilities;
  const reg = await hubCall("/api/engine/register", { json: { protocol: 1, engine_id: X.boot.engine_id, engine_url: ENGINE_ORIGIN, gpu: "NVIDIA L4 (fake)", capabilities: caps, versions: { engine: "fake" }, limits: { hard_limit_s: 7200, idle_timeout_s: 900, started_at: e.started_at }, auth_mode: "bearer" } });
  if (reg.status !== 200) { console.error("register failed"); return; }
  e.state = "ready";
  await hubCall("/api/engine/stage", { json: { protocol: 1, engine_id: X.boot.engine_id, stage: "ready", progress: 1, message: "就绪", detail: {} } });
  X.hb = setInterval(heartbeat, FAST ? 3000 : 10000);
}
async function heartbeat() {
  if (!X.boot || X.stopping) return;
  const e = S.engine;
  const hard = Math.max(0, Math.round((Date.parse(e.deadline) - NOW()) / 1000));
  const r = await hubCall("/api/engine/heartbeat", { json: { protocol: 1, engine_id: X.boot.engine_id, stage: "ready", idle_s: 5, idle_timeout_s: 900, idle_shutdown_in_s: 895, hard_limit_s: 7200, hard_remaining_s: hard, extendable: false, shutting_down: false, conversation_state: E.session ? "listening" : "idle", mode: E.mode || "coach", active_session: E.session } }).catch(() => null);
  if (r && r.data && r.data.action === "stop") shutdownEngine("hub");
}
async function shutdownEngine(reason) {
  if (X.stopping || !X.boot) return;
  X.stopping = true;
  S.engine.state = "stopping";
  engPush({ type: "shutdown", reason, stage: "stopping" });
  await hubCall("/api/engine/stage", { json: { protocol: 1, engine_id: X.boot.engine_id, stage: "stopping", message: "收尾中", detail: { reason } } }).catch(() => {});
  await sleep(FAST ? 600 : 2000);
  const sessions = X.log.length ? [{ session_id: X.lastSession, hub_saved: true }] : [];
  await hubCall("/api/engine/stage", { json: { protocol: 1, engine_id: X.boot.engine_id, stage: "stopped", message: "已关机", detail: { reason, sessions } } }).catch(() => {});
  killEngine();
}
function killEngine() {
  clearInterval(X.hb);
  X.boot = null; X.hb = null; X.stopping = false;
  S.engine = engineState("off");
  E.session = null;
}
async function ingestTurn(turn, userText, aiText, tUser, tAi) {
  await hubCall("/api/engine/ingest/turn", { json: { protocol: 1, session_id: E.session, turn_index: turn, user: { text: userText, t_offset_s: tUser, audio_seconds: 2.5, clip_id: null }, ai: { text: aiText, t_offset_s: tAi, interrupted: false }, silent_note_count: /very like|have a meeting/.test(userText) ? 2 : 0 } }).catch((e) => console.error(e));
}
/** Hang-up in --engine-only: the review (fake content, real transcript + targets) goes to the hub. */
async function finishToHub(sid, req0, started) {
  const review = buildReview({ character: req0.character || "maple", scenario: req0.scenario || "free_talk", mode: req0.mode || "coach", level: req0.level || "B1" }, sid, started, { pron: S.pron });
  review.engine_id = X.boot.engine_id;
  review.ended_at = iso(NOW()); review.duration_s = Math.max(1, Math.round((NOW() - started) / 1000));
  review.turns = X.log.filter((m) => m.role === "user").length;
  review.transcript = X.log.map((m) => ({ ...m }));
  review.targets = (req0.targets || []).map((t) => ({ item_id: t.item_id, expression: t.expression, used: X.targetsUsed.has(t.expression), turn_index: null }));
  const clips = [];
  for (const [i, sent] of review.sentences.entries()) {
    for (const [cid, kind] of [[sent.user_audio, "user"], [sent.native_audio, "native"]]) {
      const wav = speechWav(1.6, 20 + i * 2 + (kind === "user" ? 0 : 1));
      const r = await hubCall("/api/engine/ingest/blob", { raw: wav, type: "audio/wav", query: { session_id: sid, clip_id: cid, kind, turn_index: sent.turn_index, duration_s: 1.6 } });
      if (r.status === 200) clips.push(cid);
    }
  }
  const r = await hubCall("/api/engine/ingest/session", { json: { protocol: 1, session_id: sid, status: "finalized", reason: "user", clips, review } });
  return r.status === 200;
}

const engineServer = http.createServer(async (req, res) => {
  const url = new URL(req.url, ENGINE_ORIGIN);
  const p = url.pathname;
  const c = cors(req);
  try {
    if (req.method === "OPTIONS") {
      if (!c["Access-Control-Allow-Origin"]) { res.writeHead(403); return res.end(); }
      res.writeHead(204, { ...c, "Access-Control-Allow-Methods": "GET, POST, OPTIONS", "Access-Control-Allow-Headers": "authorization, content-type, last-event-id", "Access-Control-Max-Age": "600" });
      return res.end();
    }
    if (p === "/__dev/emit") { const b = (await readJson(req)) || {}; (b.events || []).forEach(engPush); return send(res, 200, { ok: true }); }
    if (ENGINE_ONLY && p.startsWith("/__dev/")) {
      if (req.headers.origin) return err(res, 403, "origin_forbidden", "dev hooks are not for browsers");
      const b = (await readJson(req)) || {};
      if (p === "/__dev/boot") {
        killEngine();
        X.boot = { engine_id: String(b.engine_id), session_token: String(b.session_token), client_token: String(b.client_token), hub_url: String(b.hub_url) };
        X.log = []; X.targetsUsed = new Set();
        const e = engineState("off");
        Object.assign(e, { engine_id: X.boot.engine_id, mode: "auto", state: "warming", client_token: X.boot.client_token, boot: X.boot,
          started_at: iso(NOW()), deadline: iso(NOW() + 7200e3), capabilities: { coach: true, duplex: true, assess: true, help: true, translate: true, tts: true } });
        S.engine = e;
        bootEngine().catch((x) => console.error(x));
        return send(res, 200, { ok: true });
      }
      if (p === "/__dev/kill") { killEngine(); return send(res, 200, { ok: true }); }
      if (p === "/__dev/pron") { S.pron = b.pron !== false; return send(res, 200, { ok: true, pron: S.pron }); }
      if (p === "/__dev/state") return send(res, 200, { state: S.engine.state, engine_id: S.engine.engine_id, session: E.session });
      return err(res, 404, "not_found", "no such dev hook");
    }
    if (p === "/engine/health") return send(res, 200, { ok: true }, c);
    if (p === "/engine/login") { res.writeHead(200, { "Content-Type": "text/html; charset=utf-8", "Referrer-Policy": "no-referrer" }); return res.end("<!doctype html><meta charset=utf-8><title>engine</title><p>假引擎的经典界面（备用）。真实引擎在这里用一次性 ticket 换 cookie。</p>"); }
    if (req.headers.origin && !c["Access-Control-Allow-Origin"]) return err(res, 403, "origin_forbidden", "来源不允许");
    if (!bearerOk(req)) return err(res, 401, "unauthorized", "令牌无效或已过期", {}, c);
    const m = req.method;
    if (p === "/avatar/api/events") {
      res.writeHead(200, { ...c, "Content-Type": "text/event-stream; charset=utf-8", "Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no" });
      const last = Number(req.headers["last-event-id"] || 0);
      if (last) engLog.filter((x) => x.id > last).forEach((x) => res.write(x.frame));
      res.write(`: connected\n\n`);
      engStreams.add(res);
      const ka = setInterval(() => res.write(": keepalive\n\n"), 15000);
      req.on("close", () => { clearInterval(ka); engStreams.delete(res); });
      return;
    }
    if (p === "/avatar/api/health") return send(res, 200, { ok: true, engine_id: S.engine.engine_id, ready: true, warmup: { state: "ready", progress: 1 } }, c);
    if (p === "/avatar/api/config") return send(res, 200, { engine_id: S.engine.engine_id, capabilities: S.engine.capabilities, limits: { hard_limit_s: 7200, idle_timeout_s: 900 }, active_session: E.session, mode: "coach", warmup: { state: "ready", progress: 1 } }, c);
    if (p === "/avatar/api/rtc-config") return send(res, 200, { iceServers: [] }, c);
    if (p === "/avatar/api/transcript") return send(res, 200, { turns: [] }, c);
    if (p === "/avatar/api/engine/status") return send(res, 200, { engine_id: S.engine.engine_id, state: "ready", idle_s: 12 }, c);
    if (p === "/avatar/api/engine/keepalive" && m === "POST") { engPush({ type: "idle_cleared" }); return send(res, 200, { ok: true, idle_shutdown_in_s: 900, hard_remaining_s: snapshot().hard_remaining_s, extendable: false }, c); }
    if (p === "/avatar/api/engine/login-ticket" && m === "POST") { const t = randomBytes(18).toString("base64url"); return send(res, 200, { ok: true, ticket: t, expires_in: 120, login_url: `/engine/login?ticket=${t}&next=%2F` }, c); }
    if (p === "/avatar/api/engine/shutdown" && m === "POST" && ENGINE_ONLY) { shutdownEngine("user"); return send(res, 202, { ok: true, accepted: true, stage: "stopping" }, c); }
    if (p === "/avatar/api/engine/shutdown" && m === "POST") { S.engine.state = "stopping"; S.engine.stageStart = NOW(); S.engine.pinned = false; pushStatus(); engPush({ type: "shutdown", reason: "user", stage: "stopping" }); return send(res, 202, { ok: true, accepted: true, stage: "stopping" }, c); }
    if (p === "/avatar/api/session/start" && m === "POST") {
      const b = (await readJson(req)) || {};
      E.session = ulid(); E.turn = -1; E.replyN = 0; E.mode = b.mode; E.started = NOW(); E.req = b;
      X.log = []; X.targetsUsed = new Set();
      engPush({ type: "session_started", session_id: E.session, mode: b.mode, scenario: b.scenario });
      engPush({ type: "state", state: b.mode === "duplex" ? "duplex_live" : "listening" });
      return send(res, 200, { ok: true, session_id: E.session, mode: b.mode, scenario: b.scenario, targets: (b.targets || []).map((t) => ({ item_id: t.item_id, expression: t.expression })), started_at: iso(NOW()) }, c);
    }
    if (p === "/avatar/api/session/finish" && m === "POST") {
      const b = (await readJson(req)) || {};
      if (b.session_id !== E.session) return err(res, 409, "session_not_active", "不是当前会话", {}, c);
      const sid = E.session; const req0 = E.req || {};
      if (E.turn < 0) { E.session = null; return send(res, 200, { ok: true, review_status: "empty" }, c); }
      E.session = null;
      if (ENGINE_ONLY) {
        X.lastSession = sid;
        setTimeout(async () => {
          const ok = await finishToHub(sid, req0, E.started || NOW()).catch((x) => { console.error(x); return false; });
          engPush({ type: "review_ready", session_id: sid, session_ids: [sid], hub_saved: ok, status: ok ? "ready" : "failed" });
          if (b.shutdown) shutdownEngine("user");
        }, FAST ? 600 : 2000);
        return send(res, 202, { ok: true, session_id: sid, review_status: "generating" }, c);
      }
      // The finished review lands on the hub (ingest), then review_ready.
      S.sessions.set(sid, { id: sid, status: "finalized", pending: true, review: buildReview({ character: req0.character || "maple", scenario: req0.scenario || "free_talk", mode: req0.mode || "coach", level: req0.level || "B1" }, sid, E.started || NOW(), { pron: S.pron }), error_count: 4 });
      setTimeout(() => {
        const s = S.sessions.get(sid); if (s) s.pending = false;
        engPush({ type: "review_ready", session_id: sid, session_ids: [sid], hub_saved: true, status: "ready" });
        if (b.shutdown) { S.engine.state = "stopping"; S.engine.stageStart = NOW(); S.engine.pinned = false; pushStatus(); engPush({ type: "shutdown", reason: "user", stage: "stopping" }); }
      }, FAST ? 1200 : 3500);
      return send(res, 202, { ok: true, session_id: sid, review_status: "generating" }, c);
    }
    if ((p.match(/^\/avatar\/api\/session\/([^/]+)\/review$/))) return send(res, 200, { ok: true, status: "generating", hub_saved: false, review: null }, c);
    if (p === "/avatar/api/coach/opener" && m === "POST") {
      const reply_id = "r0";
      engPush({ type: "reply_start", reply_id });
      engPush({ type: "state", state: "speaking" });
      engPush({ type: "assistant_sentence", reply_id, sentence_index: 0, text: D.CALL_SCRIPT[0].text, t_audio: 0 });
      X.log.push({ role: "ai", text: D.CALL_SCRIPT[0].text, zh: D.CALL_SCRIPT[0].zh, t: 0 });
      setTimeout(() => engPush({ type: "translation", reply_id, sentence_index: 0, zh: D.CALL_SCRIPT[0].zh }), 400);
      setTimeout(() => { engPush({ type: "reply_end", reply_id, interrupted: false }); engPush({ type: "state", state: "listening" }); }, 3200);
      return send(res, 200, { ok: true, audio: wavDataUrl(3, 1) }, c);
    }
    if (p === "/avatar/api/coach/text" && m === "POST") {
      const b = (await readJson(req)) || {};
      const r = await engineReply(String(b.text || ""));
      setTimeout(() => { engPush({ type: "reply_end", reply_id: r.reply_id, interrupted: false }); engPush({ type: "state", state: "listening" }); }, r.seconds * 1000 + 400);
      if (ENGINE_ONLY && E.session) {
        const tUser = Math.round((NOW() - E.started) / 100) / 10, aiText = r.R.sentences.join(" ");
        X.log.push({ role: "user", text: String(b.text || ""), zh: null, t: tUser, turn_index: E.turn });
        X.log.push({ role: "ai", text: aiText, zh: r.R.zh.join(""), t: tUser + 1.5 });
        if (r.R.target) X.targetsUsed.add(r.R.target);
        if (/look forward to/i.test(String(b.text || ""))) X.targetsUsed.add("look forward to doing");
        ingestTurn(E.turn, String(b.text || ""), aiText, tUser, tUser + 1.5);
      }
      return send(res, 200, { ok: true, reply_id: r.reply_id, audio: wavDataUrl(r.seconds, E.replyN + 2) }, c);
    }
    if (p === "/avatar/api/translate" && m === "POST") { const b = (await readJson(req)) || {}; const hit = [...SCRIPT_REPLIES.flatMap((x) => x.sentences.map((s, i) => [s, x.zh[i]])), [D.CALL_SCRIPT[0].text, D.CALL_SCRIPT[0].zh]].find(([s]) => String(b.text).includes(s)); return send(res, 200, { ok: true, zh: hit ? hit[1] : "（假翻译）这句话的中文意思。" }, c); }
    if (p === "/avatar/api/tts" && m === "POST") { const b = (await readJson(req)) || {}; const sec = Math.min(6, String(b.text || "").split(/\s+/).length * 0.34 / (b.speed || 1)); return send(res, 200, { ok: true, audio: wavDataUrl(Math.max(0.6, sec), 5), duration_s: sec }, c); }
    if (p === "/avatar/api/help" && m === "POST") {
      if (E.mode === "duplex") return err(res, 409, "not_in_duplex", "Duplex 模式不支持帮我说", {}, c);
      const b = (await readJson(req)) || {};
      const H = D.HELP_ME_SAY;
      return send(res, 200, { ok: true, zh: b.text_zh || H.zh, options: H.options.map((o, i) => ({ level: i === 0 ? "simple" : "natural", en: o.en, audio: wavDataUrl(2.4, 8 + i) })), keywords: H.keywords }, c);
    }
    if (p === "/avatar/api/assess" && m === "POST") {
      const body = await readBody(req);
      const mp = parseMultipart(body, req.headers["content-type"]);
      if (!mp || !mp.files.audio) return err(res, 400, "invalid_request", "缺少 audio", {}, c);
      const ref = mp.fields.reference_text || "";
      if (DEMO_DIR) {
        const c0 = CLIPS.find((x) => x.text === ref);
        if (!c0) return err(res, 409, "recorded_only", "演示只有录好的六句，不能给新录音打分", {}, c);
        return send(res, 200, { ok: true, ...c0.result }, c);
      }
      const validated = S.pron;
      const overall = validated ? 86 : null;
      return send(res, 200, { ok: true, overall, accuracy: overall, fluency: validated ? 78 : null, completeness: 100, wpm: 118, words: validated ? ref.split(/\s+/).filter(Boolean).map((w, i) => ({ w: w.replace(/[^A-Za-z']/g, ""), score: i % 5 === 2 ? 62 : 90, phonemes: [] })) : [], validated, validated_fluency: validated, srs: { pass_threshold: 80, passed: validated ? overall >= 80 : null }, fluency_metrics: { wpm: 118 } }, c);
    }
    if (/^\/avatar\/(coach|duplex)\/webrtc\/offer$/.test(p) && m === "POST") return err(res, 503, "rtc_unavailable", "假引擎不提供 WebRTC（本地调试用文字备用通道）", {}, c);
    if (p.match(/^\/avatar\/api\/session\/[^/]+\/clips\/[^/]+$/)) { res.writeHead(200, { ...c, "Content-Type": "audio/wav" }); return res.end(speechWav(2, 4)); }
    return err(res, 404, "not_found", "没有这个接口", {}, c);
  } catch (e) {
    console.error(e);
    if (!res.headersSent) err(res, 500, "internal", String(e.message || e), {}, c);
  }
});

// ------------------------------------------------------------------ run
reset({ engine: process.env.OC_ENGINE_STATE || "off" });
const RUN = join(HERE, ".run");
mkdirSync(RUN, { recursive: true });
const pidFile = join(RUN, ENGINE_ONLY ? `fake_engine-${ENGINE_PORT}.pid` : `fake_hub-${HUB_PORT}.pid`);
writeFileSync(pidFile, String(process.pid));
const bye = () => { try { unlinkSync(pidFile); } catch (_) {} process.exit(0); };
process.on("SIGTERM", bye);
process.on("SIGINT", bye);
if (!ENGINE_ONLY) hubServer.listen(HUB_PORT, HOST, () => console.log(`fake oral-hub  ${HUB_ORIGIN}/   (password: ${PASSWORD})`));
else console.log(`engine-only: callbacks go to the real oral-hub at ${HUB_ORIGIN}`);
engineServer.listen(ENGINE_PORT, HOST, () => console.log(`fake engine    ${ENGINE_ORIGIN}`));
