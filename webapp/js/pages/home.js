// 首页：选角色、选场景（难度/语速/模式）、引擎状态、今日目标与打卡、待复习入口、最近复盘。
// Works without the engine. Data: GET /api/me/home (+ catalog/settings already in the store).

import { icon } from "../icons.js";
import { store, setSettings, subscribe, characters, charById, scenarios, scenarioByKey, levels, set } from "../store.js";
import { engineReady } from "../engine_ctl.js";
import { hub } from "../api/index.js";
import { call } from "../call/session.js";
import { AvatarStage } from "../stage/avatar.js";
import { $, $$, esc, avatarThumb, releaseThumbs, engineCard, engineChip, ring, openLayer, closeLayer, toast, emptyArt, dayLabel } from "../ui.js";

let homeCache = null; // last /api/me/home payload (instant re-render when coming back)

function greeting() {
  const h = new Date().getHours();
  return h < 6 ? "夜深了" : h < 11 ? "早上好" : h < 14 ? "中午好" : h < 18 ? "下午好" : "晚上好";
}

function heroHtml() {
  const c = charById(store.settings.character);
  return `
  <section class="hero" aria-label="选择陪练角色">
    <div class="hero-stage" id="hero-stage"><div class="hero-aura"></div></div>
    <div class="hero-top">
      <div class="hero-name"><span class="t-caps" style="color:inherit;opacity:.7">今天陪你练</span>
        <h2>${esc(c.name)}</h2><p>${esc(c.tagline)}</p>
        <div class="row wrap" style="--gap:6px;margin-top:8px">${(c.traits || []).map((t) => `<span class="chip sm glass">${esc(t)}</span>`).join("")}</div>
      </div>
    </div>
    <div class="char-picker" role="radiogroup" aria-label="角色">
      ${characters().map((ch) => `<button class="char-pick" role="radio" aria-checked="${ch.id === c.id}" data-char="${ch.id}" aria-label="${esc(ch.name)}">
        ${avatarThumb(ch.id, 52)}<span>${esc(ch.name)}</span></button>`).join("")}
    </div>
  </section>`;
}

function scenarioHtml() {
  const s = store.settings;
  const lv = levels();
  const all = [...scenarios().filter((x) => x.key !== "custom"), ...store.customScenarios.map((x) => ({ key: `custom:${x.id}`, icon: "wand", title: x.title, sub: x.prompt_zh, mine: true }))];
  const custom = scenarios().find((x) => x.key === "custom") || { key: "custom", icon: "wand", title: "自定义场景", sub: "一句话描述你想练的", isNew: true };
  return `
  <section class="section" aria-labelledby="sc-h">
    <div class="section-head"><h2 id="sc-h">练什么</h2><span class="t-xs t-3">${all.length} 个场景</span></div>
    <div class="scenarios" role="radiogroup" aria-label="场景">
      ${[...all, custom].map((x) => `<button class="scenario" role="radio" aria-checked="${x.key === s.scenario}" data-scenario="${esc(x.key)}">
        <span class="sc-ico">${icon(x.icon || "scenario")}</span>
        <span class="sc-text"><span class="sc-title">${esc(x.title)}${x.isNew ? '<span class="new-tag">新</span>' : ""}${x.mine ? '<span class="new-tag">我的</span>' : ""}</span><span class="sc-sub">${esc(x.sub || "")}</span></span>
      </button>`).join("")}
    </div>
    <div class="tune card">
      <div class="tune-row"><span class="tune-label">模式</span>
        <div class="seg" role="group" aria-label="模式">
          <button data-mode="coach" aria-pressed="${s.mode === "coach"}">${icon("bubbles")}Coach 分段</button>
          <button data-mode="duplex" aria-pressed="${s.mode === "duplex"}">${icon("bolt")}Duplex 全双工</button>
        </div></div>
      <p class="tune-hint">${s.mode === "coach" ? "说完停顿她再回；对话中不纠错，结束统一复盘。支持帮我说、点句翻译。" : "像真人电话一样随时抢话打断，练反应速度；帮我说不可用，翻译在复盘里。"}</p>
      <div class="tune-row"><span class="tune-label">难度</span>
        <div class="seg" role="group" aria-label="难度">${lv.map((l) => `<button data-level="${l.key}" aria-pressed="${s.level === l.key}" title="${esc(l.hint)}">${l.label}</button>`).join("")}</div></div>
      <p class="tune-hint">${esc((lv.find((l) => l.key === s.level) || lv[1]).hint)}</p>
      <div class="tune-row"><span class="tune-label">语速</span>
        <div class="slider grow"><input type="range" min="0.8" max="1.2" step="0.05" value="${s.speed}" aria-label="她的语速" data-speed style="--pct:${((s.speed - 0.8) / 0.4) * 100}%">
        <div class="slider-ticks"><span>0.8× 慢</span><span data-speed-val>${Number(s.speed).toFixed(2)}×</span><span>1.2× 快</span></div></div></div>
    </div>
  </section>`;
}

function ctaHtml() {
  const s = store.settings;
  const c = charById(s.character);
  const sc = scenarioByKey(s.scenario);
  const ready = engineReady();
  const st = store.engine.state;
  const inCall = call.active;
  return `<div class="cta-dock" data-slot="cta">
    <div class="cta-inner">
      <div class="cta-meta"><span class="t-sm" style="font-weight:640">${esc(sc.title)} · ${esc(s.level)} · ${s.mode === "coach" ? "Coach" : "Duplex"}</span>
        <span class="t-xs t-3">${inCall ? "通话进行中，点右边回去" : ready ? `和 ${esc(c.name)} 视频通话` : st === "starting" || st === "warming" ? "引擎启动中，好了会通知你" : "需要先启动对话引擎（约 8 分钟）"}</span></div>
      ${inCall
        ? `<a class="btn btn-primary btn-lg" href="#/call">${icon("phone")}回到通话</a>`
        : ready
          ? `<a class="btn btn-primary btn-lg" href="#/call?fresh=1" data-start>${icon("phone")}开始通话</a>`
          : st === "starting" || st === "warming"
            ? `<button class="btn btn-primary btn-lg" data-action="engine-sheet"><span class="spin"></span>查看进度</button>`
            : `<button class="btn btn-primary btn-lg" data-action="engine-start" ${st === "stopping" ? "disabled" : ""}>${icon("power")}${st === "stopping" ? "关机中" : "启动引擎"}</button>`}
    </div></div>`;
}

function todayHtml(h) {
  if (!h) return `<section class="card card-lg today"><div class="skeleton" style="height:76px"></div><div class="skeleton" style="height:44px;margin-top:16px"></div></section>`;
  const t = h.today || {};
  const goal = t.goal_min || store.settings.daily_goal_min || 20;
  const done = Math.min(goal, Math.round(t.done_min || 0));
  const names = ["日", "一", "二", "三", "四", "五", "六"];
  // the hub sends the last 7 days, today last: label each one by its own date
  const days = t.week_days?.length === 7 ? t.week_days.map((d) => names[new Date(`${d}T00:00:00`).getDay()]) : [...names.slice(1), names[0]];
  const todayIdx = t.today_index ?? ((new Date().getDay() + 6) % 7);
  const first = !t.streak && !t.done_min && h.first_day;
  return `<section class="card card-lg today">
    <div class="row" style="--gap:16px">
      ${ring(done, { size: 76, stroke: 9, max: goal, label: `<span><b class="t-num" style="font-size:20px">${done}</b><span class="t-xs t-3">/${goal} 分</span></span>` })}
      <div class="grow">
        <div class="t-h3">今日目标</div>
        <div class="t-sm t-2">${first ? `第一天：说满 ${goal} 分钟就点亮打卡` : done >= goal ? "今天的目标完成了" : `再说 ${goal - done} 分钟就完成`}</div>
        <div class="streak"><span class="flame">${icon("flame")}</span><b class="t-num">${t.streak || 0}</b> 天连续打卡${t.best_streak ? `<span class="t-3 t-xs">· 最长 ${t.best_streak}</span>` : ""}</div>
      </div>
    </div>
    <div class="week">${days.map((d, i) => {
      const v = (t.week || [])[i] || 0;
      return `<div class="wd ${v >= 1 ? "full" : v > 0 ? "part" : ""} ${i === todayIdx ? "today" : ""}"><span class="wd-dot" style="--v:${Math.round(Math.min(1, v) * 100)}%">${v >= 1 ? icon("check") : ""}</span><span>${d}</span></div>`;
    }).join("")}</div>
  </section>`;
}

function dueHtml(h) {
  if (!h) return `<section class="card card-lg"><div class="skeleton" style="height:64px"></div></section>`;
  const d = h.due || {};
  if (!d.error && !d.vocab && !d.total_items) {
    return `<section class="card card-lg due empty-due">
      <div class="row"><span class="due-ico">${icon("cards")}</span><div class="grow"><div class="t-h3">${h.first_day ? "错题本还是空的" : "今天没有要复习的"}</div>
      <div class="t-sm t-2">${h.first_day ? "聊完一次，说错的句子和新词会自动整理进来，按遗忘曲线提醒你复习。" : "按遗忘曲线安排，到期了会出现在这里。"}</div></div></div></section>`;
  }
  return `<a class="card card-lg due tappable" href="#/practice/run">
    <div class="row"><span class="due-ico">${icon("cards")}</span>
      <div class="grow"><div class="t-h3">复习 ${d.error || 0} 条错题 · ${d.vocab || 0} 个生词</div><div class="t-sm t-2">约 ${Math.max(1, Math.round(d.minutes || ((d.error || 0) * 0.5 + (d.vocab || 0) * 0.25)))} 分钟 · 引擎没开也能复习</div></div>
      <span class="icon-btn" aria-hidden="true">${icon("chevronRight")}</span></div>
    ${d.peek ? `<div class="due-peek"><span class="t-xs t-3">你说过</span><s class="t-en">${esc(d.peek.said)}</s>${icon("arrowRight")}<span class="t-xs t-3">说说看？</span></div>` : ""}
  </a>`;
}

function targetsHtml(h) {
  if (!h || !(h.targets || []).length) return "";
  return `<section class="card card-lg targets">
    <div class="row between"><div class="t-h3">${icon("target")}这次她会引导你用上</div><span class="t-xs t-3">来自错题本</span></div>
    <ul class="target-list">${h.targets.map((x) => `<li><span class="t-en tx">${esc(x.expression)}</span>${x.from ? `<span class="t-xs t-3">替换「${esc(x.from)}」</span>` : ""}</li>`).join("")}</ul>
    <p class="t-xs t-3">对话里她会自然地创造机会让你说出这些表达，复盘时会标出用上了几个。</p>
  </section>`;
}

export function sessionRow(s, size = 40) {
  const score = s.band != null ? `Band ${Number(s.band).toFixed(1)}` : s.score != null ? s.score : "";
  const tone = s.band != null ? "" : s.score >= 75 ? "good" : "warn";
  const pending = s.status === "generating" || s.status === "partial" || s.hub_saved === false;
  return `<a class="list-row" href="#/review/${encodeURIComponent(s.session_id)}">${avatarThumb(s.character, size)}
    <div class="main"><div class="title">${esc(s.scenario_title || s.scenario)}</div><div class="sub">${dayLabel(s.started_at)} · ${Math.max(1, Math.round((s.duration_s || 0) / 60))} 分钟 · ${s.mode === "duplex" ? "Duplex" : "Coach"}${s.errors != null ? ` · ${s.errors} 处可改进` : ""}</div></div>
    <div class="trail">${pending ? `<span class="chip sm warn">${icon("cloudOff")}${s.status === "generating" ? "生成中" : "复盘未完成"}</span>` : score !== "" ? `<span class="score-pill ${tone}" title="估计分">${score}</span>` : ""}${icon("chevronRight")}</div></a>`;
}

function recentHtml(h) {
  if (!h) return `<section class="section"><div class="section-head"><h2>最近复盘</h2></div><div class="skeleton" style="height:180px"></div></section>`;
  if (!(h.recent || []).length) {
    return `<section class="section"><div class="section-head"><h2>最近复盘</h2></div>
      <div class="card empty" style="padding:28px 20px">${emptyArt()}<h3>还没有对话记录</h3><p>第一次通话结束后，这里会出现带打分和逐句改写的复盘。</p></div></section>`;
  }
  return `<section class="section"><div class="section-head"><h2>最近复盘</h2><a class="t-sm t-accent" href="#/history">全部</a></div>
    <div class="card list" style="padding:0 16px">${h.recent.slice(0, 3).map((s) => sessionRow(s)).join("")}</div></section>`;
}

export function mount(el) {
  let h = homeCache;
  let stage = null;
  let io = null;

  const draw = () => {
    el.innerHTML = `<div class="page home">
      <header class="page-head home-head">
        <div class="lead"><div><div class="t-sm t-3 show-desktop">${greeting()}</div><h1 class="t-page">今天想聊点什么？</h1></div></div>
        <div class="row head-tools" style="--gap:8px"><span class="t-sm t-3 hide-desktop">${greeting()}</span><span class="grow hide-desktop"></span><span data-slot="chip">${engineChip()}</span>
          <button class="icon-btn filled hide-desktop" data-action="settings" aria-label="设置">${icon("settings")}</button></div>
      </header>
      ${h && h.__cached ? `<div class="notice" style="margin-bottom:12px">${icon("cloudOff")}<span>显示的是离线缓存，联网后自动刷新</span></div>` : ""}
      <div class="home-grid">
        <div class="home-main">
          ${heroHtml()}
          <div class="hide-desktop" data-slot="engine-m" style="margin-top:16px">${engineReady() ? "" : engineCard({ compact: true })}</div>
          ${scenarioHtml()}
          ${ctaHtml()}
        </div>
        <aside class="home-side">
          <div class="show-desktop" data-slot="engine-d">${engineCard()}</div>
          ${todayHtml(h)}
          ${dueHtml(h)}
          ${targetsHtml(h)}
          ${recentHtml(h)}
        </aside>
      </div>
    </div>`;
    mountStage();
    watchDock();
  };

  // The avatar pack is big (≈5 MB sprites / Live2D model): never on the critical path.
  const mountStage = () => {
    if (stage) stage.dispose();
    const host = $("#hero-stage", el);
    if (!host) return;
    const wide = innerWidth >= 1024;
    stage = new AvatarStage(host, store.settings.character, {
      deferMs: document.readyState === "complete" ? 60 : 700,
      layout: { pad_top: wide ? 24 : 18, pad_bottom: wide ? 96 : 92, portrait_pad_bottom: 92, x: wide ? 0.72 : 0.7, scale: wide ? 1.08 : 1.06 },
    });
    host.classList.add("loading");
    stage.ready.then((k) => { host.classList.remove("loading"); if (k === "sprite2d" || k === "live2d") releaseThumbs(); if (k !== "disposed") stage.setEmotion("happy"); });
  };

  // Fix: the floating start bar must never sit on top of tappable things.
  // Phone: it is a solid strip docked above the tab bar (content scrolls under it like under
  // the tab bar, and the page reserves its height at the bottom). While the inline engine card
  // — whose buttons do the same thing — is on screen, the strip tucks away entirely.
  const watchDock = () => {
    if (io) io.disconnect();
    const dock = $('[data-slot="cta"]', el);
    const card = $('[data-slot="engine-m"] .engine-card', el);
    if (!dock) return;
    if (!card || innerWidth >= 1024 || !("IntersectionObserver" in self)) { dock.classList.remove("tucked"); return; }
    io = new IntersectionObserver((ents) => { dock.classList.toggle("tucked", ents[0].isIntersecting); }, { threshold: 0, rootMargin: "0px 0px -8px 0px" });
    io.observe(card);
    const r = card.getBoundingClientRect();
    dock.classList.toggle("tucked", r.top < innerHeight && r.bottom > 0);
  };

  const refreshEngine = () => {
    $$('[data-slot="chip"]', el).forEach((n) => { n.innerHTML = engineChip(); });
    const d = $('[data-slot="engine-d"]', el);
    if (d) d.innerHTML = engineCard();
    const m = $('[data-slot="engine-m"]', el);
    if (m) m.innerHTML = engineReady() ? "" : engineCard({ compact: true });
    const cta = $('[data-slot="cta"]', el);
    if (cta) cta.outerHTML = ctaHtml();
    const sheetCard = document.querySelector('.sheet [data-slot="engine-card"]');
    if (sheetCard) sheetCard.innerHTML = engineCard();
    watchDock();
  };

  const load = () => hub.home().then((d) => { h = homeCache = d; if (el.isConnected) { const y = scrollY; draw(); scrollTo(0, y); } }).catch((e) => {
    if (!h && el.isConnected) toast(e.offline ? "离线中，部分内容需要联网" : `首页数据没加载出来：${e.message}`, "", e.offline ? "wifiOff" : "alert");
  });

  const saveSettings = (patch) => { setSettings(patch); hub.saveSettings(patch).catch(() => {}); };

  el.addEventListener("click", (e) => {
    const ch = e.target.closest(".char-pick");
    if (ch) { saveSettings({ character: ch.dataset.char }); draw(); return; }
    const sc = e.target.closest("[data-scenario]");
    if (sc) {
      if (sc.dataset.scenario === "custom") { customScenario(() => draw()); return; }
      saveSettings({ scenario: sc.dataset.scenario });
      $$("[data-scenario]", el).forEach((b) => b.setAttribute("aria-checked", String(b === sc)));
      const cta = $('[data-slot="cta"]', el); cta.outerHTML = ctaHtml(); watchDock();
      if (sc.dataset.scenario === "ielts") toast("雅思模考：Part 1→2→3 本地计时，结束给 band 估分", "", "exam");
      return;
    }
    const m = e.target.closest("[data-mode]");
    if (m) { saveSettings({ mode: m.dataset.mode }); draw(); return; }
    const lv = e.target.closest("[data-level]");
    if (lv) { saveSettings({ level: lv.dataset.level }); draw(); }
  });
  el.addEventListener("input", (e) => {
    if (e.target.matches("[data-speed]")) {
      const v = Number(e.target.value);
      e.target.style.setProperty("--pct", `${((v - 0.8) / 0.4) * 100}%`);
      $("[data-speed-val]", el).textContent = `${v.toFixed(2)}×`;
    }
  });
  el.addEventListener("change", (e) => { if (e.target.matches("[data-speed]")) saveSettings({ speed: Number(e.target.value) }); });

  const unsub = subscribe((st, kind) => { if (kind === "engine") refreshEngine(); if (kind === "catalog") draw(); });
  const unsubCall = call.subscribe((k) => { if (k === "phase") { const cta = $('[data-slot="cta"]', el); if (cta) { cta.outerHTML = ctaHtml(); watchDock(); } } });
  draw();
  load();
  return () => { unsub(); unsubCall(); if (stage) stage.dispose(); if (io) io.disconnect(); };
}

function customScenario(done) {
  const p = openLayer(`
    <div class="sheet-head"><h3>一句话自定义场景</h3><button class="icon-btn" data-action="close" aria-label="关闭">${icon("close")}</button></div>
    <form data-cs>
      <div class="field"><label for="cs-title">名字</label><input id="cs-title" class="input" maxlength="20" placeholder="例如：和房东谈续租" required></div>
      <div class="field" style="margin-top:12px"><label for="cs">你想练什么？</label>
        <textarea id="cs" class="input" maxlength="300" placeholder="例如：我下周要跟美国房东谈续租和涨房租的事" required></textarea>
        <span class="hint">她会扮演对应角色，并按你选的难度说话。中文英文都可以。开场白在通话开始时由她现说。</span></div>
      <div class="t-caps" style="margin:16px 0 8px">试试这些</div>
      <div class="row wrap" style="--gap:6px">
        <button type="button" class="chip" data-fill="机场改签|在机场改签被取消的航班">机场改签</button>
        <button type="button" class="chip" data-fill="导师组会|给导师汇报这周实验进展，她会追问细节">导师组会</button>
        <button type="button" class="chip" data-fill="饭局闲聊|和外国同事吃饭聊各自家乡的美食">饭局闲聊</button>
        <button type="button" class="chip" data-fill="客户沟通|向客户解释项目为什么延期，并提出补救方案">客户沟通</button>
      </div>
      <div class="row" style="margin-top:20px;justify-content:flex-end"><button class="btn btn-ghost" type="button" data-action="close">取消</button><button class="btn btn-primary" type="submit">${icon("check")}保存场景</button></div>
    </form>`, { label: "自定义场景" });
  p.addEventListener("click", (e) => {
    const f = e.target.closest("[data-fill]");
    if (f) { const [t, d] = f.dataset.fill.split("|"); p.querySelector("#cs-title").value = t; p.querySelector("#cs").value = d; }
  });
  p.querySelector("form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const title = p.querySelector("#cs-title").value.trim();
    const prompt_zh = p.querySelector("#cs").value.trim();
    const btn = p.querySelector('[type="submit"]');
    btn.disabled = true;
    try {
      const saved = await hub.saveCustomScenario({ title, prompt_zh, level: store.settings.level });
      set({ customScenarios: [...store.customScenarios.filter((x) => x.id !== saved.id), saved] });
      setSettings({ scenario: `custom:${saved.id}` });
      hub.saveSettings({ scenario: `custom:${saved.id}` }).catch(() => {});
      closeLayer();
      toast("已保存到我的场景（存云端，下次还在）", "good");
      done && done();
    } catch (err) {
      btn.disabled = false;
      toast(err.offline ? "离线中，联网后再保存" : `保存失败：${err.message}`, "bad");
    }
  });
}
