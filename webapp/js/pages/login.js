// 登录：口令登录（30 天免登录），错误次数与限速提示。oral-hub 的应用层门禁。

import { icon, brandMark } from "../icons.js";
import { hub } from "../api/index.js";
import { $, toast, esc } from "../ui.js";

export function mount(el, route, { onLoggedIn } = {}) {
  el.innerHTML = `<div class="login">
    <div class="login-bg" aria-hidden="true"><i class="aur a1"></i><i class="aur a2"></i><i class="aur a3"></i></div>
    <form class="login-card" autocomplete="on" novalidate>
      <div class="brand" style="justify-content:center">${brandMark()}<span class="brand-name">开口<small>oral-coach</small></span></div>
      <h1 class="t-title" style="text-align:center;margin-top:18px">欢迎回来</h1>
      <p class="t-sm t-2" style="text-align:center;margin-top:4px">这是你自己的口语陪练，输入口令进入</p>
      <input type="text" name="username" autocomplete="username" value="owner" hidden>
      <div class="field" style="margin-top:22px"><label for="pw">口令</label>
        <input id="pw" class="input" type="password" name="password" autocomplete="current-password" placeholder="••••••••" required autofocus>
        <span class="hint" data-slot="hint">口令在服务器上设置，只存哈希，不经过任何 bot</span></div>
      <label class="row remember"><span class="switch"><input type="checkbox" name="remember" checked><span></span></span><span class="t-sm">30 天内免登录</span></label>
      <button class="btn btn-primary btn-lg btn-block" type="submit" style="margin-top:18px">${icon("lock")}进入</button>
      <p class="t-xs t-3" style="text-align:center;margin-top:14px">${icon("shield", 'style="width:13px;height:13px;display:inline;vertical-align:-2px"')} 形象素材和学习数据都在登录之后</p>
    </form></div>`;
  const form = $("form", el);
  const field = $(".field", el);
  const hint = $('[data-slot="hint"]', el);
  let lockTimer = 0;
  const lock = (sec) => {
    const btn = $('[type="submit"]', el);
    btn.disabled = true;
    let left = sec;
    const tick = () => {
      hint.textContent = `尝试太频繁，请 ${Math.ceil(left / 60) > 1 ? `${Math.ceil(left / 60)} 分钟` : `${left} 秒`}后再试`;
      if (left-- <= 0) { clearInterval(lockTimer); btn.disabled = false; hint.textContent = "可以再试了"; field.classList.remove("error"); }
    };
    tick();
    lockTimer = setInterval(tick, 1000);
  };
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const pw = form.elements.password.value;
    if (!pw) { field.classList.add("error"); hint.textContent = "先输入口令"; return; }
    const btn = $('[type="submit"]', el);
    btn.disabled = true;
    btn.innerHTML = `<span class="spin"></span>正在进入`;
    try {
      await hub.login(pw, form.elements.remember.checked);
      toast(form.elements.remember.checked ? "已登录 · 30 天内免登录" : "已登录", "good", "check");
      onLoggedIn && onLoggedIn();
    } catch (err) {
      btn.disabled = false;
      btn.innerHTML = `${icon("lock")}进入`;
      field.classList.add("error");
      if (err.status === 429) lock(Number(err.data?.retry_after || err.data?.error?.retry_after || 300));
      else if (err.status === 401) {
        const left = err.data?.error?.remaining ?? err.data?.remaining;
        hint.textContent = left != null ? `口令不对，再试一次（还剩 ${esc(left)} 次）` : "口令不对，再试一次";
        form.elements.password.select();
      } else hint.textContent = err.offline ? "离线中，联网后才能登录" : `登录失败：${err.message}`;
    }
  });
  return () => clearInterval(lockTimer);
}
