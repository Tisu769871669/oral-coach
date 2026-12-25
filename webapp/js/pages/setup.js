// 首次设置口令（docs/hub-api.md §1 “待设置”状态）：一次性设置码 + 新口令两遍 → 直接登录（30 天）。
// The hub only enters this state when it has no passphrase at all; every other /api/* then
// answers 503 setup_required and api/hub.js routes here. The hub's own fallback page
// (GET /setup) does the same job without this app.

import { icon, brandMark } from "../icons.js";
import { hub } from "../api/index.js";
import { $, toast, esc } from "../ui.js";

const DEFAULT_MIN = 12;
// From a /setup#code=… link. Kept in memory only (the page re-mounts once /api/me says 503) and
// removed from the address bar / history right away.
let carriedCode = "";

export function mount(el, route, { onLoggedIn, toLogin } = {}) {
  let min = DEFAULT_MIN;
  let lockTimer = 0;
  el.innerHTML = `<div class="login setup">
    <div class="login-bg" aria-hidden="true"><i class="aur a1"></i><i class="aur a2"></i><i class="aur a3"></i></div>
    <form class="login-card" autocomplete="on" novalidate>
      <div class="brand" style="justify-content:center">${brandMark()}<span class="brand-name">开口<small>oral-coach</small></span></div>
      <h1 class="t-title" style="text-align:center;margin-top:18px">第一次使用，先设口令</h1>
      <p class="t-sm t-2" style="text-align:center;margin-top:4px">填部署时拿到的一次性设置码，再设一个只有你知道的口令</p>
      <input type="text" name="username" autocomplete="username" value="owner" hidden>
      <div class="field" data-f="code" style="margin-top:22px"><label for="su-code">设置码</label>
        <input id="su-code" class="input t-en" name="code" autocomplete="one-time-code" autocapitalize="off" autocorrect="off" spellcheck="false" required autofocus>
        <span class="hint" data-slot="code-hint">24 小时内有效，只能用一次</span></div>
      <div class="field" data-f="password"><label for="su-pw">新口令</label>
        <div class="pw-wrap"><input id="su-pw" class="input" type="password" name="password" autocomplete="new-password" minlength="${DEFAULT_MIN}" required>
          <button type="button" class="icon-btn pw-eye" data-eye aria-label="显示口令" aria-pressed="false">${icon("eye")}</button></div>
        <div class="pw-meter" aria-hidden="true"><i></i></div>
        <span class="hint" data-slot="pw-hint">至少 ${DEFAULT_MIN} 个字符，建议用一句只有你知道的话</span></div>
      <div class="field" data-f="password2"><label for="su-pw2">再输一遍</label>
        <input id="su-pw2" class="input" type="password" name="password2" autocomplete="new-password" required>
        <span class="hint" data-slot="pw2-hint"></span></div>
      <button class="btn btn-primary btn-lg btn-block" type="submit" style="margin-top:18px">${icon("shield")}设置并进入</button>
      <p class="t-xs t-3" style="text-align:center;margin-top:14px">${icon("lock", 'style="width:13px;height:13px;display:inline;vertical-align:-2px"')} 口令只以 argon2id 哈希存在服务器上，明文不经过任何 bot</p>
    </form></div>`;
  const form = $("form", el);
  const f = (k) => $(`[data-f="${k}"]`, el);
  if (route && route.params && route.params.code) carriedCode = String(route.params.code).trim().slice(0, 200);
  if (/^#\/?code=/.test(location.hash)) history.replaceState(null, "", location.pathname + "#/setup");
  if (carriedCode) { form.elements.code.value = carriedCode; setTimeout(() => form.elements.password.focus(), 0); }
  const hint = (k, text, bad = false) => { const n = $(`[data-slot="${k}"]`, el); n.textContent = text; n.closest(".field").classList.toggle("error", bad); };
  const btn = $('[type="submit"]', el);
  const btnIdle = btn.innerHTML;

  // Status: code expiry + minimum length; if the hub already has a passphrase → login.
  hub.setupStatus().then((st) => {
    if (!st.setup_required) { toast("口令已经设置过了，请直接登录", "", "lock"); toLogin && toLogin(); return; }
    min = st.min_length || DEFAULT_MIN;
    form.elements.password.minLength = min;
    hint("pw-hint", `至少 ${min} 个字符，建议用一句只有你知道的话`);
    if (st.code_expires_at) {
      const h = Math.max(0, (Date.parse(st.code_expires_at) - Date.now()) / 3600e3);
      hint("code-hint", h >= 1 ? `只能用一次 · 约 ${Math.floor(h)} 小时后过期（过期后 hub 会自动换新码）` : "只能用一次 · 不到 1 小时就过期了");
    }
  }).catch(() => {});

  const strength = () => {
    const v = form.elements.password.value;
    const kinds = [/[a-z]/, /[A-Z]/, /\d/, /[^\w\s]/, /\s/, /[^\x00-\x7f]/].filter((re) => re.test(v)).length;
    const score = v.length < min ? Math.min(1, v.length / min) * 0.34 : Math.min(1, 0.4 + (v.length - min) / 24 + kinds * 0.08);
    const m = $(".pw-meter", el);
    m.style.setProperty("--v", `${Math.round(score * 100)}%`);
    m.dataset.level = v.length < min ? "short" : score < 0.6 ? "ok" : "good";
  };
  form.addEventListener("input", (e) => {
    if (e.target.name === "password") { strength(); if (form.elements.password.value.length >= min) hint("pw-hint", `至少 ${min} 个字符 ✓`); }
    if (e.target.name === "password2" || e.target.name === "password") {
      const a = form.elements.password.value, b = form.elements.password2.value;
      hint("pw2-hint", b && a !== b ? "两遍不一样" : b && a === b ? "一致 ✓" : "", !!b && a !== b && b.length >= a.length);
    }
    f(e.target.name)?.classList.remove("error");
  });
  el.addEventListener("click", (e) => {
    const eye = e.target.closest("[data-eye]");
    if (!eye) return;
    const on = eye.getAttribute("aria-pressed") !== "true";
    eye.setAttribute("aria-pressed", String(on));
    eye.setAttribute("aria-label", on ? "隐藏口令" : "显示口令");
    form.elements.password.type = form.elements.password2.type = on ? "text" : "password";
  });

  const lock = (sec) => {
    btn.disabled = true;
    let left = sec;
    clearInterval(lockTimer);
    const tick = () => {
      hint("code-hint", `尝试太频繁，请 ${left > 90 ? `${Math.ceil(left / 60)} 分钟` : `${left} 秒`}后再试`, true);
      if (left-- <= 0) { clearInterval(lockTimer); btn.disabled = false; hint("code-hint", "可以再试了"); }
    };
    tick();
    lockTimer = setInterval(tick, 1000);
  };

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const code = form.elements.code.value.trim();
    const password = form.elements.password.value;
    const password2 = form.elements.password2.value;
    if (!code) { hint("code-hint", "先填设置码", true); form.elements.code.focus(); return; }
    if (password.length < min) { hint("pw-hint", `口令至少 ${min} 个字符`, true); form.elements.password.focus(); return; }
    if (password !== password2) { hint("pw2-hint", "两遍不一样", true); form.elements.password2.focus(); return; }
    btn.disabled = true;
    btn.innerHTML = `<span class="spin"></span>正在设置`;
    try {
      await hub.setup({ code, password, password2 });
      carriedCode = "";
      toast("口令设好了 · 30 天内免登录", "good", "check");
      onLoggedIn && onLoggedIn();
    } catch (err) {
      btn.disabled = false;
      btn.innerHTML = btnIdle;
      const d = err.data?.error || {};
      if (err.status === 429) lock(Number(d.retry_after || err.data?.retry_after || 300));
      else if (err.code === "bad_code") { hint("code-hint", d.remaining != null ? `设置码不对（还剩 ${esc(d.remaining)} 次）` : "设置码不对", true); form.elements.code.select(); }
      else if (err.code === "code_expired") hint("code-hint", "设置码已过期：hub 已自动换了新码，找部署的人重新取一份", true);
      else if (err.code === "invalid_password") hint("pw-hint", err.message || `口令至少 ${min} 个字符`, true);
      else if (err.code === "already_set") { toast("口令已经设置过了，请直接登录", "", "lock"); toLogin && toLogin(); }
      else hint("code-hint", err.offline ? "离线中，联网后才能设置" : `没设置成功：${err.message}`, true);
    }
  });
  return () => clearInterval(lockTimer);
}
