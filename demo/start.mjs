#!/usr/bin/env node
// Read-aloud scoring demo. Needs Node 18+ and nothing else: no install, no GPU, no model.
//   node demo/start.mjs [--port 8790] [--no-open]
// Runs the real web app against a small local server that plays back recorded results.

import { spawn } from "node:child_process";
import { createServer } from "node:net";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const REPO = join(dirname(fileURLToPath(import.meta.url)), "..");
const arg = (k, d) => { const i = process.argv.indexOf(k); return i > 0 ? Number(process.argv[i + 1]) : d; };
const free = (port) => new Promise((ok) => {
  const s = createServer().once("error", () => ok(false)).once("listening", () => s.close(() => ok(true)));
  s.listen(port, "127.0.0.1");
});

if (Number(process.versions.node.split(".")[0]) < 18) { console.error("需要 Node 18 或更新版本 / Node 18+ required"); process.exit(1); }
let port = arg("--port", 8790);
for (let i = 0; !(await free(port) && await free(port + 1)); i++, port += 10) {
  if (i > 20) { console.error("找不到空闲端口，请用 --port 指定 / no free port, pass --port"); process.exit(1); }
}
const child = spawn(process.execPath, [join(REPO, "webapp/dev/fake_hub.mjs"), "--demo", "--hub-port", port, "--engine-port", port + 1],
  { stdio: ["ignore", "ignore", "inherit"], env: { ...process.env, OC_ENGINE_STATE: "ready" } });
child.on("exit", (code) => process.exit(code ?? 0));
for (const s of ["SIGINT", "SIGTERM"]) process.on(s, () => child.kill("SIGTERM"));

const url = `http://127.0.0.1:${port}/`;
for (let i = 0; i < 100; i++) {
  if (await fetch(`${url}healthz`).then((r) => r.ok, () => false)) break;
  await new Promise((r) => setTimeout(r, 100));
}
console.log(`跟读打分演示 / read-aloud demo:  ${url}\n按 Ctrl+C 结束 / Ctrl+C to stop`);
if (!process.argv.includes("--no-open")) {
  const [cmd, ...a] = { darwin: ["open"], win32: ["cmd", "/c", "start", ""] }[process.platform] || ["xdg-open"];
  spawn(cmd, [...a, url], { stdio: "ignore", detached: true }).on("error", () => {}).unref();
}
