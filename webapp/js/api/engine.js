// oral-coach v4 · Colab engine client (cross-origin, https://<id>.gradio.live).
// Address + client_token come from oral-hub (GET /api/engine/connection); every request
// carries `Authorization: Bearer <client_token>` and no cookies. The token never goes into a
// URL: SSE is read with fetch() + ReadableStream (sse.js), engine audio is fetched with the
// header and turned into a blob: URL. See docs/protocol.md §5–§6, §9.

import { ApiError, readResponse, request } from "./http.js";
import { openStream } from "./sse.js";

const conn = { url: "", token: "", engineId: "", expiresAt: 0 };
let onUnauthorized = () => {};

export function setEngineHooks({ unauthorized } = {}) { if (unauthorized) onUnauthorized = unauthorized; }

/** Configure from the hub's /api/engine/connection payload. */
export function setConnection(c) {
  conn.url = String(c?.engine_url || "").replace(/\/+$/, "");
  conn.token = c?.client_token || "";
  conn.engineId = c?.engine_id || "";
  conn.expiresAt = c?.expires_at ? Date.parse(c.expires_at) : 0;
}
export function clearConnection() { setConnection(null); }
export const connection = () => ({ ...conn });
export const engineOrigin = () => { try { return new URL(conn.url).origin; } catch (_) { return ""; } };
const auth = () => (conn.token ? { Authorization: `Bearer ${conn.token}` } : {});

async function call(method, path, { body, form, timeoutMs = 20000, raw = false } = {}) {
  if (!conn.url) throw new ApiError(0, "engine_not_connected", "还没有连上对话引擎");
  const init = { method, headers: { Accept: "application/json", ...auth() }, credentials: "omit", mode: "cors", timeoutMs };
  if (form) init.body = form;
  else if (body !== undefined) { init.headers["Content-Type"] = "application/json"; init.body = JSON.stringify(body); }
  const res = await request(conn.url + path, init);
  if (res.status === 401) onUnauthorized();
  if (raw) { if (!res.ok) await readResponse(res); return res; }
  return readResponse(res);
}
const get = (p, o) => call("GET", p, o);
const post = (p, body = {}, o = {}) => call("POST", p, { ...o, body });

export const engine = {
  health: () => get("/avatar/api/health", { timeoutMs: 8000 }),
  /** v3 config + engine_id, capabilities {coach, duplex, assess, help, translate, tts}, limits, active_session. */
  config: () => get("/avatar/api/config"),
  status: () => get("/avatar/api/engine/status"),
  /** “继续练习（重置空闲计时）” — never extends the 2 h hard limit. */
  keepalive: () => post("/avatar/api/engine/keepalive"),
  shutdown: () => post("/avatar/api/engine/shutdown"),
  /** One-time (120 s, purpose “login”) ticket for the engine's own classic page (fallback UI). */
  loginTicket: () => post("/avatar/api/engine/login-ticket"),
  /** Absolute URL on the engine origin for a ticket's login_url. */
  engineUrl: (path) => new URL(path, conn.url).href,
  rtcConfig: () => get("/avatar/api/rtc-config"),
  transcript: () => get("/avatar/api/transcript"),

  sessionStart: (opts) => post("/avatar/api/session/start", opts),
  /** → 202 {review_status:"generating"} | 200 {review_status:"empty"}; shutdown:true = 结束并关闭引擎. */
  sessionFinish: (session_id, shutdown = false) => post("/avatar/api/session/finish", { session_id, shutdown }, { timeoutMs: 30000 }),
  sessionReview: (id) => get(`/avatar/api/session/${encodeURIComponent(id)}/review`),

  coachOpener: () => post("/avatar/api/coach/opener"),
  coachText: (text) => post("/avatar/api/coach/text", { text }, { timeoutMs: 60000 }),
  translate: (text) => post("/avatar/api/translate", { text }, { timeoutMs: 25000 }),
  /** Slow replay: {text, speed 0.5–1.2} → {audio: data:audio/mp4;base64,…, duration_s}. */
  tts: (text, speed = 0.7) => post("/avatar/api/tts", { text, speed, voice: null }, { timeoutMs: 30000 }),
  /** Coach only (Duplex → 409 not_in_duplex). */
  help: (text_zh) => post("/avatar/api/help", text_zh ? { text_zh } : {}, { timeoutMs: 30000 }),
  /** multipart audio + reference_text → {overall, words, validated, srs:{passed|null}, fluency_metrics, …}. */
  assess: (audioBlob, referenceText) => {
    const f = new FormData();
    f.append("audio", audioBlob, audioBlob.type.includes("mp4") ? "a.m4a" : audioBlob.type.includes("ogg") ? "a.ogg" : "a.webm");
    f.append("reference_text", referenceText);
    return call("POST", "/avatar/api/assess", { form: f, timeoutMs: 30000 });
  },

  /** Engine-hosted clip (before the hub has it) → blob: URL (caller revokes). */
  clipBlobUrl: async (sessionId, clipId) => {
    const res = await call("GET", `/avatar/api/session/${encodeURIComponent(sessionId)}/clips/${encodeURIComponent(clipId)}`, { raw: true });
    return URL.createObjectURL(await res.blob());
  },

  offerUrl: (mode) => `${conn.url}/avatar/${mode === "duplex" ? "duplex" : "coach"}/webrtc/offer`,
  authHeaders: auth,

  /** SSE /avatar/api/events with Bearer; handlers get the parsed JSON (type field). */
  events: ({ onMessage, onState }) => openStream({
    url: `${conn.url}/avatar/api/events`,
    headers: () => auth(),
    onMessage,
    onState: (s, info) => { if (s === "unauthorized") onUnauthorized(); onState && onState(s, info); },
  }),
};
