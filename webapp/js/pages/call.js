// 通话页：形象全屏 + 悬浮控制栏 + 气泡流/字幕 + 四种状态 + Coach/Duplex 差异 + 冷启动
// + 帮我说 + 点句翻译/慢速重播 + 点词释义 + 雅思本地计时 + 空闲/时长提醒 + 出错与文字备用通道。
// UI only: the call itself is the `call` singleton (call/session.js) and keeps running in
// the background when the user leaves this page.

import { icon } from "../icons.js";
import { store, subscribe, setSettings, charById, scenarioByKey } from "../store.js";
import { engineReady, engineEta, remainingMin, fmtRemain, ensureEngine } from "../engine_ctl.js";
import { call } from "../call/session.js";
import { AvatarStage } from "../stage/avatar.js";
import { play, stopAudio } from "../audio.js";
import { hub } from "../api/index.js";
import { $, $$, esc, avatarThumb, tappableWords, wordPopover, openLayer, closeLayer, toast, engineStepper, reducedMotion, closePopover } from "../ui.js";

const STATE_COPY = {
  listening: { pill: "轮到你说", sub: "在听", ic: "ear" },
  user_speaking: { pill: "你在说…", sub: "在听你说", ic: "mic" },
  thinking: { pill: "她在想…", sub: "思考中", ic: "sparkle" },
  speaking: { pill: "她在说", sub: "可以随时打断", ic: "speaker" },
  interrupted: { pill: "你打断了她", sub: "她停下来听你说", ic: "hand" },
  duplex: { pill: "", sub: "全双工 · 随时插话", ic: "bolt" },
};
const PILL_STATE = { user_speaking: "listening" }; // visual state for CSS (4 designed states)
const EMO = { listening: "neutral", user_speaking: "neutral", thinking: "thinking", speaking: "happy", interrupted: "surprised", duplex: "happy" };

const IELTS_PARTS = [
  { part: 1, label: "P1", phases: [{ key: "answer", label: "问答", s: 270 }] },
  { part: 2, label: "P2", phases: [{ key: "prep", label: "准备时间", s: 60 }, { key: "answer", label: "作答时间", s: 120 }] },
  { part: 3, label: "P3", phases: [{ key: "answer", label: "讨论", s: 270 }] },
];

export function mount(root, route) {
  const P = route.params;
  const s = store.settings;
  // A live call wins over the current selection (we came back to it).
  const live = call.active || call.phase === "ending";
  const mode = live ? call.mode : P.mode || s.mode;
  const charId = live ? call.character : s.character;
  const scenarioKey = live ? call.scenario : s.scenario;
  const c = charById(charId);
  const sc = scenarioByKey(scenarioKey);
  const duplex = mode === "duplex";
  const ielts = sc.key === "ielts";
  let view = innerWidth >= 1024 ? "bubbles" : s.view;
  let openMsg = null;
  const zhShown = new Set();
  const seen = new Set(); // bubbles already on screen: no entry animation on re-render

  root.innerHTML = `
  <div class="call" data-state="${duplex ? "duplex" : "listening"}" data-mode="${mode}" data-view="${view}" data-cold="1" data-char-theme="${c.id}">
    <div class="call-bg" aria-hidden="true"><i class="aur a1"></i><i class="aur a2"></i><i class="aur a3"></i></div>
    <div class="call-main">
      <div class="call-stage" id="call-stage" aria-label="${esc(c.name)} 的形象"></div>
      <div class="stage-load" data-slot="stage-load" hidden><span class="spin"></span><span data-slot="stage-pct">正在加载形象…</span></div>
      <div class="think-orbit" aria-hidden="true"><i></i><i></i><i></i></div>
      <div class="speak-glow" aria-hidden="true"></div>

      <header class="call-top">
        <a class="call-btn ghost" href="#/home" aria-label="返回首页（通话在后台保持）">${icon("back")}</a>
        <div class="call-id">
          ${avatarThumb(c.id, 36)}
          <div class="ci-text"><div class="ci-name">${esc(c.name)}<span class="eq" aria-hidden="true"><i></i><i></i><i></i><i></i></span></div>
            <div class="ci-sub"><span data-slot="status">${duplex ? STATE_COPY.duplex.sub : "连接中"}</span> · <span class="t-num" data-slot="clock">00:00</span></div></div>
        </div>
        <div class="call-badges">
          ${duplex ? `<span class="glass-chip">${icon("bolt")}Duplex</span>` : `<span class="glass-chip">${icon("bubbles")}Coach · ${esc(s.level)}</span>`}
          <button class="glass-chip remain" data-action="engine-sheet" aria-label="引擎剩余时长">${icon("timer")}<span class="t-num" data-slot="remain">${fmtRemain(remainingMin()) || "引擎"}</span></button>
        </div>
        <button class="call-btn ghost" data-action="settings" aria-label="通话设置">${icon("settings")}</button>
      </header>

      ${duplex
        ? `<button class="rt-meter" data-action="rt" data-rt="warming" aria-label="实时性，点开看详情"><span class="rt-bars"><i></i><i></i><i></i></span><span data-slot="rt"><b>实时性</b> · 测量中</span></button>`
        : `<div class="turn-pill" role="status" aria-live="polite"><span class="tp-ico">${icon("ear")}</span><span data-slot="pill">轮到你说</span>
            <span class="tp-who"><span class="who you">你</span><span class="who her">她</span></span></div>`}

      ${ielts ? ieltsHtml(sc) : ""}
      <div data-slot="banner"></div>

      <aside class="convo-panel" aria-label="对话记录">
        <div class="cp-head show-desktop"><div class="seg" role="tablist"><button role="tab" aria-selected="true" data-cp="convo">对话</button><button role="tab" aria-selected="false" data-cp="targets">目标表达 <span class="count" data-slot="tcount">0/0</span></button></div></div>
        <div class="convo" id="convo" tabindex="0" aria-live="polite"></div>
        <div class="cp-targets" data-slot="cp-targets" hidden></div>
        ${duplex ? "" : `<div class="targets-tray" aria-label="目标表达" data-slot="tray"></div>`}
      </aside>
      <div class="captions" id="captions" aria-live="polite"></div>
    </div>

    <nav class="call-dock" aria-label="通话控制">
      ${duplex ? duplexLanes() : ""}
      <form class="text-dock" data-slot="text-dock" hidden>
        <input class="input glass-input" name="t" autocomplete="off" placeholder="打字和她聊（备用通道）" aria-label="输入英文">
        <button class="btn btn-primary" type="submit" aria-label="发送">${icon("arrowRight")}</button>
      </form>
      <div class="dock-row">
        <button class="dock-btn" data-action="view" aria-pressed="${view === "captions"}" aria-label="字幕 / 气泡切换">
          <span class="db-ico">${icon(view === "captions" ? "bubbles" : "captions")}</span><span class="db-label">${view === "captions" ? "气泡" : "字幕"}</span></button>
        <button class="dock-btn" data-action="help" ${duplex ? 'aria-disabled="true" title="Duplex 模式不支持帮我说"' : ""} aria-label="帮我说">
          <span class="db-ico">${icon("lifebuoy")}</span><span class="db-label">帮我说</span></button>
        <button class="mic-btn" data-action="mic" aria-pressed="true" aria-label="麦克风（开）">
          <span class="vr r1"></span><span class="vr r2"></span><span class="vr r3"></span>
          <span class="mic-core">${icon("mic")}</span></button>
        <button class="dock-btn" data-action="interrupt" ${duplex ? 'aria-disabled="true" title="Duplex 里直接说话就是打断"' : ""} aria-label="打断她">
          <span class="db-ico">${icon("hand")}</span><span class="db-label">打断</span></button>
        <button class="dock-btn hang" data-action="hangup" aria-label="挂断">
          <span class="db-ico">${icon("hangup")}</span><span class="db-label">挂断</span></button>
      </div>
    </nav>
    <div class="credit-line" data-slot="credit"></div>
    <div data-slot="overlay"></div>
  </div>`;

  const callEl = $(".call", root);
  const convo = $("#convo", root);
  const caps = $("#captions", root);
  const stageHost = $("#call-stage", root);

  // ---------------------------------------------------------------- avatar
  const layoutFor = () => {
    const wide = innerWidth >= 1024;
    const H = stageHost.clientHeight || innerHeight;
    if (wide) return { pad_top: 118, pad_bottom: Math.round(H * 0.33), x: 0.5, scale: 1 };
    return view === "bubbles"
      ? { pad_top: duplex ? 112 : 118, portrait_pad_bottom: Math.round(H * (duplex ? 0.55 : 0.47)), x: 0.5, scale: 1.02 }
      : { pad_top: 120, portrait_pad_bottom: Math.round(H * 0.37), x: 0.5, scale: 1.02 };
  };
  const loadEl = $('[data-slot="stage-load"]', root);
  const loadTimer = setTimeout(() => { loadEl.hidden = false; }, 400);
  const avatar = new AvatarStage(stageHost, c.id, {
    layout: layoutFor(),
    onProgress: (got, total) => {
      const pct = total ? Math.round((got / total) * 100) : 0;
      $('[data-slot="stage-pct"]', root).textContent = `正在加载形象 ${pct}%${total ? `（${(got / 1048576).toFixed(1)} / ${(total / 1048576).toFixed(1)} MB）` : ""}`;
    },
  });
  avatar.ready.then((kind) => {
    clearTimeout(loadTimer);
    loadEl.hidden = true;
    if (kind === "disposed") return;
    $('[data-slot="credit"]', root).textContent = avatar.credit || "";
    applyAvatar();
  });
  const applyAvatar = () => {
    avatar.relayout(layoutFor());
    avatar.setEmotion(EMO[call.conv] || "neutral");
    avatar.setActivity(call.conv === "speaking" ? "speaking" : call.conv === "thinking" ? "thinking" : "listening");
  };
  const onResize = () => avatar.relayout(layoutFor());
  addEventListener("resize", onResize);

  // ---------------------------------------------------------------- rendering
  const sentHtml = (m) => (m.sentences || []).map((x, i) => `<span class="sent" data-i="${i}">${tappableWords(x.text)}</span>`).join(" ");
  const zhOf = (m) => (m.sentences || []).map((x) => x.zh).filter(Boolean).join(" ");
  const aiBubble = (m) => {
    if (m.thinking) return `<div class="msg ai thinking ${seen.has(m.id) ? "seen" : ""}"><div class="bubble"><span class="dots"><i></i><i></i><i></i></span></div></div>`;
    const showZh = (s.auto_translate || zhShown.has(m.id)) && zhOf(m);
    return `
    <div class="msg ai ${m.cut ? "cut" : ""} ${m.live ? "live" : ""} ${openMsg === m.id ? "open" : ""} ${seen.has(m.id) ? "seen" : ""}" data-id="${m.id}">
      <div class="bubble">
        <p class="en t-en">${sentHtml(m)}${m.cut ? '<span class="cut-mark">—</span>' : ""}</p>
        ${showZh ? `<p class="zh">${esc(zhOf(m))}</p>` : ""}
        ${m.target ? `<span class="target-hit">${icon("target")}在引导你用：<b class="t-en">${esc(m.target)}</b></span>` : ""}
        ${m.cut ? `<span class="chip sm warn cut-tag">${icon("hand")}已打断</span>` : ""}
      </div>
      <div class="msg-actions" role="toolbar" aria-label="这句话">
        <button class="ma" data-action="translate" ${duplex ? 'aria-disabled="true"' : ""}>${icon("translate")}翻译</button>
        <button class="ma" data-action="slow">${icon("slow")}慢速重播</button>
        <button class="ma" data-action="replay">${icon("repeat")}重播</button>
        <button class="ma" data-action="save">${icon("bookmark")}收藏</button>
      </div>
    </div>`;
  };
  const userBubble = (m) => `
    <div class="msg user ${m.partial ? "partial" : ""} ${seen.has(m.id) ? "seen" : ""}" data-id="${m.id}">
      <div class="bubble"><p class="t-en">${m.partial && !m.text ? '<span class="t-3">正在听…</span>' : esc(m.text)}${m.partial ? '<span class="caret"></span>' : ""}</p>
      ${m.logged ? `<button class="logged" data-action="logged" data-n="${m.logged}" aria-label="已静默记录 ${m.logged} 处可改进">${icon("sparkle")}${m.logged}</button>` : ""}
      ${m.overlap ? `<span class="chip sm info">${icon("bolt")}插话</span>` : ""}</div>
    </div>`;

  function renderConvo() {
    const nearBottom = convo.scrollHeight - convo.scrollTop - convo.clientHeight < 80;
    let html = duplex
      ? `<div class="convo-start t-xs">${icon("bolt")}全双工：可以随时插话，她也可能抢话 · 翻译在复盘里提供</div>`
      : `<div class="convo-start t-xs">${icon("lock")}对话中不纠错 · 错误静默记录，挂断后统一复盘</div>`;
    for (const m of call.messages) html += m.role === "ai" ? aiBubble(m) : userBubble(m);
    convo.innerHTML = html;
    call.messages.forEach((m) => seen.add(m.id));
    renderCaptions();
    if (nearBottom || call.messages.at(-1)?.role === "user") requestAnimationFrame(() => { convo.scrollTo({ top: convo.scrollHeight, behavior: "instant" }); }); // instant: re-renders would cancel a smooth scroll halfway
  }
  function renderCaptions() {
    const ai = call.messages.findLast((m) => m.role === "ai");
    const user = call.messages.findLast((m) => m.role === "user");
    const userAfter = user && ai ? call.messages.indexOf(user) > call.messages.indexOf(ai) : !!user;
    let h = "";
    if (user && user.text) h += `<div class="cap-user t-en ${user.partial ? "live" : ""}">${esc(user.text)}${user.partial ? '<span class="caret"></span>' : ""}</div>`;
    if (ai && ai.thinking) h += `<div class="cap-ai thinking"><span class="dots"><i></i><i></i><i></i></span></div>`;
    else if (ai) {
      const last = ai.sentences.at(-1);
      h += `<div class="cap-ai ${ai.live ? "live" : ""}"><p class="en t-en">${tappableWords(ai.sentences.slice(-2).map((x) => x.text).join(" "))}</p>${last && last.zh ? `<p class="zh">${esc(ai.sentences.slice(-2).map((x) => x.zh).filter(Boolean).join(" "))}</p>` : ""}</div>`;
    }
    caps.innerHTML = h || `<div class="cap-ai"><p class="en t-3">${duplex ? "直接开口就行" : "等她开场，或者你先说"}</p></div>`;
    caps.dataset.userLast = userAfter ? "1" : "0";
  }
  function renderTargets() {
    const t = call.targets;
    const tray = $('[data-slot="tray"]', root);
    const html = t.length ? `<span class="tt-label">${icon("target")}目标表达</span>${t.map((x) => `<span class="tt ${x.used ? "used" : ""}">${x.used ? icon("check") : ""}<span class="t-en">${esc(x.expression)}</span></span>`).join("")}` : "";
    if (tray) { tray.innerHTML = html; tray.hidden = !t.length; }
    $('[data-slot="tcount"]', root).textContent = `${t.filter((x) => x.used).length}/${t.length}`;
    $('[data-slot="cp-targets"]', root).innerHTML = t.length
      ? `<ul class="tgt">${t.map((x) => `<li class="${x.used ? "ok" : ""}">${icon(x.used ? "check" : "target")}<span class="t-en">${esc(x.expression)}</span><span class="t-xs t-3">${x.used ? "用上了" : "她会找机会引导你"}</span></li>`).join("")}</ul>`
      : `<p class="t-sm t-3" style="padding:16px">错题本里还没有要引导的表达。</p>`;
  }
  function renderConv() {
    const st = call.conv;
    callEl.dataset.state = duplex ? "duplex" : PILL_STATE[st] || st;
    callEl.dataset.userTalking = st === "user_speaking" ? "1" : "0";
    const copy = STATE_COPY[st] || STATE_COPY.listening;
    const pill = $('[data-slot="pill"]', root);
    if (pill) pill.textContent = copy.pill;
    const ico = $(".tp-ico", root);
    if (ico) ico.innerHTML = icon(copy.ic);
    $('[data-slot="status"]', root).textContent = call.phase === "connecting" ? "连接中" : copy.sub;
    applyAvatar();
  }
  function renderBanner() {
    const slot = $('[data-slot="banner"]', root);
    const w = call.maxWarning || call.idleWarning;
    if (!w) { slot.innerHTML = ""; return; }
    const left = Math.max(0, Math.round(w.shutdown_in_s - (Date.now() - w.at) / 1000));
    const mmss = `${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`;
    slot.innerHTML = call.maxWarning
      ? `<div class="idle-banner max" role="alert">${icon("timer")}<div class="grow"><b>即将结束并复盘</b><div class="t-xs" style="opacity:.8">单次 2 小时上限快到了，<span class="t-num" data-slot="bn-left">${mmss}</span> 后自动复盘并关机（不能续时）</div></div></div>`
      : `<div class="idle-banner" role="alert">${icon("timer")}<div class="grow"><b><span class="t-num" data-slot="bn-left">${mmss}</span> 后自动复盘并关机</b><div class="t-xs" style="opacity:.75">已经 13 分钟没说话了，引擎空闲会自动释放</div></div>
          <button class="btn btn-sm btn-primary" data-action="keepalive">继续练习（重置空闲计时）</button></div>`;
  }
  function renderOverlay() {
    const slot = $('[data-slot="overlay"]', root);
    const textDock = $('[data-slot="text-dock"]', root);
    textDock.hidden = !(call.textMode && !duplex);
    callEl.classList.toggle("texting", !textDock.hidden);
    if (!engineReady() && !call.active && call.phase !== "ended") { slot.innerHTML = coldHtml(c); callEl.dataset.cold = "1"; return; }
    callEl.removeAttribute("data-cold");
    const e = call.error;
    if (call.phase === "connecting") slot.innerHTML = `<div class="cold connecting" role="status"><div class="cold-card"><div class="cold-top">${avatarThumb(c.id, 56)}<div><div class="t-h3">正在接通 ${esc(c.name)}</div><div class="t-sm" style="opacity:.75">建立加密语音通道 · 允许麦克风后就能开口</div></div></div><div class="bar thin striped" style="margin-top:16px"><i style="--v:66%"></i></div></div></div>`;
    else if (e && !call.textMode && ["mic_denied", "mic_unsupported", "rtc_offer", "rtc_busy", "rtc_lost"].includes(e.code)) slot.innerHTML = errorHtml(e);
    else if (call.phase === "error") slot.innerHTML = `<div class="call-error" role="alertdialog" aria-label="没接通"><div class="cold-card"><div class="err-ico">${icon("alert")}</div><div class="t-h3" style="text-align:center">没接通</div><p class="t-sm" style="opacity:.8;text-align:center;margin-top:6px">${esc(e ? e.message : "")}</p><div class="stack" style="--gap:8px;margin-top:16px"><button class="btn btn-primary btn-block" data-action="restart">${icon("refresh")}重试</button><a class="btn btn-block glass-btn" href="#/home">回首页</a></div></div></div>`;
    else if (call.phase === "ended") slot.innerHTML = `<div class="call-error" role="status"><div class="cold-card"><div class="err-ico">${icon("power")}</div><div class="t-h3" style="text-align:center">${call.endedReason === "shutdown" ? "引擎已结束这次通话" : "通话已结束"}</div><p class="t-sm" style="opacity:.8;text-align:center;margin-top:6px">${call.lastShutdown === "idle" ? "空闲 15 分钟，已自动复盘并关机。" : call.lastShutdown === "max_duration" ? "到了单次 2 小时上限，已自动复盘并关机。" : "复盘会自动保存到云端。"}</p><div class="stack" style="--gap:8px;margin-top:16px">${call.sessionId ? `<a class="btn btn-primary btn-block" href="#/review/${esc(call.sessionId)}?generating=1">${icon("sparkle")}查看复盘</a>` : ""}<a class="btn btn-block glass-btn" href="#/home">回首页</a></div></div></div>`;
    else slot.innerHTML = "";
  }
  function renderRt() {
    const r = call.rt;
    const m = $(".rt-meter", root);
    if (!m || !r) return;
    m.dataset.rt = r.status === "bad" ? "lagging" : r.status;
    const label = r.status === "ok" ? "实时正常" : r.status === "warn" ? "偶尔卡顿" : r.status === "bad" ? "跟不上实时" : "测量中";
    $('[data-slot="rt"]', root).innerHTML = `<b>${label}</b>${r.rtf != null ? ` · RTF ${r.rtf.toFixed(2)}×` : ""}${r.latency != null ? ` · 延迟 ${Math.round(r.latency)} ms` : ""}`;
  }
  function renderMuted() {
    const b = $('[data-action="mic"]', root);
    b.setAttribute("aria-pressed", String(!call.muted));
    b.setAttribute("aria-label", call.muted ? "麦克风（已静音）" : "麦克风（开）");
    b.querySelector(".mic-core").innerHTML = icon(call.muted ? "micOff" : "mic");
    callEl.classList.toggle("muted", call.muted);
  }
  const renderAll = () => { renderConvo(); renderTargets(); renderConv(); renderBanner(); renderOverlay(); renderRt(); renderMuted(); };

  // ---------------------------------------------------------------- live updates
  const unsubCall = call.subscribe((kind, data) => {
    if (kind === "messages") renderConvo();
    else if (kind === "conv") renderConv();
    else if (kind === "targets") renderTargets();
    else if (kind === "banner") renderBanner();
    else if (kind === "phase" || kind === "error") { renderOverlay(); renderConv(); }
    else if (kind === "rt") renderRt();
    else if (kind === "muted") renderMuted();
    else if (kind === "emotion") avatar.setEmotion(data);
    else if (kind === "toast") toast(data.msg, data.kind || "", data.kind === "bad" ? "alert" : "info");
    else if (kind === "shutdown") toast(data.reason === "idle" ? "空闲太久，引擎正在复盘并关机" : data.reason === "max_duration" ? "到了 2 小时上限，正在复盘并关机" : "引擎正在关机", "", "power");
  });
  const unsubStore = subscribe((st, kind) => {
    if (kind !== "engine") return;
    const ov = $(".cold:not(.connecting)", root);
    if (ov) {
      const steps = ov.querySelector("[data-slot='cold-steps']");
      if (steps) steps.innerHTML = engineStepper();
      const eta = ov.querySelector("[data-slot='eta']");
      if (eta && (store.engine.state === "starting" || store.engine.state === "warming")) eta.textContent = `预计还要 ${engineEta()} 分钟`;
      if (["off", "error", "busy"].includes(store.engine.state) !== ov.classList.contains("off")) renderOverlay();
    }
    $('[data-slot="remain"]', root).textContent = fmtRemain(remainingMin()) || "引擎";
    maybeStart();
  });

  function maybeStart() {
    if (call.active || call.phase === "ending") return;
    if (call.phase === "ended" && P.fresh !== "1") return;
    if (!engineReady()) { renderOverlay(); return; }
    const ov = $(".cold", root);
    if (ov && !ov.classList.contains("connecting")) { ov.classList.add("gone"); setTimeout(() => ov.remove(), 450); }
    call.start({ mode, character: c.id, scenario: scenarioKey, level: s.level, speed: s.speed, autoTranslate: s.auto_translate });
  }

  // ---------------------------------------------------------------- frame loop: meters, karaoke, clock
  let raf = 0;
  let lastKaraoke = 0;
  const clockEl = $('[data-slot="clock"]', root);
  const loop = (now) => {
    const her = call.tick();
    const mine = call.micLevel();
    callEl.style.setProperty("--lvl", (call.conv === "listening" || call.conv === "user_speaking" || call.conv === "interrupted" || duplex ? mine : 0).toFixed(3));
    callEl.style.setProperty("--her", her.toFixed(3));
    avatar.setTalking(her > 0.05);
    if (duplex) duplexTick(her, mine);
    if (now - lastKaraoke > 120) { lastKaraoke = now; karaoke(); }
    raf = requestAnimationFrame(loop);
  };
  if (!reducedMotion()) raf = requestAnimationFrame(loop);
  else {
    const slow = setInterval(() => { call.tick(); karaoke(); }, 100);
    raf = -1;
    root._slow = slow;
  }
  const clock = setInterval(() => {
    const sec = call.elapsedS;
    clockEl.textContent = `${String(Math.floor(sec / 60)).padStart(2, "0")}:${String(sec % 60).padStart(2, "0")}`;
    call.checkDeadline();
    if (call.idleWarning || call.maxWarning) {
      const left = $('[data-slot="bn-left"]', root);
      const w = call.maxWarning || call.idleWarning;
      if (left) { const l = Math.max(0, Math.round(w.shutdown_in_s - (Date.now() - w.at) / 1000)); left.textContent = `${Math.floor(l / 60)}:${String(l % 60).padStart(2, "0")}`; }
    }
    if (ielts) ieltsTick();
  }, 1000);

  // Karaoke: light up the words of her latest sentence at ~speech pace (no word timings in v4.0).
  function karaoke() {
    const m = call.messages.findLast((x) => x.role === "ai" && x.live && x.sentences && x.sentences.length);
    if (!m) return;
    const s0 = m.sentences.at(-1);
    const per = 0.34 / (store.settings.speed || 1);
    const n = Math.floor((performance.now() - s0.at) / 1000 / per);
    const lists = [$$(`.msg[data-id="${m.id}"] .sent[data-i="${m.sentences.length - 1}"] .w`, convo), $$("#captions .cap-ai.live .w", root)];
    lists.forEach((ws, li) => {
      const offset = li === 1 && m.sentences.length > 1 ? (m.sentences.at(-2).text.match(/[A-Za-z'’-]+/g) || []).length : 0;
      ws.forEach((w, k) => w.classList.toggle("said", li === 1 ? k < offset + n : k < n));
    });
    $$(`.msg[data-id="${m.id}"] .sent:not(:last-child) .w`, convo).forEach((w) => w.classList.add("said"));
  }
  function duplexTick(her, mine) {
    const lanes = $$(".lane", root);
    lanes.forEach((lane, li) => {
      const lvl = li === 0 ? her : mine;
      const bars = lane.querySelectorAll("i");
      const t = performance.now() / 1000;
      bars.forEach((b, k) => b.style.setProperty("--h", `${Math.round(8 + Math.min(1, lvl * (0.6 + 0.4 * Math.abs(Math.sin(t * 7 + k * 0.7)))) * 92)}%`));
      lane.classList.toggle("on", lvl > 0.06);
    });
  }

  // ---------------------------------------------------------------- IELTS (local timer)
  const ie = { part: 0, phase: 0, left: IELTS_PARTS[0].phases[0].s, running: false };
  function ieltsTick() {
    if (!ie.running) return;
    ie.left = Math.max(0, ie.left - 1);
    if (ie.left === 0) {
      const p = IELTS_PARTS[ie.part];
      if (ie.phase < p.phases.length - 1) { ie.phase++; ie.left = p.phases[ie.phase].s; toast("准备时间到，开始作答", "", "timer"); }
      else ie.running = false;
    }
    renderIelts();
  }
  function renderIelts() {
    const el = $(".ielts", root);
    if (!el) return;
    const p = IELTS_PARTS[ie.part];
    const ph = p.phases[ie.phase];
    $$(".part", el).forEach((b, i) => { b.className = `part ${i < ie.part ? "done" : i === ie.part ? "now" : ""}`; });
    el.querySelector("[data-slot='ie-left']").textContent = `${Math.floor(ie.left / 60)}:${String(ie.left % 60).padStart(2, "0")}`;
    el.querySelector("[data-slot='ie-phase']").textContent = ie.running ? ph.label : `${ph.label} · 未开始`;
    el.querySelector(".tv").style.strokeDashoffset = (97.4 * (1 - ie.left / ph.s)).toFixed(1);
    el.querySelector("[data-slot='ie-go']").textContent = ie.running ? "暂停" : ie.left === 0 ? "下一部分" : "开始计时";
  }

  // ---------------------------------------------------------------- interactions
  root.addEventListener("click", async (e) => {
    const w = e.target.closest(".w");
    if (w) {
      e.stopPropagation();
      const sentEl = w.closest(".sent, .en");
      wordPopover(w, w.dataset.word, { dark: true, context: sentEl ? sentEl.textContent.trim() : "" });
      return;
    }
    const bubble = e.target.closest(".msg.ai:not(.thinking) .bubble");
    if (bubble && !e.target.closest(".msg-actions")) {
      const id = bubble.closest(".msg").dataset.id;
      openMsg = openMsg === id ? null : id;
      $$(".msg.open", convo).forEach((m) => m.classList.remove("open"));
      if (openMsg) bubble.closest(".msg").classList.add("open");
      return;
    }
    const cp = e.target.closest("[data-cp]");
    if (cp) {
      $$("[data-cp]", root).forEach((b) => b.setAttribute("aria-selected", String(b === cp)));
      convo.hidden = cp.dataset.cp !== "convo";
      $('[data-slot="cp-targets"]', root).hidden = cp.dataset.cp !== "targets";
      return;
    }
    const a = e.target.closest("[data-action]");
    if (!a) return;
    const act = a.dataset.action;
    const msgEl = a.closest(".msg");
    const msg = msgEl && call.messages.find((m) => m.id === msgEl.dataset.id);
    const text = msg ? (msg.sentences || []).map((x) => x.text).join(" ") : "";
    if (act === "translate" && msg) {
      if (duplex) { toast("Duplex 模式的翻译在复盘里提供", "", "translate"); return; }
      if (zhShown.has(msg.id)) { zhShown.delete(msg.id); renderConvo(); return; }
      zhShown.add(msg.id);
      if (!zhOf(msg)) {
        a.disabled = true;
        try { const r = await call.engine.translate(text); msg.sentences.forEach((x, i) => { if (i === 0) x.zh = r.zh; }); }
        catch (err) { toast(`翻译失败：${err.message}`, "bad"); zhShown.delete(msg.id); }
      }
      renderConvo();
    } else if ((act === "slow" || act === "replay") && msg) {
      a.classList.add("playing");
      try {
        const r = await call.engine.tts(text, act === "slow" ? 0.7 : 1.0);
        await play(r.audio, { mouth: true });
      } catch (err) { toast(`播放失败：${err.message}`, "bad"); }
      a.classList.remove("playing");
    } else if (act === "save" && msg) {
      try { await hub.addVocab({ word: text, example_en: text, source: "manual", source_session_id: call.sessionId || undefined }); a.innerHTML = `${icon("bookmarkFill")}已收藏`; toast("已收藏到生词本 · 句子", "good", "bookmark"); }
      catch (err) { toast(err.offline ? "离线中，联网后再收藏" : `收藏失败：${err.message}`, "bad"); }
    } else if (act === "logged") toast(`对话中不打断你：这句有 ${a.dataset.n} 处已静默记录，挂断后统一复盘`, "", "sparkle");
    else if (act === "view") {
      view = view === "bubbles" ? "captions" : "bubbles";
      callEl.dataset.view = view;
      setSettings({ view });
      a.querySelector(".db-ico").innerHTML = icon(view === "captions" ? "bubbles" : "captions");
      a.querySelector(".db-label").textContent = view === "captions" ? "气泡" : "字幕";
      a.setAttribute("aria-pressed", String(view === "captions"));
      setTimeout(() => avatar.relayout(layoutFor()), 340);
    } else if (act === "help") {
      if (duplex) { toast("Duplex 模式不支持帮我说（Moshi 不能插入提示）；翻译和改写在复盘里", "", "info"); return; }
      if (call.phase !== "live") { toast("接通后才能用帮我说", "", "info"); return; }
      helpSheet();
    } else if (act === "interrupt") {
      if (duplex) { toast("Duplex 里直接开口就是打断", "", "info"); return; }
      if (!call.interrupt()) toast("她没在说话；直接开口就行", "", "info");
    } else if (act === "mic") {
      lipsyncResume();
      call.setMuted(!call.muted);
      toast(call.muted ? "已静音：她听不到你" : "麦克风已打开", "", call.muted ? "micOff" : "mic");
    } else if (act === "hangup") hangupSheet();
    else if (act === "rt") rtSheet();
    else if (act === "keepalive") {
      a.disabled = true;
      try { await call.keepalive(); toast("已重置空闲计时，继续练吧", "good", "timer"); } catch (err) { toast(`操作失败：${err.message}`, "bad"); a.disabled = false; }
    } else if (act === "cold-review") location.hash = "#/practice";
    else if (act === "mic-retry") { lipsyncResume(); call.retryRtc(); }
    else if (act === "mic-text") { call.useText(); setTimeout(() => $('[data-slot="text-dock"] input', root)?.focus(), 50); }
    else if (act === "restart") { call.phase = "idle"; maybeStart(); }
    else if (act === "cue-toggle") { const el = $(".ielts", root); if (innerWidth < 600) el.classList.toggle("expanded"); else el.classList.toggle("collapsed"); }
    else if (act === "ie-go") {
      const p = IELTS_PARTS[ie.part];
      if (ie.running) ie.running = false;
      else if (ie.left === 0) { ie.part = Math.min(2, ie.part + 1); ie.phase = 0; ie.left = IELTS_PARTS[ie.part].phases[0].s; ie.running = true; }
      else ie.running = true;
      if (p) renderIelts();
    } else if (act === "ie-part") { ie.part = Number(a.dataset.i); ie.phase = 0; ie.left = IELTS_PARTS[ie.part].phases[0].s; ie.running = false; renderIelts(); }
  });
  $('[data-slot="text-dock"]', root).addEventListener("submit", (e) => {
    e.preventDefault();
    const inp = e.target.elements.t;
    const v = inp.value.trim();
    if (!v) return;
    inp.value = "";
    call.sendText(v);
  });
  const lipsyncResume = () => import("../stage/avatar.js").then((m) => m.lipsync.ensureContext());

  const onKey = (e) => {
    if (e.target.closest("input, textarea") || document.body.classList.contains("has-layer")) return;
    if (e.key === " ") { e.preventDefault(); $('[data-action="mic"]', root).click(); }
    if (e.key === "i" || e.key === "I") $('[data-action="interrupt"]', root).click();
    if (e.key === "h" || e.key === "H") $('[data-action="help"]', root).click();
  };
  addEventListener("keydown", onKey);

  renderAll();
  if (ielts) renderIelts();
  maybeStart();

  return () => {
    if (raf > 0) cancelAnimationFrame(raf);
    clearInterval(root._slow);
    clearInterval(clock); clearTimeout(loadTimer);
    removeEventListener("resize", onResize); removeEventListener("keydown", onKey);
    unsubCall(); unsubStore(); avatar.dispose(); closePopover();
  };

  // ---------------------------------------------------------------- sheets
  function helpSheet() {
    const p = openLayer(`<div data-slot="help"></div>`, { label: "帮我说", dark: true });
    p.classList.add("glass-sheet");
    let result = null;
    const slot = () => p.querySelector('[data-slot="help"]');
    const ask = () => {
      slot().innerHTML = `
        <div class="sheet-head"><h3>${icon("lifebuoy")} 卡住了？</h3><button class="icon-btn" data-action="close" aria-label="关闭">${icon("close")}</button></div>
        <p class="t-sm" style="opacity:.75">打一句中文，或者直接用你刚才说的那句。她会给你两种英文说法，你在对话里复述一遍就行。${store.settings.zh_help ? "<br>通话里直接说中文也会自动触发。" : ""}</p>
        <form class="row" style="--gap:8px;margin-top:14px" data-help-form><input class="input glass-input grow" name="zh" placeholder="我想说…" aria-label="输入中文" autofocus><button class="btn btn-primary" type="submit" aria-label="生成英文说法">${icon("arrowRight")}</button></form>
        <button class="btn btn-block glass-btn" data-help="last" style="margin-top:10px">${icon("repeat")}用我刚才说的那句</button>`;
    };
    const loading = () => { slot().innerHTML = `<div class="sheet-head"><h3>${icon("lifebuoy")} 正在想怎么说…</h3></div><div class="skeleton" style="height:64px;opacity:.3"></div><div class="skeleton" style="height:64px;margin-top:10px;opacity:.3"></div>`; };
    const show = (r) => {
      result = r;
      slot().innerHTML = `
        <div class="sheet-head"><h3>${icon("lifebuoy")} 可以这样说</h3><button class="icon-btn" data-action="close" aria-label="关闭">${icon("close")}</button></div>
        ${r.zh ? `<div class="said-zh">${icon("quote")}<span>${esc(r.zh)}</span></div>` : ""}
        <div class="stack" style="--gap:10px;margin-top:14px">${(r.options || []).map((o, i) => `
          <div class="say-opt ${o.level === "natural" ? "picked" : ""}"><span class="chip sm ${o.level === "natural" ? "accent" : ""}">${o.level === "natural" ? "地道" : "简单"}</span>
            <p class="t-en">${tappableWords(o.en)}</p>
            <button class="icon-btn" data-play="${i}" aria-label="听一遍" ${o.audio ? "" : "disabled"}>${icon("speaker")}</button></div>`).join("")}</div>
        ${(r.keywords || []).length ? `<div class="row wrap" style="--gap:6px;margin-top:12px">${r.keywords.map((k) => `<span class="chip sm glass"><b class="t-en">${esc(k.w)}</b>&nbsp;${esc(k.zh)}</span>`).join("")}</div>` : ""}
        <button class="btn btn-primary btn-block btn-lg" data-action="close" style="margin-top:16px">${icon("mic")}回到对话，复述一遍</button>`;
    };
    const run = async (zh) => {
      loading();
      try { show(await call.engine.help(zh || undefined)); }
      catch (e) { ask(); toast(e.code === "not_in_duplex" ? "Duplex 模式不支持帮我说" : `没生成出来：${e.message}`, "bad"); }
    };
    ask();
    p.addEventListener("submit", (e) => { e.preventDefault(); const v = e.target.elements.zh.value.trim(); if (v) run(v); });
    p.addEventListener("click", (e) => {
      if (e.target.closest('[data-help="last"]')) run("");
      const pl = e.target.closest("[data-play]");
      if (pl && result) play(result.options[Number(pl.dataset.play)].audio, { mouth: true });
      const w = e.target.closest(".w");
      if (w) wordPopover(w, w.dataset.word, { dark: true });
    });
  }

  function hangupSheet() {
    const min = Math.max(1, Math.round(call.elapsedS / 60));
    const p = openLayer(`
      <div class="sheet-head"><h3>结束这次通话？</h3><button class="icon-btn" data-action="close" aria-label="关闭">${icon("close")}</button></div>
      <div class="end-summary"><div><b class="t-num">${call.phase === "live" ? min : 0}</b><span>分钟</span></div><div><b class="t-num">${call.userWords}</b><span>开口词数</span></div><div><b class="t-num">${call.notes}</b><span>待复盘处</span></div></div>
      <div class="stack" style="--gap:8px;margin-top:18px">
        <button class="btn btn-primary btn-lg btn-block" data-end="review">${icon("sparkle")}结束并查看复盘</button>
        <button class="btn btn-outline btn-block" data-end="shutdown">${icon("power")}结束并关闭引擎（省 GPU）</button>
        <button class="btn btn-ghost btn-block" data-action="close">继续聊</button>
      </div>
      <p class="t-xs t-3" style="margin-top:10px">默认保留引擎，方便马上再聊一次；不关的话空闲 15 分钟会自动复盘并关机${remainingMin() != null ? `，本次还剩 ${fmtRemain(remainingMin()).replace("剩 ", "")}` : ""}。</p>`, { label: "结束通话" });
    p.addEventListener("click", async (e) => {
      const b = e.target.closest("[data-end]");
      if (!b) return;
      $$("[data-end]", p).forEach((x) => { x.disabled = true; });
      b.innerHTML = `<span class="spin"></span>${b.dataset.end === "shutdown" ? "正在结束并关闭引擎…" : "正在结束…"}`;
      stopAudio();
      const r = await call.finish({ shutdown: b.dataset.end === "shutdown" });
      closeLayer();
      if (r.reviewStatus === "empty" || !r.sessionId) { toast("这次还没开口，没有生成复盘", "", "info"); location.hash = "#/home"; return; }
      location.hash = `#/review/${encodeURIComponent(r.sessionId)}?generating=1`;
    });
  }

  function rtSheet() {
    const r = call.rt || {};
    const tone = r.status === "ok" ? "ok" : r.status === "warn" ? "warn" : r.status === "bad" ? "bad" : "";
    openLayer(`
      <div class="sheet-head"><h3>${icon("bolt")} 实时性</h3><button class="icon-btn" data-action="close" aria-label="关闭">${icon("close")}</button></div>
      <div class="rt-big"><span class="rt-dot ${tone}"></span><div><b>${tone === "ok" ? "正常 · 跟得上实时" : tone === "warn" ? "偶尔卡顿" : tone === "bad" ? "跟不上实时" : "还在测量"}</b>
        <div class="t-sm t-2">${r.mean ? `Moshi 每 ${r.budget || 80} ms 音频帧平均算 ${Math.round(r.mean)} ms（RTF ${r.rtf.toFixed(2)}×）` : "接通后几秒内出结果"}${r.latency != null ? ` · 延迟 ${Math.round(r.latency)} ms` : ""}</div></div></div>
      <div class="rt-scale"><span class="ok">&lt; 0.9× 流畅</span><span class="warn">0.9–1.0× 偶尔卡</span><span class="bad">&gt; 1.0× 跟不上</span></div>
      <div class="notice" style="margin-top:14px">${icon("info")}<span>L4 上 Duplex 处于实时边缘。变红时建议挂断后切回 Coach 模式${r.over != null ? `；超时帧占比 ${Math.round(r.over * 100)}%` : ""}。</span></div>`, { label: "实时性" });
  }
}

function ieltsHtml(sc) {
  const cue = sc.cue || { title: "Describe a skill you learned that took a long time.", bullets: ["what the skill was", "when and how you learned it", "why it took so long", "and explain how you feel about it now"] };
  return `<section class="ielts" aria-label="雅思计时">
    <div class="ielts-head">
      <div class="parts">${IELTS_PARTS.map((p, i) => `<button class="part ${i === 0 ? "now" : ""}" data-action="ie-part" data-i="${i}">${p.label}</button>`).join("")}</div>
      <div class="ielts-timer"><svg viewBox="0 0 36 36" aria-hidden="true"><circle cx="18" cy="18" r="15.5" class="tr"/><circle cx="18" cy="18" r="15.5" class="tv" style="stroke-dashoffset:0"/></svg>
        <div><b class="t-num" data-slot="ie-left">4:30</b><span data-slot="ie-phase">问答</span></div></div>
      <button class="btn btn-sm btn-ink" data-action="ie-go" data-slot="ie-go">开始计时</button>
      <button class="call-btn ghost sm" data-action="cue-toggle" aria-label="展开 / 收起题卡">${icon("chevronDown")}</button>
    </div>
    <div class="cue">
      <div class="t-xs" style="opacity:.7">Part 2 · 题卡 · 准备 1 分钟，作答 1–2 分钟（本地计时）</div>
      <p class="cue-title t-en">${esc(cue.title)}</p>
      <ul class="t-en">${cue.bullets.map((b) => `<li>${esc(b)}</li>`).join("")}</ul>
      <textarea class="notes" rows="2" placeholder="可以在这里记要点（只你可见，不上传）" aria-label="要点"></textarea>
    </div>
  </section>`;
}

function coldHtml(c) {
  const e = store.engine;
  const off = e.state === "off" || e.state === "error" || e.state === "busy" || e.state === "stopping";
  const title = e.state === "busy" ? "GPU 正被占用" : e.state === "error" ? "引擎启动失败" : e.state === "stopping" ? "引擎正在关机" : off ? "对话引擎还没开" : `正在接通 ${esc(c.name)}`;
  const sub = e.state === "off" && e.error?.code === "vm_lost" ? esc(e.error.message) :
    e.state === "busy" ? "空出来时可以通知你；不会抢占" : e.state === "error" ? esc(e.error?.message || "可以重试或手动填写地址") : e.state === "stopping" ? "关机完成后可以重新启动" : off ? "启动大约需要 8 分钟" : `预计还要 ${engineEta()} 分钟`;
  return `<div class="cold ${off ? "off" : ""}" role="dialog" aria-label="${off ? "对话引擎未开启" : "正在接通"}">
    <div class="cold-card">
      <div class="cold-top">${avatarThumb(c.id, 56)}<div><div class="t-h3">${title}</div>
        <div class="t-sm" style="opacity:.75" data-slot="eta">${sub}</div></div></div>
      ${off
        ? (e.state === "stopping" ? "" : `<button class="btn btn-primary btn-lg btn-block" data-action="engine-start" style="margin-top:16px">${icon("power")}${e.state === "error" ? "重试启动" : "启动对话引擎"}</button>
           <button class="btn btn-ghost btn-block" data-action="engine-manual" style="color:inherit;margin-top:6px">${icon("link")}手动填写后端地址</button>`)
        : `<div data-slot="cold-steps">${engineStepper()}</div>`}
      <div class="cold-foot">
        <button class="btn btn-sm glass-btn" data-action="cold-review">${icon("cards")}等的时候去复习</button>
        <button class="btn btn-sm glass-btn" data-action="engine-notify">${icon("bell")}好了通知我</button>
      </div>
    </div></div>`;
}

function errorHtml(e) {
  const mic = e.code === "mic_denied" || e.code === "mic_unsupported";
  return `<div class="call-error" role="alertdialog" aria-label="${mic ? "麦克风不可用" : "语音通道不可用"}">
    <div class="cold-card">
      <div class="err-ico">${icon(mic ? "micOff" : "wifiOff")}</div>
      <div class="t-h3" style="text-align:center">${mic ? (e.code === "mic_unsupported" ? "这个浏览器用不了麦克风" : "麦克风被拒绝了") : "语音通道没连上"}</div>
      <p class="t-sm" style="opacity:.8;text-align:center;margin-top:6px">${mic ? "她听不到你。点地址栏左边的锁形图标 → 麦克风 → 允许，然后重试。" : `${esc(e.message)}。可能被网络拦截了，可以重试或先用文字聊。`}</p>
      <div class="stack" style="--gap:8px;margin-top:16px">
        <button class="btn btn-primary btn-block" data-action="mic-retry">${icon("refresh")}重试</button>
        <button class="btn btn-block glass-btn" data-action="mic-text">${icon("keyboard")}先用文字聊（备用通道）</button>
      </div></div></div>`;
}

function duplexLanes() {
  const bars = (n) => Array.from({ length: n }, () => "<i></i>").join("");
  return `<div class="lanes" aria-hidden="true">
    <div class="lane her"><span class="lane-label">她</span><span class="lane-bars">${bars(28)}</span></div>
    <div class="lane you"><span class="lane-label">你</span><span class="lane-bars">${bars(28)}</span></div>
  </div>`;
}
