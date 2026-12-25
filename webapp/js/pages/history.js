// 记录：历史会话列表（复盘入口），分页，空状态、离线、待同步提示。
// Data: GET /api/sessions?cursor=&limit= → {items, next_cursor, pending_sync}.

import { icon } from "../icons.js";
import { hub } from "../api/index.js";
import { esc, emptyArt, loadError, skeleton, dayGroup, dayLabel } from "../ui.js";
import { sessionRow } from "./home.js";

export function mount(el) {
  let items = null;
  let cursor = null;
  let err = null;
  let cached = false;
  let pending = [];
  let loading = false;

  const draw = () => {
    const head = `<header class="page-head"><div class="lead"><h1 class="t-page">记录</h1></div></header>`;
    if (err && !items) { el.innerHTML = `<div class="page history">${head}${loadError(err)}</div>`; return; }
    if (!items) { el.innerHTML = `<div class="page history">${head}${skeleton([64, 64, 64, 64, 64])}</div>`; return; }
    if (!items.length) {
      el.innerHTML = `<div class="page history">${head}<div class="card card-lg empty">${emptyArt()}<h3>还没有对话记录</h3><p>每次通话结束都会生成复盘：总分、逐句改写和对比播放。</p><a class="btn btn-primary" href="#/home">${icon("phone")}开始第一次对话</a></div></div>`;
      return;
    }
    const groups = new Map();
    for (const s of items) { const g = dayGroup(s.started_at); if (!groups.has(g)) groups.set(g, []); groups.get(g).push(s); }
    el.innerHTML = `<div class="page history">${head}
      ${cached ? `<div class="notice" style="margin-bottom:12px">${icon("cloudOff")}<span>离线缓存 · 只读</span></div>` : ""}
      ${pending.length ? `<div class="notice warn" style="margin-bottom:16px">${icon("cloudOff")}<span><strong>${pending.length} 次复盘未完成。</strong>${pending.map((p) => esc(dayLabel(p.started_at))).join("、")} 那次引擎中途断开，目前只有转写；完整复盘写在 Drive outbox 里的话，云端会自动补导入。</span></div>` : ""}
      ${[...groups].map(([g, list]) => `<section class="hist-group"><div class="t-caps" style="margin:18px 4px 8px">${g}</div>
        <div class="card list" style="padding:0 16px">${list.map((s) => sessionRow(s, 44)).join("")}</div></section>`).join("")}
      ${cursor ? `<button class="btn btn-outline btn-block" data-more style="margin-top:16px">${loading ? '<span class="spin"></span>' : ""}加载更多</button>` : ""}
    </div>`;
  };

  const load = async (more = false) => {
    loading = true;
    try {
      const r = await hub.sessions({ cursor: more ? cursor : undefined });
      items = more ? [...items, ...(r.items || [])] : r.items || [];
      cursor = r.next_cursor || null;
      pending = r.pending_sync || [];
      cached = !!r.__cached;
      err = null;
    } catch (e) { err = e; }
    loading = false;
    if (el.isConnected) draw();
  };
  el.addEventListener("click", (e) => {
    if (e.target.closest("[data-more]")) { load(true); draw(); }
    if (e.target.closest("[data-retry]")) { err = null; draw(); load(); }
  });
  draw();
  load();
  return () => {};
}
