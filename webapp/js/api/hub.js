// oral-coach v4 · oral-hub client (same origin). Every call to the hub goes through here, so
// when docs/hub-api.md changes only this file (and engine.js) needs to follow.
//
// Conventions:
//   * cookie session (SameSite=Lax, HttpOnly) — sent automatically, same origin;
//   * every mutating request carries `X-Requested-With: oral-hub` (CSRF guard) and JSON;
//   * login state comes from GET /api/me (401 → logged out); the shell itself is public;
//   * a 401 anywhere fires onUnauthorized (the app clears private caches → login page).
//   * offline: GETs may be answered by the service worker from cache, flagged by the
//     `X-OC-Cache: hit` response header → result.__cached = true (read-only mode).

import { ApiError, readResponse, request } from "./http.js";
import * as A from "./adapt.js";

const XRW = { "X-Requested-With": "oral-hub" };
let onUnauthorized = () => {};
let onCacheState = () => {};
let onSetupRequired = () => {};
export function setHubHooks({ unauthorized, cacheState, setupRequired } = {}) {
  if (unauthorized) onUnauthorized = unauthorized;
  if (cacheState) onCacheState = cacheState;
  if (setupRequired) onSetupRequired = setupRequired;
}

const enc = encodeURIComponent;
function qs(params) {
  const p = Object.entries(params || {}).filter(([, v]) => v !== undefined && v !== null && v !== "");
  return p.length ? "?" + p.map(([k, v]) => `${enc(k)}=${enc(v)}`).join("&") : "";
}

async function call(method, path, { body, form, query, timeoutMs, raw = false, quiet401 = false } = {}) {
  const init = { method, headers: { Accept: "application/json" }, credentials: "same-origin", timeoutMs };
  if (method !== "GET" && method !== "HEAD") Object.assign(init.headers, XRW);
  if (form) init.body = form; // multipart: browser sets the boundary
  else if (body !== undefined) { init.headers["Content-Type"] = "application/json"; init.body = JSON.stringify(body); }
  const res = await request(path + qs(query), init);
  if (res.status === 401 && !quiet401) onUnauthorized();
  let data;
  try {
    if (raw) { if (!res.ok) await readResponse(res); return res; }
    data = await readResponse(res);
  } catch (e) {
    // First run: the hub has no passphrase yet → every other /api/* answers 503 setup_required.
    if (e instanceof ApiError && e.code === "setup_required") onSetupRequired();
    throw e;
  }
  const cached = res.headers.get("x-oc-cache") === "hit";
  if (method === "GET") onCacheState(path, cached);
  if (data && typeof data === "object" && cached) Object.defineProperty(data, "__cached", { value: true });
  return data;
}
const get = (p, o) => call("GET", p, o);
const post = (p, body, o = {}) => call("POST", p, { ...o, body });
const put = (p, body, o = {}) => call("PUT", p, { ...o, body });
const del = (p, o) => call("DELETE", p, o);

const then = (p, fn) => p.then((d) => keepCached(d, fn(d)));
/** Adapters return new objects: carry the SW "served from cache" flag across. */
function keepCached(src, out) {
  if (src && src.__cached && out && typeof out === "object") Object.defineProperty(out, "__cached", { value: true });
  return out;
}

export const hub = {
  // ---------------------------------------------------------------- auth (docs/hub-api.md §1)
  /** → {user, today, features, …}; throws ApiError(401) when logged out. Never cached by the SW. */
  me: () => get("/api/me", { quiet401: true }),
  /** 401 {error:{code:"bad_password", remaining}}; 429 {error:{retry_after}}. */
  login: (password, remember = true) => post("/api/auth/login", { password, remember }, { quiet401: true }),
  logout: () => post("/api/auth/logout", {}),
  /** First-run setup (public): → {setup_required, code_expires_at, min_length}. */
  setupStatus: () => get("/api/setup/status"),
  /** {code, password, password2} → 200 + cookie (signed in). 401 bad_code{remaining} / code_expired,
   *  400 invalid_password, 409 already_set, 429 rate_limited{retry_after}. */
  setup: ({ code, password, password2 }) => post("/api/setup", { code, password, password2 }, { quiet401: true }),
  /** {current, password, password2} → {signed_out_sessions}. 401 bad_password{remaining},
   *  400 invalid_password, 409 password_managed_by_env, 429 rate_limited. */
  changePassword: ({ current, password, password2 }) => post("/api/auth/password", { current, password, password2 }, { quiet401: true }),

  // ---------------------------------------------------------------- catalog & settings (§2)
  catalog: () => then(get("/api/catalog"), (d) => { const c = A.catalog(d); A.setCatalogRef(c); return c; }),
  settings: () => then(get("/api/settings"), A.settingsIn),
  /** Partial update; UI keys are mapped to hub keys, device-only keys are dropped. */
  saveSettings: (patch) => {
    const out = A.settingsOut(patch);
    return Object.keys(out).length ? put("/api/settings", out).then(A.settingsIn) : Promise.resolve(null);
  },
  customScenarios: () => get("/api/scenarios/custom").then((d) => d.items || []),
  /** {title, prompt_zh, level} — text only; no live opener preview. */
  saveCustomScenario: (s) => post("/api/scenarios/custom", s),
  updateCustomScenario: (id, s) => put(`/api/scenarios/custom/${enc(id)}`, s),
  deleteCustomScenario: (id) => del(`/api/scenarios/custom/${enc(id)}`),

  // ---------------------------------------------------------------- home & sessions (§3, §4)
  home: () => then(get("/api/me/home"), A.home),
  sessions: ({ cursor, limit = 20 } = {}) => then(get("/api/sessions", { query: { cursor, limit } }), A.sessions),
  /** Structured review (PROTOCOL §7) + audio map; 404 while the engine is still writing it. */
  session: (id) => then(get(`/api/sessions/${enc(id)}`), A.sessionDetail),
  deleteSession: (id) => del(`/api/sessions/${enc(id)}`),
  /** Hub audio is played straight from this URL (M4A/AAC, Range supported). */
  audioUrl: (sessionId, clipId) => `/api/sessions/${enc(sessionId)}/audio/${enc(clipId)}`,
  /**
   * Shadowing result (multipart: meta JSON + optional audio). scores = the engine's assess
   * result or null when the engine is off. → {ok, clip_id, srs:{applied, rating, reason}};
   * idempotent by review_id. The hub itself records “good” when validated && overall ≥ 80.
   */
  saveShadow: (sessionId, { reviewId, sentenceId, itemId = null, scores = null, audio }) => {
    const f = new FormData();
    f.append("meta", JSON.stringify({
      review_id: reviewId, sentence_id: sentenceId, item_id: itemId, answered_at: new Date().toISOString(),
      scores: scores ? { overall: scores.overall ?? null, validated: !!scores.validated, srs_passed: scores.srs ? scores.srs.passed ?? null : null } : null,
    }));
    if (audio) f.append("audio", audio, audio.type && audio.type.includes("mp4") ? "shadow.m4a" : "shadow.webm");
    return call("POST", `/api/sessions/${enc(sessionId)}/shadow`, { form: f });
  },

  // ---------------------------------------------------------------- SRS (§5)
  srsDue: ({ type = "all", limit = 50 } = {}) => then(get("/api/srs/due", { query: { type, limit } }), A.srsDue),
  srsSummary: () => then(get("/api/srs/summary"), A.srsSummary),
  srsItems: ({ type, state, cursor, limit = 50 } = {}) => get("/api/srs/items", { query: { type, state, cursor, limit } }).then((d) => ({ ...d, items: (d.items || []).map(A.card) })),
  /** → [{item_id, expression, prompt_zh, natural}] for the next call's guidance. */
  srsTargets: (limit = 3) => get("/api/srs/targets", { query: { limit } }).then((d) => d.targets || d.items || []),
  /** Batch upload of offline ratings → review_ids the hub is done with (drop them locally). */
  srsReviews: (reviews) => post("/api/srs/reviews", { reviews }).then((d) => A.reviewsAck(d, reviews)),
  /** {word, zh?, ipa?, pos?, example_en?, source_session_id?, source: dict|help|manual}. */
  addVocab: (v) => post("/api/vocab", v),
  deleteSrsItem: (id) => del(`/api/srs/items/${enc(id)}`),

  // ---------------------------------------------------------------- stats (§6)
  stats: {
    overview: (range = "30d") => then(get("/api/stats/overview", { query: { range } }), (d) => A.statsOverview(d, range)),
    daily: (days = 14) => then(get("/api/stats/daily", { query: { days } }), A.statsDaily),
    errors: (weeks = 8) => then(get("/api/stats/errors", { query: { weeks } }), A.statsErrors),
    calendar: (weeks = 18) => then(get("/api/stats/calendar", { query: { weeks } }), A.statsCalendar),
    cefr: () => then(get("/api/stats/cefr"), A.statsCefr),
    fluency: (weeks = 8) => then(get("/api/stats/fluency", { query: { weeks } }), A.statsFluency),
  },

  // ---------------------------------------------------------------- dictionary, recordings, export (§7, §9, §10)
  dict: (word) => then(get(`/api/dict/${enc(String(word).toLowerCase())}`), A.dict),
  exportUrl: () => "/api/export",
  recordingsUsage: () => get("/api/recordings/usage"),
  /** Deletes only the user's own recordings (user + shadow); native audio stays. */
  deleteRecordings: (before) => del("/api/recordings", { query: { before } }),
  sync: () => get("/api/sync"),
  syncOutbox: () => post("/api/sync/outbox", {}),

  // ---------------------------------------------------------------- engine control (§11)
  /** 202 {engine_id, state, stage, existing}; busy / approval_required arrive in the status. */
  engineStart: () => post("/api/engine/start", {}),
  /** Snapshot (state, stage, progress, eta_s, stages[], message, gpu, deadline, hard_remaining_s, busy, error, …). */
  engineStatus: () => get("/api/engine/status"),
  /** SSE path for openStream (same frame format as the engine; first frame = snapshot). */
  engineEventsUrl: "/api/engine/events",
  /** → {engine_id, engine_url, client_token, expires_at, capabilities}. Memory only; never cached. */
  engineConnection: () => get("/api/engine/connection"),
  engineStop: () => post("/api/engine/stop", { reason: "user" }),
  /** Manual notebook: only the URL and engine_id — the hub derives the client token. */
  engineManual: (engine_url, engine_id) => post("/api/engine/manual", { engine_url, engine_id }),

  // ---------------------------------------------------------------- avatars (§8, behind login)
  avatarManifestUrl: (char) => `/api/avatars/${enc(char)}/manifest.json`,
  /** → v3-shaped manifest {kind: sprite2d|live2d, …, credit}; URLs absolute on the hub. */
  avatarManifest: (char, url) => get(url || `/api/avatars/${enc(char)}/manifest.json`).then(A.avatarManifest),
};

export { ApiError };
