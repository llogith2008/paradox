#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT="${PARADOX_PORT:-8765}"
URL="http://127.0.0.1:${PORT}"
UI_URL="${URL}/?v=19"

open_ui() {
  if command -v google-chrome >/dev/null 2>&1; then
    google-chrome --app="${UI_URL}" --class=PARADOX >/dev/null 2>&1 &
  elif command -v firefox >/dev/null 2>&1; then
    firefox "${UI_URL}" >/dev/null 2>&1 &
  else
    xdg-open "${UI_URL}" >/dev/null 2>&1 &
  fi
}

# If PARADOX server (e.g. systemd user service) is already online, open UI directly.
if python3 -c "import urllib.request; urllib.request.urlopen('${URL}/api/health', timeout=1)" >/dev/null 2>&1; then
  open_ui
  exit 0
fi

cd "$PROJECT_DIR"
source .venv/bin/activate

echo "Starting PARADOX Neural Server on ${URL}..."
uvicorn paradox.server.app:app --host 127.0.0.1 --port "$PORT" &
SERVER_PID=$!

cleanup() {
  if kill -0 "$SERVER_PID" 2>/dev/null; then
    kill "$SERVER_PID"
  fi
}
trap cleanup EXIT INT TERM

for _ in $(seq 1 30); do
  if python3 -c "import urllib.request; urllib.request.urlopen('${URL}/api/health', timeout=1)" >/dev/null 2>&1; then
    break
  fi
  sleep 0.3
done

open_ui
wait "$SERVER_PID"
