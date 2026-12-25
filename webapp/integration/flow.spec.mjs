// Integration: the REAL oral-hub (temp DB, mock engine runner) serves the built PWA (webapp/dist);
// the fake engine (--engine-only) plays Colab against it. One owner journey per screen size:
// first-run setup → login → home → engine start (every stage) → call (text fallback) → hang up →
// review (item_id self-rating + shadowing) → practice (offline queue + replay) → progress →
// history → change passphrase → logout.
//
// Every request is recorded: only the hub (same origin) or the fake engine origin are allowed; no
// console errors, no page errors, no unexpected HTTP errors. Run through integration/run.sh.
//
// Secrets: the passphrases are random per run and only live in this process (never logged, never
// in a screenshot); the setup code is read from the hub's 0600 file and masked in screenshots.
import { test, expect } from "@playwright/test";
import { randomBytes } from "node:crypto";
import { mkdirSync, readFileSync, writeFileSync, existsSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { DatabaseSync } from "node:sqlite";

const HUB = process.env.OC_IT_HUB || "http://127.0.0.1:8801";
const ENGINE = process.env.OC_IT_ENGINE || "http://127.0.0.1:8803";
const ROOT = process.env.OC_IT_ROOT;
const SHOTS = join(dirname(fileURLToPath(import.meta.url)), "..", "screenshots", "integration");
const AUDIT = join(SHOTS, "_requests_audit.json");
mkdirSync(SHOTS, { recursive: true });

const PASS1 = `it-${randomBytes(18).toString("base64url")}`;
const PASS2 = `it-${randomBytes(18).toString("base64url")}`;

const db = () => new DatabaseSync(join(ROOT, "data", "oral.db"), { readOnly: true });
const sql = (q, ...args) => { const d = db(); try { return d.prepare(q).all(...args); } finally { d.close(); } };
const engineDev = (path, body = {}) => fetch(ENGINE + path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }).then((r) => r.json());

test("一次完整使用：真 hub + 假引擎", async ({ page, context }, ti) => {
  test.skip(!ROOT, "run through webapp/integration/run.sh");
  const size = ti.project.name;
  const phone = size === "phone";

  // ------------------------------------------------------------ request / console audit
  const requests = [], bad = [], errors = [], httpErrors = [];
  const allowed = [];
  let stepName = "";
  const step = (name, fn) => test.step(name, async () => { stepName = name; await fn(); });
  // allowHttp(status, re): declared as expected for the rest of the run; allowHere(): only in this step
  const allowHttp = (status, re) => allowed.push([status, re, null]);
  const allowHere = (status, re) => allowed.push([status, re, stepName]);
  page.on("request", (r) => {
    const u = new URL(r.url());
    if (["data:", "blob:"].includes(u.protocol)) return;
    requests.push(`${r.method()} ${u.origin === HUB ? "hub" : u.origin === ENGINE ? "engine" : u.origin}${u.pathname}`);
    if (u.origin !== HUB && u.origin !== ENGINE) bad.push(r.url());
  });
  page.on("response", (r) => {
    if (r.status() < 400) return;
    const u = new URL(r.url());
    httpErrors.push({ step: stepName.split("：")[0], status: r.status(), path: u.pathname, ok: allowed.some(([s, re, st]) => s === r.status() && re.test(u.pathname) && (st === null || st === stepName)) });
  });
  page.on("pageerror", (e) => errors.push(`pageerror: ${e.message}`));
  page.on("console", (m) => {
    if (m.type() !== "error") return;
    const t = m.text();
    const st = /status of (\d{3})/.exec(t);
    if (st && /Failed to load resource/.test(t) && httpErrors.some((h) => h.status === Number(st[1]) && h.ok)) return;
    errors.push(`console: ${t}`);
  });
  const shot = async (name, opts = {}) => {
    await page.evaluate(() => document.fonts && document.fonts.ready);
    await page.waitForTimeout(400);
    await page.screenshot({ path: join(SHOTS, `${name}--${size}.png`), animations: "disabled", caret: "hide", ...opts });
  };
  const dropToasts = () => page.evaluate(() => document.querySelectorAll(".toast").forEach((t) => t.remove()));

  // ------------------------------------------------------------ 1. first-run setup
  await step("首次设置口令（hub 待设置状态 → 前端设置页）", async () => {
    allowHttp(503, /^\/api\/me$/); // setup_required until a passphrase exists
    allowHttp(401, /^\/api\/setup$/);
    // the hub keeps every other API closed meanwhile
    const closed = await page.request.get(`${HUB}/api/catalog`);
    expect(closed.status()).toBe(503);
    expect((await closed.json()).error.code).toBe("setup_required");
    // /setup#code=… fills the code and drops it from the address bar
    await page.goto("/setup#code=not-the-real-code");
    await expect(page.locator(".login.setup")).toBeVisible();
    await expect(page.locator("#su-code")).toHaveValue("not-the-real-code");
    expect(new URL(page.url()).hash).toBe("#/setup");
    // a new user's first page: https://oral.example.com/setup → the PWA's own setup page
    await page.goto("/setup");
    await expect(page.locator(".login.setup")).toBeVisible();
    await expect(page.locator('[data-slot="code-hint"]')).toContainText("小时后过期");
    await shot("01-setup");
    await page.fill("#su-code", "wrong-code-0000");
    await page.fill("#su-pw", PASS1);
    await page.fill("#su-pw2", PASS1);
    await page.click('form button[type="submit"]');
    await expect(page.locator('[data-slot="code-hint"]')).toContainText("还剩 4 次");
    const code = readFileSync(join(ROOT, "data", "setup_code.txt"), "utf8").split("\n")[0].trim();
    await page.fill("#su-code", code);
    await shot("01b-setup-filled", { mask: [page.locator("#su-code")] });
    const setupResp = page.waitForResponse((r) => r.url().endsWith("/api/setup") && r.request().method() === "POST");
    await page.click('form button[type="submit"]');
    expect((await setupResp).status()).toBe(200);
    await expect(page.locator(".page.home")).toBeVisible();
    expect(new URL(page.url()).pathname).toBe("/");
    expect(existsSync(join(ROOT, "data", "setup_code.txt"))).toBe(false); // used up
    const again = await page.request.post(`${HUB}/api/setup`, { data: { code, password: PASS2, password2: PASS2 }, headers: { Origin: HUB, "X-Requested-With": "oral-hub", "Sec-Fetch-Site": "same-origin" } });
    expect(again.status()).toBe(409); // one-time
  });

  // ------------------------------------------------------------ 2. login
  await step("登录（错口令 → 对口令）", async () => {
    allowHttp(401, /^\/api\/auth\/login$/);
    // an expired / missing cookie: whatever the app asks for before it knows answers 401 (docs/hub-api.md §1)
    allowHere(401, /^\/api\//);
    await context.clearCookies();
    await page.goto("/#/home");
    await expect(page.locator(".login-card")).toBeVisible();
    await page.fill("#pw", "definitely wrong");
    await page.click('form button[type="submit"]');
    await expect(page.locator('[data-slot="hint"]')).toContainText("还剩");
    await shot("02-login-error");
    await page.fill("#pw", PASS1);
    await page.click('form button[type="submit"]');
    await expect(page.locator(".page.home")).toBeVisible();
    const cookies = await context.cookies(HUB);
    const sess = cookies.find((c) => c.name === "oral_session");
    expect(sess && sess.httpOnly && sess.sameSite === "Lax").toBeTruthy();
  });

  // ------------------------------------------------------------ 3. home
  await step("首页：角色、场景、缩略图（hub 预生成 128px）", async () => {
    allowHttp(404, /^\/api\/avatars\/tide\/manifest\.json$/); // no Live2D pack in this run unless OC_LIVE2D_DIR is set
    const cat = await (await page.request.get(`${HUB}/api/catalog`)).json();
    const maple = cat.characters.find((c) => c.id === "maple");
    expect(maple.avatar.thumb_url).toMatch(/^\/api\/avatars\/maple\/[0-9a-f]{12}\/_thumb_128\.webp$/);
    await page.reload();
    await expect(page.locator(".char-pick")).toHaveCount(4);
    await expect(page.locator(".scenario")).toHaveCount(9);
    await expect.poll(() => page.locator('.avatar img[src*="_thumb_128.webp"]').count(), { timeout: 15000 }).toBeGreaterThan(0);
    await dropToasts();
    await shot("03-home");
  });

  // ------------------------------------------------------------ 4. engine start
  await step("启动引擎：排队 → 申卡 → 装依赖 → 权重 → 预热 → 就绪", async () => {
    // record what the owner sees, in the page (every 50 ms): the stepper's current step + the chip label
    await page.evaluate(() => {
      window.__stages = [];
      window.__stageTimer = setInterval(() => {
        const step = document.querySelector('.sheet .step[aria-current="step"] b, .sheet .step[aria-current="step"]');
        const chip = document.querySelector(".engine-chip");
        for (const t of [step && step.textContent, chip && chip.getAttribute("aria-label")]) {
          const v = (t || "").replace(/\s+/g, " ").trim();
          if (v && window.__stages.at(-1) !== v && !window.__stages.includes(v)) window.__stages.push(v);
        }
      }, 50);
    });
    // open the engine sheet first and start from there, so the stepper is on screen from the queue on
    await page.locator(".engine-chip").click();
    await expect(page.locator(".sheet")).toBeVisible();
    const start = page.waitForResponse((r) => r.url().endsWith("/api/engine/start"));
    await page.locator('.sheet [data-action="engine-start"]').click();
    expect((await start).status()).toBe(202);
    await expect(page.locator('.sheet .step[aria-current="step"]')).toContainText(/加载模型权重|模型预热/, { timeout: 20000 });
    await shot("04-engine-starting");
    await expect(page.locator(".engine-chip")).toHaveAttribute("data-engine", "ready", { timeout: 30000 });
    const labels = (await page.evaluate(() => { clearInterval(window.__stageTimer); return window.__stages; })).join(" | ");
    for (const want of ["排队", "申请 L4", "安装依赖", "加载模型权重", "模型预热"]) expect(labels, `stages seen: ${labels}`).toContain(want);
    await expect(page.locator(".sheet")).toContainText("对话引擎已就绪");
    await page.keyboard.press("Escape");
    await expect(page.locator(".toast", { hasText: "对话引擎已就绪" })).toBeVisible();
    await expect(page.locator('[data-slot="cta"] a[data-start]')).toBeVisible();
    await shot("04b-engine-ready");
    const run = sql("SELECT state, stage, engine_url, gpu, env_file_deleted FROM engine_runs ORDER BY started_ts DESC LIMIT 1")[0];
    expect(run).toMatchObject({ state: "ready", stage: "ready", engine_url: ENGINE, gpu: "NVIDIA L4 (fake)" });
    await dropToasts();
  });

  // ------------------------------------------------------------ 5. call
  let sid = null;
  await step("通话：WebRTC 不可用 → 文字备用通道，两轮对话", async () => {
    allowHttp(503, /\/webrtc\/offer$/); // the fake engine has no WebRTC
    const conn = page.waitForResponse((r) => r.url().endsWith("/api/engine/connection"));
    await page.locator('[data-slot="cta"] a[data-start]').click();
    const c = await (await conn).json();
    expect(c.engine_url).toBe(ENGINE);
    const offer = await page.waitForRequest((r) => /\/webrtc\/offer$/.test(r.url()));
    expect(offer.headers().authorization).toBe(`Bearer ${c.client_token}`);
    expect(offer.url()).not.toContain(c.client_token);
    await expect(page.locator(".call-error")).toBeVisible();
    await page.locator('[data-action="mic-text"]').click();
    await expect(page.locator('[data-slot="text-dock"]')).toBeVisible();
    await expect(page.locator(".msg.ai").first()).toContainText("lovely to hear from you", { timeout: 15000 });
    await expect(page.locator(".call")).toHaveAttribute("data-state", "listening", { timeout: 15000 });
    await shot("05-call-listening");
    await page.fill('[data-slot="text-dock"] input', "It was busy. I have a meeting with my boss this morning and he very like my idea.");
    await page.keyboard.press("Enter");
    await expect(page.locator(".call")).toHaveAttribute("data-state", "speaking", { timeout: 15000 });
    await expect(page.locator(".msg.user .logged")).toBeVisible();
    await shot("05b-call-speaking");
    await expect(page.locator(".call")).toHaveAttribute("data-state", "listening", { timeout: 20000 });
    await page.fill('[data-slot="text-dock"] input', "I look forward to showing them the new version next week.");
    await page.keyboard.press("Enter");
    await expect(page.locator(".msg.user")).toHaveCount(2);
    await expect(page.locator(".call")).toHaveAttribute("data-state", "listening", { timeout: 20000 });
    // every turn reached the hub (ingest/turn) while the call is still on
    await expect.poll(() => sql("SELECT COUNT(*) n FROM turns")[0].n, { timeout: 10000 }).toBe(2);
  });

  // ------------------------------------------------------------ 6. hang up → review
  let detail = null;
  await step("挂断 → 复盘（引擎默认保留）", async () => {
    await page.locator('[data-action="hangup"]').click();
    await expect(page.locator('[data-end="shutdown"]')).toContainText("结束并关闭引擎");
    await shot("06-call-hangup");
    const got = page.waitForResponse((r) => /\/api\/sessions\/[0-9A-Z]{26}$/.test(new URL(r.url()).pathname) && r.request().method() === "GET", { timeout: 30000 });
    await page.locator('[data-end="review"]').click();
    await expect(page.locator(".rv-hero")).toBeVisible({ timeout: 30000 });
    await expect(page).toHaveURL(/#\/review\/[0-9A-Z]{26}$/);
    sid = page.url().split("/").pop();
    detail = await (await got).json();
    expect(detail.id).toBe(sid);
    expect(detail.status).toBe("finalized");
    // hub side: one transaction made the session, the error cards and the per-sentence mapping
    const mapped = sql("SELECT sentence_id, item_id FROM session_items WHERE session_id=?", sid);
    expect(mapped.length).toBeGreaterThan(0);
    for (const m of mapped) expect(detail.review.sentences.find((s) => s.id === m.sentence_id).item_id).toBe(m.item_id);
    await expect(page.locator(".chip", { hasText: "已加入错题本" }).first()).toBeVisible();
    await shot("06b-review", { fullPage: !phone });
    const st = await page.evaluate(() => fetch("/api/engine/status").then((r) => r.json()));
    expect(st.state).toBe("ready"); // kept by default
  });

  // ------------------------------------------------------------ 7. shadowing + self-rating with item_id
  await step("跟读：分数不可信 → 四档自评带 item_id；分数可信且 ≥ 80 → hub 自动记“记得”", async () => {
    const first = detail.review.sentences.find((s) => s.item_id);
    const idx = detail.review.sentences.indexOf(first);
    await engineDev("/__dev/pron", { pron: false }); // assessment not validated → self-rating
    await page.locator("[data-shadow]").nth(idx).click();
    await expect(page.locator('.sh-steps li[aria-current="step"]')).toHaveText(/听/);
    await page.locator('[data-sh="record"]').first().click();
    await page.waitForTimeout(1200);
    const save = page.waitForResponse((r) => /\/api\/sessions\/[^/]+\/shadow$/.test(r.url()));
    await page.locator('[data-sh="stop"]').click();
    const saved = await (await save).json();
    expect(saved.srs).toMatchObject({ applied: false, item_id: first.item_id, reason: "not_validated" });
    await expect(page.locator("[data-rate]")).toHaveCount(4);
    await shot("07-shadow-self-rate");
    const up = page.waitForRequest((r) => r.url().endsWith("/api/srs/reviews"));
    await page.locator('[data-rate="good"]').click();
    const body = JSON.parse((await up).postData());
    expect(body.reviews[0]).toMatchObject({ item_id: first.item_id, rating: "good", source: "shadow" });
    await expect.poll(() => sql("SELECT COUNT(*) n FROM srs_review_logs WHERE item_id=? AND source='shadow' AND rating=3", first.item_id)[0].n).toBe(1);
    await page.keyboard.press("Escape");
    // validated and ≥ 80 → applied by the hub, no self-rating
    await engineDev("/__dev/pron", { pron: true });
    const second = detail.review.sentences.find((s, i) => s.item_id && i !== idx);
    const idx2 = detail.review.sentences.indexOf(second);
    await page.locator("[data-shadow]").nth(idx2).click();
    await page.locator('[data-sh="record"]').first().click();
    await page.waitForTimeout(1200);
    const save2 = page.waitForResponse((r) => /\/api\/sessions\/[^/]+\/shadow$/.test(r.url()));
    await page.locator('[data-sh="stop"]').click();
    const saved2 = await (await save2).json();
    expect(saved2.srs).toMatchObject({ applied: true, item_id: second.item_id, rating: "good" });
    await expect(page.locator(".sh-score")).toContainText("86");
    await expect(page.locator("[data-rate]")).toHaveCount(0);
    await shot("07b-shadow-auto");
    await page.keyboard.press("Escape");
  });

  // ------------------------------------------------------------ 8. practice with offline replay
  await step("复习：在线自评、离线排队、联网补传", async () => {
    const logs = () => sql("SELECT COUNT(*) n FROM srs_review_logs WHERE source='flashcard'")[0].n;
    await page.goto("/#/practice");
    await expect(page.locator(".due-hero")).toBeVisible();
    await page.evaluate(async () => { await navigator.serviceWorker.ready; });
    await shot("08-practice");
    await page.goto("/#/practice/run");
    await expect(page.locator(".flip .front")).toBeVisible();
    await page.locator("[data-flip]").click();
    await expect(page.locator(".flip")).toHaveClass(/flipped/);
    await shot("08b-practice-card-back");
    const up = page.waitForRequest((r) => r.url().endsWith("/api/srs/reviews"));
    await page.locator('[data-rate="good"]').click();
    await up;
    await expect.poll(logs).toBe(1);
    const queued = () => page.evaluate(() => new Promise((r) => { const q = indexedDB.open("oral-coach"); q.onsuccess = () => { const t = q.result.transaction("reviews").objectStore("reviews").count(); t.onsuccess = () => r(t.result); }; }));
    await expect.poll(queued).toBe(0);
    await page.reload();
    await page.waitForFunction(() => !!navigator.serviceWorker.controller);
    await page.goto("/#/practice/run");
    await expect(page.locator(".flip .front")).toBeVisible();
    await context.setOffline(true);
    await page.goto("/#/home").catch(() => {});
    await page.goto("/#/practice/run");
    await expect(page.locator(".global-banner")).toContainText("离线中");
    await page.locator("[data-flip]").click();
    await page.locator('[data-rate="hard"]').click();
    await expect.poll(queued).toBe(1);
    await shot("08c-practice-offline");
    expect(logs()).toBe(1); // nothing reached the hub while offline
    await context.setOffline(false);
    await expect.poll(logs, { timeout: 15000 }).toBe(2);
    await expect.poll(queued).toBe(0);
  });

  // ------------------------------------------------------------ 9. progress + history
  await step("进度、记录", async () => {
    await page.goto("/#/progress");
    await expect(page.locator("#ch-daily svg")).toBeVisible();
    await expect(page.locator("#ch-cal svg")).toBeVisible();
    await shot("09-progress", { fullPage: true });
    await page.goto("/#/history");
    await expect(page.locator(".list-row")).toHaveCount(1);
    await shot("09b-history");
    await page.locator(".list-row").first().click();
    await expect(page.locator(".rv-hero")).toBeVisible();
  });

  // ------------------------------------------------------------ 10. change passphrase
  await step("设置里改口令", async () => {
    allowHttp(401, /^\/api\/auth\/password$/);
    await page.goto("/#/settings");
    await expect(page.locator(".drawer")).toBeVisible();
    await shot("10-settings");
    await page.locator("[data-pw]").click();
    await page.fill("#cp-cur", "not the current one");
    await page.fill("#cp-new", PASS2);
    await page.fill("#cp-new2", PASS2);
    await page.locator('.pw-form [type="submit"]').click();
    await expect(page.locator('[data-slot="current"]')).toContainText("当前口令不对");
    await page.fill("#cp-cur", PASS1);
    await page.locator('.pw-form [type="submit"]').click();
    await expect(page.locator(".toast", { hasText: "口令已修改" })).toBeVisible();
    await shot("10b-settings-password-changed");
  });

  // ------------------------------------------------------------ 11. logout (+ the new passphrase works)
  await step("登出，再用新口令登录", async () => {
    await page.goto("/#/home");
    await page.locator('[data-action="settings"]:visible').first().click();
    allowHere(401, /^\/api\/me$/); // probed below: logged out for real
    await page.locator("[data-logout]").click();
    await expect(page.locator(".login-card")).toBeVisible();
    const left = await page.evaluate(async () => (await caches.keys()).filter((k) => k.startsWith("oc-private-")));
    expect(left).toEqual([]);
    expect((await page.evaluate(() => fetch("/api/me").then((r) => r.status)))).toBe(401);
    await shot("11-logged-out");
    await page.fill("#pw", PASS1); // the old one no longer works
    await page.click('form button[type="submit"]');
    await expect(page.locator('[data-slot="hint"]')).toContainText("还剩");
    await page.fill("#pw", PASS2);
    await page.click('form button[type="submit"]');
    await expect(page.locator(".page.home")).toBeVisible();
  });

  // ------------------------------------------------------------ audit
  const audit = existsSync(AUDIT) ? JSON.parse(readFileSync(AUDIT, "utf8")) : {};
  audit[size] = { hub: HUB, engine: ENGINE, requests: [...new Set(requests)].sort(), non_allowed_origins: bad, http_errors: httpErrors, console_errors: errors };
  writeFileSync(AUDIT, JSON.stringify(audit, null, 1) + "\n");
  expect(bad, "requests to other origins").toEqual([]);
  expect(httpErrors.filter((h) => !h.ok), "unexpected HTTP errors").toEqual([]);
  expect(errors, "console / page errors").toEqual([]);
});
