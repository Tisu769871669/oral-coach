// 跟读演示的入口页。只有演示后端（node demo/start.mjs）会打开它：声音和分数都是录好的，
// 走的却是正式的跟读和复盘页面（pages/review.js），接口也和正式的一样。

import { icon } from "../icons.js";
import { store } from "../store.js";
import { hub } from "../api/index.js";
import { esc, loadError, skeleton } from "../ui.js";

export function mount(el) {
  const id = store.me?.features?.demo?.session_id || "";
  const link = (i) => `#/review/${id}?shadow=1&idx=${i}`;
  const head = `<header class="page-head"><div class="lead"><div><h1 class="t-page">跟读打分演示</h1>
      <p class="t-sm t-2" style="margin-top:4px">听一句示范，放一段别人的跟读，看机器给每个词、每个音素打几分，再和专家打的分比。</p></div></div></header>`;
  el.innerHTML = `<div class="page demo">${head}${skeleton([72, 72, 72, 72])}</div>`;
  hub.session(id).then((d) => {
    const S = d.review.sentences;
    el.innerHTML = `<div class="page demo">${head}
      <div class="row wrap" style="--gap:10px"><a class="btn btn-primary btn-lg" href="${link(0)}">${icon("mic")}从第一句开始</a><a class="btn btn-outline btn-lg" href="#/review/${id}">${icon("chart")}直接看复盘</a></div>
      <section class="section"><div class="section-head"><h2>六句话，从读得好到读得差</h2></div>
        <div class="demo-list">${S.map((s, i) => `<a class="card demo-row" href="${link(i)}"><span class="demo-n t-num">${i + 1}</span>
          <span class="grow"><b class="t-en">${esc(s.natural)}</b><span class="t-xs t-3">学习者 ${esc(s.speaker.label)}</span></span>${icon("chevronRight")}</a>`).join("")}</div></section>
      <section class="card demo-src"><h2 class="t-h3">声音和分数是哪来的</h2>
        <ul><li>学习者的录音和专家分：公开数据集 <b>speechocean762</b> 的测试集（CC BY 4.0），母语普通话的成年人，训练时没有用过他们的录音。</li>
          <li>机器分：正式的打分程序在显卡上算过、存下来的结果，这里原样播放。</li>
          <li>示范音：开源语音合成 Kokoro-82M 生成。</li>
          <li>六句是手工挑的，不能代表平均水平。全部 2,498 句的结果用 <code>python tools/evaluate.py</code> 重算。</li></ul></section>
      <p class="t-sm t-3 demo-more">想看其他页面：<a href="#/home">完整界面</a>（那边的学习数据是假的）。</p>
    </div>`;
  }).catch((e) => { el.innerHTML = `<div class="page demo">${head}${loadError(e)}</div>`; });
  return () => {};
}
