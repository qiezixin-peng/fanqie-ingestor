from __future__ import annotations

import json
from pathlib import Path

import openpyxl
import pytest

from fanqie_ingestor.batch import load_batch_rows, run_batch_file
from fanqie_ingestor.config import IngestorConfig
from fanqie_ingestor.engine import FanqieIngestor
from fanqie_ingestor.models import Candidate, IngestorError, SongQuery
from fanqie_ingestor.verifier import PublicPageVerifier

_REAL_MONDAY_XLSX = (
    Path(__file__).resolve().parents[2] / "Monday_番茄歌曲清单_20261118_排除11月19日上传(1).xlsx"
)


class _StubLocator:
    def __init__(self, fail_once_for: str | None = None) -> None:
        self.calls: list[str] = []
        self.fail_once_for = fail_once_for

    def locate(self, query: SongQuery) -> list[Candidate]:
        self.calls.append(query.title)
        if self.fail_once_for == query.title:
            self.fail_once_for = None
            raise IngestorError("transient error", error_code="locator_adb_failed")
        if query.title == "幸福来的时候慢一点":
            return [
                Candidate(
                    book_id="7702909281942701111",
                    title="幸福来的时候慢一点",
                    artist="盐城黑大帅",
                    author_id="7702909281942705433",
                )
            ]
        return []

    def close(self) -> None:
        return None


def test_monday_xlsx_load_checkpoint_and_export_no_metrics(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "monday-sample.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "番茄歌曲清单"
    ws.cell(row=2, column=1, value="Monday 番茄歌曲清单")
    headers = ["歌曲名称", "歌手", "发行口", "SID", "TaskID"]
    for col, h in enumerate(headers, 1):
        ws.cell(row=7, column=col, value=h)
    ws.cell(row=8, column=1, value="幸福来的时候慢一点")
    ws.cell(row=8, column=2, value="盐城黑大帅")
    ws.cell(row=8, column=5, value="task-1")
    ws.cell(row=9, column=1, value="未找到的歌")
    ws.cell(row=9, column=2, value="某歌手")
    ws.cell(row=9, column=5, value="task-2")
    wb.save(xlsx_path)
    wb.close()

    cfg = IngestorConfig(
        db_path=tmp_path / "ingest.sqlite3",
        verify_public_page=False,
        min_request_interval_seconds=0.0,
    )
    locator = _StubLocator(fail_once_for="未找到的歌")
    out_xlsx = tmp_path / "monday-aligned.xlsx"
    out_jsonl = tmp_path / "monday-aligned.jsonl"
    out_csv = tmp_path / "monday-aligned.csv"

    with FanqieIngestor(cfg, locator=locator) as ingestor:
        # First pass with limit=1 processes only row 8
        s1 = run_batch_file(ingestor, xlsx_path, limit=1)
        assert s1.total_rows == 2
        assert s1.processed_now == 1
        assert s1.aligned == 1

        # Second pass skips row 8 (checkpoint) and hits transient error on row 9
        s2 = run_batch_file(ingestor, xlsx_path, limit=0)
        assert s2.reused_from_checkpoint == 1
        assert s2.processed_now == 1
        assert s2.error == 1

        # Third pass retries row 9 error -> now NOT_FOUND, writes all outputs
        s3 = run_batch_file(
            ingestor,
            xlsx_path,
            output_xlsx=out_xlsx,
            output_jsonl=out_jsonl,
            output_csv=out_csv,
            retry_errors=True,
        )
        assert s3.reused_from_checkpoint == 1
        assert s3.processed_now == 1
        assert s3.aligned == 1
        assert s3.not_found == 1

    # Verify non-destructive export wrote ONLY ingestion columns and zero metrics
    out_wb = openpyxl.load_workbook(out_xlsx, data_only=True)
    out_ws = out_wb["番茄歌曲清单"]
    out_headers = [out_ws.cell(row=7, column=c).value for c in range(1, out_ws.max_column + 1)]
    assert "SID" in out_headers
    assert "番茄歌曲链接" in out_headers
    assert "入库状态" in out_headers
    assert "入库说明" in out_headers
    assert not any(
        isinstance(h, str) and ("播放" in h or "收藏" in h) for h in out_headers
    )
    sid_col = out_headers.index("SID") + 1
    url_col = out_headers.index("番茄歌曲链接") + 1
    assert out_ws.cell(row=8, column=sid_col).value == "7702909281942701111"
    assert (
        out_ws.cell(row=8, column=url_col).value
        == "https://www.novelfm.com/music/7702909281942701111"
    )
    out_wb.close()

    jsonl_lines = [json.loads(line) for line in out_jsonl.read_text("utf-8").splitlines()]
    assert len(jsonl_lines) == 2
    assert jsonl_lines[0]["author_id"] == "7702909281942705433"
    assert "play_num" not in jsonl_lines[0]
    assert out_csv.is_file()


def test_csv_and_jsonl_loading(tmp_path: Path) -> None:
    csv_path = tmp_path / "songs.csv"
    csv_path.write_text("歌曲名称,歌手,request_id\n晴天,周杰伦,c1\n", encoding="utf-8-sig")
    _, csv_rows = load_batch_rows(csv_path)
    assert len(csv_rows) == 1
    assert csv_rows[0].query.title == "晴天"
    assert csv_rows[0].query.request_id == "c1"

    jsonl_path = tmp_path / "songs.jsonl"
    jsonl_path.write_text(
        json.dumps({"title": "夜曲", "artist": "周杰伦", "id": "j1"}, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    _, jsonl_rows = load_batch_rows(jsonl_path)
    assert len(jsonl_rows) == 1
    assert jsonl_rows[0].query.artist == "周杰伦"
    assert jsonl_rows[0].query.request_id == "j1"

    with pytest.raises(ValueError, match="不能覆盖"):
        cfg = IngestorConfig(db_path=tmp_path / "db.sqlite3")
        with FanqieIngestor(
            cfg, verifier=PublicPageVerifier(fetch=lambda _: ""), locator=_StubLocator()
        ) as ing:
            run_batch_file(ing, tmp_path / "x.xlsx", output_xlsx=tmp_path / "x.xlsx")


@pytest.mark.skipif(not _REAL_MONDAY_XLSX.is_file(), reason="real Monday workbook not present")
def test_real_monday_workbook_parses_all_1976_rows_readonly() -> None:
    batch_key, rows = load_batch_rows(_REAL_MONDAY_XLSX)
    assert len(batch_key) == 24
    assert len(rows) == 1976
    assert rows[0].query.title == "幸福来的时候慢一点"
    assert rows[0].query.artist == "盐城黑大帅"
    assert rows[0].query.known_book_id is None


def test_batch_circuit_breaker_on_consecutive_errors_and_captcha(tmp_path: Path) -> None:
    class _ErrLocator:
        def __init__(self, code: str) -> None:
            self.code = code
            self.calls = 0

        def locate(self, _query: SongQuery) -> list[Candidate]:
            self.calls += 1
            raise IngestorError("blocked", error_code=self.code)

        def close(self) -> None:
            return None

    csv_path = tmp_path / "six.csv"
    lines = ["title,artist\n", *[f"歌{i},歌手{i}\n" for i in range(1, 7)]]
    csv_path.write_text("".join(lines), encoding="utf-8")

    # 3 consecutive network errors -> abort after row 3 of 6
    net_loc = _ErrLocator("search_network_error")
    cfg = IngestorConfig(
        db_path=tmp_path / "cb1.sqlite3",
        verify_public_page=False,
        max_consecutive_errors=3,
    )
    out_jsonl = tmp_path / "cb1.jsonl"
    with FanqieIngestor(cfg, locator=net_loc) as ing:
        summary = run_batch_file(ing, csv_path, output_jsonl=out_jsonl)
    assert net_loc.calls == 3
    assert summary.processed_now == 3
    assert summary.error == 3
    assert summary.aborted is True
    assert summary.abort_reason is not None and "连续 3 次" in summary.abort_reason
    assert len(out_jsonl.read_text("utf-8").splitlines()) == 3

    # Captcha aborts IMMEDIATELY on row 1
    cap_loc = _ErrLocator("search_verification_required")
    cfg2 = IngestorConfig(
        db_path=tmp_path / "cb2.sqlite3",
        verify_public_page=False,
        max_consecutive_errors=3,
    )
    with FanqieIngestor(cfg2, locator=cap_loc) as ing:
        summary2 = run_batch_file(ing, csv_path)
    assert cap_loc.calls == 1
    assert summary2.processed_now == 1
    assert summary2.aborted is True
    assert summary2.abort_reason is not None and "人机验证" in summary2.abort_reason
