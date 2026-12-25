// oral-coach v4 · contract adapters. The hub/engine wire formats (docs/hub-api.md,
// docs/protocol.md) are mapped here onto the small view-models the pages render, so when an
// interface changes after review only api/ needs to follow — pages never read raw payloads.

const pick = (o, k, d = null) => (o && o[k] != null ? o[k] : d);
const min = (s) => Math.round((Number(s) || 0) / 60);

let catalogRef = null; // set by hub.catalog(): scenario titles, avatar versions
export function setCatalogRef(c) { catalogRef = c; }
export const scenarioTitle = (key, custom) =>
  custom || ((catalogRef && catalogRef.scenarios) || []).find((s) => s.key === key)?.title || key || "";

const SOURCE_LABEL = (src) => {
  if (!src) return "";
  if (typeof src === "string") return src;
  const d = src.date_local ? new Date(`${src.date_local}T00:00:00`) : null;
  const when = d && !isNaN(d) ? `${d.getMonth() + 1} 月 ${d.getDate()} 日` : "";
  return [scenarioTitle(src.scenario), when].filter(Boolean).join(" · ");
};

// ------------------------------------------------------------------ catalog
/** GET /api/catalog → characters with page-friendly names (name, tagline, traits, avatar). */
export function catalog(raw) {
  const chars = (raw.characters || []).map((c) => {
    const av = c.avatar || {};
    const thumb = av.thumb_url || (av.available && av.version && c.renderer === "sprite2d" ? `/api/avatars/${encodeURIComponent(c.id)}/${encodeURIComponent(av.version)}/base.webp` : null);
    return {
      ...c,
      name: c.display_name || c.name || c.id,
      name_en: c.name_en || "",
      tagline: c.tagline_zh || c.tagline || "",
      traits: c.traits || c.tags || [],
      theme: c.theme || {},
      avatar: av.available === false ? { available: false } : { available: true, version: av.version, manifest: av.manifest_url, thumb },
    };
  });
  const scenarios = (raw.scenarios || []).map((s) => ({ ...s, isNew: !!s.is_new }));
  const levels = (raw.levels || []).map((l) => ({ ...l, label: l.label || l.key }));
  return { characters: chars, scenarios, levels, modes: raw.modes || [], vendor: raw.vendor || {}, limits: raw.limits || {} };
}

/** HUB avatar manifest → the v3 public manifest the renderers take (+ kind, credit). */
export function avatarManifest(raw) {
  const credit = raw.credit || "";
  if (raw.live2d || raw.renderer === "live2d") return { kind: "live2d", version: raw.version, credit, ...(raw.live2d || {}) };
  return { kind: "sprite2d", credit, ...(raw.sprite2d || raw), version: raw.version };
}

// ------------------------------------------------------------------ settings
// Hub keys are canonical; the UI uses a few legacy names for the same settings.
const SETTING_ALIASES = { zh_triggers_help: "zh_help", ready_notify: "notify_ready", reminder_time: "remind_at" };
export function settingsIn(raw) {
  const s = { ...(raw.settings || raw) };
  for (const [hubKey, uiKey] of Object.entries(SETTING_ALIASES)) if (hubKey in s) { s[uiKey] = s[hubKey]; delete s[hubKey]; }
  if (s.custom_scenario_id && s.scenario === "custom") s.scenario = `custom:${s.custom_scenario_id}`;
  return s;
}
const HUB_SETTING_KEYS = new Set(["character", "scenario", "mode", "level", "speed", "view", "auto_translate", "zh_triggers_help", "guide_targets",
  "daily_goal_min", "reminder_time", "theme", "reduce_motion", "ready_notify", "custom_scenario_id"]);
export function settingsOut(patch) {
  const out = {};
  for (const [k, v] of Object.entries(patch)) {
    const hubKey = Object.entries(SETTING_ALIASES).find(([, ui]) => ui === k)?.[0] || k;
    if (hubKey === "scenario" && typeof v === "string" && v.startsWith("custom:")) { out.scenario = "custom"; out.custom_scenario_id = v.slice(7); continue; }
    if (HUB_SETTING_KEYS.has(hubKey)) out[hubKey] = v;
  }
  return out; // local-only keys (hd_textures, remind) stay on this device
}

// ------------------------------------------------------------------ sessions
export function sessionRow(s) {
  return {
    session_id: s.id || s.session_id,
    character: s.character, scenario: s.scenario,
    scenario_title: scenarioTitle(s.scenario, s.custom_title),
    started_at: s.started_at, duration_s: s.duration_s, mode: s.mode, level: s.level, words: s.words,
    errors: pick(s, "error_count"), score: pick(s, "overall"), band: pick(s, "ielts_band"),
    status: s.status, pron_validated: !!s.pron_validated,
  };
}

export function sessions(raw) {
  const items = (raw.items || []).map(sessionRow);
  return { items, next_cursor: raw.next_cursor || null, pending_sync: items.filter((x) => x.status === "partial") };
}

/** GET /api/sessions/{id} → {review (PROTOCOL §7), status, hub_saved, audio map, shadows}. */
export function sessionDetail(raw) {
  const R = raw.review || {};
  // A sentence's SRS card id (for shadowing self-ratings) — hub may attach it per sentence.
  const itemBySentence = raw.items_by_sentence || {};
  R.sentences = (R.sentences || []).map((s) => ({ ...s, item_id: s.item_id || itemBySentence[s.id] || null }));
  return {
    session_id: raw.id || R.session_id,
    status: raw.status === "partial" ? "partial" : "ready",
    hub_saved: true,
    source: raw.source || "hub",
    review: R,
    audio: raw.audio || {},
    shadows: raw.shadows || [],
    scenario_title: scenarioTitle(R.scenario, raw.custom_title || R.custom_title),
    character: R.character, scenario: R.scenario, mode: R.mode, level: R.level, started_at: R.started_at, duration_s: R.duration_s,
  };
}

// ------------------------------------------------------------------ home
export function home(raw) {
  const t = raw.today || {};
  const week = raw.week || [];
  const goal = t.goal_min || 20;
  const srs = raw.srs || {};
  const recent = (raw.recent_sessions || []).map(sessionRow);
  const streak = raw.streak || {};
  return {
    today: {
      goal_min: goal, done_min: min(t.practice_s), streak: streak.current || 0, best_streak: streak.longest || 0,
      week: week.map((d) => Math.min(1, (Number(d.practice_s) || 0) / 60 / goal)),
      today_index: week.length ? week.length - 1 : undefined,
      week_days: week.map((d) => d.date),
    },
    first_day: !recent.length && !streak.longest && !srs.due_error && !srs.due_vocab,
    due: {
      error: srs.due_error || 0, vocab: srs.due_vocab || 0,
      minutes: srs.est_minutes,
      peek: srs.preview && srs.preview.original ? { said: srs.preview.original, prompt_zh: srs.preview.prompt_zh } : null,
    },
    targets: (raw.targets || []).map((x) => ({ item_id: x.item_id, expression: x.expression, natural: x.natural, prompt_zh: x.prompt_zh })),
    recent,
    pending_sync: raw.pending_sync || { sessions: 0 },
  };
}

// ------------------------------------------------------------------ SRS
export function card(c) {
  const type = c.item_type === "vocab" ? "vocab" : "error";
  return {
    ...c,
    item_id: c.id, type,
    said: c.original || null,
    category: (c.categories || [])[0] || null,
    ex: c.example_en || null,
    source: SOURCE_LABEL(c.source),
    word: c.word || c.expression || null,
  };
}

export function srsSummary(raw) {
  const by = raw.by_type || {};
  const order = ["new", "learning", "review", "mastered"];
  const counts = (o) => order.map((k) => (o && o[k]) || 0);
  const recent = (raw.recent || []).map(card);
  const due = raw.due || {};
  return {
    due: { error: due.error || 0, vocab: due.vocab || 0, total: due.total || 0 },
    total: { error: counts(by.error).reduce((a, b) => a + b, 0), vocab: counts(by.vocab).reduce((a, b) => a + b, 0) },
    mastery: { error: counts(by.error), vocab: counts(by.vocab) },
    minutes: { error: raw.est_minutes, vocab: raw.est_minutes },
    recent: { error: recent.filter((x) => x.type === "error"), vocab: recent.filter((x) => x.type === "vocab") },
    tomorrow_due: raw.tomorrow_due || 0,
  };
}

export const srsDue = (raw) => ({ items: (raw.items || []).map(card), total_due: raw.total_due || 0 });

/** POST /api/srs/reviews → review_ids the hub is done with (applied, duplicate or rejected). */
export function reviewsAck(raw, sent) {
  if (Array.isArray(raw?.results)) return raw.results.filter((r) => ["applied", "duplicate", "rejected"].includes(r.status)).map((r) => r.review_id);
  return sent.map((r) => r.review_id);
}

// ------------------------------------------------------------------ stats
const CEFR = ["A1", "A2", "B1", "B2", "C1", "C2"];
/** "B1+" → 2.5 on the A1…C2 = 0…6 scale (mark sits inside the band). */
function cefrValue(label) {
  if (!label) return null;
  const m = String(label).match(/^([ABC][12])([+-]?)/);
  if (!m) return null;
  const i = CEFR.indexOf(m[1]);
  return i < 0 ? null : i + (m[2] === "+" ? 0.75 : m[2] === "-" ? 0.25 : 0.5);
}

export function statsOverview(raw, range) {
  const days = range === "7d" ? 7 : range === "all" ? null : 30;
  return {
    enough_data: raw.enough_data !== false && (raw.sessions == null || raw.sessions > 0 || (raw.streak && raw.streak.longest > 0)),
    week: {
      minutes: min(raw.practice_s),
      minutes_delta_pct: raw.practice_change_pct ?? null,
      words: raw.words || 0,
      words_delta_pct: raw.words_prev ? ((raw.words - raw.words_prev) / raw.words_prev) * 100 : null,
      days,
    },
    sessions: raw.sessions || 0,
    streak: raw.streak?.current || 0, best_streak: raw.streak?.longest || 0,
    cefr: raw.cefr?.estimate || null,
  };
}
export const statsDaily = (raw) => ({ goal_min: raw.goal_min || 20, days: (raw.days || []).map((d) => ({ date: d.date, minutes: min(d.practice_s) })) });
export const statsCalendar = (raw) => ({ goal_min: raw.goal_min || 20, days: (raw.days || []).map((d) => ({ date: d.date, minutes: min(d.practice_s), level: d.level })) });

const CAT_ZH = { tense: "时态", article: "冠词", collocation: "搭配", chinglish: "中式表达", preposition: "介词", agreement: "主谓一致", word_order: "语序", fluency: "流畅度", other: "其他" };
/** 9 categories × N weeks → the 4 most frequent (palette has 4 series), design order kept. */
export function statsErrors(raw) {
  const weeks = raw.weeks || [];
  const cats = raw.categories || Object.keys(CAT_ZH);
  const total = (k) => weeks.reduce((a, w) => a + ((w.per100 || {})[k] || 0), 0);
  const top = cats.filter((k) => k !== "other").map((k) => [k, total(k)]).filter(([, v]) => v > 0)
    .sort((a, b) => b[1] - a[1]).slice(0, 4).map(([k]) => k).sort((a, b) => cats.indexOf(a) - cats.indexOf(b));
  const label = (iso) => { const d = new Date(`${iso}T00:00:00`); return isNaN(d) ? iso : `${d.getMonth() + 1}/${d.getDate()}`; };
  const series = top.map((k) => ({ key: k, label: CAT_ZH[k] || k, values: weeks.map((w) => Number(((w.per100 || {})[k] || 0).toFixed(1))) }));
  let insight = raw.insight_zh || "";
  if (!insight && series.length && weeks.length > 1) {
    const ch = series.map((s) => ({ s, d: s.values.at(-1) - s.values[0] })).sort((a, b) => a.d - b.d);
    const best = ch[0], worst = ch.at(-1);
    insight = `${best.s.label}错误 ${weeks.length} 周里${best.d < 0 ? `降了 ${Math.abs(best.d).toFixed(1)}` : "基本持平"}（每百词）${worst.d > 0.2 ? `；${worst.s.label}有回升，下次对话会多引导` : ""}。`;
  }
  return { weeks: weeks.map((w) => label(w.week_start)), series, insight_zh: insight };
}

export function statsCefr(raw) {
  const now = raw.current || null;
  const v = cefrValue(now);
  const nextIdx = v == null ? null : Math.min(5, Math.floor(v) + 1);
  const hist = (raw.history || []).map((h) => {
    const m = String(h.month || "").match(/-(\d{2})$/);
    return { month: m ? `${Number(m[1])} 月` : h.month, label: h.cefr };
  });
  return { now, value: v, next: v == null || v >= 5.9 ? null : CEFR[nextIdx], pct: v == null ? 0 : Math.round((v - Math.floor(v)) * 100), history: hist, estimated: raw.estimated !== false };
}

export function statsFluency(raw) {
  const w = (raw.weeks || []).filter((x) => x.sessions);
  return { wpm: w.map((x) => Math.round(x.wpm || 0)), fillers: w.map((x) => Number((x.fillers_per100 || 0).toFixed(1))) };
}

// ------------------------------------------------------------------ dictionary
export function dict(raw) {
  const ex = (raw.examples || [])[0];
  return {
    word: raw.word, lemma: raw.lemma,
    ipa: raw.ipa || "", pos: (raw.pos || []).join(" "),
    zh: (raw.zh || []).join("；"),
    ex: ex ? ex.en : (raw.en || [])[0] || "",
    cefr: raw.cefr || (raw.tags || []).find((t) => /^(cet4|cet6|ielts|toefl)$/.test(t))?.toUpperCase() || null,
    in_vocab: !!raw.in_vocab,
  };
}
