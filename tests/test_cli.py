from __future__ import annotations

import json
from pathlib import Path

import pytest

from fanqie_ingestor.cli import main
from fanqie_ingestor.config import IngestorConfig
from fanqie_ingestor.links import normalize_track_url
from fanqie_ingestor.models import AlignResult, AlignStatus, SongQuery
from fanqie_ingestor.store import IngestStore


def test_cli_align_one_file_stats_and_cache_export(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    db_path = tmp_path / "ingest.sqlite3"
    monkeypatch.setenv("FANQIE_INGEST_DB_PATH", str(db_path))
    monkeypatch.setenv("FANQIE_INGEST_LOCATOR_MODE", "catalog_only")
    monkeypatch.setenv("FANQIE_INGEST_TOKEN", "cli-test-token")

    # Seed aligned cache
    store = IngestStore(db_path)
    store.initialize()
    store.save_aligned(
        SongQuery(title="底线", artist="桃之幺幺"),
        AlignResult(
            request_id="r1",
            query_title="底线",
            query_artist="桃之幺幺",
            status=AlignStatus.ALIGNED,
            book_id="7707950582270951234",
            track_url=normalize_track_url("7707950582270951234"),
            author_id="7707950582270956825",
            matched_title="底线",
            matched_artist="桃之幺幺",
            confidence=0.95,
            match_source="android_app",
            reason="ok",
        ),
    )
    store.close()

    # stats command
    assert main(["stats"]) == 0
    stats_out = json.loads(capsys.readouterr().out)
    assert stats_out["aligned_mappings"] == 1

    # align-one hitting cache cleanly
    assert main(["align-one", "--title", "底线", "--artist", "桃之幺幺"]) == 0
    one_out = json.loads(capsys.readouterr().out)
    assert one_out["book_id"] == "7707950582270951234"
    assert one_out["match_source"] == "cache"

    # align-file CSV -> JSONL
    csv_in = tmp_path / "in.csv"
    csv_in.write_text("title,artist\n底线,桃之幺幺\n", encoding="utf-8")
    jsonl_out = tmp_path / "out.jsonl"
    assert main(["align-file", str(csv_in), "--output-jsonl", str(jsonl_out)]) == 0
    file_out = json.loads(capsys.readouterr().out)
    assert file_out["aligned"] == 1
    assert jsonl_out.is_file()

    # cache-export to csv and json
    csv_export = tmp_path / "cache.csv"
    assert main(["cache-export", str(csv_export)]) == 0
    capsys.readouterr()
    assert csv_export.is_file()

    # doctor --json in catalog_only mode
    assert main(["doctor", "--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert any(c["code"] == "locator_mode" and c["status"] == "ok" for c in doc["checks"])
    assert IngestorConfig.from_env().locator_mode == "catalog_only"


def test_cli_align_file_returns_exit_code_2_on_circuit_breaker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FANQIE_INGEST_DB_PATH", str(tmp_path / "cb-cli.sqlite3"))
    monkeypatch.setenv("FANQIE_INGEST_LOCATOR_MODE", "local_android")
    monkeypatch.setenv("FANQIE_INGEST_START_CMD", "nonexistent-fanqie-start-cmd-xyz")
    monkeypatch.setenv("FANQIE_INGEST_TOKEN", "cli-test-token")

    csv_in = tmp_path / "four.csv"
    csv_in.write_text("title,artist\n歌1,人1\n歌2,人2\n歌3,人3\n歌4,人4\n", encoding="utf-8")
    exit_code = main(["align-file", str(csv_in), "--max-consecutive-errors", "2"])
    assert exit_code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["aborted"] is True
    assert payload["processed_now"] == 2
    assert payload["error"] == 2
