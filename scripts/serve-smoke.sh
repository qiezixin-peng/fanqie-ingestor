#!/usr/bin/env bash
set -euo pipefail

BASE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="$BASE_DIR/.env"

CACHED_TITLE="底线"
CACHED_ARTIST="桃之幺幺"
LIVE_TITLE=""
LIVE_ARTIST=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --cached-title)
      CACHED_TITLE="${2:?Missing value for --cached-title}"
      shift 2
      ;;
    --cached-artist)
      CACHED_ARTIST="${2:?Missing value for --cached-artist}"
      shift 2
      ;;
    --live-miss)
      LIVE_TITLE="${2:?Missing title for --live-miss}"
      LIVE_ARTIST="${3:?Missing artist for --live-miss}"
      shift 3
      ;;
    *)
      echo "Unknown option: $1" >&2
      echo "Usage: $0 [--cached-title TITLE] [--cached-artist ARTIST] [--live-miss TITLE ARTIST]" >&2
      exit 2
      ;;
  esac
done

if [ ! -f "$ENV_FILE" ]; then
  echo "Missing $ENV_FILE; run ./scripts/serve-start.sh first." >&2
  exit 1
fi

set -a
# shellcheck source=/dev/null
source "$ENV_FILE"
set +a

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

"$BASE_DIR/.venv/bin/python" - "$CHECK_HOST" "$PORT" "$TOKEN" "$CACHED_TITLE" "$CACHED_ARTIST" "$LIVE_TITLE" "$LIVE_ARTIST" <<'PY'
import sys
import httpx

host, port, token, cached_title, cached_artist, live_title, live_artist = sys.argv[1:8]
base_url = f"http://{host}:{port}"
headers = {"X-Ingestor-Token": token}

with httpx.Client(base_url=base_url, timeout=180.0, trust_env=False) as client:
    unauth = client.get("/v1/health")
    assert unauth.status_code == 403, f"expected 403 without token, got {unauth.status_code}"

    health = client.get("/v1/health", headers=headers)
    assert health.status_code == 200, f"expected 200 health, got {health.status_code}: {health.text}"
    h_json = health.json()
    assert h_json["extract_mode"] == "share_link", h_json
    assert h_json["on_demand_configured"] is True, h_json
    print(f"OK unauth=403, health=200 extract_mode={h_json['extract_mode']} runtime_active={h_json['runtime_active']}")

    cached = client.post(
        "/v1/align",
        headers=headers,
        json={"title": cached_title, "artist": cached_artist, "use_cache": True},
    )
    assert cached.status_code == 200, f"cache align failed: {cached.status_code} {cached.text}"
    c_json = cached.json()
    assert c_json["status"] == "aligned", c_json
    after_cache = client.get("/v1/health", headers=headers).json()
    assert after_cache["runtime_active"] is False, f"expected runtime_active=False on cache hit: {after_cache}"
    print(f"OK cache_hit status={c_json['status']} book_id={c_json['book_id']} runtime_active={after_cache['runtime_active']}")

    if live_title and live_artist:
        live = client.post(
            "/v1/align",
            headers=headers,
            json={"title": live_title, "artist": live_artist, "use_cache": False},
        )
        assert live.status_code == 200, f"live align failed: {live.status_code} {live.text}"
        l_json = live.json()
        assert l_json["status"] == "aligned", l_json
        after_live = client.get("/v1/health", headers=headers).json()
        assert after_live["runtime_active"] is True, f"expected runtime_active=True after live locate: {after_live}"
        print(f"OK live_miss status={l_json['status']} book_id={l_json['book_id']} runtime_active={after_live['runtime_active']}")

        stopped = client.post("/v1/runtime/stop", headers=headers)
        assert stopped.status_code == 200, f"runtime stop failed: {stopped.status_code} {stopped.text}"
        s_json = stopped.json()
        assert s_json["runtime_active"] is False, s_json
        print(f"OK runtime_stop runtime_active={s_json['runtime_active']}")
PY
