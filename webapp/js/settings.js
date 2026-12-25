// 设置抽屉：对话引擎、陪练默认值、对话中行为、目标与提醒、外观、数据（同步 / 导出 / 清理录音 /
// 退出登录）、关于与署名。Writes go to PUT /api/settings (merged); device-only keys
// (高清贴图) stay in localStorage. No “空闲关机分钟数”: fixed at 15 min.

import { icon } from "./icons.js";
import { store, setSettings, characters, charById, levels } from "./store.js";
import { hub, connection, clearPrivateCaches, pendingReviews } from "./api/index.js";
import { openLayer, closeLayer, toast, engineCard, avatarThumb, esc } from "./ui.js";
import { ensureEngine } from "./engine_ctl.js";

const row = (ic, title, sub, trail, attrs = "") => `<div class="list-row" ${attrs}><span class="ico">${icon(ic)}</span><div class="main"><div class="title">${title}</div>${sub ? `<div class="sub">${sub}</div>` : ""}</div><div class="trail">${trail}</div></div>`;
const sw = (on, key, label) => `<label class="switch"><input type="checkbox" ${on ? "checked" : ""} data-set="${key}" aria-label="${esc(label)}"><span></span></label>`;
const seg = (key, opts, cur, label) => `<div class="seg" role="group" aria-label="${esc(label)}" style="margin-top:8px">${opts.map(([v, l]) => `<button data-seg="${key}" data-v="${esc(v)}" aria-pressed="${String(cur) === String(v)}">${l}</button>`).join("")}</div>`;

let deferredInstall = null;
addEventListener("beforeinstallprompt", (e) => { e.preventDefault(); deferredInstall = e; });

const fmtBytes = (b) => (b >= 1048576 ? `${(b / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(b / 1024))} KB`);

export function openSettings() {
  const s = store.settings;
  const conn = connection();
  const e = store.engine;
  const standalone = matchMedia("(display-mode: standalone)").matches || navigator.standalone;
  const p = openLayer(`
    <div class="page-head" style="margin-bottom:8px"><h2 class="t-title">设置</h2><button class="icon-btn" data-action="close" aria-label="关闭">${icon("close")}</button></div>
    <div class="t-caps group-title">对话引擎</div>
    <div data-slot="engine-card">${engineCard()}</div>
    <div class="group" style="margin-top:10px">
      ${row("link", "后端地址", `<span class="t-en">${esc(conn.url || e.engine_url || (e.state === "ready" ? "已就绪 · 连接时获取" : "未连接"))}</span>`, `<button class="btn btn-ghost btn-sm" data-action="engine-manual">手动连接</button>`)}
      ${e.state === "ready" ? row("external", "引擎经典界面（备用）", "新页面打开引擎自带的 v3 界面；用一次性登录票据，令牌不进地址栏", `<button class="btn btn-ghost btn-sm" data-classic>打开</button>`) : ""}
      ${row("timer", "空闲自动关机", "15 分钟没说话就复盘并关机（固定）；单次最长 2 小时", `<span class="t-sm t-3">15 分钟</span>`)}
      ${row("bell", "引擎就绪通知", "启动完成后推送通知", sw(s.notify_ready !== false, "notify_ready", "引擎就绪通知"))}
    </div>

    <div class="t-caps group-title">陪练</div>
    <div class="group">
      <div class="list-row"><span class="ico">${icon("user")}</span><div class="main"><div class="title">默认角色</div>
        <div class="row wrap" style="--gap:8px;margin-top:8px">${characters().map((c) => `<button class="chip ${c.id === s.character ? "accent" : ""}" data-seg="character" data-v="${esc(c.id)}" aria-pressed="${c.id === s.character}">${avatarThumb(c.id, 20)}${esc(c.name)}</button>`).join("")}</div></div></div>
      <div class="list-row"><span class="ico">${icon("bubbles")}</span><div class="main"><div class="title">默认模式</div>
        ${seg("mode", [["coach", "Coach 分段"], ["duplex", "Duplex 全双工"]], s.mode, "默认模式")}</div></div>
      <div class="list-row"><span class="ico">${icon("chart")}</span><div class="main"><div class="title">难度</div>
        ${seg("level", levels().map((l) => [l.key, l.label]), s.level, "难度")}</div></div>
      <div class="list-row"><span class="ico">${icon("speaker")}</span><div class="main"><div class="title">她的语速 <span class="t-3 t-sm t-num" data-slot="spd">${Number(s.speed).toFixed(2)}×</span></div>
        <div class="slider"><input type="range" min="0.8" max="1.2" step="0.05" value="${s.speed}" style="--pct:${((s.speed - 0.8) / 0.4) * 100}%" aria-label="语速" data-speed></div></div></div>
    </div>

    <div class="t-caps group-title">对话中</div>
    <div class="group">
      ${row("translate", "自动显示中文翻译", "关掉后点句子才显示（Duplex 的翻译在复盘里）", sw(s.auto_translate, "auto_translate", "自动显示中文翻译"))}
      ${row("lifebuoy", "说中文自动触发帮我说", "检测到中文时给出英文说法（仅 Coach）", sw(s.zh_help !== false, "zh_help", "说中文自动触发帮我说"))}
      ${row("target", "引导使用错题本表达", "她会找机会让你用上说错过的表达", sw(s.guide_targets !== false, "guide_targets", "引导使用错题本表达"))}
      ${row("sparkle", "对话中纠错", "不打断：错误静默记录，挂断后统一复盘", `<span class="t-sm t-3">不打断</span>`)}
      <div class="list-row"><span class="ico">${icon("captions")}</span><div class="main"><div class="title">手机上默认显示</div>
        ${seg("view", [["bubbles", "气泡"], ["subtitles", "字幕"]], s.view === "captions" ? "subtitles" : s.view, "默认显示")}</div></div>
    </div>

    <div class="t-caps group-title">目标与提醒</div>
    <div class="group">
      <div class="list-row"><span class="ico">${icon("target")}</span><div class="main"><div class="title">每日目标</div>
        ${seg("daily_goal_min", [[10, "10 分钟"], [20, "20 分钟"], [30, "30 分钟"], [45, "45 分钟"]], s.daily_goal_min, "每日目标")}</div></div>
      <div class="list-row"><span class="ico">${icon("bell")}</span><div class="main"><div class="title">练习提醒</div><div class="sub">需要把开口添加到主屏幕并允许通知</div></div>
        <div class="trail"><input class="input input-sm t-num" type="time" value="${esc(s.remind_at || "21:30")}" data-time aria-label="提醒时间" ${s.remind_at ? "" : "disabled"}>${sw(!!s.remind_at, "remind", "练习提醒")}</div></div>
    </div>

    <div class="t-caps group-title">外观</div>
    <div class="group">
      <div class="list-row"><span class="ico">${icon("moon")}</span><div class="main"><div class="title">主题</div>
        ${seg("theme", [["system", "跟随系统"], ["light", "浅色"], ["dark", "深色"]], s.theme, "主题")}</div></div>
      ${row("sparkle", "减少动效", "关掉光晕、呼吸等循环动画（系统设置了也会自动减少）", sw(s.reduce_motion, "reduce_motion", "减少动效"))}
      ${row("live2d", "高清贴图（小汐）", "手机默认用 2K 贴图，打开后用原始 4K（多下载约 25 MB）", sw(!!s.hd_textures, "hd_textures", "高清贴图"))}
      ${standalone ? "" : row("phone", "添加到主屏幕", "像 App 一样全屏打开，第二次秒开", `<button class="btn btn-soft btn-sm" data-install>${icon("download")}安装</button>`)}
    </div>

    <div class="t-caps group-title">数据</div>
    <div class="group">
      ${row("cloud", "同步状态", `<span data-slot="sync">正在查询…</span>`, `<button class="btn btn-ghost btn-sm" data-sync>立即同步</button>`)}
      ${row("download", "导出全部数据", "JSON（设置、复盘、错题本、复习记录；不含音频）", `<a class="btn btn-ghost btn-sm" href="${hub.exportUrl()}" download>${icon("download")}导出</a>`)}
      ${row("trash", "清理我的录音", `<span data-slot="rec">服务器保留 90 天，之后只在 Drive 归档；只删你自己的录音，保留地道说法音频</span>`, `<button class="btn btn-ghost btn-sm" data-del-rec>清理</button>`)}
      ${row("key", "修改口令", store.me?.features?.password_change === false ? "口令写在服务器的配置文件里，只能在服务器上改" : "改完后其他设备会退出登录，这台保持登录", `<button class="btn btn-ghost btn-sm" data-pw ${store.me?.features?.password_change === false ? 'disabled aria-disabled="true"' : ""}>修改</button>`)}
      ${row("lock", "退出登录", "同时清掉这台设备上的形象素材和学习数据缓存", `<button class="btn btn-ghost btn-sm" data-logout>退出</button>`)}
    </div>

    <div class="t-caps group-title">关于与署名</div>
    <div class="group credits">
      <p>角色头像是本项目自己画的占位图；立绘和 Live2D 模型需要自备。</p>
      <p>字体：DM Sans、Fraunces（SIL OFL 1.1）。离线词典：ECDICT（MIT）。模型：faster-whisper、Qwen3、Kokoro、Moshi。</p>
      <p class="t-3">所有分数都是模型估计，只用来看趋势。</p>
    </div>`, { kind: "drawer", label: "设置" });

  const save = (patch) => { setSettings(patch); hub.saveSettings(patch).catch((err) => { if (!err.offline) toast(`设置没存上：${err.message}`, "bad"); }); };

  hub.sync().then((d) => {
    const n = p.querySelector('[data-slot="sync"]');
    if (!n) return;
    const parts = [];
    if (d.outbox && d.outbox.pending_runs) parts.push(`${d.outbox.pending_runs} 次复盘在 Drive outbox 等待导入`);
    if (d.partial_sessions) parts.push(`${d.partial_sessions} 次复盘未完成`);
    if (d.backup && d.backup.last_ok_at) parts.push(`上次备份 ${new Date(d.backup.last_ok_at).toLocaleDateString("zh-CN")}`);
    n.textContent = parts.join(" · ") || "已同步 · 每晚备份到 Drive";
  }).catch(() => { const n = p.querySelector('[data-slot="sync"]'); if (n) n.textContent = store.offline ? "离线中" : "暂时查不到"; });
  pendingReviews().then((k) => { if (k) { const n = p.querySelector('[data-slot="sync"]'); if (n) n.textContent += ` · 本机 ${k} 条自评待上传`; } });
  hub.recordingsUsage().then((u) => {
    const n = p.querySelector('[data-slot="rec"]');
    const b = (u.user?.bytes || 0) + (u.shadow?.bytes || 0);
    if (n) n.textContent = `你的录音 ${(u.user?.count || 0) + (u.shadow?.count || 0)} 段 · ${fmtBytes(b)}；服务器保留 ${u.local_days || 90} 天，之后只在 Drive 归档。地道说法音频保留。`;
  }).catch(() => {});

  p.addEventListener("click", async (ev) => {
    const sg = ev.target.closest("[data-seg]");
    if (sg) {
      const key = sg.dataset.seg;
      let v = sg.dataset.v;
      if (key === "daily_goal_min") v = Number(v);
      if (key === "view") v = v === "subtitles" ? "captions" : "bubbles";
      p.querySelectorAll(`[data-seg="${key}"]`).forEach((b) => { b.setAttribute("aria-pressed", String(b === sg)); if (key === "character") b.classList.toggle("accent", b === sg); });
      save(key === "view" ? { view: v } : { [key]: v });
      return;
    }
    if (ev.target.closest("[data-install]")) {
      if (deferredInstall) { deferredInstall.prompt(); deferredInstall = null; }
      else toast("在浏览器菜单里选“添加到主屏幕”（iPhone：分享 → 添加到主屏幕）", "", "phone", { ms: 5000 });
      return;
    }
    const sy = ev.target.closest("[data-sync]");
    if (sy) { sy.disabled = true; try { await hub.syncOutbox(); toast("已请云端检查 Drive outbox", "good", "cloud"); } catch (err) { toast(`没发出去：${err.message}`, "bad"); } sy.disabled = false; return; }
    if (ev.target.closest("[data-del-rec]")) { confirmDeleteRecordings(); return; }
    if (ev.target.closest("[data-pw]")) { changePassword(); return; }
    const cl = ev.target.closest("[data-classic]");
    if (cl) {
      // Open the tab inside the tap (popup blockers), then point it at the ticket URL.
      const w = window.open("about:blank", "_blank");
      if (w) w.opener = null;
      cl.disabled = true;
      try {
        const eng = await ensureEngine();
        const t = await eng.loginTicket();
        if (w) w.location.href = eng.engineUrl(t.login_url); else toast("浏览器拦截了新窗口", "bad");
      } catch (err) { if (w) w.close(); toast(`打不开：${err.message}`, "bad"); }
      cl.disabled = false;
      return;
    }
    if (ev.target.closest("[data-logout]")) {
      try { await hub.logout(); } catch (_) { /* still clear locally */ }
      await clearPrivateCaches();
      closeLayer();
      document.dispatchEvent(new CustomEvent("oc:logged-out"));
    }
  });
  p.addEventListener("change", (ev) => {
    const t = ev.target;
    if (t.dataset.set) {
      const k = t.dataset.set;
      if (k === "remind") {
        const time = p.querySelector("[data-time]");
        time.disabled = !t.checked;
        save({ remind_at: t.checked ? time.value || "21:30" : null });
        if (t.checked && "Notification" in self && Notification.permission === "default") Notification.requestPermission().catch(() => {});
      } else save({ [k]: t.checked });
      if (k === "notify_ready" && t.checked && "Notification" in self && Notification.permission === "default") Notification.requestPermission().catch(() => {});
      return;
    }
    if (t.matches("[data-time]")) save({ remind_at: t.value });
    if (t.matches("[data-speed]")) save({ speed: Number(t.value) });
  });
  p.addEventListener("input", (ev) => {
    if (ev.target.matches("[data-speed]")) {
      const v = Number(ev.target.value);
      ev.target.style.setProperty("--pct", `${((v - 0.8) / 0.4) * 100}%`);
      p.querySelector('[data-slot="spd"]').textContent = `${v.toFixed(2)}×`;
    }
  });
  return p;
}

function confirmDeleteRecordings() {
  const p = openLayer(`
    <div class="sheet-head"><h3>清理我的录音？</h3><button class="icon-btn" data-action="close" aria-label="关闭">${icon("close")}</button></div>
    <p class="t-sm t-2">删除你自己的录音和跟读录音（服务器和 Drive 归档都删）。文字复盘、分数、错题卡和地道说法音频都保留。删除后复盘里的“你的录音”会变成不可播放。</p>
    <div class="seg block" role="group" aria-label="范围" style="margin-top:14px">
      <button data-range="all" aria-pressed="true">全部</button><button data-range="30" aria-pressed="false">30 天以前的</button><button data-range="90" aria-pressed="false">90 天以前的</button></div>
    <div class="row" style="margin-top:20px;justify-content:flex-end"><button class="btn btn-ghost" data-action="close">取消</button><button class="btn btn-danger" data-go>${icon("trash")}删除</button></div>`, { label: "清理录音" });
  let range = "all";
  p.addEventListener("click", async (e) => {
    const r = e.target.closest("[data-range]");
    if (r) { range = r.dataset.range; p.querySelectorAll("[data-range]").forEach((b) => b.setAttribute("aria-pressed", String(b === r))); return; }
    const go = e.target.closest("[data-go]");
    if (!go) return;
    go.disabled = true;
    const before = range === "all" ? undefined : new Date(Date.now() - Number(range) * 864e5).toISOString().slice(0, 10);
    try {
      const res = await hub.deleteRecordings(before);
      closeLayer();
      toast(`已删除 ${res.deleted?.count ?? 0} 段录音${res.drive_pending ? `（Drive 上还有 ${res.drive_pending} 个在重试）` : ""}`, "good", "trash");
    } catch (err) { go.disabled = false; toast(err.offline ? "离线中，联网后再删" : `没删掉：${err.message}`, "bad"); }
  });
}

/** POST /api/auth/password — current + new twice; other devices are signed out by the hub. */
function changePassword() {
  const min = 12;
  const p = openLayer(`
    <div class="sheet-head"><h3>修改口令</h3><button class="icon-btn" data-action="close" aria-label="关闭">${icon("close")}</button></div>
    <form class="pw-form" novalidate autocomplete="on">
      <input type="text" name="username" autocomplete="username" value="owner" hidden>
      <div class="field" data-f="current"><label for="cp-cur">当前口令</label>
        <input id="cp-cur" class="input" type="password" name="current" autocomplete="current-password" required>
        <span class="hint" data-slot="current"></span></div>
      <div class="field" data-f="password"><label for="cp-new">新口令</label>
        <input id="cp-new" class="input" type="password" name="password" autocomplete="new-password" minlength="${min}" required>
        <span class="hint" data-slot="password">至少 ${min} 个字符</span></div>
      <div class="field" data-f="password2"><label for="cp-new2">再输一遍</label>
        <input id="cp-new2" class="input" type="password" name="password2" autocomplete="new-password" required>
        <span class="hint" data-slot="password2"></span></div>
      <p class="t-xs t-3" style="margin-top:4px">${icon("shield", 'style="width:13px;height:13px;display:inline;vertical-align:-2px"')} 改完后其他设备都会退出登录，这台设备保持登录</p>
      <div class="row" style="margin-top:18px;justify-content:flex-end"><button type="button" class="btn btn-ghost" data-action="close">取消</button><button class="btn btn-primary" type="submit">${icon("check")}保存新口令</button></div>
    </form>`, { label: "修改口令" });
  const form = p.querySelector("form");
  const hint = (k, text, bad = true) => { const n = p.querySelector(`[data-slot="${k}"]`); n.textContent = text; n.closest(".field").classList.toggle("error", bad); };
  form.addEventListener("input", (e) => { const fld = e.target.closest(".field"); if (fld) fld.classList.remove("error"); });
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const current = form.elements.current.value, password = form.elements.password.value, password2 = form.elements.password2.value;
    if (!current) { hint("current", "先输入当前口令"); return; }
    if (password.length < min) { hint("password", `新口令至少 ${min} 个字符`); return; }
    if (password !== password2) { hint("password2", "两遍不一样"); return; }
    const btn = form.querySelector('[type="submit"]');
    btn.disabled = true;
    try {
      const r = await hub.changePassword({ current, password, password2 });
      closeLayer();
      toast(`口令已修改${r.signed_out_sessions ? `，其他 ${r.signed_out_sessions} 台设备已退出` : ""}`, "good", "check");
    } catch (err) {
      btn.disabled = false;
      const d = err.data?.error || {};
      if (err.code === "bad_password") hint("current", d.remaining != null ? `当前口令不对（还剩 ${d.remaining} 次）` : "当前口令不对");
      else if (err.code === "invalid_password") hint("password", err.message);
      else if (err.code === "password_managed_by_env") hint("current", "口令写在服务器的配置文件里，只能在服务器上改");
      else if (err.status === 429) hint("current", `尝试太频繁，请 ${Math.ceil((d.retry_after || 300) / 60)} 分钟后再试`);
      else hint("current", err.offline ? "离线中，联网后再改" : `没改成：${err.message}`);
    }
  });
  setTimeout(() => form.elements.current.focus(), 50);
}
