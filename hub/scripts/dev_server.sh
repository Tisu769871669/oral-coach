#!/usr/bin/env bash
# Local dev server for oral-hub on a fixed port with a PID file (this machine has no `ss -ltnp`).
#   hub/scripts/dev_server.sh start   # http://127.0.0.1:8796, data in hub/var/dev
#   hub/scripts/dev_server.sh stop
#   hub/scripts/dev_server.sh status
# The dev password is generated on first start and printed once (stored only as a hash).
# ORAL_HUB_DEV_SETUP=1 starts without a passphrase instead (first-run /setup flow; the one-time
# code is in hub/var/dev/data/setup_code.txt).
set -euo pipefail
HUB="$(cd "$(dirname "$0")/.." && pwd)"
PORT="${ORAL_HUB_DEV_PORT:-8796}"
VAR="$HUB/var/dev"
PID="$HUB/var/dev.pid"
LOG="$HUB/var/dev.log"
PY="$HUB/.venv/bin/python"
mkdir -p "$VAR"

running() { [[ -f "$PID" ]] && kill -0 "$(cat "$PID")" 2>/dev/null; }

case "${1:-}" in
  start)
    if running; then echo "already running (pid $(cat "$PID")) on http://127.0.0.1:$PORT"; exit 0; fi
    HASH_FILE="$VAR/password_hash"
    if [[ "${ORAL_HUB_DEV_SETUP:-0}" == 1 ]]; then HASH_FILE=/dev/null
    elif [[ ! -f "$VAR/password_hash" ]]; then
      pw="$("$PY" -c 'import secrets; print(secrets.token_urlsafe(12))')"
      "$PY" -c 'import sys; from argon2 import PasswordHasher; print(PasswordHasher().hash(sys.argv[1]))' "$pw" > "$VAR/password_hash"
      chmod 600 "$VAR/password_hash"
      echo "dev password (shown once): $pw"
    fi
    ORAL_HUB_DEV=1 ORAL_HUB_COOKIE_SECURE=0 ORAL_HUB_PORT="$PORT" \
    ORAL_HUB_PUBLIC_ORIGIN="http://127.0.0.1:$PORT" ORAL_HUB_DATA_DIR="$VAR/data" \
    ORAL_HUB_BACKUP_DIR="$VAR/backups" ORAL_HUB_PASSWORD_HASH_FILE="$HASH_FILE" \
    ORAL_HUB_ENGINE_AUTO="${ORAL_HUB_ENGINE_AUTO:-0}" ORAL_HUB_PID_FILE="$PID" \
    ORAL_HUB_WEBAPP_DIR="${ORAL_HUB_WEBAPP_DIR:-$HUB/../webapp/dist}" \
      nohup "$PY" -m oral_hub >> "$LOG" 2>&1 &
    for _ in $(seq 1 50); do
      if curl -fsS "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then
        echo "oral-hub dev on http://127.0.0.1:$PORT (pid $(cat "$PID"), log $LOG)"; exit 0
      fi
      sleep 0.2
    done
    echo "did not come up, see $LOG" >&2; exit 1 ;;
  stop)
    if running; then kill "$(cat "$PID")"; for _ in $(seq 1 50); do running || break; sleep 0.2; done; fi
    rm -f "$PID"; echo "stopped" ;;
  status)
    if running; then echo "running (pid $(cat "$PID")) on http://127.0.0.1:$PORT"; else echo "not running"; fi ;;
  *) echo "usage: $0 start|stop|status" >&2; exit 2 ;;
esac
