// oral-coach v4 · hand-written SVG charts (no library). Follows the dataviz method:
// thin marks, 4px rounded data-ends anchored to the baseline, 2px lines, ≥8px end dots with a
// 2px surface ring, hairline solid grid, legend for ≥2 series + selective direct labels,
// hover tooltip/crosshair on every chart, table view for the multi-series chart.

const NS = "http://www.w3.org/2000/svg";
const fmt = (v) => (Math.round(v * 10) / 10).toString();

function tipEl() {
  let t = document.querySelector(".tip");
  if (!t) { t = document.createElement("div"); t.className = "tip"; t.hidden = true; document.body.appendChild(t); }
  return t;
}
function showTip(html, x, y) {
  const t = tipEl();
  t.innerHTML = html;
  t.hidden = false;
  const w = t.offsetWidth, h = t.offsetHeight;
  t.style.left = `${Math.min(innerWidth - w - 8, Math.max(8, x - w / 2))}px`;
  t.style.top = `${Math.max(8, y - h - 14)}px`;
}
export function hideTip() { const t = document.querySelector(".tip"); if (t) t.hidden = true; }

function niceMax(v, step) { return Math.ceil(v / step) * step; }

/** Column chart, one series. data: [{d, m, today}] */
export function columnChart(host, data, { goal = 20, unit = "分钟" } = {}) {
  const W = Math.max(280, host.clientWidth), H = 190;
  const pad = { l: 30, r: 8, t: 16, b: 26 };
  const max = niceMax(Math.max(goal, ...data.map((d) => d.m)) * 1.08, 10);
  const iw = W - pad.l - pad.r, ih = H - pad.t - pad.b;
  const slot = iw / data.length;
  const bw = Math.min(24, slot * 0.58);
  const y = (v) => pad.t + ih - (v / max) * ih;
  let s = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="最近 ${data.length} 天每日练习分钟数">`;
  for (let v = 0; v <= max; v += 10) {
    s += `<line x1="${pad.l}" x2="${W - pad.r}" y1="${y(v)}" y2="${y(v)}" stroke="var(--grid)" stroke-width="1"/>`;
    s += `<text x="${pad.l - 6}" y="${y(v) + 4}" text-anchor="end" class="ax">${v}</text>`;
  }
  s += `<line x1="${pad.l}" x2="${W - pad.r}" y1="${y(goal)}" y2="${y(goal)}" stroke="var(--ink-3)" stroke-width="1"/>
        <rect x="${pad.l + 2}" y="${y(goal) - 17}" width="44" height="15" rx="4" fill="var(--surface-1)"/><text x="${pad.l + 6}" y="${y(goal) - 6}" class="ax">目标 ${goal}</text>`;
  data.forEach((d, i) => {
    const cx = pad.l + slot * i + slot / 2;
    const x0 = cx - bw / 2;
    const top = y(d.m);
    const h = pad.t + ih - top;
    if (d.m > 0) {
      const r = Math.min(4, h);
      s += `<path d="M${x0},${pad.t + ih} V${top + r} Q${x0},${top} ${x0 + r},${top} H${x0 + bw - r} Q${x0 + bw},${top} ${x0 + bw},${top + r} V${pad.t + ih} Z" fill="var(--accent)" opacity="${d.today ? 1 : 0.78}"/>`;
    }
    if (d.today) s += `<text x="${cx}" y="${top - 6}" text-anchor="middle" class="lbl">${d.m}</text>`;
    if (i % 2 === (data.length - 1) % 2) s += `<text x="${cx}" y="${H - 8}" text-anchor="middle" class="ax">${d.today ? "今天" : d.d}</text>`;
    s += `<rect class="hit" x="${pad.l + slot * i}" y="${pad.t}" width="${slot}" height="${ih}" fill="transparent" data-i="${i}"/>`;
  });
  s += "</svg>";
  host.innerHTML = s;
  host.querySelectorAll(".hit").forEach((r) => {
    const d = data[r.dataset.i];
    const on = (e) => showTip(`<div class="tip-title">${d.today ? "今天" : d.d}</div><div>${d.m ? `${d.m} ${unit}` : "没有练习"}${d.m >= goal ? " · 达标" : ""}</div>`, e.clientX, r.getBoundingClientRect().top + (y(d.m) - pad.t) * (r.getBoundingClientRect().height / ih));
    r.addEventListener("pointermove", on);
    r.addEventListener("pointerleave", hideTip);
  });
}

/** Multi-line chart with legend, leader-lined end labels and a crosshair tooltip. */
export function lineChart(host, { weeks, series }, { unit = "次 / 百词" } = {}) {
  const W = Math.max(300, host.clientWidth), H = 230;
  const pad = { l: 30, r: 96, t: 14, b: 26 };
  const iw = W - pad.l - pad.r, ih = H - pad.t - pad.b;
  const max = niceMax(Math.max(...series.flatMap((s) => s.values)) * 1.05, 1);
  const x = (i) => pad.l + (i / (weeks.length - 1)) * iw;
  const y = (v) => pad.t + ih - (v / max) * ih;
  const colors = ["var(--series-1)", "var(--series-2)", "var(--series-3)", "var(--series-4)"];
  let s = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="各类错误每百词出现次数，近 8 周">`;
  for (let v = 0; v <= max; v += 1) {
    s += `<line x1="${pad.l}" x2="${pad.l + iw}" y1="${y(v)}" y2="${y(v)}" stroke="var(--grid)"/><text x="${pad.l - 6}" y="${y(v) + 4}" text-anchor="end" class="ax">${v}</text>`;
  }
  weeks.forEach((w, i) => { if (i % 2 === 1 || weeks.length < 6) s += `<text x="${x(i)}" y="${H - 8}" text-anchor="middle" class="ax">${w}</text>`; });
  s += `<line class="xh" x1="0" x2="0" y1="${pad.t}" y2="${pad.t + ih}" stroke="var(--ink-3)" stroke-width="1" visibility="hidden"/>`;
  series.forEach((se, k) => {
    const d = se.values.map((v, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(" ");
    s += `<path d="${d}" fill="none" stroke="${colors[k]}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`;
  });
  // end labels: keep ≥15px apart, leader line when nudged
  const ends = series.map((se, k) => ({ k, label: se.label, v: se.values.at(-1), y0: y(se.values.at(-1)) })).sort((a, b) => a.y0 - b.y0);
  ends.forEach((e, i) => { e.y = i ? Math.max(e.y0, ends[i - 1].y + 15) : e.y0; });
  const overflow = ends.length ? ends.at(-1).y - (pad.t + ih) : 0;
  if (overflow > 0) ends.forEach((e) => (e.y -= overflow));
  ends.forEach((e) => {
    const ex = x(weeks.length - 1);
    if (Math.abs(e.y - e.y0) > 2) s += `<path d="M${ex + 6},${e.y0} L${ex + 12},${e.y}" stroke="var(--ink-3)" stroke-width="1" fill="none"/>`;
    s += `<text x="${ex + 14}" y="${e.y + 4}" class="lbl">${e.label} ${fmt(e.v)}</text>`;
  });
  series.forEach((se, k) => {
    s += `<circle cx="${x(weeks.length - 1)}" cy="${y(se.values.at(-1))}" r="4" fill="${colors[k]}" stroke="var(--surface-1)" stroke-width="2"/>`;
  });
  series.forEach((se, k) => { s += `<circle class="hd" data-k="${k}" r="4" fill="${colors[k]}" stroke="var(--surface-1)" stroke-width="2" visibility="hidden"/>`; });
  s += `<rect class="hit" x="${pad.l}" y="${pad.t}" width="${iw}" height="${ih}" fill="transparent"/></svg>`;
  host.innerHTML = s;
  const svg = host.querySelector("svg");
  const hit = svg.querySelector(".hit");
  const xh = svg.querySelector(".xh");
  hit.addEventListener("pointermove", (e) => {
    const r = svg.getBoundingClientRect();
    const sx = ((e.clientX - r.left) / r.width) * W;
    const i = Math.max(0, Math.min(weeks.length - 1, Math.round(((sx - pad.l) / iw) * (weeks.length - 1))));
    xh.setAttribute("x1", x(i)); xh.setAttribute("x2", x(i)); xh.setAttribute("visibility", "visible");
    svg.querySelectorAll(".hd").forEach((c) => { const k = c.dataset.k; c.setAttribute("cx", x(i)); c.setAttribute("cy", y(series[k].values[i])); c.setAttribute("visibility", "visible"); });
    const rows = series.map((se, k) => ({ se, k })).sort((a, b) => b.se.values[i] - a.se.values[i])
      .map(({ se, k }) => `<div class="tip-row"><span class="k" style="background:${colors[k]}"></span>${se.label}<b>${fmt(se.values[i])}</b></div>`).join("");
    showTip(`<div class="tip-title">${weeks[i]} 那周 · ${unit}</div>${rows}`, r.left + (x(i) / W) * r.width, r.top + (pad.t / H) * r.height);
  });
  hit.addEventListener("pointerleave", () => { hideTip(); xh.setAttribute("visibility", "hidden"); svg.querySelectorAll(".hd").forEach((c) => c.setAttribute("visibility", "hidden")); });
}

export function lineTable({ weeks, series }) {
  return `<table class="data-table"><thead><tr><th>周</th>${series.map((s) => `<th>${s.label}</th>`).join("")}</tr></thead>
    <tbody>${weeks.map((w, i) => `<tr><td>${w}</td>${series.map((s) => `<td>${fmt(s.values[i])}</td>`).join("")}</tr>`).join("")}</tbody></table>`;
}

/** Streak calendar heatmap (sequential: one hue, light → dark). cells: [{date, m}] */
export function calendar(host, cells, { goal = 20 } = {}) {
  const gap = 3;
  const weeks = Math.ceil(cells.length / 7);
  const size = Math.max(10, Math.min(16, Math.floor((host.clientWidth - 22) / weeks) - gap));
  const W = 22 + weeks * (size + gap), H = 18 + 7 * (size + gap);
  const lvl = (m) => (!m ? 0 : m < goal / 2 ? 1 : m < goal ? 2 : m < goal * 1.5 ? 3 : 4);
  const fills = ["var(--surface-2)", "var(--heat-1)", "var(--heat-2)", "var(--heat-3)", "var(--heat-4)"];
  let s = `<svg viewBox="0 0 ${W} ${H}" width="${W}" height="${H}" role="img" aria-label="近 ${weeks} 周打卡日历">`;
  ["一", "三", "五"].forEach((d, i) => { s += `<text x="0" y="${18 + (i * 2) * (size + gap) + size - 3}" class="ax">${d}</text>`; });
  let lastMonth = -1;
  let lastLabelEnd = -Infinity;
  const LABEL_W = 26; // "12月" at 11px
  cells.forEach((c, i) => {
    const col = Math.floor(i / 7), row = i % 7;
    const x = 22 + col * (size + gap), y = 18 + row * (size + gap);
    // Month labels: a month that starts in the last column(s) is right-aligned to the edge
    // instead of running off the SVG, and labels never overlap.
    if (row === 0 && c.date.getMonth() !== lastMonth) {
      lastMonth = c.date.getMonth();
      const fits = x + LABEL_W <= W;
      const lx = fits ? x : W - 1;
      const start = fits ? x : W - 1 - LABEL_W;
      if (start >= lastLabelEnd + 4) {
        s += `<text x="${lx}" y="11" class="ax" ${fits ? "" : 'text-anchor="end"'}>${lastMonth + 1}月</text>`;
        lastLabelEnd = start + LABEL_W;
      }
    }
    const today = i === cells.length - 1;
    s += `<rect class="cell" data-i="${i}" x="${x}" y="${y}" width="${size}" height="${size}" rx="4" fill="${fills[lvl(c.m)]}" ${today ? 'stroke="var(--ink-1)" stroke-width="1.5"' : ""}/>`;
  });
  s += "</svg>";
  host.innerHTML = s;
  host.querySelectorAll(".cell").forEach((r) => {
    const c = cells[r.dataset.i];
    r.addEventListener("pointermove", (e) => showTip(`<div class="tip-title">${c.date.getMonth() + 1} 月 ${c.date.getDate()} 日</div><div>${c.m ? `练了 ${c.m} 分钟${c.m >= goal ? " · 打卡" : ""}` : "没有练习"}</div>`, e.clientX, r.getBoundingClientRect().top));
    r.addEventListener("pointerleave", hideTip);
  });
}

/** Tiny sparkline for stat tiles (de-emphasis hue, last point in accent). */
export function sparkline(values, { w = 96, h = 28 } = {}) {
  const min = Math.min(...values), max = Math.max(...values);
  const x = (i) => 2 + (i / (values.length - 1)) * (w - 6);
  const y = (v) => h - 4 - ((v - min) / (max - min || 1)) * (h - 8);
  const d = values.map((v, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(" ");
  return `<svg class="spark" viewBox="0 0 ${w} ${h}" width="${w}" height="${h}" aria-hidden="true"><path d="${d}" fill="none" stroke="var(--ink-3)" stroke-width="1.5" stroke-linejoin="round"/>
    <circle cx="${x(values.length - 1)}" cy="${y(values.at(-1))}" r="3.5" fill="var(--accent)" stroke="var(--surface-1)" stroke-width="2"/></svg>`;
}
