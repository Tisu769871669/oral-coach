#!/usr/bin/env bash
# Start / stop the dev fake hub + fake engine (fixed ports, PID file — no port scanning).
#   webapp/dev/dev.sh start [--fast]   → http://127.0.0.1:8790/  (password: oral)
#   webapp/dev/dev.sh stop | status
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN="$HERE/.run"; PID="$RUN/fake_hub-8790.pid"; LOG="$RUN/fake_hub.log"
mkdir -p "$RUN"
alive() { [[ -f "$PID" ]] && kill -0 "$(cat "$PID")" 2>/dev/null; }
case "${1:-status}" in
  start)
    if alive; then echo "already running (pid $(cat "$PID"))"; exit 0; fi
    shift || true
    nohup node "$HERE/fake_hub.mjs" "$@" >"$LOG" 2>&1 &
    for _ in $(seq 1 50); do alive && grep -q "fake engine" "$LOG" 2>/dev/null && break; sleep 0.1; done
    cat "$LOG" ;;
  stop)
    if alive; then kill "$(cat "$PID")"; for _ in $(seq 1 30); do alive || break; sleep 0.1; done; echo stopped; else echo "not running"; fi
    rm -f "$PID" ;;
  status)
    if alive; then echo "running (pid $(cat "$PID"))"; else echo "not running"; fi ;;
  *) echo "usage: $0 start [--fast] | stop | status" >&2; exit 2 ;;
esac
