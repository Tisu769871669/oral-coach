// Smoke tests: main flows on phone (390×844) and desktop (1440×900) against the fake hub +
// fake engine. Screenshots → webapp/screenshots/<name>--<phone|desktop>.png.
import { test, expect, reset, pinEngine, emit, devState, login, shot, HUB } from "./fixtures.mjs";

const phone = (ti) => ti.project.name === "phone";

test.beforeEach(async () => { await reset({ engine: "off" }); });

test("登录：错口令提示剩余次数，正确口令进入首页", async ({ page }, ti) => {
  page.allowHttp(401, /^\/api\/auth\/login$/);
  await page.goto("/?shot=1");
  await expect(page.locator(".login-card")).toBeVisible();
  await shot(page, "01-login", ti);
  await page.fill("#pw", "wrong");
  await page.click('form button[type="submit"]');
  await expect(page.locator('[data-slot="hint"]')).toContainText("还剩 4 次");
  await shot(page, "01b-login-error", ti);
  await page.fill("#pw", "oral");
  await page.click('form button[type="submit"]');
  await expect(page.locator(".page.home")).toBeVisible();
  // shell is public, data only after login: the private calls happen now
  await expect(page.locator(".char-pick")).toHaveCount(4);
});

test("首次设置口令：设置码 + 新口令两遍 → 直接登录；之后可以在设置里改口令", async ({ page }, ti) => {
  await reset({ engine: "off", setup: true });
  page.allowHttp(503, /^\/api\/me$/); // the hub answers 503 setup_required until a passphrase exists
  page.allowHttp(401, /^\/api\/setup$/);
  await page.goto("/?shot=1"); // the hub serves the shell; /api/me → 503 setup_required → #/setup
  await expect(page).toHaveURL(/\/(setup)?(\?shot=1)?(#\/setup)?$/);
  await expect(page.locator(".login.setup")).toBeVisible();
  await expect(page.locator('[data-slot="code-hint"]')).toContainText("小时后过期");
  await shot(page, "00-setup", ti);
  await page.fill("#su-code", "wrong-code");
  await page.fill("#su-pw", "short");
  await page.fill("#su-pw2", "short");
  await page.click('form button[type="submit"]');
  await expect(page.locator('[data-slot="pw-hint"]')).toContainText("至少 12 个字符"); // checked before any request
  await page.fill("#su-pw", "my own long passphrase");
  await page.fill("#su-pw2", "my own long passphrase");
  await expect(page.locator(".pw-meter")).toHaveAttribute("data-level", "good");
  await page.click('form button[type="submit"]');
  await expect(page.locator('[data-slot="code-hint"]')).toContainText("还剩 4 次");
  await shot(page, "00b-setup-bad-code", ti);
  await page.fill("#su-code", "dev-setup-code");
  await page.click('form button[type="submit"]');
  await expect(page.locator(".page.home")).toBeVisible();
  expect(new URL(page.url()).pathname).toBe("/");
  // change it from the settings drawer (other devices are signed out by the hub)
  page.allowHttp(401, /^\/api\/auth\/password$/);
  await page.goto("/?shot=1#/settings");
  await page.locator("[data-pw]").click();
  await page.fill("#cp-cur", "not it");
  await page.fill("#cp-new", "an even longer passphrase");
  await page.fill("#cp-new2", "an even longer passphrase");
  await page.locator('.pw-form [type="submit"]').click();
  await expect(page.locator('[data-slot="current"]')).toContainText("当前口令不对");
  await shot(page, "10b-settings-change-password", ti);
  await page.fill("#cp-cur", "my own long passphrase");
  await page.locator('.pw-form [type="submit"]').click();
  await expect(page.locator(".toast", { hasText: "口令已修改" })).toBeVisible();
});

test("首页（引擎未开）：悬浮条不挡可点元素，选角色/场景写回设置", async ({ page }, ti) => {
  page.allowHttp(404, /^\/api\/avatars\/tide\/manifest\.json$/);
  await login(page);
  await expect(page.locator(".scenario")).toHaveCount(9);
  await expect(page.locator(".engine-card:visible").first()).toBeVisible();
  await page.waitForTimeout(900); // hero avatar is deferred
  await shot(page, "02-home-engine-off", ti);
  if (phone(ti)) {
    // While the inline engine card (same action) is on screen the dock is tucked away.
    await expect(page.locator('[data-slot="cta"]')).toHaveClass(/tucked/);
    await page.evaluate(() => scrollTo(0, document.body.scrollHeight));
    await page.waitForTimeout(400);
    await expect(page.locator('[data-slot="cta"]')).not.toHaveClass(/tucked/);
    // Nothing tappable may sit under the dock or the tab bar once scrolled to the end.
    const covered = await page.evaluate(() => {
      const dock = document.querySelector('[data-slot="cta"] .cta-inner').getBoundingClientRect();
      const bar = document.querySelector(".tabbar").getBoundingClientRect();
      const top = Math.min(dock.top, bar.top);
      const main = document.querySelector(".page.home");
      const last = [...main.querySelectorAll("a, button, .card")].filter((n) => !n.closest(".cta-dock") && n.offsetParent).map((n) => n.getBoundingClientRect().bottom);
      return Math.max(...last) - top;
    });
    expect(covered).toBeLessThanOrEqual(0);
    await shot(page, "02b-home-scrolled-end", ti);
  }
  // Both sizes, at rest at the top and at the end: no tappable element is partly under the bar.
  for (const y of [0, 1e6]) {
    await page.evaluate((yy) => scrollTo(0, yy), y);
    await page.waitForTimeout(400);
    const hits = await page.evaluate(() => {
      const dock = document.querySelector('[data-slot="cta"]');
      if (!dock || getComputedStyle(dock).visibility === "hidden") return [];
      const d = dock.getBoundingClientRect();
      return [...document.querySelectorAll(".page.home a, .page.home button, .page.home .scenario")]
        .filter((n) => !n.closest('[data-slot="cta"]') && n.offsetParent)
        .map((n) => [n, n.getBoundingClientRect()])
        .filter(([, r]) => r.bottom > d.top + 1 && r.top < d.top - 1 && r.right > d.left && r.left < d.right) // straddles the bar's top edge
        .map(([n]) => n.textContent.trim().slice(0, 20));
    });
    if (y > 0) expect(hits, "tappables cut by the start bar at the end of the page").toEqual([]);
    if (y === 0 && !phone(ti)) await shot(page, "02-home-engine-off-top", ti);
  }
  // character → theme + PUT /api/settings (with CSRF header)
  const put = page.waitForRequest((r) => r.url().endsWith("/api/settings") && r.method() === "PUT");
  await page.locator('.char-pick[data-char="sage"]').click();
  const req = await put;
  expect(req.headers()["x-requested-with"]).toBe("oral-hub");
  expect(JSON.parse(req.postData())).toEqual({ character: "sage" });
  await expect(page.locator("html")).toHaveAttribute("data-char", "sage");
  await page.locator('[data-scenario="ielts"]').click();
  await expect(page.locator('[data-scenario="ielts"]')).toHaveAttribute("aria-checked", "true");
  await page.locator('[data-mode="duplex"]').click();
  await expect(page.locator('[data-mode="duplex"]')).toHaveAttribute("aria-pressed", "true");
  const st = await devState();
  expect(st.settings).toMatchObject({ character: "sage", scenario: "ielts", mode: "duplex" });
  await page.locator('.char-pick[data-char="tide"]').click();
  await expect(page.locator("#hero-stage .stage-card")).toBeVisible(); // no pack → designed fallback
  await shot(page, "02c-home-tide-fallback", ti);
});

test("启动引擎：排队 → 申卡 → 装依赖 → 权重 → 预热 → 就绪", async ({ page }, ti) => {
  await login(page);
  const start = page.waitForRequest((r) => r.url().endsWith("/api/engine/start"));
  await page.locator('[data-action="engine-start"]:visible').first().click();
  await start;
  await expect(page.locator(".engine-chip")).toHaveAttribute("data-engine", /starting|warming/);
  // pin a mid-way stage for a deterministic picture of the stepper
  await pinEngine({ state: "starting", stage: "weights", progress: 0.6 });
  await page.locator(".engine-chip").click();
  await expect(page.locator('.sheet .step[aria-current="step"]')).toContainText("加载模型权重");
  await shot(page, "03-engine-starting", ti);
  await page.keyboard.press("Escape");
  await pinEngine({ state: "warming", progress: 0.4, pinned: false });
  // the fake runs the warmup stage to the end → ready + notice, CTA becomes “开始通话”
  await expect(page.locator(".engine-chip")).toHaveAttribute("data-engine", "ready", { timeout: 15000 });
  await expect(page.locator(".toast", { hasText: "对话引擎已就绪" })).toBeVisible();
  await expect(page.locator('[data-slot="cta"] a[data-start]')).toBeVisible();
  await shot(page, "03b-engine-ready", ti);
});

test("启动请求的应答比进度推送晚到：不能把进度退回“排队”", async ({ page }) => {
  await login(page);
  await page.route("**/api/engine/start", async (route) => {
    const response = await route.fetch(); // the hub has started; hold its answer back
    await pinEngine({ state: "starting", stage: "weights", progress: 0.6 });
    await page.waitForFunction(() => window.__oc.store.engine.stage === "weights");
    await route.fulfill({ response });
  });
  const answered = page.waitForResponse((r) => r.url().endsWith("/api/engine/start"));
  await page.locator('[data-action="engine-start"]:visible').first().click();
  await (await answered).finished();
  await page.waitForTimeout(300); // give the late answer time to do harm
  await page.locator(".engine-chip").click();
  await expect(page.locator('.sheet .step[aria-current="step"]')).toContainText("加载模型权重");
});

test("引擎各种异常状态：GPU 被占 / 失败 / 重连 / 关机中", async ({ page }, ti) => {
  await login(page);
  for (const st of ["busy", "error", "reconnecting", "stopping"]) {
    await pinEngine({ state: st });
    await expect(page.locator(".engine-chip")).toHaveAttribute("data-engine", st);
    if (st === "busy") await expect(page.locator(".engine-card:visible").first()).toContainText("other-job");
    if (phone(ti)) { await page.locator(".engine-chip").click(); await shot(page, `03c-engine-${st}`, ti); await page.keyboard.press("Escape"); }
  }
});

test("通话：冷启动卡、WebRTC 失败走文字通道、四种状态、提醒、帮我说、挂断看复盘", async ({ page }, ti) => {
  test.setTimeout(120_000); // the longest flow: cold start → call → review
  page.allowHttp(503, /\/webrtc\/offer$/);
  // cold start: engine warming → stepper over the avatar
  await pinEngine({ state: "warming", progress: 0.62 });
  await login(page, "#/call");
  await expect(page.locator(".cold")).toBeVisible();
  await shot(page, "04-call-cold-start", ti);
  // ready → the call connects; the fake engine has no WebRTC → designed fallback
  const conn = page.waitForResponse((r) => r.url().endsWith("/api/engine/connection"));
  await pinEngine({ state: "ready" });
  const c = await (await conn).json();
  expect(c.client_token).toBeTruthy();
  const offer = await page.waitForRequest((r) => /\/webrtc\/offer$/.test(r.url()));
  expect(offer.headers().authorization).toBe(`Bearer ${c.client_token}`);
  expect(offer.url()).not.toContain(c.client_token); // the token never goes into a URL
  await expect(page.locator(".call-error")).toBeVisible();
  await shot(page, "04b-call-rtc-failed", ti);
  await page.locator('[data-action="mic-text"]').click();
  await expect(page.locator('[data-slot="text-dock"]')).toBeVisible();
  // opener (SSE: reply_start → assistant_sentence → reply_end)
  await expect(page.locator(".msg.ai").first()).toContainText("lovely to hear from you", { timeout: 10000 });
  await expect(page.locator(".call")).toHaveAttribute("data-state", "listening", { timeout: 10000 });
  await shot(page, "04c-call-listening", ti);
  await page.fill('[data-slot="text-dock"] input', "It was busy. I have a meeting with my boss this morning and he very like my idea.");
  await page.keyboard.press("Enter");
  await expect(page.locator(".call")).toHaveAttribute("data-state", "thinking");
  await shot(page, "04d-call-thinking", ti);
  await expect(page.locator(".call")).toHaveAttribute("data-state", "speaking");
  await expect(page.locator(".msg.user .logged")).toBeVisible(); // silent_note: “✦ 2”, no correction in-call
  await shot(page, "04e-call-speaking", ti);
  await emit([{ type: "state", state: "interrupted" }]);
  await expect(page.locator(".call")).toHaveAttribute("data-state", "interrupted");
  await shot(page, "04f-call-interrupted", ti);
  // translate a sentence of hers (tap bubble → toolbar)
  await page.locator(".msg.ai .bubble").first().click({ position: { x: 6, y: 20 } }); // the padding: words open the dictionary
  await page.locator('.msg.ai.open [data-action="translate"]').click();
  await expect(page.locator(".msg.ai .zh").first()).toBeVisible();
  // idle warning (13 min) → “继续练习（重置空闲计时）” calls the engine keepalive
  await emit([{ type: "idle_warning", idle_s: 780, shutdown_in_s: 120 }]);
  await expect(page.locator(".idle-banner")).toBeVisible();
  await shot(page, "04g-call-idle-warning", ti);
  const ka = page.waitForRequest((r) => r.url().endsWith("/avatar/api/engine/keepalive"));
  await page.locator('[data-action="keepalive"]').click();
  await ka;
  await expect(page.locator(".idle-banner")).toHaveCount(0);
  // 1 h 58 min: “即将结束并复盘”, no extend button
  await emit([{ type: "max_duration_warning", shutdown_in_s: 120, extendable: false }]);
  await expect(page.locator(".idle-banner.max")).toContainText("即将结束并复盘");
  await expect(page.locator('.idle-banner.max [data-action="keepalive"]')).toHaveCount(0);
  await shot(page, "04h-call-max-duration", ti);
  // help me say (Coach)
  await page.locator('[data-action="help"]').click();
  await page.locator('[data-help="last"]').click();
  await expect(page.locator(".say-opt")).toHaveCount(2);
  await shot(page, "04i-call-help-me-say", ti);
  await page.keyboard.press("Escape");
  // hang up → review
  await page.locator('[data-action="hangup"]').click();
  await expect(page.locator('[data-end="shutdown"]')).toContainText("结束并关闭引擎");
  await shot(page, "04j-call-hangup", ti);
  await page.locator('[data-end="review"]').click();
  await expect(page.locator(".gen")).toBeVisible();
  await expect(page.locator(".rv-hero")).toBeVisible({ timeout: 15000 });
  await expect(page).toHaveURL(/#\/review\/[0-9A-Z]{26}$/);
  // engine kept by default
  expect((await devState()).engine.state).toBe("ready");
});

test("通话：Duplex 下帮我说置灰，实时性指示", async ({ page }, ti) => {
  page.allowHttp(503, /\/webrtc\/offer$/);
  await pinEngine({ state: "ready" });
  await login(page, "#/call?mode=duplex");
  await page.locator('[data-action="mic-text"]').click().catch(() => {});
  await expect(page.locator('[data-action="help"]')).toHaveAttribute("aria-disabled", "true");
  await emit([{ type: "duplex_perf", rtf: 0.82, latency_ms: 240, mean_ms: 66, budget_ms: 80 }, { type: "duplex_text", role: "ai", text: "So what are you up to this weekend?" }]);
  await expect(page.locator(".rt-meter")).toHaveAttribute("data-rt", "ok");
  await page.locator('[data-action="help"]').click({ force: true }); // greyed out, but a tap explains why
  await expect(page.locator(".toast", { hasText: "Duplex" })).toBeVisible();
  await shot(page, "04k-call-duplex", ti);
});

test("复盘：分数标估计、音素明细、跟读三步（当前步骤高亮）、80 分以上自动记“记得”", async ({ page }, ti) => {
  await pinEngine({ state: "ready" });
  await login(page, "#/history");
  await page.locator(".list-row").first().click();
  await expect(page.locator(".rv-hero")).toBeVisible();
  await expect(page.locator(".rv-hero")).toContainText("估计");
  // subtitle facts never break inside one fact (“B1” alone on a line)
  const lines = await page.locator(".rv-sub > span").evaluateAll((els) => els.map((e) => e.getClientRects().length));
  expect(Math.max(...lines)).toBe(1);
  await shot(page, "05-review", ti, { fullPage: !phone(ti) });
  await page.locator(".pw.has").nth(7).click();
  await expect(page.locator(".popover")).toBeVisible();
  await shot(page, "05b-review-phoneme", ti);
  await page.mouse.click(5, 5);
  await page.locator("[data-shadow]").first().click();
  await expect(page.locator('.sh-steps li[aria-current="step"]')).toHaveText(/听/);
  await expect(page.locator(".sh-steps li.current")).toHaveCount(1);
  await shot(page, "05c-shadow-listen", ti);
  await page.locator('[data-sh="record"]').first().click();
  await expect(page.locator('.sh-steps li[aria-current="step"]')).toHaveText(/跟读/);
  await shot(page, "05d-shadow-record", ti);
  await page.waitForTimeout(1200);
  const save = page.waitForResponse((r) => /\/api\/sessions\/[^/]+\/shadow$/.test(r.url()));
  await page.locator('[data-sh="stop"]').click();
  const saved = await (await save).json();
  expect(saved.srs.applied).toBe(true); // validated && 86 ≥ 80 → hub recorded “good”
  await expect(page.locator('.sh-steps li[aria-current="step"]')).toHaveText(/结果/);
  await expect(page.locator(".sh-score")).toContainText("86");
  await expect(page.locator("[data-rate]")).toHaveCount(0); // no self-rating needed
  await shot(page, "05e-shadow-result", ti);
});

test("复盘：发音分不可用时隐藏发音分；引擎没开时跟读结果退回自评", async ({ page }, ti) => {
  await reset({ engine: "off", pron: false });
  await login(page, "#/history");
  await page.locator(".list-row").first().click();
  await expect(page.locator(".rv-hero")).toBeVisible();
  await expect(page.locator(".subscore")).toHaveCount(2); // grammar + vocab only
  await expect(page.locator(".pron-note")).toBeVisible();
  await expect(page.locator(".pw.has")).toHaveCount(0);
  await page.locator("[data-shadow]").first().click();
  await page.locator('[data-sh="record"]').first().click();
  await page.waitForTimeout(900);
  await page.locator('[data-sh="stop"]').click();
  await expect(page.locator(".shadow-sheet .notice.warn")).toContainText("发音打分需要对话引擎");
  await expect(page.locator("[data-rate]")).toHaveCount(4);
  await shot(page, "05f-shadow-engine-off", ti);
  const up = page.waitForRequest((r) => r.url().endsWith("/api/srs/reviews"));
  await page.locator('[data-rate="good"]').click();
  const body = JSON.parse((await up).postData());
  expect(body.reviews[0]).toMatchObject({ rating: "good", source: "shadow" });
  expect(body.reviews[0].review_id).toMatch(/^[0-9A-HJKMNP-TV-Z]{26}$/);
});

test("复习：卡片翻面自评，离线时只读缓存 + 本机排队，联网后补传", async ({ page, context }, ti) => {
  await login(page, "#/practice");
  await expect(page.locator(".due-hero")).toBeVisible();
  await shot(page, "06-practice", ti);
  await page.goto("/?shot=1#/practice/run");
  await expect(page.locator(".flip .front")).toContainText("用英语怎么说");
  await shot(page, "06b-practice-card-front", ti);
  await page.locator("[data-flip]").click();
  await expect(page.locator(".flip")).toHaveClass(/flipped/);
  await shot(page, "06c-practice-card-back", ti);
  const up = page.waitForRequest((r) => r.url().endsWith("/api/srs/reviews"));
  await page.locator('[data-rate="good"]').click();
  await up;
  const queued = () => page.evaluate(() => new Promise((r) => { const q = indexedDB.open("oral-coach"); q.onsuccess = () => { const t = q.result.transaction("reviews").objectStore("reviews").count(); t.onsuccess = () => r(t.result); }; }));
  await expect.poll(queued).toBe(0); // acknowledged by the hub → dropped from the local queue
  // offline: the API read cache needs the service worker → reload without ?shot so it registers
  await page.goto("/#/practice");
  await page.evaluate(async () => { await navigator.serviceWorker.ready; });
  await page.reload();
  await page.waitForFunction(() => !!navigator.serviceWorker.controller);
  await page.goto("/#/practice/run");
  await expect(page.locator(".flip .front")).toBeVisible();
  await context.setOffline(true);
  await page.goto("/#/home").catch(() => {});
  await page.goto("/#/practice/run");
  await expect(page.locator(".global-banner")).toContainText("离线中");
  await expect(page.locator(".run .notice", { hasText: "离线复习中" })).toBeVisible();
  await page.locator("[data-flip]").click();
  await page.locator('[data-rate="hard"]').click();
  await expect.poll(queued).toBe(1);
  await shot(page, "06d-practice-offline", ti);
  const before = (await devState()).reviews.length;
  await context.setOffline(false);
  await expect.poll(async () => (await devState()).reviews.length, { timeout: 10000 }).toBe(before + 1);
});

test("PWA：外壳离线可开，形象素材缓存并带版本号", async ({ page, context }, ti) => {
  await page.goto("/#/login");
  await page.fill("#pw", "oral");
  await page.click('form button[type="submit"]');
  await expect(page.locator(".page.home")).toBeVisible();
  await page.evaluate(async () => { await navigator.serviceWorker.ready; });
  await page.reload();
  await page.waitForFunction(() => !!navigator.serviceWorker.controller);
  await page.waitForTimeout(1500); // hero avatar loads → avatar cache
  const caches = await page.evaluate(async () => {
    const keys = await caches.keys();
    const out = {};
    for (const k of keys) out[k] = (await (await caches.open(k)).keys()).map((r) => new URL(r.url).pathname);
    return out;
  });
  const shell = Object.keys(caches).find((k) => k.startsWith("oc-shell-"));
  expect(shell).toMatch(/^oc-shell-[0-9a-f]{12}$/);
  expect(caches[shell]).toContain("/js/main.js");
  expect((caches["oc-private-avatars"] || []).some((p) => /^\/api\/avatars\/maple\/[0-9a-f]{12}\/base\.(webp|png)$/.test(p))).toBe(true);
  expect(Object.values(caches).flat().some((p) => p.startsWith("/api/engine/") || p.startsWith("/api/auth/") || p === "/api/me")).toBe(false);
  await context.setOffline(true);
  await page.reload();
  await expect(page.locator(".page.home")).toBeVisible();
  await expect(page.locator(".global-banner")).toBeVisible();
  await shot(page, "07-offline-home", ti);
  await context.setOffline(false);
  // logout clears the private caches
  await page.reload();
  await page.locator('[data-action="settings"]:visible').first().click();
  await page.locator("[data-logout]").click();
  await expect(page.locator(".login-card")).toBeVisible();
  const left = await page.evaluate(async () => (await caches.keys()).filter((k) => k.startsWith("oc-private-")));
  expect(left).toEqual([]);
});

test("进度、记录、设置", async ({ page }, ti) => {
  await login(page, "#/progress");
  await expect(page.locator("#ch-daily svg")).toBeVisible();
  await expect(page.locator("#ch-cal svg")).toBeVisible();
  // every month label of the streak calendar fits inside the SVG
  const overflow = await page.locator("#ch-cal svg").evaluate((svg) => {
    const w = svg.getBoundingClientRect().right;
    return Math.max(...[...svg.querySelectorAll("text")].map((t) => t.getBoundingClientRect().right)) - w;
  });
  expect(overflow).toBeLessThanOrEqual(0.5);
  await shot(page, "08-progress", ti, { fullPage: true });
  await page.goto("/?shot=1#/history");
  await expect(page.locator(".list-row").first()).toBeVisible();
  await shot(page, "09-history", ti);
  await page.goto("/?shot=1#/settings");
  await expect(page.locator(".drawer")).toBeVisible();
  await expect(page.locator(".drawer")).not.toContainText("空闲关机分钟");
  await shot(page, "10-settings", ti);
  const del = page.waitForRequest((r) => r.url().includes("/api/recordings") && r.method() === "DELETE");
  await page.locator("[data-del-rec]").click();
  await page.locator("[data-go]").click();
  await del;
});

test("深色模式与空状态", async ({ page }, ti) => {
  await reset({ engine: "ready", empty: true });
  await page.emulateMedia({ colorScheme: "dark" });
  await login(page);
  await expect(page.locator(".page.home")).toBeVisible();
  await page.waitForTimeout(900);
  await shot(page, "11-home-dark-new-user", ti);
  await page.goto("/?shot=1#/practice");
  await expect(page.locator(".empty")).toBeVisible();
  await shot(page, "11b-practice-empty-dark", ti);
});

test("手机重新打开页面时也能看到 Colab 失联原因并重新启动", async ({ page }) => {
  const message = "与 Colab 的连接已中断，云端会话可能已被回收。请稍后重新启动引擎";
  await pinEngine({ state: "off", code: "vm_lost", message });
  await login(page);
  await expect(page.locator('.engine-card[data-engine="off"] .ec-sub').first()).toHaveText(message);
  await page.reload();
  await expect(page.locator('.engine-card[data-engine="off"] .ec-sub').first()).toHaveText(message);
  await expect(page.locator('.engine-card [data-action="engine-start"]').first()).toBeEnabled();
});
