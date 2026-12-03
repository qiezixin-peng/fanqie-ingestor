from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fanqie_ingestor.config import IngestorConfig
from fanqie_ingestor.engine import FanqieIngestor
from fanqie_ingestor.guard import is_source_allowed, parse_allow_sources
from fanqie_ingestor.lifecycle import OnDemandRuntimeManager
from fanqie_ingestor.models import AlignResult, AlignStatus, Candidate, IngestorError, SongQuery
from fanqie_ingestor.store import IngestStore
from fanqie_ingestor.store_schema import result_from_json
from fanqie_ingestor.verifier import PublicPageVerifier


def _track_page_fetcher(tracks: dict[str, tuple[str, str, str | None, str | None]]):
    def _fetch(url: str) -> str:
        book_id = url.rsplit("/", 1)[-1]
        if book_id == "timeout":
            raise IngestorError("timeout", error_code="public_page_timeout", retryable=True)
        if book_id not in tracks:
            raise IngestorError("upstream err", error_code="public_page_http_error", retryable=True)
        title, artist, album, version = tracks[book_id]
        info: dict[str, object] = {
            "book_id": book_id,
            "book_name": title,
            "author": artist,
            "album_title": album,
            "singing_version_name": version,
            "genre": "流行",
            "author_id": "7707950582270956825",
        }
        payload = {"loaderData": {"music_(id)/page": {"pageData": {"api_book_info": info}}}}
        return f"<script>window._ROUTER_DATA = {json.dumps(payload, ensure_ascii=False)};</script>"

    return _fetch


class _SlowGateLocator:
    def __init__(self, book_id: str) -> None:
        self.book_id = book_id
        self.entered = threading.Event()
        self.release = threading.Event()
        self.calls: list[str] = []

    def locate(self, query: SongQuery) -> list[Candidate]:
        self.calls.append(query.title)
        self.entered.set()
        self.release.wait(timeout=5.0)
        return [Candidate(book_id=self.book_id, title=query.title, artist=query.artist)]

    def close(self) -> None:
        return None


def test_lock_split_allows_light_paths_while_android_busy_returns_503(tmp_path: Path) -> None:
    b_cached = "7709337678893812761"
    b_known = "7709337678956743705"
    b_slow = "7709337678956743706"
    cfg = IngestorConfig(
        db_path=tmp_path / "split.sqlite3",
        server_token="tok",
        min_request_interval_seconds=0.0,
        align_lock_timeout_seconds=0.05,
    )
    verifier = PublicPageVerifier(
        fetch=_track_page_fetcher(
            {
                b_cached: ("底线", "桃之幺幺", None, None),
                b_known: ("已知曲", "已知歌手", "专辑A", "正式版"),
                b_slow: ("慢歌", "慢歌手", None, None),
            }
        ),
        min_interval_seconds=0.0,
    )
    locator = _SlowGateLocator(b_slow)
    ingestor = FanqieIngestor(cfg, verifier=verifier, locator=locator)
    ingestor.store.save_aligned(
        SongQuery(title="底线", artist="桃之幺幺"),
        AlignResult(
            request_id="seed",
            query_title="底线",
            query_artist="桃之幺幺",
            status=AlignStatus.ALIGNED,
            book_id=b_cached,
            track_url=f"https://www.novelfm.com/music/{b_cached}",
            matched_title="底线",
            matched_artist="桃之幺幺",
            confidence=1.0,
            match_source="seed",
            reason="ok",
        ),
    )
    headers = {"X-Ingestor-Token": "tok"}
    try:
        with TestClient(create_app_with(cfg, ingestor)) as client, ThreadPoolExecutor(
            max_workers=2
        ) as pool:
            slow_future = pool.submit(
                client.post,
                "/v1/align",
                headers=headers,
                json={"request_id": "slow", "title": "慢歌", "artist": "慢歌手"},
            )
            assert locator.entered.wait(timeout=3.0)

            health = client.get("/v1/health", headers=headers)
            assert health.status_code == 200 and health.json()["busy"] is True

            cached = client.post(
                "/v1/align",
                headers=headers,
                json={"title": "底线", "artist": "桃之幺幺"},
            )
            assert cached.status_code == 200 and cached.json()["book_id"] == b_cached

            known = client.post(
                "/v1/align",
                headers=headers,
                json={"title": "已知曲", "artist": "已知歌手", "known_book_id": b_known},
            )
            assert known.status_code == 200 and known.json()["book_id"] == b_known

            track = client.get(f"/v1/tracks/{b_known}", headers=headers)
            assert track.status_code == 200 and track.json()["book_id"] == b_known

            busy = client.post(
                "/v1/align",
                headers=headers,
                json={"title": "另一首", "artist": "其他歌手"},
            )
            assert busy.status_code == 503
            assert busy.headers["Retry-After"] == "5"
            assert busy.json() == {
                "status": "error",
                "error_code": "ingestor_busy",
                "retryable": True,
                "reason": "Android 定位器正忙，请稍后重试",
            }
            locator.release.set()
            assert slow_future.result(timeout=5.0).status_code == 200
    finally:
        locator.release.set()
        ingestor.close()


def create_app_with(cfg: IngestorConfig, ingestor: FanqieIngestor) -> Any:
    from fanqie_ingestor.server import create_app

    return create_app(cfg, ingestor=ingestor)


def test_process_circuit_breaker_cooldown_reset_and_light_bypass(tmp_path: Path) -> None:
    b_known = "7709337678893812761"
    events: list[list[str]] = []

    class _ModeLocator:
        def __init__(self) -> None:
            self.fail_code: str | None = "search_verification_required"
            self.calls = 0

        def locate(self, query: SongQuery) -> list[Candidate]:
            self.calls += 1
            if self.fail_code is not None:
                raise IngestorError("fail", error_code=self.fail_code, retryable=True)
            return [Candidate(book_id=b_known, title=query.title, artist=query.artist)]

        def close(self) -> None:
            return None

    now = [10.0]
    cfg = IngestorConfig(
        db_path=tmp_path / "cb.sqlite3",
        server_token="tok",
        min_request_interval_seconds=0.0,
        max_consecutive_errors=2,
        circuit_cooldown_seconds=30.0,
        start_cmd="start-avd",
        stop_cmd="stop-avd",
    )
    locator = _ModeLocator()
    runtime = OnDemandRuntimeManager(
        start_cmd=cfg.start_cmd,
        stop_cmd=cfg.stop_cmd,
        runner=lambda argv, _t: events.append(argv),
    )
    verifier = PublicPageVerifier(
        fetch=_track_page_fetcher({b_known: ("底线", "桃之幺幺", None, None)}),
        min_interval_seconds=0.0,
    )
    ingestor = FanqieIngestor(
        cfg, verifier=verifier, locator=locator, runtime=runtime, clock=lambda: now[0]
    )
    headers = {"X-Ingestor-Token": "tok"}
    try:
        with TestClient(create_app_with(cfg, ingestor)) as client:
            # 1) Invalid query does NOT touch circuit breaker
            bad = client.post("/v1/align", headers=headers, json={"title": "", "artist": ""})
            assert bad.json()["error_code"] == "invalid_query"
            assert client.get("/v1/health", headers=headers).json()["consecutive_errors"] == 0

            # 2) Verification opens circuit immediately
            r1 = client.post("/v1/align", headers=headers, json={"title": "歌1", "artist": "A1"})
            assert r1.json()["error_code"] == "search_verification_required"
            h1 = client.get("/v1/health", headers=headers).json()
            assert h1["circuit_open"] is True
            assert h1["last_error_code"] == "search_verification_required"

            # Reset runtime events & verify Android search fails fast without waking runtime
            events.clear()
            r2 = client.post("/v1/align", headers=headers, json={"title": "歌2", "artist": "A2"})
            assert r2.status_code == 200
            assert r2.json()["error_code"] == "circuit_open"
            assert r2.json()["retryable"] is False
            assert events == [] and locator.calls == 1

            # Known SID + GET /v1/tracks + cache bypass open circuit!
            known = client.post(
                "/v1/align",
                headers=headers,
                json={"title": "底线", "artist": "桃之幺幺", "known_book_id": b_known},
            )
            assert known.status_code == 200 and known.json()["status"] == "aligned"
            track = client.get(f"/v1/tracks/{b_known}", headers=headers)
            assert track.status_code == 200 and track.json()["book_id"] == b_known

            # Mixed /v1/align/batch exposes circuit_open=True while letting known_id succeed
            batch_open = client.post(
                "/v1/align/batch",
                headers=headers,
                json={
                    "items": [
                        {"request_id": "m1", "title": "歌X", "artist": "AX"},
                        {
                            "request_id": "m2",
                            "title": "底线",
                            "artist": "桃之幺幺",
                            "known_book_id": b_known,
                        },
                    ]
                },
            )
            assert batch_open.status_code == 200
            bo = batch_open.json()
            assert bo["circuit_open"] is True and bo["aborted"] is False
            assert bo["aligned"] == 1 and bo["error"] == 1
            assert bo["results"][0]["error_code"] == "circuit_open"
            assert events == []

            # 3) Cooldown expiry auto-resets circuit; consecutive errors open at threshold=2
            now[0] += 31.0
            locator.fail_code = "locator_adb_failed"
            e1 = client.post("/v1/align", headers=headers, json={"title": "歌3", "artist": "A3"})
            assert e1.json()["error_code"] == "locator_adb_failed"
            assert client.get("/v1/health", headers=headers).json()["circuit_open"] is False

            # A clean empty locate resets consecutive_errors back to 0!
            locator.fail_code = None
            res_ok = client.post(
                "/v1/align", headers=headers, json={"title": "底线2", "artist": "A"}
            )
            assert res_ok.status_code == 200
            assert client.get("/v1/health", headers=headers).json()["consecutive_errors"] == 0

            # Two consecutive errors trip circuit, then /v1/circuit/reset clears it
            locator.fail_code = "locator_adb_failed"
            client.post("/v1/align", headers=headers, json={"title": "歌4", "artist": "A4"})
            client.post("/v1/align", headers=headers, json={"title": "歌5", "artist": "A5"})
            assert client.get("/v1/health", headers=headers).json()["circuit_open"] is True
            reset_res = client.post("/v1/circuit/reset", headers=headers)
            assert reset_res.status_code == 200 and reset_res.json()["circuit_open"] is False
            batch_closed = client.post(
                "/v1/align/batch",
                headers=headers,
                json={"items": [{"title": "底线", "artist": "桃之幺幺", "known_book_id": b_known}]},
            )
            assert batch_closed.status_code == 200
            assert batch_closed.json()["circuit_open"] is False
            assert batch_closed.json()["aligned"] == 1
    finally:
        ingestor.close()


def test_tracks_verify_allow_android_runtime_start_and_miss_cache(tmp_path: Path) -> None:
    b_known = "7709337678893812761"
    events: list[list[str]] = []
    fetch_calls: list[str] = []
    now = [100.0]

    def _fetch(url: str) -> str:
        fetch_calls.append(url)
        if url.endswith("/9999999999999999999"):
            raise IngestorError("timeout", error_code="public_page_timeout", retryable=True)
        if url.endswith("/8888888888888888888"):
            raise IngestorError("bad gateway", error_code="public_page_http_error", retryable=True)
        return _track_page_fetcher({b_known: ("底线", "桃之幺幺", "专辑1", "原版")})(url)

    class _TrackLocator:
        def __init__(self) -> None:
            self.fail = True
            self.calls: list[str] = []

        def locate(self, query: SongQuery) -> list[Candidate]:
            self.calls.append(query.title)
            if self.fail:
                raise IngestorError("adb fail", error_code="locator_adb_failed", retryable=True)
            if query.title == "底线":
                return [Candidate(book_id=b_known, title="底线", artist="桃之幺幺")]
            return []

        def close(self) -> None:
            return None

    cfg = IngestorConfig(
        db_path=tmp_path / "tracks.sqlite3",
        server_token="tok",
        min_request_interval_seconds=0.0,
        miss_cache_ttl_seconds=60.0,
        start_cmd="start-avd",
        stop_cmd="stop-avd",
    )
    locator = _TrackLocator()
    runtime = OnDemandRuntimeManager(
        start_cmd=cfg.start_cmd,
        stop_cmd=cfg.stop_cmd,
        runner=lambda argv, _t: events.append(argv),
    )
    verifier = PublicPageVerifier(
        fetch=_fetch, min_interval_seconds=0.0, page_cache_ttl_seconds=60.0
    )
    ingestor = FanqieIngestor(
        cfg, verifier=verifier, locator=locator, runtime=runtime, clock=lambda: now[0]
    )
    headers = {"X-Ingestor-Token": "tok"}
    try:
        with TestClient(create_app_with(cfg, ingestor)) as client:
            # 1) GET /v1/tracks/{book_id}: validation, fresh, 504/502 errors, zero runtime wake
            assert client.get("/v1/tracks/abc", headers=headers).status_code == 400
            t1 = client.get(f"/v1/tracks/{b_known}", headers=headers)
            assert t1.status_code == 200
            assert t1.json()["from_cache"] is False
            assert len(t1.json()["response_sha256"]) == 64
            t2 = client.get(f"/v1/tracks/{b_known}", headers=headers)
            assert t2.status_code == 200 and t2.json()["from_cache"] is True
            t3 = client.get(f"/v1/tracks/{b_known}?fresh=true", headers=headers)
            assert t3.status_code == 200 and t3.json()["from_cache"] is False
            assert len(fetch_calls) == 2

            r_to = client.get("/v1/tracks/9999999999999999999", headers=headers)
            assert r_to.status_code == 504 and r_to.json()["retryable"] is True
            r_502 = client.get("/v1/tracks/8888888888888888888", headers=headers)
            assert r_502.status_code == 502
            assert r_502.json()["error_code"] == "public_page_http_error"

            # 2) allow_android=False never calls locator or runtime, never writes miss_cache
            disabled = client.post(
                "/v1/align",
                headers=headers,
                json={"title": "未命中曲", "artist": "歌手X", "allow_android": False},
            )
            assert disabled.status_code == 200
            assert disabled.json()["status"] == "not_found"
            assert disabled.json()["miss_reason"] == "android_disabled"
            assert events == [] and locator.calls == []
            assert client.get("/v1/health", headers=headers).json()["miss_cache_size"] == 0

            # 3) ERROR results are NEVER stored in miss_cache
            err = client.post(
                "/v1/align", headers=headers, json={"title": "未命中曲", "artist": "歌手X"}
            )
            assert err.json()["status"] == "error" and err.json()["retryable"] is True
            assert client.get("/v1/health", headers=headers).json()["miss_cache_size"] == 0

            # 4) Completed NOT_FOUND stored in miss_cache, bypassed on use_cache=false, expires
            locator.fail = False
            miss1 = client.post(
                "/v1/align", headers=headers, json={"title": "未命中曲", "artist": "歌手X"}
            )
            assert miss1.json()["miss_reason"] == "empty_search"
            assert len(locator.calls) == 2
            assert client.get("/v1/health", headers=headers).json()["miss_cache_size"] == 1

            miss_cached = client.post(
                "/v1/align", headers=headers, json={"title": "未命中曲", "artist": "歌手X"}
            )
            assert miss_cached.json()["status"] == "not_found" and len(locator.calls) == 2

            client.post(
                "/v1/align",
                headers=headers,
                json={"title": "未命中曲", "artist": "歌手X", "use_cache": False},
            )
            assert len(locator.calls) == 3

            now[0] += 61.0
            assert client.get("/v1/health", headers=headers).json()["miss_cache_size"] == 0
            client.post(
                "/v1/align", headers=headers, json={"title": "未命中曲", "artist": "歌手X"}
            )
            assert len(locator.calls) == 4

            # 5) POST /v1/runtime/start wakes runtime idempotently
            client.post("/v1/runtime/stop", headers=headers)
            events.clear()
            started = client.post("/v1/runtime/start", headers=headers)
            assert started.status_code == 200 and started.json()["runtime_active"] is True
            assert events == [["start-avd"]]
    finally:
        ingestor.close()


def test_miss_reason_enums_legacy_json_defaults_and_allow_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = IngestorConfig(
        db_path=tmp_path / "reasons.sqlite3",
        server_token="tok",
        min_request_interval_seconds=0.0,
        miss_cache_ttl_seconds=0.0,
    )
    pages = {
        "7700000000000000001": ("晴天 (DJ版)", "周杰伦", None, "DJ"),
        "7700000000000000002": ("晴天", "张杰", None, None),
        "7700000000000000003": ("七里香", "周杰伦", None, None),
        "7700000000000000004": ("毫不相关", "陌生人", None, None),
        "7700000000000000005": ("唯一歌", "唯一人", None, None),
        "7700000000000000006": ("唯一歌", "唯一人", None, None),
    }

    class _MapLocator:
        def __init__(self) -> None:
            self.data: dict[tuple[str, str], list[Candidate]] = {}

        def locate(self, query: SongQuery) -> list[Candidate]:
            return list(self.data.get((query.title, query.artist), []))

        def close(self) -> None:
            return None

    locator = _MapLocator()
    locator.data = {
        ("晴天", "周杰伦"): [
            Candidate(book_id="7700000000000000001", title="晴天", artist="周杰伦")
        ],
        ("晴天", "张学友"): [Candidate(book_id="7700000000000000002", title="晴天", artist="张杰")],
        ("夜曲", "周杰伦"): [
            Candidate(book_id="7700000000000000003", title="七里香", artist="周杰伦")
        ],
        ("对不上", "没这个人"): [
            Candidate(book_id="7700000000000000004", title="毫不相关", artist="陌生人")
        ],
        ("唯一歌", "唯一人"): [
            Candidate(book_id="7700000000000000005", title="唯一歌", artist="唯一人"),
            Candidate(book_id="7700000000000000006", title="唯一歌", artist="唯一人"),
        ],
    }
    verifier = PublicPageVerifier(fetch=_track_page_fetcher(pages), min_interval_seconds=0.0)
    with FanqieIngestor(cfg, verifier=verifier, locator=locator) as ing:
        assert ing.align_one(SongQuery(title="空搜索", artist="无人")).miss_reason == "empty_search"
        assert (
            ing.align_one(SongQuery(title="晴天", artist="周杰伦")).miss_reason
            == "version_mismatch"
        )
        assert (
            ing.align_one(SongQuery(title="晴天", artist="张学友")).miss_reason
            == "title_ok_singer_mismatch"
        )
        assert (
            ing.align_one(SongQuery(title="夜曲", artist="周杰伦")).miss_reason
            == "singer_ok_title_mismatch"
        )
        assert (
            ing.align_one(SongQuery(title="对不上", artist="没这个人")).miss_reason
            == "no_title_no_singer_match"
        )
        assert (
            ing.align_one(SongQuery(title="唯一歌", artist="唯一人")).miss_reason
            == "ambiguous_candidates"
        )
        assert (
            ing.align_one(SongQuery(title="禁搜", artist="某人"), allow_android=False).miss_reason
            == "android_disabled"
        )

    # Legacy SQLite JSON without retryable/miss_reason deserializes safely
    legacy_json = json.dumps(
        {
            "request_id": "old-1",
            "query_title": "旧歌",
            "query_artist": "旧人",
            "status": "not_found",
            "reason": "legacy",
            "candidates": [],
        }
    )
    restored = result_from_json(legacy_json)
    assert restored.retryable is False and restored.miss_reason is None

    # Config defaults + allow_sources enforcement
    monkeypatch.delenv("FANQIE_INGEST_HTTP_TRUST_ENV", raising=False)
    monkeypatch.setenv("FANQIE_INGEST_TOKEN", "tok")
    monkeypatch.setenv("FANQIE_INGEST_ALLOW_SOURCES", "127.0.0.1/32,10.0.0.0/8")
    env_cfg = IngestorConfig.from_env()
    assert env_cfg.http_trust_env is False
    assert env_cfg.runtime_cmd_timeout_seconds == 180.0
    assert env_cfg.align_lock_timeout_seconds == 5.0
    assert env_cfg.miss_cache_ttl_seconds == 600.0
    nets = parse_allow_sources("127.0.0.1/32")
    assert is_source_allowed("::ffff:127.0.0.1", nets) is True
    assert is_source_allowed("testclient", nets) is False
    with pytest.raises(ValueError, match="IP/CIDR"):
        parse_allow_sources("not-a-cidr")
    ip_cfg = IngestorConfig(
        db_path=tmp_path / "ip.sqlite3",
        server_token="tok",
        allow_sources=("127.0.0.1/32",),
        verify_public_page=False,
    )
    ip_ingestor = FanqieIngestor(ip_cfg, locator=_MapLocator())
    try:
        with TestClient(create_app_with(ip_cfg, ip_ingestor)) as ip_client:
            blocked = ip_client.get("/v1/health", headers={"X-Ingestor-Token": "tok"})
            assert blocked.status_code == 403
            assert blocked.json()["detail"] == "来源 IP 不在允许列表"
    finally:
        ip_ingestor.close()

    store = IngestStore(tmp_path / "legacy_db.sqlite3")
    store.initialize()
    store._conn.execute(
        """
        INSERT INTO batch_items (
            batch_key, item_key, request_id, title, artist, status,
            book_id, track_url, author_id, confidence, match_source,
            reason, error_code, result_json, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL, 0.0, NULL, ?, NULL, ?, ?)
        """,
        (
            "b-legacy",
            "row:1",
            "old-1",
            "旧歌",
            "旧人",
            "not_found",
            "legacy",
            legacy_json,
            "2026-01-01T00:00:00Z",
        ),
    )
    store._conn.commit()
    loaded = store.get_batch_item("b-legacy", "row:1")
    store.close()
    assert loaded is not None and loaded.retryable is False and loaded.miss_reason is None


def test_catalog_coordinator_author_sync_thread_safe(tmp_path: Path) -> None:
    cfg = IngestorConfig(
        db_path=tmp_path / "threads.sqlite3",
        verify_public_page=False,
        author_sync_ttl_seconds=300.0,
    )
    with FanqieIngestor(cfg, locator=None) as ing:
        errors: list[BaseException] = []

        def _worker(tid: int) -> None:
            try:
                for idx in range(250):
                    aid = f"{tid:02d}{idx:012d}"
                    ing._catalog._mark_author_synced(aid)
                    ing._catalog._is_author_sync_due(aid)
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(_worker, range(8)))
        assert errors == []
        assert len(ing._catalog._author_synced_at) <= 1001


def test_health_nonblocking_during_slow_runtime_start_and_stop(tmp_path: Path) -> None:
    start_entered = threading.Event()
    start_release = threading.Event()
    stop_entered = threading.Event()
    stop_release = threading.Event()

    def _runner(argv: list[str], _timeout: float) -> None:
        if argv == ["start-avd"]:
            start_entered.set()
            assert start_release.wait(timeout=5.0)
        elif argv == ["stop-avd"]:
            stop_entered.set()
            assert stop_release.wait(timeout=5.0)

    cfg = IngestorConfig(
        db_path=tmp_path / "rt-nonblock.sqlite3",
        server_token="tok",
        verify_public_page=False,
        start_cmd="start-avd",
        stop_cmd="stop-avd",
    )
    runtime = OnDemandRuntimeManager(
        start_cmd=cfg.start_cmd,
        stop_cmd=cfg.stop_cmd,
        runner=_runner,
    )
    ingestor = FanqieIngestor(cfg, runtime=runtime)
    headers = {"X-Ingestor-Token": "tok"}
    try:
        with (
            TestClient(create_app_with(cfg, ingestor)) as client,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            init_h = client.get("/v1/health", headers=headers)
            assert init_h.status_code == 200
            assert init_h.json()["runtime_state"] == "stopped"
            assert init_h.json()["runtime_active"] is False

            start_future = pool.submit(client.post, "/v1/runtime/start", headers=headers)
            assert start_entered.wait(timeout=3.0)
            t0 = time.monotonic()
            h_starting = client.get("/v1/health", headers=headers)
            assert (time.monotonic() - t0) < 0.5
            assert h_starting.status_code == 200
            assert h_starting.headers.get("cache-control") == "no-store"
            assert h_starting.json()["runtime_state"] == "starting"
            assert h_starting.json()["runtime_active"] is False

            start_release.set()
            start_res = start_future.result(timeout=5.0)
            assert start_res.status_code == 200
            assert start_res.json() == {
                "status": "ok",
                "on_demand_configured": True,
                "runtime_active": True,
            }
            assert client.get("/v1/health", headers=headers).json()["runtime_state"] == "running"

            stop_future = pool.submit(client.post, "/v1/runtime/stop", headers=headers)
            assert stop_entered.wait(timeout=3.0)
            t1 = time.monotonic()
            h_stopping = client.get("/v1/health", headers=headers)
            assert (time.monotonic() - t1) < 0.5
            assert h_stopping.status_code == 200
            assert h_stopping.json()["runtime_state"] == "stopping"
            assert h_stopping.json()["runtime_active"] is False

            stop_release.set()
            stop_res = stop_future.result(timeout=5.0)
            assert stop_res.status_code == 200
            assert stop_res.json() == {
                "status": "ok",
                "on_demand_configured": True,
                "runtime_active": False,
            }
            assert client.get("/v1/health", headers=headers).json()["runtime_state"] == "stopped"
    finally:
        start_release.set()
        stop_release.set()
        ingestor.close()


def test_http_security_hardening_docs_headers_body_limit_and_global_allowlist(
    tmp_path: Path,
) -> None:
    cfg = IngestorConfig(
        db_path=tmp_path / "sec.sqlite3",
        server_token="tok",
        verify_public_page=False,
    )
    ingestor = FanqieIngestor(cfg)
    app = create_app_with(cfg, ingestor)

    @app.get("/_test_boom")
    def _boom() -> dict[str, Any]:
        raise RuntimeError("boom")

    headers = {"X-Ingestor-Token": "tok"}
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            for doc_path in ("/docs", "/redoc", "/openapi.json"):
                res = client.get(doc_path)
                assert res.status_code == 404
                assert res.headers.get("cache-control") == "no-store"

            h = client.get("/v1/health", headers=headers)
            assert h.status_code == 200
            assert h.headers.get("cache-control") == "no-store"
            assert h.json()["runtime_state"] == "stopped"

            unauth = client.get("/v1/health")
            assert unauth.status_code == 403
            assert unauth.headers.get("cache-control") == "no-store"

            invalid = client.post(
                "/v1/align",
                headers={**headers, "Content-Type": "application/json"},
                json={"use_cache": {"invalid": True}},
            )
            assert invalid.status_code == 422
            assert invalid.headers.get("cache-control") == "no-store"
            assert invalid.json()["error_code"] == "validation_error"

            oversized = client.post(
                "/v1/align",
                headers={**headers, "Content-Type": "application/json"},
                content=b"{" + (b" " * 1_048_576),
            )
            assert oversized.status_code == 413
            assert oversized.headers.get("cache-control") == "no-store"
            assert oversized.json()["error_code"] == "payload_too_large"

            def _chunks() -> Iterator[bytes]:
                for _ in range(17):
                    yield b"x" * 65536

            streamed = client.post(
                "/v1/align",
                headers={**headers, "Content-Type": "application/json"},
                content=_chunks(),
            )
            assert streamed.status_code == 413
            assert streamed.headers.get("cache-control") == "no-store"
            assert streamed.json()["error_code"] == "payload_too_large"

            boom_res = client.get("/_test_boom", headers=headers)
            assert boom_res.status_code == 500
            assert boom_res.headers.get("cache-control") == "no-store"
            assert boom_res.json()["error_code"] == "internal_error"
    finally:
        ingestor.close()

    ip_cfg = IngestorConfig(
        db_path=tmp_path / "sec-ip.sqlite3",
        server_token="tok",
        allow_sources=("127.0.0.1/32",),
        verify_public_page=False,
    )
    ip_ingestor = FanqieIngestor(ip_cfg)
    try:
        with TestClient(create_app_with(ip_cfg, ip_ingestor)) as ip_client:
            for path in ("/docs", "/v1/health"):
                blocked = ip_client.get(path, headers=headers)
                assert blocked.status_code == 403
                assert blocked.headers.get("cache-control") == "no-store"
                body = blocked.json()
                assert body["error_code"] == "forbidden_source"
                assert body["detail"] == "来源 IP 不在允许列表"
    finally:
        ip_ingestor.close()
