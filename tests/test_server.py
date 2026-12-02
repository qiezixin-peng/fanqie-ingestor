from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fanqie_ingestor.config import AndroidConfig, IngestorConfig
from fanqie_ingestor.engine import FanqieIngestor
from fanqie_ingestor.lifecycle import OnDemandRuntimeManager
from fanqie_ingestor.models import Candidate, IngestorError, SongQuery
from fanqie_ingestor.server import create_app


class _StaticLocator:
    def locate(self, query: SongQuery) -> list[Candidate]:
        if query.title == "底线":
            return [
                Candidate(
                    book_id="7707950582270951234",
                    title="底线",
                    artist="桃之幺幺",
                    author_id="7707950582270956825",
                )
            ]
        return []

    def close(self) -> None:
        return None


def test_server_requires_valid_token(tmp_path: Path) -> None:
    bad_cfg = IngestorConfig(
        db_path=tmp_path / "db.sqlite3",
        server_token="replace-with-a-random-local-token",
    )
    with pytest.raises(ValueError, match="FANQIE_INGEST_TOKEN"):
        create_app(bad_cfg)

    empty_cfg = IngestorConfig(db_path=tmp_path / "db.sqlite3", server_token="")
    with pytest.raises(ValueError, match="FANQIE_INGEST_TOKEN"):
        create_app(empty_cfg)


def test_server_endpoints_align_batch_and_compat_resolve(tmp_path: Path) -> None:
    cfg = IngestorConfig(
        db_path=tmp_path / "db.sqlite3",
        server_token="secret-token-xyz",
        verify_public_page=False,
    )
    ingestor = FanqieIngestor(cfg, locator=_StaticLocator())
    app = create_app(cfg, ingestor=ingestor)
    try:
        with TestClient(app) as client:
            assert client.get("/v1/health").status_code == 403
            bad_auth = client.get("/v1/health", headers={"X-Ingestor-Token": "wrong"})
            assert bad_auth.status_code == 403

            h = client.get("/v1/health", headers={"X-Ingestor-Token": "secret-token-xyz"})
            assert h.status_code == 200
            assert h.json()["status"] == "ok"

            align_res = client.post(
                "/v1/align",
                headers={"X-Ingestor-Token": "secret-token-xyz"},
                json={"request_id": "s1", "title": "底线", "artist": "桃之幺幺"},
            )
            assert align_res.status_code == 200
            body = align_res.json()
            assert body["status"] == "aligned"
            assert body["book_id"] == "7707950582270951234"
            assert body["track_url"] == "https://www.novelfm.com/music/7707950582270951234"
            assert body["author_id"] == "7707950582270956825"

            # Supports legacy X-Resolver-Token & /v1/resolve protocol v1
            compat = client.post(
                "/v1/resolve",
                headers={"X-Resolver-Token": "secret-token-xyz"},
                json={
                    "protocol_version": 1,
                    "song": {"song_id": "s1", "title": "底线", "artists": "桃之幺幺"},
                },
            )
            assert compat.status_code == 200
            assert compat.json()["book_id"] == "7707950582270951234"
            assert len(compat.json()["candidates"]) == 1

            batch = client.post(
                "/v1/align/batch",
                headers={"X-Ingestor-Token": "secret-token-xyz"},
                json={
                    "items": [
                        {"request_id": "s1", "title": "底线", "artist": "桃之幺幺"},
                        {"request_id": "s2", "title": "不存在", "artist": "未知"},
                    ]
                },
            )
            assert batch.status_code == 200
            b_json = batch.json()
            assert b_json["total"] == 2
            assert b_json["aligned"] == 1
            assert b_json["not_found"] == 1

            stats = client.get("/v1/stats", headers={"X-Ingestor-Token": "secret-token-xyz"})
            assert stats.status_code == 200
            assert stats.json()["stats"]["aligned_mappings"] == 1
            assert h.json()["extract_mode"] == "frida"
            assert h.json()["idle_stop_seconds"] == 0.0
            assert h.json()["stop_on_close"] is False
    finally:
        ingestor.close()


def test_server_runtime_stop_health_and_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[list[str]] = []

    def fake_runner(argv: list[str], _timeout: float) -> None:
        events.append(argv)

    cfg = IngestorConfig(
        db_path=tmp_path / "rt.sqlite3",
        server_token="secret-token-xyz",
        verify_public_page=False,
        start_cmd="./scripts/avd-start.sh",
        stop_cmd="./scripts/avd-stop.sh",
        idle_stop_seconds=300.0,
        stop_on_close=True,
        android=AndroidConfig(extract_mode="share_link"),
    )
    runtime = OnDemandRuntimeManager(
        start_cmd=cfg.start_cmd,
        stop_cmd=cfg.stop_cmd,
        idle_stop_seconds=cfg.idle_stop_seconds,
        stop_on_close=cfg.stop_on_close,
        runner=fake_runner,
    )
    ingestor = FanqieIngestor(cfg, locator=_StaticLocator(), runtime=runtime)
    try:
        with TestClient(create_app(cfg, ingestor=ingestor)) as client:
            assert client.post("/v1/runtime/stop").status_code == 403
            assert (
                client.post(
                    "/v1/runtime/stop", headers={"X-Ingestor-Token": "wrong"}
                ).status_code
                == 403
            )
            health = client.get(
                "/v1/health", headers={"X-Ingestor-Token": "secret-token-xyz"}
            ).json()
            assert health["extract_mode"] == "share_link"
            assert health["idle_stop_seconds"] == 300.0
            assert health["stop_on_close"] is True
            assert health["runtime_active"] is False

            res = client.post(
                "/v1/align",
                headers={"X-Ingestor-Token": "secret-token-xyz"},
                json={"title": "底线", "artist": "桃之幺幺"},
            )
            assert res.status_code == 200
            assert (
                client.get(
                    "/v1/health", headers={"X-Ingestor-Token": "secret-token-xyz"}
                ).json()["runtime_active"]
                is True
            )

            stop_res = client.post(
                "/v1/runtime/stop", headers={"X-Ingestor-Token": "secret-token-xyz"}
            )
            assert stop_res.status_code == 200
            assert stop_res.json() == {
                "status": "ok",
                "on_demand_configured": True,
                "runtime_active": False,
            }
            assert events == [["./scripts/avd-start.sh"], ["./scripts/avd-stop.sh"]]
    finally:
        ingestor.close()

    # FastAPI lifespan with owns_ingestor=True closes and stops active runtime on shutdown
    cfg_owned = IngestorConfig(
        db_path=tmp_path / "owned.sqlite3",
        server_token="secret-token-xyz",
        verify_public_page=False,
        start_cmd="./scripts/avd-start.sh",
        stop_cmd="./scripts/avd-stop.sh",
        stop_on_close=True,
        android=AndroidConfig(extract_mode="share_link"),
    )
    monkeypatch.setattr("fanqie_ingestor.lifecycle._default_run", fake_runner)
    monkeypatch.setattr(
        "fanqie_ingestor.android.share_locator.ShareLinkAndroidLocator.locate",
        lambda _self, _q: [
            Candidate(
                book_id="7707950582270951234",
                title="底线",
                artist="桃之幺幺",
            )
        ],
    )
    with TestClient(create_app(cfg_owned)) as client2:
        res2 = client2.post(
            "/v1/align",
            headers={"X-Ingestor-Token": "secret-token-xyz"},
            json={"title": "底线", "artist": "桃之幺幺"},
        )
        assert res2.status_code == 200
        assert (
            client2.get(
                "/v1/health", headers={"X-Ingestor-Token": "secret-token-xyz"}
            ).json()["runtime_active"]
            is True
        )
    assert events[-2:] == [["./scripts/avd-start.sh"], ["./scripts/avd-stop.sh"]]


class _ErrorLocator:
    def __init__(self, codes: list[str]) -> None:
        self._codes = list(codes)
        self.calls = 0

    def locate(self, _query: SongQuery) -> list[Candidate]:
        self.calls += 1
        code = self._codes.pop(0)
        raise IngestorError(f"boom-{code}", error_code=code, retryable=False)

    def close(self) -> None:
        return None


def test_server_align_batch_circuit_breaker(tmp_path: Path) -> None:
    cfg = IngestorConfig(
        db_path=tmp_path / "cb1.sqlite3",
        server_token="secret-token-xyz",
        verify_public_page=False,
        max_consecutive_errors=3,
    )
    ver_loc = _ErrorLocator(["search_verification_required", "locator_adb_failed"])
    with TestClient(create_app(cfg, ingestor=FanqieIngestor(cfg, locator=ver_loc))) as c1:
        res = c1.post(
            "/v1/align/batch",
            headers={"X-Ingestor-Token": "secret-token-xyz"},
            json={
                "items": [
                    {"title": "歌1", "artist": "人1"},
                    {"title": "歌2", "artist": "人2"},
                    {"title": "歌3", "artist": "人3"},
                ]
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert body["total"] == 3
        assert body["processed"] == 1
        assert body["error"] == 1
        assert body["aborted"] is True
        assert "人机验证" in body["abort_reason"]
        assert ver_loc.calls == 1

    cfg2 = IngestorConfig(
        db_path=tmp_path / "cb2.sqlite3",
        server_token="secret-token-xyz",
        verify_public_page=False,
        max_consecutive_errors=2,
    )
    err_loc = _ErrorLocator(["locator_adb_failed", "share_link_extract_failed", "other"])
    with TestClient(create_app(cfg2, ingestor=FanqieIngestor(cfg2, locator=err_loc))) as c2:
        res2 = c2.post(
            "/v1/align/batch",
            headers={"X-Ingestor-Token": "secret-token-xyz"},
            json={
                "items": [
                    {"title": "歌1", "artist": "人1"},
                    {"title": "歌2", "artist": "人2"},
                    {"title": "歌3", "artist": "人3"},
                    {"title": "歌4", "artist": "人4"},
                ]
            },
        )
        assert res2.status_code == 200
        b2 = res2.json()
        assert b2["total"] == 4
        assert b2["processed"] == 2
        assert b2["error"] == 2
        assert b2["aborted"] is True
        assert "连续 2 次" in b2["abort_reason"]
        assert err_loc.calls == 2
