// First-screen performance on a phone with DevTools' “Fast 4G” network throttling (cold cache,
// no service worker yet): the home page must be usable within 3 s, and the avatar pack (MBs)
// must not be on the critical path — it is lazy-loaded after the page is interactive.
import { test, expect, reset, HUB } from "./fixtures.mjs";
import { writeFileSync } from "node:fs";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

// DevTools “Fast 4G” preset: 9 Mbit/s down, 1.5 Mbit/s up, 60 ms RTT × 2.75 latency factor.
const FAST_4G = { offline: false, latency: 60 * 2.75, downloadThroughput: (9e6 / 8) * 0.9, uploadThroughput: (1.5e6 / 8) * 0.9 };

test("首屏性能：Fast 4G 限速下首页 3 秒内可操作，形象素材懒加载", async ({ page, context }, ti) => {
  test.skip(ti.project.name !== "phone", "phone only");
  await reset({ engine: "off" });
  // Signed in out of band (cookie): we time a returning user opening the app on a cold cache.
  const r = await fetch(`${HUB}/api/auth/login`, { method: "POST", headers: { "Content-Type": "application/json", Origin: HUB, "X-Requested-With": "oral-hub" }, body: JSON.stringify({ password: "oral", remember: true }) });
  const [name, ...rest] = r.headers.get("set-cookie").split(";")[0].split("=");
  await context.addCookies([{ name, value: rest.join("="), url: HUB }]);
  const cdp = await context.newCDPSession(page);
  await cdp.send("Network.enable");
  await cdp.send("Network.setCacheDisabled", { cacheDisabled: true });
  await cdp.send("Network.emulateNetworkConditions", FAST_4G);
  const reqs = [];
  page.on("request", (q) => reqs.push({ t: Date.now(), path: new URL(q.url()).pathname }));
  const t0 = Date.now();
  await page.goto("/?nosw#/home", { waitUntil: "commit" });
  // Usable = the primary action and the scenario list are on screen with live handlers, and a
  // tap is answered right away (measured inside the page: tap → aria-checked flips).
  await expect(page.locator('[data-action="engine-start"]:visible').first()).toBeVisible({ timeout: 6000 });
  await expect(page.locator('[data-scenario="ielts"]')).toBeVisible();
  const tap = await page.evaluate(() => new Promise((res) => {
    const t = performance.now();
    requestAnimationFrame(() => {
      const b = document.querySelector('[data-scenario="ielts"]');
      b.click();
      res({ ok: b.getAttribute("aria-checked") === "true", ms: Math.round(performance.now() - t) });
    });
  }));
  const tInteractive = Date.now() - t0;
  await page.waitForTimeout(3000);
  const firstAvatarFile = reqs.find((x) => /^\/api\/avatars\/[^/]+\/[^/]+\//.test(x.path));
  const out = {
    network: "DevTools Fast 4G (9 Mbit/s, 165 ms), cold cache, no service worker",
    home_interactive_ms: tInteractive, tap_response_ms: tap.ms,
    first_avatar_file_request_ms: firstAvatarFile ? firstAvatarFile.t - t0 : null,
    requests_before_interactive: reqs.filter((x) => x.t - t0 <= tInteractive).map((x) => x.path),
  };
  writeFileSync(join(dirname(fileURLToPath(import.meta.url)), "..", "screenshots", "_perf_fast4g.json"), JSON.stringify(out, null, 1));
  expect(tap.ok).toBe(true);
  expect(tInteractive).toBeLessThan(3000);
  expect(out.requests_before_interactive.some((p) => /^\/api\/avatars\/[^/]+\/[^/]+\//.test(p))).toBe(false); // avatar pack: lazy
});
