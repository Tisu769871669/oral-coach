// Playwright smoke tests against the dev fake hub + fake engine (two origins, like production).
//   cd webapp && npm ci && npx playwright test        (screenshots → webapp/screenshots/)
// Chromium is the only browser installed on this machine; set PW_CHROMIUM to override its path.
import { defineConfig } from "@playwright/test";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const HUB = 18794, ENGINE = 18796;
const launch = {
  args: ["--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream", "--autoplay-policy=no-user-gesture-required"],
  ...(process.env.PW_CHROMIUM ? { executablePath: process.env.PW_CHROMIUM } : {}),
};

export default defineConfig({
  testDir: "tests",
  timeout: 60_000,
  expect: { timeout: 8_000 },
  fullyParallel: false,
  workers: 1, // one fake hub with mutable state
  reporter: [["list"]],
  use: { baseURL: `http://127.0.0.1:${HUB}/`, launchOptions: launch, permissions: ["microphone", "notifications"], locale: "zh-CN", timezoneId: "Asia/Shanghai" },
  projects: [
    { name: "phone", use: { viewport: { width: 390, height: 844 }, deviceScaleFactor: 2, isMobile: true, hasTouch: true,
      userAgent: "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Mobile Safari/537.36" } },
    { name: "desktop", use: { viewport: { width: 1440, height: 900 }, deviceScaleFactor: 1 } },
  ],
  webServer: {
    command: `node dev/fake_hub.mjs --hub-port ${HUB} --engine-port ${ENGINE} --fast`,
    url: `http://127.0.0.1:${HUB}/healthz`,
    env: { OC_AVATAR_PACK: join(dirname(fileURLToPath(import.meta.url)), "../tests/fixtures/sprite2d/testpack") },
    reuseExistingServer: false,
    stdout: "ignore",
  },
});
