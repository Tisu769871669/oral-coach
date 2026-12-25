#!/usr/bin/env bash
# Browser integration test: the REAL oral-hub (temp DB, mock engine runner) serving the built PWA
# (webapp/dist) + the fake engine in --engine-only mode, driven by Playwright on phone and desktop.
# Fixed ports + PID files (no port scanning); everything started here is stopped on exit.
#
#   webapp/integration/run.sh                 # both sizes
#   webapp/integration/run.sh phone           # one size
#   OC_LIVE2D_DIR=… OC_CUBISM_CORE=… webapp/integration/run.sh   # optional: real Live2D pack
#
# Screenshots → webapp/screenshots/integration/, request audit → …/integration/_requests_audit.json
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WEBAPP="$(dirname "$HERE")"
REPO="$(dirname "$WEBAPP")"
PY="${OC_HUB_PYTHON:-$REPO/hub/.venv/bin/python}"
HUB_PORT="${OC_IT_HUB_PORT:-8801}"
ENGINE_PORT="${OC_IT_ENGINE_PORT:-8803}"
RUN_DIR="$HERE/.run"
mkdir -p "$RUN_DIR"
PROJECTS=("${@:-phone desktop}")
read -r -a PROJECTS <<< "${PROJECTS[*]}"

stop_pid() {  # stop the process named in a PID file (if it is still ours)
  local f="$1"
  [[ -f "$f" ]] || return 0
  local pid; pid="$(cat "$f")"
  if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
    kill "$pid" 2>/dev/null || true
    for _ in $(seq 1 50); do kill -0 "$pid" 2>/dev/null || break; sleep 0.1; done
    kill -9 "$pid" 2>/dev/null || true
  fi
  rm -f "$f"
}
cleanup() {
  stop_pid "$RUN_DIR/hub.pid"
  stop_pid "$RUN_DIR/engine.pid"
}
trap cleanup EXIT INT TERM

port_busy() { curl -s -o /dev/null --max-time 1 "http://127.0.0.1:$1/" ; }
wait_up() { for _ in $(seq 1 100); do curl -fsS -o /dev/null --max-time 1 "$1" && return 0; sleep 0.2; done; echo "not up: $1" >&2; return 1; }

cd "$WEBAPP"
node tools/release.mjs --check
npm run -s dist >/dev/null
[[ -d node_modules/@playwright/test ]] || npm ci --silent

status=0
for project in "${PROJECTS[@]}"; do
  cleanup
  if port_busy "$HUB_PORT" || port_busy "$ENGINE_PORT"; then echo "port $HUB_PORT or $ENGINE_PORT is in use" >&2; exit 1; fi
  ROOT="$(mktemp -d "${TMPDIR:-/tmp}/oc-it-$project-XXXXXX")"
  "$PY" "$HERE/hub_server.py" --root "$ROOT" --port "$HUB_PORT" --engine-port "$ENGINE_PORT" \
    --pid-file "$RUN_DIR/hub.pid" > "$ROOT/hub.log" 2>&1 &
  node "$WEBAPP/dev/fake_hub.mjs" --engine-only --hub-port "$HUB_PORT" --engine-port "$ENGINE_PORT" --fast \
    > "$ROOT/engine.log" 2>&1 &
  echo $! > "$RUN_DIR/engine.pid"
  wait_up "http://127.0.0.1:$HUB_PORT/healthz"
  wait_up "http://127.0.0.1:$ENGINE_PORT/engine/health"
  echo "== $project: hub :$HUB_PORT (data $ROOT/data), fake engine :$ENGINE_PORT"
  if ! OC_IT_ROOT="$ROOT" OC_IT_HUB="http://127.0.0.1:$HUB_PORT" OC_IT_ENGINE="http://127.0.0.1:$ENGINE_PORT" \
      npx playwright test -c integration/playwright.config.mjs --project="$project"; then
    status=1
    echo "-- hub log (tail) --"; tail -n 40 "$ROOT/hub.log"; echo "-- engine log (tail) --"; tail -n 40 "$ROOT/engine.log"
  fi
  cleanup
  # the temp dir only holds throwaway test data (DB, setup code file); remove it
  rm -rf "$ROOT"
done
exit $status
