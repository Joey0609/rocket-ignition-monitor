#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "$SCRIPT_DIR/app/main.py" ]]; then
  APP_DIR="$SCRIPT_DIR"
elif [[ -f "$SCRIPT_DIR/rocket-ignition-monitor/app/main.py" ]]; then
  APP_DIR="$SCRIPT_DIR/rocket-ignition-monitor"
else
  echo "[ERROR] Could not locate app/main.py in $SCRIPT_DIR or $SCRIPT_DIR/rocket-ignition-monitor" >&2
  exit 1
fi
cd "$APP_DIR"

# Load .env if present
if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  source .env
  set +a
fi

HOST="${HOST:-0.0.0.0}"
PORT="${PORT:-2050}"
WORKERS="${WORKERS:-1}"
DATA_DIR="${DATA_DIR:-./data}"
LOG_FILE="${LOG_FILE:-${DATA_DIR}/server.log}"
PID_FILE="${PID_FILE:-${DATA_DIR}/uvicorn.pid}"

mkdir -p "$DATA_DIR"

if [[ -x .venv/bin/python ]]; then
  PYTHON_BIN=".venv/bin/python"
elif [[ -x venv/bin/python ]]; then
  PYTHON_BIN="venv/bin/python"
elif command -v python3 >/dev/null 2>&1; then
  PYTHON_BIN="$(command -v python3)"
else
  echo "[ERROR] Python not found (.venv/bin/python, venv/bin/python, or python3)." >&2
  exit 1
fi

# Collect existing PIDs (from PID file + running uvicorn app.main:app processes)
collect_pids() {
  local pids=()
  if [[ -f "$PID_FILE" ]]; then
    local file_pid
    file_pid="$(tr -d '[:space:]' < "$PID_FILE" || true)"
    if [[ "$file_pid" =~ ^[0-9]+$ ]] && kill -0 "$file_pid" 2>/dev/null; then
      pids+=("$file_pid")
    fi
  fi

  if command -v pgrep >/dev/null 2>&1; then
    while IFS= read -r p; do
      [[ -n "$p" && "$p" != "$$" ]] && pids+=("$p")
    done < <(pgrep -f "uvicorn.*app\.main:app" || true)
  fi

  if ((${#pids[@]} > 0)); then
    printf '%s\n' "${pids[@]}" | sort -u
  fi
}

OLD_PIDS="$(collect_pids)"
if [[ -n "$OLD_PIDS" ]]; then
  echo "[INFO] Found running process(es): $(echo "$OLD_PIDS" | tr '\n' ' ')"
  for pid in $OLD_PIDS; do
    echo "[INFO] Sending SIGTERM to PID $pid..."
    kill "$pid" 2>/dev/null || true
  done

  # Wait up to 10s for graceful shutdown
  for _ in $(seq 1 20); do
    STILL_ALIVE=""
    for pid in $OLD_PIDS; do
      if kill -0 "$pid" 2>/dev/null; then
        STILL_ALIVE="$STILL_ALIVE $pid"
      fi
    done
    if [[ -z "$STILL_ALIVE" ]]; then
      break
    fi
    sleep 0.5
  done

  # Force kill any remaining process
  for pid in $OLD_PIDS; do
    if kill -0 "$pid" 2>/dev/null; then
      echo "[WARN] PID $pid did not exit in time, sending SIGKILL..."
      kill -9 "$pid" 2>/dev/null || true
    fi
  done
else
  echo "[INFO] No existing uvicorn process found."
fi

rm -f "$PID_FILE"

echo "[INFO] Starting uvicorn in $APP_DIR on ${HOST}:${PORT}..."
nohup "$PYTHON_BIN" -m uvicorn app.main:app \
  --host "$HOST" \
  --port "$PORT" \
  --workers "$WORKERS" \
  >> "$LOG_FILE" 2>&1 &

NEW_PID=$!
echo "$NEW_PID" > "$PID_FILE"

check_health() {
  if command -v curl >/dev/null 2>&1; then
    curl -sf "http://127.0.0.1:${PORT}/api/health" >/dev/null 2>&1
  else
    "$PYTHON_BIN" -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:${PORT}/api/health', timeout=2)" >/dev/null 2>&1
  fi
}

for _ in $(seq 1 30); do
  if ! kill -0 "$NEW_PID" 2>/dev/null; then
    echo "[ERROR] Service exited unexpectedly. Recent logs:" >&2
    tail -n 30 "$LOG_FILE" >&2 || true
    rm -f "$PID_FILE"
    exit 1
  fi
  if check_health; then
    echo "[OK] Service is ready (PID: $NEW_PID, http://127.0.0.1:${PORT}/api/health)."
    echo "[OK] Log file: $APP_DIR/$LOG_FILE"
    exit 0
  fi
  sleep 1
done

echo "[WARN] Health check timed out after 30s, but process $NEW_PID is still running. Check $APP_DIR/$LOG_FILE."
exit 1
