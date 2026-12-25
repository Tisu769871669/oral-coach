// 复盘页：总分 + 分项（模型估计的标“估计”，过了门槛的发音 / 流利度评测标“参考分”）；流利度客观指标；逐句改写（改动高亮 + 发音着色，
// 仅在 pron_validated 时）；录音 vs 地道说法对比播放；跟读重练（听 → 跟读 → 结果）。
// Data: GET /api/sessions/{id} (PROTOCOL §7 review). While the engine is still writing it we
// show the generating state and poll; if the hub could not save it (hub_saved=false) we read it
// from the engine (GET /avatar/api/session/{id}/review) and play clips through Bearer fetches.

import { icon } from "../icons.js";
import { store, charById, CATEGORY_LABEL } from "../store.js";
import { engineReady, ensureEngine } from "../engine_ctl.js";
import { hub, idb, queueReview, ulid } from "../api/index.js";
import { call } from "../call/session.js";
import { play, stopAudio, record, replay } from "../audio.js";
import { $, $$, esc, avatarThumb, diffHtml, popover, closePopover, openLayer, closeLayer, toast, waveOf, scoreTone, ring, tappableWords, wordPopover, dayLabel, loadError } from "../ui.js";

const RATINGS = [
  { key: "again", label: "忘了", hint: "1 分钟" }, { key: "hard", label: "模糊", hint: "1 天" },
  { key: "good", label: "记得", hint: "3 天" }, { key: "easy", label: "很熟", hint: "7 天" },
];

export function mount(el, route) {
  const id = decodeURIComponent(route.parts[0] || "");
  let data = null;
  let fromEngine = false;
  let poll = 0;
  let genStart = Date.now();
  let disposed = false;
  const blobUrls = new Map(); // clip_id → blob: URL (engine-hosted clips)

  const shell = (inner, meta = null) => {
    const r = meta || {};
    const c = charById(r.character || store.settings.character);
    return `<div class="page review" data-char-theme="${c.id}">
    <header class="page-head">
      <div class="lead"><a class="icon-btn" href="${r.kind === "read_aloud" ? "#/demo" : "#/history"}" aria-label="返回">${icon("back")}</a>
        <div class="grow" style="min-width:0"><h1 class="t-title">${esc(r.scenario_title || "复盘")}${r.kind === "read_aloud" ? "" : ` · ${esc(c.name)}`}</h1>
          ${r.started_at && r.kind !== "read_aloud" ? `<div class="t-xs t-3 rv-sub"><span>${dayLabel(r.started_at)}</span><span>${Math.max(1, Math.round((r.duration_s || 0) / 60))} 分钟</span><span>${r.mode === "duplex" ? "Duplex" : "Coach"}</span><span>${esc(r.level || "")}</span></div>` : ""}</div></div>
      ${r.started_at && r.kind !== "read_aloud" ? `<div class="row" style="--gap:4px"><a class="icon-btn" href="${hub.exportUrl()}?session=${encodeURIComponent(id)}" download aria-label="导出">${icon("download")}</a></div>` : ""}
    </header>${inner}</div>`;
  };

  const generating = () => {
    const t = (Date.now() - genStart) / 1000;
    const steps = ["转写与时间戳对齐", "流利度评测", "错句改写与归类", "生成地道说法音频", "同步到错题本"];
    const cur = Math.min(steps.length - 1, Math.floor(t / 5));
    el.innerHTML = shell(`<div class="card card-lg gen" aria-live="polite">
      <div class="row">${avatarThumb(store.settings.character, 48)}<div><div class="t-h3">正在生成复盘</div><div class="t-sm t-2">约 20 秒 · 引擎关了也会保存在云端</div></div></div>
      <div class="stepper">${steps.map((s, i) => `<div class="step ${i < cur ? "done" : i === cur ? "active" : ""}" ${i === cur ? 'aria-current="step"' : ""}><span class="node">${i < cur ? icon("check") : i === cur ? '<span class="spin" style="width:12px;height:12px"></span>' : ""}</span><span class="s-title">${s}</span><span class="s-meta"></span></div>`).join("")}</div>
      ${t > 90 ? `<p class="t-xs t-3" style="margin-top:12px">比平时久了一点。可以先离开，生成好会出现在“记录”里。</p>` : ""}
    </div>
    <div class="gen-skel"><div class="skeleton" style="height:120px"></div><div class="skeleton" style="height:84px"></div><div class="skeleton" style="height:200px"></div></div>`);
  };

  async function fetchReview() {
    try {
      const d = await hub.session(id);
      if (d && d.review && d.status !== "generating") return { ...d, review: d.review };
      return null;
    } catch (e) {
      if (e.status === 404 || e.code === "not_found") return null;
      throw e;
    }
  }
  async function fetchFromEngine() {
    if (!engineReady()) return null;
    try {
      const eng = await ensureEngine();
      const r = await eng.sessionReview(id);
      if (r.status === "ready" && r.review) { fromEngine = true; return { session_id: id, status: "ready", hub_saved: !!r.hub_saved, review: r.review, ...pickMeta(r.review) }; }
    } catch (_) {}
    return null;
  }
  const pickMeta = (rv) => ({ character: rv.character, scenario: rv.scenario, mode: rv.mode, level: rv.level, started_at: rv.started_at, duration_s: rv.duration_s });

  async function load({ wantGen = route.params.generating === "1" } = {}) {
    if (wantGen) generating(); else el.innerHTML = shell(`<div class="review-grid"><div class="rv-col"><div class="skeleton" style="height:230px"></div><div class="skeleton" style="height:120px"></div></div><div class="rv-col"><div class="skeleton" style="height:320px"></div></div></div>`);
    try {
      // Just hung up on this session: the engine announces review_ready (SSE) once the hub has
      // it — wait for that instead of polling the hub into 404s.
      let readyEv = null;
      if (wantGen && call.sessionId === id && call.events) {
        await new Promise((r) => {
          let tick = 0;
          const on = (ev) => { if (!ev.detail || ev.detail.session_id === id || (ev.detail.session_ids || []).includes(id)) { readyEv = ev.detail || null; done(); } };
          const done = () => { clearTimeout(poll); clearInterval(tick); document.removeEventListener("oc:review-ready", on); r(); };
          document.addEventListener("oc:review-ready", on);
          poll = setTimeout(done, 60000);
          tick = setInterval(() => { if (disposed) done(); else generating(); }, 1000);
        });
        if (disposed) return;
      }
      // hub_saved=false (hub unreachable → Drive outbox): the engine's copy is all there is for now.
      let d = readyEv && readyEv.hub_saved === false ? await fetchFromEngine() : await fetchReview();
      if (!d && wantGen && !(readyEv && readyEv.status === "failed")) {
        // Poll the hub; review_ready (engine SSE) short-circuits the wait.
        const until = Date.now() + 6 * 60000;
        while (!d && !disposed && Date.now() < until) {
          await new Promise((r) => { poll = setTimeout(r, 2500); const on = () => { clearTimeout(poll); r(); }; document.addEventListener("oc:review-ready", on, { once: true }); });
          if (disposed) return;
          generating();
          d = await fetchReview();
          if (!d && Date.now() - genStart > 45000) d = await fetchFromEngine();
        }
      }
      if (!d) d = await fetchFromEngine();
      if (disposed) return;
      if (!d) { el.innerHTML = shell(`<div class="card card-lg empty"><h3>还没有这次的复盘</h3><p>如果刚挂断，复盘可能还在生成或待同步（引擎会把它写到 Drive outbox，云端会自动补导入）。</p><button class="btn btn-primary" data-retry>${icon("refresh")}再看一次</button></div>`); return; }
      data = d;
      if (route.params.generating === "1") history.replaceState(null, "", `#/review/${encodeURIComponent(id)}`);
      render();
      if (route.params.shadow) setTimeout(() => shadowFlow(Number(route.params.idx || 0)), 60);
    } catch (e) {
      if (!disposed) el.innerHTML = shell(loadError(e));
    }
  }

  // ---------------------------------------------------------------- render
  function render() {
    const R = data.review;
    const meta = { ...pickMeta(R), ...data };
    meta.kind = R.kind;
    meta.scenario_title = data.scenario_title || R.scenario_title || R.scenario;
    const c = charById(R.character);
    const ielts = !!R.ielts;
    el.innerHTML = shell(`
    ${fromEngine && !data.hub_saved ? `<div class="notice warn" style="margin-bottom:12px">${icon("cloudOff")}<span><strong>这次复盘还没存到云端。</strong>引擎已写到 Drive outbox，云端会自动补导入；现在显示的是引擎上的副本。</span></div>` : ""}
    ${data.__cached ? `<div class="notice" style="margin-bottom:12px">${icon("cloudOff")}<span>离线缓存 · 只读</span></div>` : ""}
    <div class="review-grid">
      <div class="rv-col">
        ${ielts ? ieltsHero(R, c) : R.kind === "read_aloud" ? readAloudHero(R) : heroHtml(R, c, data)}
        ${ielts || R.kind === "read_aloud" ? "" : subscoresHtml(R, data)}
        ${fluencyHtml(R)}
        ${targetsHtml(R)}
      </div>
      <div class="rv-col">
        <div class="seg block rv-tabs" role="tablist" aria-label="复盘内容">
          <button role="tab" aria-selected="true" data-tab="sent">${R.kind === "read_aloud" ? "逐句结果" : "逐句改写"} <span class="count">${(R.sentences || []).length}</span></button>
          ${R.kind === "read_aloud" ? "" : `<button role="tab" aria-selected="false" data-tab="script">完整转写</button>
          <button role="tab" aria-selected="false" data-tab="tips">下次怎么练</button>`}
        </div>
        <div data-slot="tab">${sentencesHtml(R)}</div>
      </div>
    </div>`, meta);
  }

  const audioSrc = async (clip) => {
    if (!clip) return null;
    if (!fromEngine || data.hub_saved) return hub.audioUrl(id, clip);
    if (blobUrls.has(clip)) return blobUrls.get(clip);
    const eng = await ensureEngine();
    const u = await eng.clipBlobUrl(id, clip);
    blobUrls.set(clip, u);
    return u;
  };

  el.addEventListener("click", (e) => {
    if (e.target.closest("[data-retry]")) { load({ wantGen: true }); return; }
    const tab = e.target.closest("[data-tab]");
    if (tab && data) {
      $$("[data-tab]", el).forEach((b) => b.setAttribute("aria-selected", String(b === tab)));
      const R = data.review;
      $('[data-slot="tab"]', el).innerHTML = tab.dataset.tab === "sent" ? sentencesHtml(R) : tab.dataset.tab === "tips" ? tipsHtml(R) : scriptHtml(R);
      return;
    }
    const pw = e.target.closest(".pw");
    if (pw) { phonemePop(pw); return; }
    const w = e.target.closest(".w");
    if (w) { wordPopover(w, w.dataset.word, { context: w.closest("p")?.textContent.trim() }); return; }
    const pl = e.target.closest("[data-play]");
    if (pl) { playCompare(pl); return; }
    const sh = e.target.closest("[data-shadow]");
    if (sh && data) { shadowFlow((data.review.sentences || []).findIndex((s) => s.id === sh.dataset.shadow)); return; }
    if (e.target.closest('[data-act="shadow-all"]')) shadowFlow(0);
  });

  async function playCompare(btn, { rate = 1, src: given } = {}) {
    if (btn.classList.contains("playing")) { stopAudio(); return; }
    const bars = btn.querySelectorAll(".wave i");
    const reset = () => { btn.classList.remove("playing"); const p = btn.querySelector(".pbtn"); if (p) p.innerHTML = icon("play"); bars.forEach((b) => b.classList.remove("on")); };
    let src = given;
    try { if (!src) src = await audioSrc(btn.dataset.clip); } catch (err) { toast(`音频取不到：${err.message}`, "bad"); return; }
    if (!src) { toast("这句没有录音", "", "info"); return; }
    $$(".cmp.playing, .sh-play.playing", document).forEach((b) => b !== btn && b.classList.remove("playing"));
    btn.classList.add("playing");
    const p = btn.querySelector(".pbtn"); if (p) p.innerHTML = icon("pause");
    const ok = await play(src, { rate, onTick: (q) => bars.forEach((b, i) => b.classList.toggle("on", i / bars.length < q)) });
    reset();
    if (ok === false && !btn.isConnected) return;
  }

  function phonemePop(pw) {
    const R = data.review;
    const s = (R.sentences || []).find((x) => pw.closest(`[data-id="${x.id}"]`));
    const wd = s && (s.words || [])[Number(pw.dataset.i)];
    if (!wd) return;
    const score = wd.score;
    const tone = score >= 80 ? "good" : score >= 65 ? "warn" : "bad";
    const ph = (wd.phonemes || []).filter((p) => p.score < 65);
    const tip = (s.pron_tips || {})[wd.w.toLowerCase()];
    if (R.kind === "read_aloud") { popover(pw, phonemeTable(wd)); return; }
    popover(pw, `<div class="row between"><div><div class="wc-word t-en">${esc(wd.w)}</div><div class="t-xs t-3">发音参考分 <b class="t-num">${score}</b></div></div><span class="chip ${tone}">${score >= 80 ? "好" : score >= 65 ? "一般" : "要练"}</span></div>
      ${ph.length ? `<div class="ph-cmp">${ph.map((p) => `<div><span class="t-xs t-3">标准</span><b class="t-en">/${esc(p.ipa)}/</b></div>${icon("arrowRight")}<div><span class="t-xs t-3">听起来像</span><b class="t-en bad-ink">/${esc(p.heard || "?")}/</b></div>`).join("")}</div>` : ""}
      ${tip ? `<p class="t-sm" style="margin-top:8px">${esc(tip)}</p>` : `<p class="t-sm t-2" style="margin-top:6px">${score >= 80 ? "这个词读得很好。" : "整体可以，元音再饱满一点。"}</p>`}`);
  }

  // ---------------------------------------------------------------- shadowing: listen → record → result
  function shadowFlow(startIdx = 0) {
    const R = data.review;
    const S = R.sentences || [];
    if (!S.length) return;
    let idx = Math.max(0, startIdx);
    let rec = null;
    let last = null; // {blob, url, result}
    const p = openLayer(`<div data-slot="sh"></div>`, { label: "跟读重练", onClose: () => { if (rec) rec.cancel(); stopAudio(); if (last?.url) URL.revokeObjectURL(last.url); } });
    p.classList.add("shadow-sheet");
    const steps = ["listen", "record", "result"];
    const draw = (st) => {
      const s = S[idx];
      const slot = p.querySelector('[data-slot="sh"]');
      const at = steps.indexOf(st);
      // The current step is visibly different from done / upcoming.
      const stepper = `<ol class="sh-steps" aria-label="跟读步骤">${["听", "跟读", "结果"].map((t, i) => `<li class="${i < at ? "done" : i === at ? "current" : ""}" ${i === at ? 'aria-current="step"' : ""}><span class="n">${i < at ? icon("check") : i + 1}</span>${t}</li>`).join("")}</ol>`;
      const demo = store.me?.features?.demo;
      let body = "";
      if (st === "listen") body = `
        <p class="sh-sentence t-en">${esc(s.natural)}</p>
        <button class="sh-play cmp-like" data-sh="play">${icon("speaker")}<span>${s.speaker ? "听示范" : "听地道说法"}</span>${waveOf(s.wave?.reference, 44, idx + 3, "wave native big")}</button>
        <div class="row" style="--gap:8px"><button class="btn btn-soft btn-sm" data-sh="slow">${icon("slow")}0.7× 慢速</button><span class="t-xs t-3 grow">听 1–2 遍，跟着节奏和重音</span></div>
        <button class="btn btn-primary btn-lg btn-block" data-sh="record" style="margin-top:18px">${demo ? `${icon("play")}播放学习者的跟读` : `${icon("mic")}我来跟读`}</button>
        ${demo ? `<p class="t-xs t-3" style="text-align:center;margin-top:8px">演示不用麦克风，放的是数据集里一位学习者的录音</p>` : ""}`;
      else if (st === "record") body = `
        <p class="sh-sentence t-en">${esc(s.natural)}</p>
        <div class="sh-rec"><span class="rec-ring"></span><button class="rec-btn" data-sh="stop" aria-label="停止录音">${icon("stop")}</button></div>
        <p class="t-sm t-2" style="text-align:center" aria-live="polite">${demo ? `正在播放学习者的录音（${esc(s.speaker.label)}）` : "正在录音 · 读完点停止"} <span class="t-num" data-slot="rec-t">0:00</span></p>`;
      else body = resultHtml(s);
      slot.innerHTML = `<div class="sheet-head"><h3>${s.speaker ? "跟读" : "跟读重练"} <span class="t-sm t-3 t-num">${idx + 1}/${S.length}</span></h3><button class="icon-btn" data-action="close" aria-label="关闭">${icon("close")}</button></div>${stepper}${body}`;
    };
    const resultHtml = (s) => {
      const r = last && last.result;
      const cmp = `<div class="compare"><button class="cmp" data-sh="mine"><span class="pbtn">${icon("play")}</span><span class="cmp-l">${s.speaker ? "学习者" : "刚才的你"}</span>${waveOf(s.wave?.learner, 36, idx + 11, "wave you")}<span></span></button>
          <button class="cmp" data-sh="native"><span class="pbtn accent">${icon("play")}</span><span class="cmp-l">${s.speaker ? "示范" : "地道说法"}</span>${waveOf(s.wave?.reference, 36, idx + 7, "wave native")}<span></span></button></div>`;
      let top;
      if (!r) top = `<div class="notice warn" style="margin:8px 0 4px">${icon("lock")}<span><strong>发音打分需要对话引擎。</strong>录音已存在本机，开引擎后可以在这里打分；现在可以先对比听一听，再自己评一下。</span></div>`;
      else if (r.error) top = `<div class="notice warn" style="margin:8px 0 4px">${icon("alert")}<span>打分没成功：${esc(r.error)}。录音还在，可以先对比听。</span></div>`;
      else if (r.validated && r.overall != null) top = `
        <div class="sh-score ${toneOf(r.overall)}"><div>${ring(r.overall, { size: 84, stroke: 8, label: `<b class="t-num" style="font-size:24px">${r.overall}</b>` })}</div>
          <div><div class="t-h3">${s.speaker ? "总分" : "发音参考分"} ${r.overall}</div><div class="t-sm t-2">${last.applied ? "80 分以上：这条错题算复习了一次“记得”。" : r.overall >= 80 ? (s.item_id ? "读得不错，自己评一下记得怎么样。" : "80 分以上算读对了。") : s.item_id ? "低于 80 分，再来一次试试，或者自己评一下。" : "低于 80 分，要再练。"}</div></div></div>
        ${(r.words || []).length ? `<p class="said t-en">${r.words.map((w, i) => `<span class="pw ${w.score >= 80 ? "good" : w.score >= 65 ? "ok" : "bad"} ${(w.phonemes || []).length ? "has" : ""}" ${(w.phonemes || []).length ? `data-rw="${i}" tabindex="0" role="button"` : ""}>${esc(w.w)}</span>`).join(" ")}</p>
        ${r.words.some((w) => (w.phonemes || []).length) ? `<p class="t-xs t-3">点单词看每个音素</p>` : ""}` : ""}
        ${s.expert ? expertHtml(s) : ""}`;
      else top = `<div class="sh-score flu-only"><div class="sh-wpm"><b class="t-num">${r.wpm != null ? Math.round(r.wpm) : "—"}</b><span>词/分钟</span></div>
          <div><div class="t-h3">已收到你的跟读</div><div class="t-sm t-2">发音分还在验证，暂不显示（只给语速等客观指标）。跟着地道说法对比听，然后自己评一下记得怎么样。</div></div></div>`;
      const needSelf = s.item_id && !(last && last.applied);
      return `${top}${cmp}
        ${needSelf ? `<div class="t-caps" style="margin:16px 0 8px">这句记得怎么样？</div><div class="rate" role="group" aria-label="自评">${RATINGS.map((x) => `<button class="rate-btn ${x.key}" data-rate="${x.key}"><b>${x.label}</b><span>${x.hint}</span></button>`).join("")}</div>` : ""}
        <div class="row" style="--gap:8px;margin-top:18px"><button class="btn btn-outline grow" data-sh="record">${icon("repeat")}再来一次</button>
        ${idx < S.length - 1 ? `<button class="btn btn-primary grow" data-sh="next">下一句 ${icon("arrowRight")}</button>` : `<button class="btn btn-primary grow" data-action="close">${icon("check")}完成</button>`}</div>`;
    };
    let recTimer = 0;
    p.addEventListener("click", async (e) => {
      const rt = e.target.closest("[data-rate]");
      if (rt) {
        const s = S[idx];
        await queueReview({ item_id: s.item_id, rating: rt.dataset.rate, spoken_score: last?.result?.overall ?? null, source: "shadow" });
        $$("[data-rate]", p).forEach((b) => b.setAttribute("aria-pressed", String(b === rt)));
        toast(`已记下：${RATINGS.find((x) => x.key === rt.dataset.rate).hint}后再复习`, "good", "clock");
        return;
      }
      const rw = e.target.closest("[data-rw]");
      if (rw) { popover(rw, phonemeTable(last.result.words[Number(rw.dataset.rw)])); return; }
      const b = e.target.closest("[data-sh]");
      if (!b) return;
      const a = b.dataset.sh;
      const s = S[idx];
      if (a === "play" || a === "slow") playCompare(b, { rate: a === "slow" ? 0.7 : 1, src: await audioSrc(s.native_audio).catch(() => null) });
      else if (a === "native") playCompare(b, { src: await audioSrc(s.native_audio).catch(() => null) });
      else if (a === "mine") { if (last) playCompare(b, { src: last.url }); }
      else if (a === "next") { idx++; last = null; draw("listen"); }
      else if (a === "record") {
        stopAudio();
        const demo = !!store.me?.features?.demo;
        try { rec = demo ? await replay(await audioSrc(s.user_audio)) : await record(); } catch (err) { toast(err.message, "bad", "micOff"); return; }
        draw("record");
        const t0 = Date.now();
        recTimer = setInterval(() => { const sec = Math.round((Date.now() - t0) / 1000); const n = p.querySelector('[data-slot="rec-t"]'); if (n) n.textContent = `0:${String(sec).padStart(2, "0")}`; if (sec >= 30) p.querySelector('[data-sh="stop"]')?.click(); }, 500);
        if (demo) { const mine = rec; rec.ended.then((ok) => { if (ok && rec === mine) p.querySelector('[data-sh="stop"]')?.click(); }); }
      } else if (a === "stop") {
        clearInterval(recTimer);
        const blob = await rec.stop();
        rec = null;
        if (last?.url) URL.revokeObjectURL(last.url);
        last = { blob, url: URL.createObjectURL(blob), result: null, applied: false, reviewId: ulid() };
        const cur = last;
        if (engineReady()) {
          p.querySelector('[data-slot="sh"]').insertAdjacentHTML("beforeend", `<p class="t-sm t-3" style="text-align:center;margin-top:8px"><span class="spin"></span> 正在打分…</p>`);
          try { cur.result = await (await ensureEngine()).assess(blob, s.natural); }
          catch (err) { cur.result = { error: err.message }; }
        } else {
          // Kept on this device so it can be scored once an engine is up.
          idb.put("shadows", { id: cur.reviewId, session_id: id, sentence_id: s.id, text: s.natural, item_id: s.item_id || null, blob, at: new Date().toISOString() }).catch(() => {});
        }
        const scores = cur.result && !cur.result.error ? cur.result : null;
        const passed = !!(scores && scores.validated && scores.srs && scores.srs.passed === true);
        // The hub records the shadow (and, only when validated && ≥ 80, one “good” review itself).
        try {
          const r = await hub.saveShadow(id, { reviewId: cur.reviewId, sentenceId: s.id, itemId: s.item_id || null, scores, audio: blob });
          cur.applied = !!(r && r.srs && r.srs.applied);
          // The hub knows which card this sentence became even if the review JSON doesn't say.
          if (!s.item_id && r && r.srs && r.srs.item_id) s.item_id = r.srs.item_id;
        } catch (err) {
          if (passed && s.item_id) { await queueReview({ item_id: s.item_id, rating: "good", spoken_score: scores.overall, source: "shadow" }); cur.applied = true; }
        }
        if (cur.applied) toast("80 分以上，这条错题算复习了一次“记得”", "good", "check");
        draw("result");
      }
    });
    draw("listen");
    if (!store.shot) setTimeout(() => p.querySelector('[data-sh="play"]')?.click(), 250);
    return p;
  }

  load();
  return () => { disposed = true; clearTimeout(poll); closePopover(); stopAudio(); blobUrls.forEach((u) => URL.revokeObjectURL(u)); };
}

// ------------------------------------------------------------------ sections
const toneOf = (v) => (v >= 80 ? "good" : v >= 65 ? "ok" : "bad");

/** Every phoneme of one word: expected, heard, machine score (+ the expert's 0–2 where known). */
function phonemeTable(wd) {
  const ph = wd.phonemes || [];
  const expert = ph.some((p) => p.expert != null);
  const heard = (x) => (x ? `/${esc(x)}/` : "漏读");
  return `<div class="row between"><div class="wc-word t-en">${esc(wd.w)}</div><span class="chip ${{ good: "good", ok: "warn", bad: "bad" }[toneOf(wd.score)]}">机器 ${wd.score}${wd.expert != null ? ` · 专家 ${wd.expert * 10}` : ""}</span></div>
    <table class="ph-table"><thead><tr><th>应读</th><th>${expert ? "机器听到" : "听起来像"}</th>${expert ? "<th>专家听到</th>" : ""}<th>机器分</th>${expert ? "<th>专家分</th>" : ""}</tr></thead><tbody>
    ${ph.map((p) => `<tr class="${toneOf(p.score)}"><td class="t-en">/${esc(p.ipa)}/</td><td class="t-en">${p.score >= 80 ? "—" : heard(p.heard)}</td>${expert ? `<td class="t-en">${p.expert_heard == null ? "—" : heard(p.expert_heard)}</td>` : ""}<td class="t-num">${p.score}</td>${expert ? `<td class="t-num">${p.expert != null ? Math.round(p.expert * 50) : "—"}</td>` : ""}</tr>`).join("")}
    </tbody></table>${expert ? `<p class="t-xs t-3">听到什么：机器只在低于 80 分时提示，专家只记明显读错的。专家分换算成了百分制，“—”是没有记录。</p>` : ""}`;
}

function expertHtml(s) {
  const m = s.result.accuracy, x = s.expert.accuracy * 10, d = m - x;
  const say = Math.abs(d) < 15 ? "两边接近。" : d > 0 ? "机器给高了，这句它没听出全部问题。" : "机器比专家严。";
  return `<div class="notice" style="margin-top:12px">${icon("people")}<span>只看发音准确度，不算流利度：机器 <b class="t-num">${m}</b>，专家 <b class="t-num">${x}</b>。${say}</span></div>`;
}

/** Read-aloud sessions: machine vs. expert, one row per sentence (two dots, values printed). */
function readAloudHero(R) {
  const S = R.sentences || [];
  const row = (s, i) => {
    const m = s.result.accuracy, x = s.expert.accuracy * 10;
    return `<div class="cmp-row" title="${esc(s.natural)} 机器 ${m}，专家 ${x}"><span class="t-num t-3">${i + 1}</span>
      <span class="cmp-track"><i class="link" style="left:${Math.min(m, x)}%;width:${Math.abs(m - x)}%"></i><i class="dot expert" style="left:${x}%"></i><i class="dot machine" style="left:${m}%"></i></span>
      <span class="t-num cmp-v">${m}</span><span class="t-num cmp-v">${x}</span></div>`;
  };
  return `<section class="card card-lg rv-hero">
    <h2 class="t-h3">发音准确度：机器和专家</h2>
    <div class="cmp-chart"><div class="cmp-row cmp-head"><span></span><span class="cmp-scale"><span>0</span><span>50</span><span>100</span></span><span class="cmp-v"><i class="dot machine"></i>机器</span><span class="cmp-v"><i class="dot expert"></i>专家</span></div>
      ${S.map(row).join("")}</div>
    <p class="t-sm t-2" style="margin-top:12px">${esc(R.summary_zh || "")}</p>
  </section>`;
}
const deltaHtml = (d) => (d == null ? "" : `<span class="delta ${d > 0 ? "up" : d < 0 ? "down" : "flat"}">${icon(d >= 0 ? "arrowUp" : "arrowDown")}${d > 0 ? "+" : ""}${d}</span>`);

function heroHtml(R, c, d) {
  const sc = R.scores || {};
  return `<section class="card card-lg rv-hero">
    <div class="rv-score">
      ${ring(sc.overall || 0, { size: 132, stroke: 8, label: `<span><b class="t-display t-num big">${sc.overall ?? "—"}</b><span class="t-xs t-3 block">总分 · 估计</span></span>` })}
      <div class="rv-score-meta">
        ${sc.cefr ? `<span class="chip accent">CEFR ${esc(sc.cefr)} · 估计</span>` : ""}
        ${d.delta && d.delta.overall != null ? `<span class="delta ${d.delta.overall >= 0 ? "up" : "down"}">${icon(d.delta.overall >= 0 ? "arrowUp" : "arrowDown")}比上次 ${d.delta.overall >= 0 ? "+" : ""}${d.delta.overall}</span>` : ""}
        <div class="rv-facts"><div><b class="t-num">${Math.max(1, Math.round((R.duration_s || 0) / 60))}</b><span>分钟</span></div><div><b class="t-num">${R.words ?? "—"}</b><span>开口词数</span></div><div><b class="t-num">${R.turns ?? "—"}</b><span>轮对话</span></div></div>
      </div>
    </div>
    ${R.summary_zh ? `<div class="rv-quote">${avatarThumb(c.id, 36)}<p>${esc(R.summary_zh)}</p></div>` : `<div class="rv-quote"><p>这次只有原始转写（引擎提前结束），总评会在下次引擎在线时补上。</p></div>`}
    <p class="t-xs t-3" style="margin-top:10px">${icon("info", 'style="width:13px;height:13px;display:inline;vertical-align:-2px"')} 所有分数都是模型估计，只用来看趋势。</p>
  </section>`;
}

function ieltsHero(R, c) {
  const I = R.ielts;
  const crit = [["fc", "流利与连贯", "FC"], ["lr", "词汇丰富度", "LR"], ["gra", "语法多样与准确", "GRA"], ["p", "发音", "P"]].filter(([k]) => k !== "p" || R.pron_validated);
  return `<section class="card card-lg rv-hero">
    <div class="rv-score">
      <div class="band"><span class="t-xs t-3">Band 估分</span><b class="t-display t-num">${Number(I.band).toFixed(1)}</b><span class="chip sm warn">${icon("info")}仅供参考</span></div>
      <div class="band-crit">${crit.map(([k, label, abbr]) => `<div class="bc"><div class="row between"><span class="t-sm">${label}</span><b class="t-num">${Number(I[k] ?? 0).toFixed(1)}</b></div>
        <div class="bar"><i style="--v:${((I[k] || 0) / 9) * 100}%"></i></div><span class="t-xs t-3">${abbr}</span></div>`).join("")}</div>
    </div>
    ${R.summary_zh ? `<div class="rv-quote">${avatarThumb(c.id, 36)}<p>${esc(R.summary_zh)}</p></div>` : ""}
  </section>`;
}

function subscoresHtml(R, d) {
  const sc = R.scores || {};
  const dl = d.delta || {};
  const items = [
    R.pron_validated && sc.pron != null ? { key: "pron", label: "发音", v: sc.pron, tag: "参考分" } : null, // validated assessment
    R.fluency_validated && sc.fluency != null ? { key: "fluency", label: "流利度", v: sc.fluency, tag: "参考分" } : null,
    sc.grammar != null ? { key: "grammar", label: "语法", v: sc.grammar } : null,
    sc.vocab != null ? { key: "vocab", label: "词汇", v: sc.vocab } : null,
  ].filter(Boolean);
  if (!items.length) return "";
  return `<section class="subscores" style="--cols:${items.length}">${items.map((s) => `
    <div class="card subscore ${scoreTone(s.v)}"><div class="row between"><span class="t-sm t-2">${s.label}<span class="est">${s.tag || "估计"}</span></span>${deltaHtml(dl[s.key])}</div>
      <b class="t-num sub-v">${s.v}</b><div class="bar thin ${scoreTone(s.v)}"><i style="--v:${s.v}%"></i></div></div>`).join("")}</section>
    ${!R.pron_validated ? `<p class="t-xs t-3 pron-note">发音分还在验证（模型没过门槛），这次不显示发音分和音素明细。</p>` : ""}`;
}

function fluencyHtml(R) {
  const f = R.fluency;
  if (!f) return "";
  const lo = 60, hi = 180;
  const pct = (v) => Math.max(0, Math.min(100, ((v - lo) / (hi - lo)) * 100));
  return `<section class="card card-lg flu">
    <div class="row between"><h2 class="t-h3">流利度</h2><span class="t-xs t-3">来自词级时间戳 · 客观指标</span></div>
    ${f.wpm != null ? `<div class="wpm">
      <div class="row between"><span class="t-sm t-2">语速</span><span><b class="t-num" style="font-size:22px">${Math.round(f.wpm)}</b> <span class="t-xs t-3">词/分钟</span></span></div>
      <div class="wpm-track"><span class="band" style="left:${pct(120)}%;width:${pct(150) - pct(120)}%"></span><span class="mark" style="left:${pct(f.wpm)}%"></span></div>
      <div class="slider-ticks"><span>60</span><span>自然口语 120–150</span><span>180</span></div>
    </div>` : ""}
    <div class="flu-grid">
      <div><b class="t-num">${f.pauses_gt1s ?? "—"}</b><span>次长停顿 &gt;1 秒</span></div>
      <div><b class="t-num">${f.avg_pause_s != null ? `${f.avg_pause_s}s` : "—"}</b><span>平均停顿</span></div>
      <div><b class="t-num">${f.longest_run ?? "—"}</b><span>最长连贯词数</span></div>
    </div>
    ${(f.fillers || []).length ? `<div class="fillers"><span class="t-sm t-2">口头禅</span>${f.fillers.map((x) => `<span class="chip sm ${x.n >= 5 ? "warn" : ""}"><b class="t-en">${esc(x.w)}</b>×${x.n}</span>`).join("")}</div>` : ""}
  </section>`;
}

function targetsHtml(R) {
  if (!(R.targets || []).length) return "";
  return `<section class="card card-lg">
    <div class="row between"><h2 class="t-h3">${icon("target")} 目标表达</h2><span class="t-xs t-3">来自错题本</span></div>
    <ul class="tgt">${R.targets.map((t) => `<li class="${t.used ? "ok" : ""}">${icon(t.used ? "check" : "repeat")}<span class="t-en">${esc(t.expression)}</span><span class="t-xs t-3">${t.used ? "用上了，复习间隔延长" : "这次没用上，下次继续引导"}</span></li>`).join("")}</ul>
  </section>`;
}

function saidLine(s, R) {
  if (R.pron_validated && (s.words || []).length) {
    return s.words.map((w, i) => {
      const tone = w.score >= 80 ? "good" : w.score >= 65 ? "ok" : "bad";
      return `<span class="pw ${tone} has" data-i="${i}" tabindex="0" role="button">${esc(w.w)}</span>`;
    }).join(" ");
  }
  return tappableWords(s.original);
}

function sentencesHtml(R) {
  const S = R.sentences || [];
  if (!S.length) return `<div class="card card-lg empty" style="margin-top:10px"><h3>这次没有需要改写的句子</h3><p>说得很顺。可以看看完整转写，或者下次挑战更高难度。</p></div>`;
  return `${R.pron_validated ? `<div class="legend-pron"><span class="t-xs t-3">发音（参考分）</span><span class="lp good">好</span><span class="lp ok">一般</span><span class="lp bad">要练</span><span class="t-xs t-3 grow" style="text-align:right">点单词看音素</span></div>` : ""}
  <div class="stack sentences">${S.map((s, i) => `
    <article class="card card-lg sent" data-id="${esc(s.id)}">
      <div class="row between"><span class="t-xs t-3">${s.speaker ? `第 ${i + 1} 句 · 学习者 ${esc(s.speaker.label)}` : `第 ${(s.turn_index ?? i) + 1} 轮 · 你说`}</span><div class="row" style="--gap:4px">${(s.categories || []).map((k) => `<span class="chip sm">${CATEGORY_LABEL[k] || esc(k)}</span>`).join("")}</div></div>
      <p class="said t-en">${saidLine(s, R)}</p>
      ${s.natural === s.original ? "" : `<div class="natural"><span class="t-xs t-3">地道说法</span><p class="diff t-en">${diffHtml(s.original, s.natural)}</p></div>`}
      ${s.explanation_zh ? `<p class="explain">${esc(s.explanation_zh)}</p>` : ""}
      <div class="compare">
        <button class="cmp" data-play="you" data-clip="${esc(s.user_audio || "")}" ${s.user_audio ? "" : "disabled"}><span class="pbtn">${icon("play")}</span><span class="cmp-l">${s.speaker ? "学习者" : "你的录音"}</span>${waveOf(s.wave?.learner, 36, i + 2, "wave you")}<span class="t-xs t-3">${s.user_audio ? "" : "无"}</span></button>
        <button class="cmp" data-play="native" data-clip="${esc(s.native_audio || "")}" ${s.native_audio ? "" : "disabled"}><span class="pbtn accent">${icon("play")}</span><span class="cmp-l">${s.speaker ? "示范" : "地道说法"}</span>${waveOf(s.wave?.reference, 36, i + 7, "wave native")}<span></span></button>
      </div>
      <div class="row wrap sent-actions" style="--gap:8px">
        <button class="btn btn-primary btn-sm" data-shadow="${esc(s.id)}">${icon("repeat")}${s.speaker ? "跟读这句" : "跟读重练"}</button>
        ${s.item_id ? `<span class="chip sm good">${icon("check")}已加入错题本</span>` : ""}
      </div>
    </article>`).join("")}</div>
  <button class="btn btn-outline btn-block" data-act="shadow-all" style="margin-top:16px">${icon("repeat")}把 ${S.length} 句都跟读一遍</button>`;
}

function scriptHtml(R) {
  const T = R.transcript || [];
  const fixed = new Set((R.sentences || []).map((s) => s.turn_index));
  if (!T.length) return `<div class="card card-lg empty"><p>没有转写。</p></div>`;
  return `<div class="card card-lg script">${T.map((l) => `
    <div class="sl ${l.role === "ai" ? "ai" : "user"}">${l.role === "ai" ? avatarThumb(R.character, 28) : `<span class="me">你</span>`}<p class="t-en">${esc(l.text)}${l.role !== "ai" && fixed.has(l.turn_index) ? ` <span class="chip sm warn">${icon("sparkle")}有改写</span>` : ""}${l.zh ? `<span class="zh-line">${esc(l.zh)}</span>` : ""}</p></div>`).join("")}</div>`;
}

function tipsHtml(R) {
  const tips = R.tips_zh || [];
  const n = (R.sentences || []).filter((s) => s.item_id).length;
  return `<div class="stack">${tips.map((t, i) => `<div class="card tip-card"><span class="tip-n t-display">${i + 1}</span><p>${esc(t)}</p></div>`).join("")}
    ${n ? `<div class="notice info">${icon("info")}<span>这 ${n} 句已进错题本，按遗忘曲线复习；下次对话她会引导你用上其中的表达。</span></div>` : ""}</div>`;
}
