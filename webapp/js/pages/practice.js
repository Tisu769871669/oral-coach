// 错题本 / 生词本：概览 + 间隔重复卡片流程（翻面自评）+ 完成页。引擎没开、离线都能用：
// 自评先写 IndexedDB（客户端 ULID review_id），联网后批量补传（api/offline.js）。
// Data: GET /api/srs/summary, GET /api/srs/due?type=; writes POST /api/srs/reviews.

import { icon } from "../icons.js";
import { store, CATEGORY_LABEL } from "../store.js";
import { engineReady, ensureEngine } from "../engine_ctl.js";
import { hub, queueReview, pendingReviews } from "../api/index.js";
import { play, record } from "../audio.js";
import { $, $$, esc, diffHtml, toast, ring, emptyArt, sayText, loadError, skeleton } from "../ui.js";

const STATE_LABEL = { new: ["新", "info"], learning: ["学习中", "warn"], review: ["复习中", "accent"], mastered: ["已掌握", "good"] };
const RATINGS = [
  { key: "again", label: "忘了", hint: "1 分钟" }, { key: "hard", label: "模糊", hint: "1 天" },
  { key: "good", label: "记得", hint: "3 天" }, { key: "easy", label: "很熟", hint: "7 天" },
];
let lastRun = null; // stats for the done page

export function mount(el, route) {
  const sub = route.parts[0];
  if (sub === "run") return runFlow(el, route);
  if (sub === "done") { el.innerHTML = doneHtml(); return () => {}; }
  let tab = route.params.tab === "vocab" ? "vocab" : "errors";
  let sum = null;
  let err = null;
  const draw = () => {
    const type = tab === "errors" ? "error" : "vocab";
    const head = `<header class="page-head"><div class="lead"><h1 class="t-page">复习</h1></div>
        <div class="seg" role="tablist"><button role="tab" data-tab="errors" aria-selected="${tab === "errors"}">错题本 <span class="count">${sum ? sum.total?.error ?? 0 : "·"}</span></button><button role="tab" data-tab="vocab" aria-selected="${tab === "vocab"}">生词本 <span class="count">${sum ? sum.total?.vocab ?? 0 : "·"}</span></button></div></header>`;
    if (err && !sum) { el.innerHTML = `<div class="page practice">${head}${loadError(err)}</div>`; return; }
    if (!sum) { el.innerHTML = `<div class="page practice">${head}${skeleton([150, 110, 90, 90])}</div>`; return; }
    const total = sum.total?.[type] ?? 0;
    const due = sum.due?.[type] ?? 0;
    const items = (sum.recent && sum.recent[type]) || [];
    el.innerHTML = `<div class="page practice">${head}
      ${store.offline || sum.__cached ? `<div class="notice" style="margin-bottom:12px">${icon("wifiOff")}<span>离线复习中：用的是缓存的卡片，自评先存在本机，联网后自动同步${store.pendingReviews ? `（待同步 ${store.pendingReviews} 条）` : ""}</span></div>` : store.pendingReviews ? `<div class="notice" style="margin-bottom:12px">${icon("cloud")}<span>${store.pendingReviews} 条自评正在同步</span></div>` : ""}
      ${!total ? `<div class="card card-lg empty">${emptyArt()}<h3>${tab === "errors" ? "还没有错题" : "生词本是空的"}</h3>
          <p>${tab === "errors" ? "对话里说错的句子会自动收进来（对话中不打断你）。复盘时也可以跟读重练。" : "通话或复盘里点任意单词 → 加入生词本。"}</p>
          <a class="btn btn-primary" href="#/home">${icon("phone")}去聊一次</a></div>`
      : `<div class="practice-grid">
        <section class="card card-lg due-hero">
          <div class="row" style="--gap:18px">
            ${ring(0, { size: 92, stroke: 9, label: `<span><b class="t-num t-display" style="font-size:30px">${due}</b><span class="t-xs t-3 block">今日待复习</span></span>` })}
            <div class="grow"><div class="t-h3">${tab === "errors" ? "把说错的句子说对" : "把新词用起来"}</div>
              <div class="t-sm t-2">${due ? `约 ${Math.max(1, Math.round(sum.minutes?.[type] ?? due * (type === "error" ? 0.5 : 0.25)))} 分钟 · ` : "今天的都复习完了 · "}按遗忘曲线安排，记得越牢间隔越长</div>
              <a class="btn btn-primary" href="#/practice/run?type=${type}" style="margin-top:12px" ${due ? "" : 'aria-disabled="true"'}>${icon("cards")}${due ? "开始复习" : "提前复习"}</a></div>
          </div>
          <div class="cap-note">
            <span class="chip sm good">${icon("check")}听地道说法</span><span class="chip sm good">${icon("check")}自评记忆</span><span class="chip sm good">${icon("check")}离线可用</span>
            <span class="chip sm ${engineReady() ? "good" : ""}">${icon(engineReady() ? "check" : "lock")}开口作答打分${engineReady() ? "" : "（需引擎）"}</span>
          </div>
        </section>
        <section class="card card-lg">
          <div class="row between"><h2 class="t-h3">掌握程度</h2><span class="t-xs t-3">共 ${total} 条</span></div>
          ${masteryBar(sum.mastery?.[type] || [0, 0, 0, 0])}
        </section>
      </div>
      <section class="section">
        <div class="section-head"><h2>${tab === "errors" ? "最近收进来的" : "最近的生词"}</h2></div>
        <div class="stack" style="--gap:10px">${items.map((x) => itemRow(x)).join("")}</div>
      </section>`}
    </div>`;
  };
  const load = () => hub.srsSummary().then((d) => { sum = d; err = null; draw(); }).catch((e) => { err = e; draw(); });
  el.addEventListener("click", (e) => {
    const t = e.target.closest("[data-tab]");
    if (t) { tab = t.dataset.tab; draw(); return; }
    if (e.target.closest("[data-retry]")) { err = null; draw(); load(); return; }
    const p = e.target.closest("[data-say]");
    if (p) { e.preventDefault(); const it = findItem(p.dataset.say); if (it) playItem(it); }
  });
  const findItem = (id) => [...(sum?.recent?.error || []), ...(sum?.recent?.vocab || [])].find((x) => x.item_id === id);
  pendingReviews().then((n) => { store.pendingReviews = n; });
  draw();
  load();
  return () => {};
}

function playItem(x, rate = 1) {
  const url = x.native_audio_url || x.audio_url;
  if (url) return play(url, { rate });
  return sayText(x.type === "vocab" ? x.word : x.natural, rate === 1 ? 1 : 0.7);
}

function masteryBar(counts) {
  const labels = [["新", "var(--info)"], ["学习中", "var(--warn)"], ["复习中", "var(--accent)"], ["已掌握", "var(--good)"]];
  const total = counts.reduce((a, b) => a + b, 0) || 1;
  return `<div class="mastery" role="img" aria-label="${labels.map((l, i) => `${l[0]} ${counts[i]}`).join("，")}">
    ${counts.map((n, i) => (n ? `<span style="flex:${n};background:${labels[i][1]}" title="${labels[i][0]} ${n}"></span>` : "")).join("")}</div>
    <div class="mastery-legend">${labels.map((l, i) => `<span><i style="background:${l[1]}"></i>${l[0]} <b class="t-num">${counts[i]}</b></span>`).join("")}</div>
    <p class="t-xs t-3" style="margin-top:8px">${Math.round((counts[3] / total) * 100)}% 已掌握 · 连续记得会自动“毕业”</p>`;
}

const dueText = (iso) => {
  if (!iso) return "";
  const d = new Date(iso); const today = new Date(); today.setHours(23, 59, 59, 999);
  return d <= today ? "今天" : `${d.getMonth() + 1} 月 ${d.getDate()} 日`;
};

function itemRow(x) {
  const [lab, tone] = STATE_LABEL[x.state] || STATE_LABEL.new;
  if (x.type === "vocab") return `<div class="card srs-row">
    <div class="grow"><div class="row" style="--gap:8px"><b class="t-en" style="font-size:17px">${esc(x.word || x.sentence)}</b><span class="t-xs t-3">${esc(x.ipa || "")}</span></div>
      <div class="t-sm t-2">${esc(x.zh || "")}</div>${x.ex ? `<div class="t-xs t-3 t-en" style="margin-top:2px">${esc(x.ex)}</div>` : ""}</div>
    <div class="srs-trail"><span class="chip sm ${tone}">${lab}</span><button class="icon-btn" data-say="${esc(x.item_id)}" aria-label="朗读">${icon("speaker")}</button></div></div>`;
  return `<div class="card srs-row">
    <div class="grow"><div class="row" style="--gap:6px;margin-bottom:4px"><span class="chip sm">${CATEGORY_LABEL[x.category] || esc(x.category || "其他")}</span><span class="t-xs t-3">${esc(x.source || "")}</span></div>
      <p class="diff t-en">${diffHtml(x.said, x.natural)}</p></div>
    <div class="srs-trail"><span class="chip sm ${tone}">${lab}</span><span class="t-xs t-3">${dueText(x.due_at)}</span></div></div>`;
}

// ------------------------------------------------------------------ card flow
function runFlow(el, route) {
  const type = route.params.type; // error | vocab | undefined (both)
  let deck = null;
  let err = null;
  let i = 0;
  let flipped = false;
  let spoken = null; // assess result for the current card
  let busy = false;
  const t0 = Date.now();
  const tally = { again: 0, hard: 0, good: 0, easy: 0 };

  const draw = () => {
    if (err) { el.innerHTML = `<div class="page run"><header class="run-head"><a class="icon-btn" href="#/practice" aria-label="退出复习">${icon("close")}</a></header>${loadError(err)}</div>`; return; }
    if (!deck) { el.innerHTML = `<div class="page run"><header class="run-head"><a class="icon-btn" href="#/practice" aria-label="退出复习">${icon("close")}</a><div class="bar grow"><i style="--v:0%"></i></div></header>${skeleton([360, 64])}</div>`; return; }
    if (!deck.length) { el.innerHTML = `<div class="page run"><header class="run-head"><a class="icon-btn" href="#/practice" aria-label="退出复习">${icon("close")}</a></header><div class="card card-lg empty">${emptyArt()}<h3>今天没有要复习的</h3><p>到期的卡片会自动出现。去对话里多说说吧。</p><a class="btn btn-primary" href="#/home">${icon("phone")}去对话</a></div></div>`; return; }
    const x = deck[i];
    el.innerHTML = `<div class="page run">
      <header class="run-head">
        <a class="icon-btn" href="#/practice" aria-label="退出复习">${icon("close")}</a>
        <div class="bar grow" role="progressbar" aria-valuemin="0" aria-valuemax="${deck.length}" aria-valuenow="${i}" aria-label="进度"><i style="--v:${(i / deck.length) * 100}%"></i></div>
        <span class="t-sm t-num t-2">${i + 1}/${deck.length}</span>
      </header>
      ${store.offline || deck.__cached ? `<div class="notice" style="margin-bottom:12px">${icon("wifiOff")}<span>离线复习中，结果会在联网后同步</span></div>` : ""}
      <div class="flip ${flipped ? "flipped" : ""}">
        <div class="flip-inner">
          <section class="card card-lg face front" aria-hidden="${flipped}">${x.type === "vocab" ? vocabFront(x) : errorFront(x)}</section>
          <section class="card card-lg face back" aria-hidden="${!flipped}">${spokenHtml()}${x.type === "vocab" ? vocabBack(x) : errorBack(x)}</section>
        </div>
      </div>
      <div class="run-actions">
        ${flipped
          ? `<div class="rate" role="group" aria-label="记得怎么样">${RATINGS.map((r, k) => `<button class="rate-btn ${r.key}" data-rate="${r.key}"><b>${r.label}</b><span>${r.hint}</span><kbd class="show-desktop">${k + 1}</kbd></button>`).join("")}</div>`
          : `<div class="row" style="--gap:10px">
              ${x.type === "vocab" ? "" : `<button class="btn btn-outline btn-lg grow" data-speak>${icon("mic")}说出来${engineReady() ? "" : '<span class="chip sm" style="margin-left:4px">需引擎</span>'}</button>`}
              <button class="btn btn-primary btn-lg grow" data-flip>${icon("repeat")}看答案</button></div>
             <p class="t-xs t-3" style="text-align:center;margin-top:8px">${x.type === "vocab" ? "想想意思，再翻面" : engineReady() ? "说出来会自动打分，也可以直接翻面自评（空格键）" : "引擎没开：先小声说一遍，再翻面对答案自评（空格键）"}</p>`}
      </div>
    </div>`;
  };
  const spokenHtml = () => {
    if (!spoken) return "";
    if (spoken.error) return `<div class="notice warn" style="margin-bottom:12px">${icon("alert")}<span>打分没成功：${esc(spoken.error)}</span></div>`;
    if (spoken.validated && spoken.overall != null) return `<div class="notice ${spoken.overall >= 80 ? "info" : "warn"}" style="margin-bottom:12px">${icon("mic")}<span>你说的这句：参考分 <b>${spoken.overall}</b>（估计）${spoken.srs?.passed ? " · 已记作“记得”" : ""}</span></div>`;
    return `<div class="notice" style="margin-bottom:12px">${icon("mic")}<span>收到你的作答${spoken.wpm ? ` · ${Math.round(spoken.wpm)} 词/分钟` : ""}。发音分还在验证，对照答案自己评一下。</span></div>`;
  };

  const next = async (rating, { auto = false } = {}) => {
    const x = deck[i];
    tally[rating]++;
    await queueReview({ item_id: x.item_id, rating, spoken_score: spoken && spoken.overall != null ? spoken.overall : null });
    if (!auto) toast(`${RATINGS.find((r) => r.key === rating).hint}后再见`, "", "clock", { ms: 1200 });
    i++; flipped = false; spoken = null;
    if (i >= deck.length) {
      lastRun = { n: deck.length, ms: Date.now() - t0, tally, tomorrow: deck.__tomorrow, targets: deck.filter((d) => d.type !== "vocab").slice(0, 3).map((d) => d.natural) };
      location.hash = "#/practice/done";
    } else draw();
  };

  el.addEventListener("click", async (e) => {
    if (e.target.closest("[data-retry]")) { err = null; draw(); load(); return; }
    if (!deck || !deck.length) return;
    if (e.target.closest("[data-flip]")) { flipped = true; draw(); return; }
    const sp = e.target.closest("[data-speak]");
    if (sp) {
      if (!engineReady()) { toast("开口打分要等引擎开了；现在可以先小声说，然后翻面自评", "", "lock"); return; }
      if (busy) return;
      busy = true;
      try {
        const rec = await record();
        sp.innerHTML = `${icon("stop")}说完点这里`;
        sp.classList.add("recording");
        await new Promise((r) => sp.addEventListener("click", r, { once: true }));
        const blob = await rec.stop();
        sp.innerHTML = `<span class="spin"></span>打分中`;
        const eng = await ensureEngine();
        spoken = await eng.assess(blob, deck[i].natural);
        flipped = true;
        if (spoken.srs && spoken.srs.passed === true) { draw(); toast("80 分以上，记作“记得”", "good", "check"); setTimeout(() => next("good", { auto: true }), 900); }
        else draw();
      } catch (err2) { spoken = { error: err2.message }; flipped = true; draw(); }
      busy = false;
      return;
    }
    const r = e.target.closest("[data-rate]");
    if (r) { next(r.dataset.rate); return; }
    const pl = e.target.closest("[data-say]");
    if (pl) playItem(deck[i], pl.dataset.say === "slow" ? 0.7 : 1);
  });
  const onKey = (e) => {
    if (!deck || !deck.length || e.target.closest("input, textarea")) return;
    if (e.key === " ") { e.preventDefault(); if (!flipped) { flipped = true; draw(); } }
    if (flipped && ["1", "2", "3", "4"].includes(e.key)) $$("[data-rate]", el)[Number(e.key) - 1]?.click();
  };
  addEventListener("keydown", onKey);
  const load = async () => {
    try {
      const types = type ? [type] : ["error", "vocab"];
      const res = await Promise.all(types.map((t) => hub.srsDue({ type: t })));
      deck = res.flatMap((r) => r.items || []);
      deck.__cached = res.some((r) => r.__cached);
      deck.__tomorrow = res.reduce((a, r) => a + (r.due_tomorrow || 0), 0);
      draw();
    } catch (e) { err = e; draw(); }
  };
  draw();
  load();
  return () => removeEventListener("keydown", onKey);
}

function errorFront(x) {
  return `<div class="row between"><span class="chip sm">${CATEGORY_LABEL[x.category] || esc(x.category || "")}</span><span class="t-xs t-3">${esc(x.source || "")}</span></div>
    <div class="t-sm t-3" style="margin-top:22px">用英语怎么说</div>
    <p class="prompt-zh">${esc(x.prompt_zh || "")}</p>
    ${x.said ? `<div class="was"><span class="t-xs t-3">你当时说</span><s class="t-en">${esc(x.said)}</s></div>` : ""}
    ${x.hint_zh ? `<div class="hint-line">${icon("sparkle")}提示：${esc(x.hint_zh)}</div>` : ""}`;
}
function errorBack(x) {
  return `<div class="row between"><span class="chip sm">${CATEGORY_LABEL[x.category] || esc(x.category || "")}</span><span class="t-xs t-3">${esc(x.source || "")}</span></div>
    <p class="prompt-zh small">${esc(x.prompt_zh || "")}</p>
    <p class="answer t-en">${esc(x.natural)}</p>
    ${x.said ? `<p class="diff t-en">${diffHtml(x.said, x.natural)}</p>` : ""}
    <div class="row" style="--gap:8px;margin-top:12px"><button class="btn btn-soft btn-sm" data-say="normal">${icon("speaker")}地道说法</button><button class="btn btn-outline btn-sm" data-say="slow">${icon("slow")}0.7×</button></div>
    ${x.explanation_zh ? `<p class="explain">${esc(x.explanation_zh)}</p>` : ""}
    <div class="notice info" style="margin-top:12px">${icon("target")}<span>下次对话她会找机会让你说出这句。</span></div>`;
}
function vocabFront(x) {
  return `<div class="row between"><span class="chip sm info">生词</span><span class="t-xs t-3">${esc(x.source || "")}</span></div>
    <div class="vocab-front"><p class="vword t-en">${esc(x.word || x.sentence)}</p><p class="t-sm t-3">${esc(x.ipa || "")}${x.pos ? ` · ${esc(x.pos)}` : ""}</p>
    <button class="btn btn-soft btn-sm" data-say="normal" style="margin-top:12px">${icon("speaker")}听发音</button></div>
    <p class="t-sm t-3" style="text-align:center">它是什么意思？能用它造个句吗？</p>`;
}
function vocabBack(x) {
  return `<div class="row between"><span class="chip sm info">生词</span><span class="t-xs t-3">${esc(x.source || "")}</span></div>
    <p class="vword t-en" style="text-align:left;font-size:30px;margin-top:12px">${esc(x.word || x.sentence)}</p><p class="t-sm t-3">${esc(x.ipa || "")}${x.pos ? ` · ${esc(x.pos)}` : ""}</p>
    <p class="answer" style="font-size:20px">${esc(x.zh || "")}</p>
    ${x.ex ? `<div class="ex-quote">${icon("quote")}<p class="t-en">${esc(x.ex)}</p></div>` : ""}`;
}

function doneHtml() {
  const r = lastRun || { n: 0, ms: 0, tally: { again: 0, hard: 0, good: 0, easy: 0 }, targets: [] };
  const m = Math.floor(r.ms / 60000), s = Math.round((r.ms % 60000) / 1000);
  return `<div class="page done-page">
    <div class="done-card card card-lg">
      <div class="done-burst">${ring(r.n, { size: 120, stroke: 10, max: r.n || 1, label: `${icon("check", 'style="width:44px;height:44px;color:var(--good)"')}` })}</div>
      <h1 class="t-title" style="text-align:center">今天的复习完成了</h1>
      <p class="t-sm t-2" style="text-align:center">${r.n} 张 · ${m ? `${m} 分 ` : ""}${s} 秒${store.pendingReviews ? ` · ${store.pendingReviews} 条待同步` : ""}</p>
      <div class="done-stats"><div><b class="t-num">${r.tally.good + r.tally.easy}</b><span>记得</span></div><div><b class="t-num">${r.tally.hard}</b><span>模糊</span></div><div><b class="t-num">${r.tally.again}</b><span>忘了</span></div></div>
      ${r.targets.length ? `<div class="notice info">${icon("target")}<span>下次对话她会引导你用上 ${r.targets.map((t) => `<b class="t-en">${esc(t)}</b>`).join("、")}。</span></div>` : ""}
      <div class="row" style="--gap:10px;margin-top:18px"><a class="btn btn-outline grow" href="#/practice">回复习</a><a class="btn btn-primary grow" href="#/home">${icon("phone")}去对话里用上</a></div>
      ${r.tomorrow ? `<p class="t-xs t-3" style="text-align:center;margin-top:10px">明天待复习 ${r.tomorrow} 张</p>` : ""}
    </div></div>`;
}
