from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fanqie_ingestor.config import IngestorConfig
from fanqie_ingestor.engine import FanqieIngestor
from fanqie_ingestor.models import Candidate, SongQuery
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
    finally:
        ingestor.close()
