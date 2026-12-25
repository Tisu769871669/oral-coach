// 进度看板：练习时长、开口词数、连续打卡日历、错误类型趋势、语速/口头禅、CEFR 估计。
// Data: GET /api/stats/{overview,daily,calendar,errors,cefr,fluency}. Offline: SW read cache.

import { icon } from "../icons.js";
import { hub } from "../api/index.js";
import { $, $$, esc, emptyArt, loadError, skeleton } from "../ui.js";
import { columnChart, lineChart, lineTable, calendar, sparkline, hideTip } from "../charts.js";

const CEFR = ["A1", "A2", "B1", "B2", "C1", "C2"];
const pct = (v) => (v == null ? "" : `${v >= 0 ? "+" : ""}${Math.round(v)}%`);

export function mount(el) {
  let range = "30d";
  let D = null;
  let err = null;

  const head = () => `<header class="page-head"><div class="lead"><h1 class="t-page">进度</h1></div>
      <div class="seg" role="group" aria-label="时间范围">${[["7d", "7 天"], ["30d", "30 天"], ["all", "全部"]].map(([k, l]) => `<button data-range="${k}" aria-pressed="${range === k}">${l}</button>`).join("")}</div></header>`;

  const draw = () => {
    if (err && !D) { el.innerHTML = `<div class="page progress">${head()}${loadError(err)}</div>`; return; }
    if (!D) { el.innerHTML = `<div class="page progress">${head()}<section class="stat-row">${[1, 2, 3, 4].map(() => '<div class="card stat skeleton" style="height:96px"></div>').join("")}</section>${skeleton([240, 200])}</div>`; return; }
    const o = D.overview;
    if (o.enough_data === false) {
      el.innerHTML = `<div class="page progress">${head()}
        <div class="card card-lg empty">${emptyArt()}<h3>数据还不够画图</h3><p>练满 3 次后会出现时长、错误趋势和 CEFR 水平估计。今天先聊 10 分钟吧。</p><a class="btn btn-primary" href="#/home">${icon("phone")}开始第一次对话</a></div></div>`;
      return;
    }
    const w = o.week || {};
    const hm = (m) => (m >= 60 ? `${Math.floor(m / 60)}<small>小时</small>${m % 60}<small>分</small>` : `${m}<small>分钟</small>`);
    const cefr = D.cefr || {};
    const cefrPos = cefr.value != null ? Math.max(0, Math.min(6, cefr.value)) : null;
    const flu = D.fluency || {};
    el.innerHTML = `<div class="page progress">${head()}
    ${D.__cached ? `<div class="notice" style="margin-bottom:12px">${icon("cloudOff")}<span>离线缓存 · 只读，联网后自动刷新</span></div>` : ""}
    <section class="stat-row">
      <div class="card stat"><span class="label">${range === "7d" ? "近 7 天练习" : range === "all" ? "累计练习" : "近 30 天练习"}</span><span class="value t-num">${hm(Math.round(w.minutes || 0))}</span>${w.minutes_delta_pct != null ? `<span class="delta ${w.minutes_delta_pct >= 0 ? "up" : "down"}">${icon(w.minutes_delta_pct >= 0 ? "arrowUp" : "arrowDown")}比上期 ${pct(w.minutes_delta_pct)}</span>` : ""}</div>
      <div class="card stat"><span class="label">开口词数</span><span class="value t-num">${(w.words || 0).toLocaleString()}</span>${w.words_delta_pct != null ? `<span class="delta ${w.words_delta_pct >= 0 ? "up" : "down"}">${icon(w.words_delta_pct >= 0 ? "arrowUp" : "arrowDown")}比上期 ${pct(w.words_delta_pct)}</span>` : ""}</div>
      <div class="card stat streak-tile"><span class="label">连续打卡</span><span class="value t-num"><span class="flame">${icon("flame")}</span>${o.streak || 0}<small>天</small></span><span class="delta flat">最长 ${o.best_streak || 0} 天</span></div>
      <div class="card stat"><span class="label">CEFR 估计</span><span class="value">${esc(cefr.now || "—")}</span>${cefr.next ? `<span class="delta flat">距 ${esc(cefr.next)} 还差 ${100 - (cefr.pct || 0)}%</span>` : ""}</div>
    </section>

    <div class="prog-grid">
      <section class="card card-lg span-2">
        <div class="chart-head"><div><h2 class="t-h3">每日练习时长</h2><p class="t-xs t-3">最近 ${D.daily.days.length} 天 · 分钟</p></div></div>
        <div class="chart" id="ch-daily"></div>
      </section>

      <section class="card card-lg cal-card">
        <div class="chart-head"><div><h2 class="t-h3">打卡日历</h2><p class="t-xs t-3">练满 ${D.calendar.goal_min || 20} 分钟算打卡</p></div></div>
        <div class="chart cal" id="ch-cal"></div>
        <div class="heat-legend"><span>少</span><i style="background:var(--surface-2)"></i><i style="background:var(--heat-1)"></i><i style="background:var(--heat-2)"></i><i style="background:var(--heat-3)"></i><i style="background:var(--heat-4)"></i><span>多</span></div>
      </section>

      <section class="card card-lg">
        <div class="chart-head"><div><h2 class="t-h3">CEFR 水平估计</h2><p class="t-xs t-3">综合最近 10 次对话的语法、词汇和流利度客观指标</p></div></div>
        <div class="cefr">
          <div class="cefr-scale">${CEFR.map((c, i) => `<span class="${cefrPos != null && i < Math.floor(cefrPos) ? "passed" : ""}">${c}</span>`).join("")}${cefrPos != null ? `<i class="cefr-mark" style="left:${(cefrPos / 6) * 100}%"><b>${esc(cefr.now)}</b></i>` : ""}</div>
          <div class="cefr-hist">${(cefr.history || []).map((h) => `<div><span class="t-xs t-3">${esc(h.month)}</span><b>${esc(h.label)}</b></div>`).join("")}</div>
          <p class="t-xs t-3">估计值仅供参考：基于你的口语样本，不等同于正式考试。</p>
        </div>
      </section>

      <section class="card card-lg span-2">
        <div class="chart-head"><div><h2 class="t-h3">错误类型趋势</h2><p class="t-xs t-3">每百词出现次数 · 越低越好 · 近 ${D.errors.weeks.length} 周</p></div>
          <button class="chip outline" data-table aria-pressed="false">${icon("table")}表格</button></div>
        <div class="legend">${D.errors.series.map((s, k) => `<span><i style="background:var(--series-${k + 1})"></i>${esc(s.label)}</span>`).join("")}</div>
        <div class="chart" id="ch-err"></div>
        <div id="tb-err" hidden></div>
        ${D.errors.insight_zh ? `<p class="t-sm t-2 insight">${icon("sparkle")}${esc(D.errors.insight_zh)}</p>` : ""}
      </section>

      ${(flu.wpm || []).length > 1 ? `<section class="card card-lg">
        <div class="chart-head"><div><h2 class="t-h3">语速</h2><p class="t-xs t-3">词 / 分钟 · 近 ${flu.wpm.length} 周</p></div></div>
        <div class="mini-stat"><b class="t-num">${flu.wpm.at(-1)}</b><span class="delta ${flu.wpm.at(-1) >= flu.wpm[0] ? "up" : "down"}">${icon(flu.wpm.at(-1) >= flu.wpm[0] ? "arrowUp" : "arrowDown")}${Math.abs(flu.wpm.at(-1) - flu.wpm[0])}</span>${sparkline(flu.wpm, { w: 140, h: 40 })}</div>
        <p class="t-xs t-3">自然口语约 120–150</p>
      </section>` : ""}
      ${(flu.fillers || []).length > 1 ? `<section class="card card-lg">
        <div class="chart-head"><div><h2 class="t-h3">口头禅</h2><p class="t-xs t-3">每百词 um / like / you know 次数</p></div></div>
        <div class="mini-stat"><b class="t-num">${flu.fillers.at(-1)}</b><span class="delta ${flu.fillers.at(-1) <= flu.fillers[0] ? "up" : "down"}">${icon(flu.fillers.at(-1) <= flu.fillers[0] ? "arrowDown" : "arrowUp")}${Math.abs(flu.fillers[0] - flu.fillers.at(-1))}</span>${sparkline(flu.fillers, { w: 140, h: 40 })}</div>
        <p class="t-xs t-3">下降是好事</p>
      </section>` : ""}
    </div>
    ${o.total ? `<section class="section totals"><span>累计 <b class="t-num">${o.total.hours}</b> 小时</span><span><b class="t-num">${(o.total.words || 0).toLocaleString()}</b> 个词</span><span><b class="t-num">${o.total.sessions}</b> 次对话</span></section>` : ""}
  </div>`;
    charts();
  };

  const charts = () => {
    if (!D || !$("#ch-daily", el)) return;
    const todayKey = new Date().toISOString().slice(0, 10);
    const daily = D.daily.days.map((d) => { const dt = new Date(`${d.date}T00:00:00`); return { d: `${dt.getMonth() + 1}/${dt.getDate()}`, m: Math.round(d.minutes), today: d.date === todayKey || d.today }; });
    columnChart($("#ch-daily", el), daily, { goal: D.daily.goal_min || 20 });
    calendar($("#ch-cal", el), D.calendar.days.map((d) => ({ date: new Date(`${d.date}T00:00:00`), m: Math.round(d.minutes) })), { goal: D.calendar.goal_min || 20 });
    lineChart($("#ch-err", el), D.errors);
  };

  const load = async () => {
    try {
      const [overview, daily, calendarD, errors, cefr, fluency] = await Promise.all([
        hub.stats.overview(range), hub.stats.daily(14), hub.stats.calendar(18), hub.stats.errors(8), hub.stats.cefr().catch(() => null), hub.stats.fluency(8).catch(() => null),
      ]);
      D = { overview, daily, calendar: calendarD, errors, cefr, fluency };
      if ([overview, daily, calendarD, errors].some((x) => x && x.__cached)) D.__cached = true;
      err = null;
    } catch (e) { err = e; }
    if (el.isConnected) draw();
  };

  el.addEventListener("click", (e) => {
    const t = e.target.closest("[data-table]");
    if (t) {
      const on = t.getAttribute("aria-pressed") !== "true";
      t.setAttribute("aria-pressed", String(on));
      const tb = $("#tb-err", el);
      tb.innerHTML = lineTable(D.errors);
      tb.hidden = !on;
      $("#ch-err", el).hidden = on;
      return;
    }
    const r = e.target.closest("[data-range]");
    if (r && r.dataset.range !== range) {
      range = r.dataset.range;
      $$("[data-range]", el).forEach((b) => b.setAttribute("aria-pressed", String(b === r)));
      hub.stats.overview(range).then((o) => { if (D) { D.overview = o; draw(); } }).catch(() => {});
    }
    if (e.target.closest("[data-retry]")) { err = null; draw(); load(); }
  });
  let raf = 0;
  const onResize = () => { cancelAnimationFrame(raf); raf = requestAnimationFrame(charts); };
  addEventListener("resize", onResize);
  draw();
  load();
  return () => { removeEventListener("resize", onResize); hideTip(); };
}

