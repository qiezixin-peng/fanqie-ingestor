#!/usr/bin/env bash
set -euo pipefail

BASE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="$BASE_DIR/.env"
EXAMPLE_FILE="$BASE_DIR/.env.example"

if [ ! -f "$ENV_FILE" ]; then
  if [ ! -f "$EXAMPLE_FILE" ]; then
    echo "Missing $EXAMPLE_FILE; cannot initialize .env." >&2
    exit 1
  fi
  "$BASE_DIR/.venv/bin/python" - "$EXAMPLE_FILE" "$ENV_FILE" "$BASE_DIR" <<'PY'
import secrets
import sys
from pathlib import Path

example_path, env_path, base_dir = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
token = secrets.token_urlsafe(32)
replacements = {
    "FANQIE_INGEST_DB_PATH=": f"FANQIE_INGEST_DB_PATH={base_dir}/data/monday-prod/ingestor.sqlite3",
    "FANQIE_INGEST_TOKEN=": f"FANQIE_INGEST_TOKEN={token}",
    "FANQIE_INGEST_START_CMD=": f"FANQIE_INGEST_START_CMD={base_dir}/scripts/avd-start.sh",
    "FANQIE_INGEST_STOP_CMD=": f"FANQIE_INGEST_STOP_CMD={base_dir}/scripts/avd-stop.sh",
    "FANQIE_ANDROID_ADB_PATH=": f"FANQIE_ANDROID_ADB_PATH={base_dir}/runtime/android-sdk/platform-tools/adb",
}
lines = []
for raw in example_path.read_text(encoding="utf-8").splitlines():
    replaced = raw
    for prefix, value in replacements.items():
        if raw.startswith(prefix):
            replaced = value
            break
    lines.append(replaced)
env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY
  chmod 600 "$ENV_FILE"
  echo "Initialized $ENV_FILE with a new random token."
fi

set -a
# shellcheck source=/dev/null
source "$ENV_FILE"
set +a

export ADB_MDNS=0

TOKEN="${FANQIE_INGEST_TOKEN:-}"
if [ -z "$TOKEN" ] || [ "$TOKEN" = "replace-with-a-random-local-token" ]; then
  echo "FANQIE_INGEST_TOKEN must be configured in $ENV_FILE." >&2
  exit 1
fi

HOST="${FANQIE_INGEST_HOST:-127.0.0.1}"
PORT="${FANQIE_INGEST_PORT:-8775}"
CHECK_HOST="$HOST"
if [ "$CHECK_HOST" = "0.0.0.0" ]; then
  CHECK_HOST="127.0.0.1"
fi

mkdir -p "$BASE_DIR/runtime/serve" "$(dirname "${FANQIE_INGEST_DB_PATH:-$BASE_DIR/data/monday-prod/ingestor.sqlite3}")"
PID_FILE="$BASE_DIR/runtime/serve/server.pid"
LOG_FILE="$BASE_DIR/runtime/serve/server.log"

check_health() {
  curl -fsS --max-time 3 -H "X-Ingestor-Token: $TOKEN" "http://$CHECK_HOST:$PORT/v1/health" >/dev/null 2>&1
}

if [ -f "$PID_FILE" ]; then
  EXISTING_PID="$(tr -d ' \t\r\n' < "$PID_FILE" || true)"
  if [ -n "$EXISTING_PID" ] && kill -0 "$EXISTING_PID" 2>/dev/null && check_health; then
    echo "fanqie-ingestor serve already running (http://$HOST:$PORT, pid=$EXISTING_PID)"
    exit 0
  fi
  rm -f "$PID_FILE"
fi

cd "$BASE_DIR"
setsid "$BASE_DIR/.venv/bin/fanqie-ingestor" serve </dev/null >>"$LOG_FILE" 2>&1 &
SERVER_PID=$!
echo "$SERVER_PID" > "$PID_FILE"

for _ in $(seq 1 20); do
  if ! kill -0 "$SERVER_PID" 2>/dev/null; then
    break
  fi
  if check_health; then
    echo "fanqie-ingestor serve ready (http://$HOST:$PORT, pid=$SERVER_PID)"
    exit 0
  fi
  sleep 1
done

echo "Timed out waiting for fanqie-ingestor serve on http://$HOST:$PORT." >&2
tail -n 30 "$LOG_FILE" >&2 || true
rm -f "$PID_FILE"
exit 1
