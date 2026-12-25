#!/usr/bin/env node
// Copy exactly what ships to the browser into webapp/dist/ (gitignored) — the directory to give
// oral-hub as ORAL_HUB_WEBAPP_DIR. No transform: the files are byte-identical to webapp/, so
// what the tests ran is what is deployed. dev/, tests/, tools/, screenshots/ (which show the
// licensed artwork), node_modules/ never land in dist/ — the shell is public, unlike the art.
//
// Next to every text file it writes precompressed copies (<file>.br, brotli q11; <file>.gz, gzip -9)
// that oral-hub sends as-is by Accept-Encoding (it never compresses on the fly), and release.json
// ({release, files: {path: {sha256, bytes, br, gz}}}) — the hub's ETags come from these hashes.
// Output is deterministic: same sources → byte-identical dist/.
//   node webapp/tools/dist.mjs        (runs the release stamp check first)
import { cpSync, rmSync, mkdirSync, readFileSync, readdirSync, statSync, writeFileSync } from "node:fs";
import { createHash } from "node:crypto";
import { brotliCompressSync, gzipSync, constants as zc } from "node:zlib";
import { join, dirname, resolve, posix, extname } from "node:path";
import { fileURLToPath } from "node:url";
import { execFileSync } from "node:child_process";

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const OUT = join(ROOT, "dist");
execFileSync(process.execPath, [join(ROOT, "tools/release.mjs"), "--check"], { stdio: "inherit" });

// The service worker's precache list is the single source of truth for the shell.
const sw = readFileSync(join(ROOT, "sw.js"), "utf8");
const shell = JSON.parse(sw.match(/const SHELL = (\[[\s\S]*?\]);/)[1]).filter((f) => f !== "./");
const extra = ["sw.js", "icons/app-512.png", "fonts/dm-sans-OFL.txt", "fonts/fraunces-OFL.txt"];
rmSync(OUT, { recursive: true, force: true });
mkdirSync(OUT, { recursive: true });
let n = 0, bytes = 0;
for (const f of [...shell, ...extra]) {
  mkdirSync(dirname(join(OUT, f)), { recursive: true });
  cpSync(join(ROOT, f), join(OUT, f));
  n++; bytes += statSync(join(ROOT, f)).size;
}
cpSync(join(ROOT, "vendor"), join(OUT, "vendor"), { recursive: true }); // lazy (Live2D only)
const vend = readdirSync(join(OUT, "vendor"), { recursive: true }).length;

// ---- precompressed sidecars + release.json
const COMPRESS = new Set([".html", ".js", ".mjs", ".css", ".svg", ".json", ".webmanifest", ".txt", ".map"]);
const walk = (dir) => readdirSync(join(OUT, dir)).flatMap((name) => {
  const p = dir ? posix.join(dir, name) : name;
  return statSync(join(OUT, p)).isDirectory() ? walk(p) : [p];
});
const release = sw.match(/const RELEASE = "([0-9a-f]+)";/)[1];
const files = {};
let raw = 0, br = 0;
for (const f of walk("").sort()) {
  const data = readFileSync(join(OUT, f));
  const entry = { sha256: createHash("sha256").update(data).digest("hex"), bytes: data.length, br: null, gz: null };
  if (COMPRESS.has(extname(f).toLowerCase()) && data.length >= 256) {
    const b = brotliCompressSync(data, { params: { [zc.BROTLI_PARAM_QUALITY]: 11, [zc.BROTLI_PARAM_SIZE_HINT]: data.length } });
    const g = gzipSync(data, { level: 9 }); // no file name / mtime in the header → deterministic
    // only keep a sidecar that actually saves bytes
    if (b.length < data.length * 0.95) { writeFileSync(join(OUT, f + ".br"), b); entry.br = b.length; }
    if (g.length < data.length * 0.95) { writeFileSync(join(OUT, f + ".gz"), g); entry.gz = g.length; }
    raw += data.length; br += entry.br ?? data.length;
  }
  files[f] = entry;
}
writeFileSync(join(OUT, "release.json"), JSON.stringify({ release, files }, null, 1) + "\n");
console.log(`dist/: ${n} shell files (${(bytes / 1024).toFixed(0)} KB) + vendor/ (${vend} entries) → ${OUT}`);
console.log(`release ${release}: text ${(raw / 1024).toFixed(0)} KB → ${(br / 1024).toFixed(0)} KB brotli; .br/.gz + release.json written`);
