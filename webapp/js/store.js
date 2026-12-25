// oral-coach v4 · app state: login, catalog, user settings (mirrored to localStorage for an
// instant + offline first paint), engine snapshot, connectivity. Pages subscribe for changes.

const LS_KEY = "oc4-state";
const saved = (() => { try { return JSON.parse(localStorage.getItem(LS_KEY) || "{}"); } catch (_) { return {}; } })();
const qs = new URLSearchParams(location.search);

export const DEFAULT_SETTINGS = {
  character: "maple", scenario: "free_talk", level: "B1", speed: 1.0, mode: "coach", view: "bubbles",
  theme: "system", reduce_motion: false, auto_translate: false, zh_help: true, guide_targets: true,
  daily_goal_min: 20, remind_at: "21:30", remind: true, notify_ready: true, hd_textures: false,
};

export const store = {
  authChecked: false,
  setupRequired: false, // hub has no passphrase yet (503 setup_required) → #/setup
  loggedIn: !!saved.loggedIn, // optimistic until /api/me answers
  me: null,
  catalog: saved.catalog || null,
  settings: { ...DEFAULT_SETTINGS, ...(saved.settings || {}) },
  customScenarios: saved.customScenarios || [],
  engine: { state: "off", stage: "queue", progress: 0, eta_s: null, message: "", gpu: "", deadline: null, hub: "unknown" },
  offline: navigator.onLine === false,
  dataCached: false, // last hub read came from the SW cache
  pendingReviews: 0,
  shot: qs.get("shot") === "1", // screenshot mode: freeze clocks/animations for deterministic shots
};

const subs = new Set();
export function subscribe(fn) { subs.add(fn); return () => subs.delete(fn); }
function emit(kind) { subs.forEach((fn) => { try { fn(store, kind); } catch (e) { console.error(e); } }); }

function persist() {
  try {
    const { loggedIn, catalog, settings, customScenarios } = store;
    localStorage.setItem(LS_KEY, JSON.stringify({ loggedIn, catalog, settings, customScenarios }));
  } catch (_) {}
}

export function set(patch, kind = "state") {
  Object.assign(store, patch);
  persist();
  applyRoot();
  emit(kind);
}
export function setSettings(patch) {
  store.settings = { ...store.settings, ...patch };
  persist();
  applyRoot();
  emit("settings");
}
export function setEngine(patch) {
  store.engine = { ...store.engine, ...patch };
  emit("engine");
}

export function applyRoot() {
  const root = document.documentElement;
  const s = store.settings;
  root.dataset.char = s.character;
  if (s.theme === "system") delete root.dataset.theme; else root.dataset.theme = s.theme;
  if (s.reduce_motion) root.dataset.motion = "reduce"; else delete root.dataset.motion;
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.content = getComputedStyle(root).getPropertyValue("--char-primary").trim() || "#C4633F";
}

// ------------------------------------------------------------------ catalog helpers
export const FALLBACK_CHARACTERS = [
  { id: "maple", name: "小枫", name_en: "Maple", renderer: "sprite2d", tagline: "温柔知性的大姐姐，会认真听你把话说完", traits: ["耐心", "爱追问细节", "适合慢热"] },
  { id: "sage", name: "阿青", name_en: "Sage", renderer: "sprite2d", tagline: "冷静自信的效率派，说话干脆，偶尔逗你", traits: ["干脆", "英式口音", "适合面试"] },
  { id: "iris", name: "小鸢", name_en: "Iris", renderer: "sprite2d", tagline: "元气满满、闪闪发光，什么都觉得超有趣", traits: ["元气", "语速快", "适合闲聊"] },
  { id: "tide", name: "小汐", name_en: "小汐", renderer: "live2d", tagline: "调皮懒萌的深海吃货，偶尔小毒舌", traits: ["慢悠悠", "鲸鱼梗", "Live2D"] },
];
export const characters = () => (store.catalog && store.catalog.characters) || FALLBACK_CHARACTERS;
export const charById = (id) => characters().find((c) => c.id === id) || characters()[0];
export const scenarios = () => {
  const base = (store.catalog && store.catalog.scenarios) || [];
  return base;
};
export const scenarioByKey = (key) => {
  const custom = store.customScenarios.find((c) => `custom:${c.id}` === key);
  if (custom) return { key, icon: "wand", title: custom.title, sub: custom.prompt_zh, custom: true, prompt: custom.prompt_zh };
  return scenarios().find((s) => s.key === key) || scenarios()[0] || { key: "free_talk", title: "日常闲聊", icon: "coffee", sub: "" };
};
export const levels = () => (store.catalog && store.catalog.levels) || [
  { key: "A2", label: "A2", hint: "简单句、慢一点、多给提示" }, { key: "B1", label: "B1", hint: "日常话题流畅交流" },
  { key: "B2", label: "B2", hint: "观点表达、自然追问" }, { key: "C1", label: "C1", hint: "地道习语、快速反应" },
];

export const CATEGORY_LABEL = {
  tense: "时态", article: "冠词", collocation: "搭配", chinglish: "中式表达", preposition: "介词",
  agreement: "主谓一致", word_order: "语序", fluency: "流畅度", pron: "发音", other: "其他",
};
