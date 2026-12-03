#!/usr/bin/env bash
set -euo pipefail

BASE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="$BASE_DIR/.env"

CACHED_TITLE="底线"
CACHED_ARTIST="桃之幺幺"
LIVE_TITLE=""
LIVE_ARTIST=""
FULL_MODE=0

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
    --full)
      FULL_MODE=1
      shift 1
      ;;
    *)
      echo "Unknown option: $1" >&2
      echo "Usage: $0 [--cached-title TITLE] [--cached-artist ARTIST] [--live-miss TITLE ARTIST] [--full]" >&2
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

"$BASE_DIR/.venv/bin/python" - "$CHECK_HOST" "$PORT" "$TOKEN" "$CACHED_TITLE" "$CACHED_ARTIST" "$LIVE_TITLE" "$LIVE_ARTIST" "$FULL_MODE" <<'PY'
import sys
import httpx

host, port, token, cached_title, cached_artist, live_title, live_artist, full_mode = sys.argv[1:9]
base_url = f"http://{host}:{port}"
headers = {"X-Ingestor-Token": token}

with httpx.Client(base_url=base_url, timeout=180.0, trust_env=False) as client:
    unauth = client.get("/v1/health")
    assert unauth.status_code == 403, f"expected 403 without token, got {unauth.status_code}"

    health = client.get("/v1/health", headers=headers)
    assert health.status_code == 200, f"expected 200 health, got {health.status_code}: {health.text}"
    assert health.headers.get("cache-control") == "no-store", health.headers
    h_json = health.json()
    assert h_json["extract_mode"] == "share_link", h_json
    assert h_json["on_demand_configured"] is True, h_json
    assert h_json["runtime_state"] == "stopped", h_json
    print(f"OK unauth=403, health=200 extract_mode={h_json['extract_mode']} runtime_active={h_json['runtime_active']} runtime_state={h_json['runtime_state']}")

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

    if full_mode == "1":
        bad_auth = client.get("/v1/health", headers={"X-Ingestor-Token": "invalid-smoke-token"})
        assert bad_auth.status_code == 403, f"expected 403 on bad token, got {bad_auth.status_code}"
        assert bad_auth.headers.get("cache-control") == "no-store", bad_auth.headers

        for disabled_doc_path in ("/docs", "/redoc", "/openapi.json"):
            doc_res = client.get(disabled_doc_path)
            assert doc_res.status_code == 404, f"expected 404 on {disabled_doc_path}, got {doc_res.status_code}"
            assert doc_res.headers.get("cache-control") == "no-store", doc_res.headers

        for diag_key in (
            "busy",
            "circuit_open",
            "circuit_reason",
            "circuit_opened_at",
            "consecutive_errors",
            "last_error_code",
            "last_locate_at",
            "miss_cache_size",
        ):
            assert diag_key in h_json, f"missing health diagnostic {diag_key}: {h_json}"
        assert h_json["busy"] is False and h_json["circuit_open"] is False, h_json

        stats_res = client.get("/v1/stats", headers=headers)
        assert stats_res.status_code == 200, f"stats failed: {stats_res.status_code} {stats_res.text}"
        stats_data = stats_res.json().get("stats", {})
        assert isinstance(stats_data.get("aligned_mappings"), int), stats_res.json()

        track_res = client.get(f"/v1/tracks/{c_json['book_id']}", headers=headers)
        assert track_res.status_code == 200, f"track verify failed: {track_res.status_code} {track_res.text}"
        t_json = track_res.json()
        assert t_json["status"] == "ok" and t_json["book_id"] == c_json["book_id"], t_json
        assert len(t_json["response_sha256"]) == 64 and isinstance(t_json["from_cache"], bool), t_json
        after_track = client.get("/v1/health", headers=headers).json()
        assert after_track["runtime_active"] is False, after_track

        disabled_res = client.post(
            "/v1/align",
            headers=headers,
            json={
                "request_id": "smoke-android-disabled",
                "title": "绝对不存在测试曲目_android_disabled_xq9z7",
                "artist": "绝对不存在测试歌手_android_disabled_xq9z7",
                "allow_android": False,
            },
        )
        assert disabled_res.status_code == 200, f"disabled align failed: {disabled_res.status_code}"
        d_json = disabled_res.json()
        assert d_json["status"] == "not_found" and d_json["miss_reason"] == "android_disabled", d_json
        after_disabled = client.get("/v1/health", headers=headers).json()
        assert after_disabled["runtime_active"] is False, after_disabled

        compat = client.post(
            "/v1/resolve",
            headers={"X-Resolver-Token": token},
            json={
                "protocol_version": 1,
                "song": {"song_id": "smoke-compat", "title": cached_title, "artists": cached_artist},
            },
        )
        assert compat.status_code == 200, f"compat resolve failed: {compat.status_code} {compat.text}"
        cp_json = compat.json()
        assert cp_json["protocol_version"] == 1, cp_json
        assert cp_json["status"] == "aligned", cp_json
        assert cp_json["book_id"] == c_json["book_id"], cp_json
        after_compat = client.get("/v1/health", headers=headers).json()
        assert after_compat["runtime_active"] is False, after_compat
        print(
            f"OK full_preflight bad_auth=403 stats_aligned={stats_data['aligned_mappings']} "
            f"track_sha256={t_json['response_sha256'][:12]} android_disabled=ok "
            f"compat_book_id={cp_json['book_id']} runtime_active={after_compat['runtime_active']}"
        )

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
        assert after_live["runtime_state"] == "running", after_live
        print(f"OK live_miss status={l_json['status']} book_id={l_json['book_id']} runtime_active={after_live['runtime_active']} runtime_state={after_live['runtime_state']}")

        if full_mode == "1":
            batch = client.post(
                "/v1/align/batch",
                headers=headers,
                json={
                    "use_cache": True,
                    "items": [
                        {"request_id": "smoke-cached", "title": cached_title, "artist": cached_artist},
                        {"request_id": "smoke-known", "known_book_id": c_json["book_id"]},
                        {
                            "request_id": "smoke-miss",
                            "title": "绝对不存在测试曲目xq9z7",
                            "artist": "绝对不存在测试歌手xq9z7",
                        },
                    ],
                },
            )
            assert batch.status_code == 200, f"batch failed: {batch.status_code} {batch.text}"
            b_json = batch.json()
            assert b_json["total"] == 3 and b_json["processed"] == 3, b_json
            assert b_json["aligned"] == 2 and b_json["not_found"] == 1 and b_json["error"] == 0, b_json
            assert b_json["aborted"] is False, b_json
            print("OK batch total=3 aligned=2 not_found=1 aborted=False")

        stopped = client.post("/v1/runtime/stop", headers=headers)
        assert stopped.status_code == 200, f"runtime stop failed: {stopped.status_code} {stopped.text}"
        s_json = stopped.json()
        assert s_json["runtime_active"] is False, s_json
        after_stop = client.get("/v1/health", headers=headers).json()
        assert after_stop["runtime_state"] == "stopped", after_stop
        print(f"OK runtime_stop runtime_active={s_json['runtime_active']} runtime_state={after_stop['runtime_state']}")
    elif full_mode == "1":
        batch = client.post(
            "/v1/align/batch",
            headers=headers,
            json={
                "use_cache": True,
                "items": [
                    {"request_id": "smoke-cached", "title": cached_title, "artist": cached_artist},
                    {"request_id": "smoke-known", "known_book_id": c_json["book_id"]},
                ],
            },
        )
        assert batch.status_code == 200, f"batch failed: {batch.status_code} {batch.text}"
        b_json = batch.json()
        assert b_json["total"] == 2 and b_json["processed"] == 2, b_json
        assert b_json["aligned"] == 2 and b_json["error"] == 0 and b_json["aborted"] is False, b_json
        after_batch = client.get("/v1/health", headers=headers).json()
        assert after_batch["runtime_active"] is False, after_batch
        print(f"OK batch total=2 aligned=2 aborted=False runtime_active={after_batch['runtime_active']}")
PY
