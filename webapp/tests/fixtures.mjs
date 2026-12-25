// Shared fixtures: every page is audited.
//   * every request must be same-origin (hub) or go to the engine origin — nothing else, ever;
//   * no page errors and no console errors. Chrome logs “Failed to load resource” for every
//     HTTP error response; those are only tolerated for responses a test declares as expected
//     (e.g. 401 /api/me before login, 503 WebRTC offer on the fake engine).
import { test as base, expect } from "@playwright/test";
import { mkdirSync, writeFileSync, readFileSync, existsSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

export const HUB = "http://127.0.0.1:18794";
export const ENGINE = "http://127.0.0.1:18796";
const SHOTS = join(dirname(fileURLToPath(import.meta.url)), "..", "screenshots");
const AUDIT = join(SHOTS, "_requests_audit.json");
mkdirSync(SHOTS, { recursive: true });

// Always expected: the logged-out probe of GET /api/me answers 401 by contract (docs/hub-api.md §1).
const ALWAYS = [[401, /^\/api\/me$/]];

export const test = base.extend({
  page: async ({ page }, use, testInfo) => {
    const requests = [];
    const bad = [];
    const errors = [];
    const httpErrors = [];
    page.allowed = [...ALWAYS];
    page.allowHttp = (status, re) => page.allowed.push([status, re]);
    page.on("request", (r) => {
      const u = new URL(r.url());
      if (["data:", "blob:"].includes(u.protocol)) return;
      requests.push(`${r.method()} ${u.origin}${u.pathname}`);
      if (u.origin !== HUB && u.origin !== ENGINE) bad.push(r.url());
    });
    page.on("response", (r) => {
      if (r.status() < 400) return;
      const u = new URL(r.url());
      httpErrors.push({ status: r.status(), path: u.pathname, ok: page.allowed.some(([s, re]) => s === r.status() && re.test(u.pathname)) });
    });
    page.on("pageerror", (e) => errors.push(`pageerror: ${e.message}`));
    page.on("console", (m) => {
      if (m.type() !== "error") return;
      const t = m.text();
      const st = /status of (\d{3})/.exec(t);
      if (st && /Failed to load resource/.test(t)) {
        if (httpErrors.some((h) => h.status === Number(st[1]) && h.ok)) return;
      }
      errors.push(`console: ${t}`);
    });
    await use(page);
    // ---- audit
    const audit = existsSync(AUDIT) ? JSON.parse(readFileSync(AUDIT, "utf8")) : {};
    audit[`${testInfo.project.name} › ${testInfo.title}`] = { requests: [...new Set(requests)].sort(), non_allowed_origins: bad, http_errors: httpErrors, console_errors: errors };
    writeFileSync(AUDIT, JSON.stringify(audit, null, 1));
    expect(bad, "requests to other origins").toEqual([]);
    expect(httpErrors.filter((h) => !h.ok), "unexpected HTTP errors").toEqual([]);
    expect(errors, "console / page errors").toEqual([]);
  },
});
export { expect };

export async function dev(path, body = {}, origin = HUB) {
  const r = await fetch(origin + path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  return r.json();
}
export const reset = (o = {}) => dev("/__dev/reset", o);
export const pinEngine = (o) => dev("/__dev/engine", o);
export const emit = (events) => dev("/__dev/emit", { events }, ENGINE);
export const devState = () => fetch(`${HUB}/__dev/state`, { method: "POST" }).then((r) => r.json());

/** Log in through the real form (cookie session) and land on `hash`. */
export async function login(page, hash = "#/home", { query = "?shot=1" } = {}) {
  await page.goto(`/${query}#/login`);
  await page.fill("#pw", "oral");
  await page.click('form button[type="submit"]');
  await expect(page.locator(".page.home")).toBeVisible();
  // The “已登录” toast belongs to the login moment; keep it out of later screenshots.
  await page.evaluate(() => document.querySelectorAll(".toast").forEach((t) => t.remove()));
  if (hash !== "#/home") await page.goto(`/${query}${hash}`);
}

export async function shot(page, name, testInfo, { fullPage = false } = {}) {
  await page.evaluate(() => document.fonts && document.fonts.ready);
  await page.waitForTimeout(350);
  await page.screenshot({ path: join(SHOTS, `${name}--${testInfo.project.name}.png`), fullPage, animations: "disabled", caret: "hide" });
}
