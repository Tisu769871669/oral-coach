// The GPU-free demo (node demo/start.mjs), walked through like a visitor would: listen, play the
// learner's take, read the score, open a word, look at the review.
import { test as base, expect } from "@playwright/test";
import { spawn } from "node:child_process";
import { readFileSync, mkdirSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const REPO = join(HERE, "../..");
const SHOTS = process.env.DEMO_SHOTS || join(HERE, "../screenshots");
const { clips } = JSON.parse(readFileSync(join(REPO, "demo/data/clips.json"), "utf8"));
const NOTE = "演示用的是录好的结果，没有现场跑模型";
const SIZES = { "440x956": { width: 440, height: 956 }, "1280x800": { width: 1280, height: 800 }, "1440x900": { width: 1440, height: 900 } };

let server, url;
const test = base;
test.beforeAll(async () => {
  mkdirSync(SHOTS, { recursive: true });
  server = spawn(process.execPath, [join(REPO, "demo/start.mjs"), "--no-open", "--port", "18830"], { stdio: ["ignore", "pipe", "inherit"] });
  url = await new Promise((ok) => server.stdout.on("data", (d) => { const m = /http:\S+/.exec(d); if (m) ok(m[0]); }));
});
test.afterAll(() => server.kill("SIGTERM"));

for (const [name, viewport] of Object.entries(SIZES)) {
  test(`跟读演示走一遍 ${name}`, async ({ browser }, ti) => {
    test.skip(ti.project.name !== "desktop", "sizes are set here, once is enough");
    const ctx = await browser.newContext({ viewport, deviceScaleFactor: 1, hasTouch: viewport.width < 500, locale: "zh-CN" });
    const page = await ctx.newPage();
    const problems = [];
    page.on("pageerror", (e) => problems.push(e.message));
    page.on("console", (m) => m.type() === "error" && problems.push(m.text()));
    page.on("request", (r) => { const h = new URL(r.url()); if (h.protocol === "http:" && h.hostname !== "127.0.0.1") problems.push(r.url()); });
    const fits = async (what) => expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth), `${what} overflows sideways`).toBeLessThanOrEqual(0);
    const shot = async (n) => { await page.evaluate(() => document.fonts.ready); await page.waitForTimeout(400); await page.screenshot({ path: join(SHOTS, `demo-${n}--${name}.png`) }); };

    await page.goto(`${url}?nosw`);
    await expect(page).toHaveURL(/#\/demo$/); // no login
    await expect(page.locator(".demo-row")).toHaveCount(clips.length);
    await expect(page.locator(".demo-banner")).toContainText(NOTE);
    await fits("entry page");
    await shot("1-start");

    const at = clips.findIndex((c) => c.text.includes("have"));
    await page.locator(".demo-row").nth(at).click();
    await expect(page.locator(".sh-steps .current")).toHaveText(/听/);
    await shot("2-listen");
    await page.locator('.shadow-sheet [data-sh="record"]').click();
    await expect(page.locator(".sh-steps .current")).toHaveText(/跟读/);
    // the clip ends by itself, then the recorded result comes back through the normal API
    await expect(page.locator(".sh-score")).toContainText(String(clips[at].result.overall), { timeout: 20_000 });
    await expect(page.locator(".shadow-sheet .notice")).toContainText(String(clips[at].expert.accuracy * 10));
    await shot("3-result");
    await page.locator(".shadow-sheet .pw", { hasText: "have" }).click();
    // /v/ said as /d/: the machine and the experts heard the same thing
    await expect(page.locator(".popover .ph-table tbody tr").last()).toHaveText(/\/v\/\s*\/d\/\s*\/d\/\s*8\s*0/);
    await shot("4-phonemes");
    await page.keyboard.press("Escape"); // closes the card, then the sheet
    await expect(page.locator(".popover")).toHaveCount(0);
    await expect(page.locator(".shadow-sheet")).toBeVisible();
    await page.keyboard.press("Escape");

    await expect(page.locator(".cmp-row:not(.cmp-head)")).toHaveCount(clips.length);
    await expect(page.locator(".demo-banner")).toContainText(NOTE);
    await fits("review");
    await page.evaluate(() => scrollTo(0, 0));
    await shot("5-review");
    await page.locator(".sent .pw.has").first().click();
    await expect(page.locator(".popover .ph-table")).toBeVisible();

    await page.goto(`${url}?nosw#/home`); // the other pages say that their data is fake
    await expect(page.locator(".demo-banner")).toContainText("假的");
    await expect(page.locator(".page.home")).toBeVisible();
    await fits("home");
    await shot("6-home");
    expect(problems).toEqual([]);
    await ctx.close();
  });
}
