from __future__ import annotations

import csv
import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import openpyxl

from .links import is_valid_id
from .matching import normalize
from .models import AlignResult, SongQuery

_TITLE_ALIASES = frozenset(
    {"歌曲名称", "歌曲名", "歌名", "title", "songtitle", "tracktitle", "name"}
)
_ARTIST_ALIASES = frozenset(
    {"歌手", "艺人", "艺人名", "歌手名", "artist", "artists", "trackartist"}
)
_ALBUM_ALIASES = frozenset({"专辑", "专辑名", "album", "albumtitle"})
_VERSION_ALIASES = frozenset({"版本", "演唱版本", "version"})
_BOOK_ID_ALIASES = frozenset({"番茄sid", "番茄bookid", "bookid"})
_FLEX_ID_ALIASES = frozenset({"sid"})
_TRACK_URL_ALIASES = frozenset(
    {"番茄歌曲链接", "番茄音乐链接", "番茄链接", "trackurl", "fanqieurl"}
)
_REQUEST_ID_ALIASES = frozenset(
    {"taskid", "任务id", "monday项目id", "mondayitemid", "requestid", "id"}
)
_EXPORT_HEADERS = ("SID", "番茄歌曲链接", "入库状态", "入库说明")


@dataclass(frozen=True, slots=True)
class BatchRow:
    item_key: str
    sheet_name: str
    row_number: int
    query: SongQuery


def load_batch_rows(path: Path) -> tuple[str, list[BatchRow]]:
    """Load .xlsx, .csv, or .jsonl song lists into normalized BatchRow items."""
    if not path.is_file():
        raise ValueError(f"输入文件不存在: {path}")
    batch_key = hashlib.sha256(path.read_bytes()).hexdigest()[:24]
    suffix = path.suffix.casefold()
    if suffix in {".xlsx", ".xlsm"}:
        return batch_key, _load_xlsx_rows(path)
    if suffix == ".csv":
        return batch_key, _load_csv_rows(path)
    if suffix == ".jsonl":
        return batch_key, _load_jsonl_rows(path)
    raise ValueError(f"不支持的批量文件格式: {path.suffix}")


def write_jsonl(
    destination: Path,
    rows: Sequence[BatchRow],
    results: Sequence[AlignResult | None],
) -> int:
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp = destination.with_name(f"{destination.name}.tmp")
    lines: list[str] = []
    for row, result in zip(rows, results, strict=True):
        if result is None:
            continue
        payload = result.to_dict()
        payload["row_number"] = row.row_number
        payload["sheet_name"] = row.sheet_name
        lines.append(json.dumps(payload, ensure_ascii=False))
    tmp.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    tmp.replace(destination)
    return len(lines)


def write_csv(
    destination: Path,
    rows: Sequence[BatchRow],
    results: Sequence[AlignResult | None],
) -> int:
    destination.parent.mkdir(parents=True, exist_ok=True)
    tmp = destination.with_name(f"{destination.name}.tmp")
    fieldnames = [
        "request_id",
        "sheet_name",
        "row_number",
        "query_title",
        "query_artist",
        "status",
        "book_id",
        "track_url",
        "author_id",
        "matched_title",
        "matched_artist",
        "confidence",
        "match_source",
        "reason",
        "error_code",
    ]
    written = 0
    with tmp.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row, result in zip(rows, results, strict=True):
            if result is None:
                continue
            writer.writerow(
                {
                    "request_id": result.request_id,
                    "sheet_name": row.sheet_name,
                    "row_number": row.row_number,
                    "query_title": result.query_title,
                    "query_artist": result.query_artist,
                    "status": result.status.value,
                    "book_id": result.book_id or "",
                    "track_url": result.track_url or "",
                    "author_id": result.author_id or "",
                    "matched_title": result.matched_title or "",
                    "matched_artist": result.matched_artist or "",
                    "confidence": result.confidence,
                    "match_source": result.match_source or "",
                    "reason": result.reason,
                    "error_code": result.error_code or "",
                }
            )
            written += 1
    tmp.replace(destination)
    return written


def export_aligned_xlsx(
    source_path: Path,
    destination_path: Path,
    rows: Sequence[BatchRow],
    results: Sequence[AlignResult | None],
) -> int:
    """Copy source workbook and write ONLY ingestion columns (never metric columns)."""
    if source_path.resolve() == destination_path.resolve():
        raise ValueError("导出目标不能覆盖原始任务表")
    workbook = openpyxl.load_workbook(source_path)
    written = 0
    try:
        sheet_columns: dict[str, dict[str, int]] = {}
        for row, result in zip(rows, results, strict=True):
            if result is None or row.sheet_name not in workbook.sheetnames:
                continue
            ws = workbook[row.sheet_name]
            col_map = sheet_columns.get(row.sheet_name)
            if col_map is None:
                col_map = _ensure_export_columns(ws)
                sheet_columns[row.sheet_name] = col_map
            if result.book_id:
                ws.cell(row=row.row_number, column=col_map["SID"]).value = result.book_id
            if result.track_url:
                ws.cell(row=row.row_number, column=col_map["番茄歌曲链接"]).value = result.track_url
            ws.cell(row=row.row_number, column=col_map["入库状态"]).value = result.status.value
            ws.cell(row=row.row_number, column=col_map["入库说明"]).value = result.reason
            written += 1
        destination_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = destination_path.with_name(
            f"{destination_path.stem}.tmp{destination_path.suffix}"
        )
        workbook.save(tmp)
        tmp.replace(destination_path)
    finally:
        workbook.close()
    return written


def _load_xlsx_rows(path: Path) -> list[BatchRow]:
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    rows: list[BatchRow] = []
    matched_sheets = 0
    try:
        for ws in workbook.worksheets:
            found = _find_xlsx_header_row(ws)
            if found is None:
                continue
            matched_sheets += 1
            header_row, headers = found
            col_map = _map_header_indices(headers)
            for row_num, values in enumerate(
                ws.iter_rows(min_row=header_row + 1, values_only=True), header_row + 1
            ):
                if not any(v not in (None, "") for v in values):
                    continue
                row_dict = {
                    headers[i]: values[i] if i < len(values) else None
                    for i in range(len(headers))
                    if headers[i]
                }
                query = _row_to_query(row_dict, col_map, default_request_id=f"{ws.title}:{row_num}")
                rows.append(BatchRow(f"{ws.title}:{row_num}", ws.title, row_num, query))
    finally:
        workbook.close()
    if matched_sheets == 0:
        raise ValueError("表格中未找到包含歌名与歌手表头的有效工作表")
    return rows


def _load_csv_rows(path: Path) -> list[BatchRow]:
    rows: list[BatchRow] = []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        headers = [str(h or "").strip() for h in (reader.fieldnames or ())]
        col_map = _map_header_indices(headers)
        for row_num, raw in enumerate(reader, 2):
            if not any(v not in (None, "") for v in raw.values()):
                continue
            cleaned = {str(k or "").strip(): v for k, v in raw.items()}
            query = _row_to_query(cleaned, col_map, default_request_id=f"csv:{row_num}")
            rows.append(BatchRow(f"csv:{row_num}", "csv", row_num, query))
    return rows


def _load_jsonl_rows(path: Path) -> list[BatchRow]:
    rows: list[BatchRow] = []
    for row_num, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw_line.strip()
        if not line:
            continue
        payload = json.loads(line)
        if not isinstance(payload, dict):
            continue
        col_map = _map_header_indices([str(k) for k in payload])
        query = _row_to_query(
            {str(k): v for k, v in payload.items()}, col_map, default_request_id=f"jsonl:{row_num}"
        )
        rows.append(BatchRow(f"jsonl:{row_num}", "jsonl", row_num, query))
    return rows


def _find_xlsx_header_row(ws: Any) -> tuple[int, list[str]] | None:
    for row_num, values in enumerate(ws.iter_rows(max_row=20, values_only=True), 1):
        headers = [str(v).strip() if v is not None else "" for v in values]
        col_map = _map_header_indices(headers)
        if "title" in col_map and "artist" in col_map:
            return row_num, headers
    return None


def _ensure_export_columns(ws: Any) -> dict[str, int]:
    header_row = 1
    existing_headers: list[str] = []
    for row_num, values in enumerate(ws.iter_rows(max_row=20, values_only=True), 1):
        headers = [str(v).strip() if v is not None else "" for v in values]
        col_map = _map_header_indices(headers)
        if "title" in col_map and "artist" in col_map:
            header_row = row_num
            existing_headers = headers
            break
    by_norm = {normalize(h): idx + 1 for idx, h in enumerate(existing_headers) if h}
    next_col = len(existing_headers) + 1
    result: dict[str, int] = {}
    for target in _EXPORT_HEADERS:
        norm = normalize(target)
        if norm in by_norm:
            result[target] = by_norm[norm]
        else:
            ws.cell(row=header_row, column=next_col).value = target
            result[target] = next_col
            next_col += 1
    return result


def _map_header_indices(headers: Sequence[str]) -> dict[str, str]:
    mapped: dict[str, str] = {}
    for header in headers:
        norm = normalize(header)
        if not norm:
            continue
        if norm in _TITLE_ALIASES and "title" not in mapped:
            mapped["title"] = header
        elif norm in _ARTIST_ALIASES and "artist" not in mapped:
            mapped["artist"] = header
        elif norm in _ALBUM_ALIASES and "album" not in mapped:
            mapped["album"] = header
        elif norm in _VERSION_ALIASES and "version" not in mapped:
            mapped["version"] = header
        elif norm in _BOOK_ID_ALIASES and "known_book_id" not in mapped:
            mapped["known_book_id"] = header
        elif norm in _FLEX_ID_ALIASES and "flex_sid" not in mapped:
            mapped["flex_sid"] = header
        elif norm in _TRACK_URL_ALIASES and "known_track_url" not in mapped:
            mapped["known_track_url"] = header
        elif norm in _REQUEST_ID_ALIASES and "request_id" not in mapped:
            mapped["request_id"] = header
    return mapped


def _row_to_query(
    row: dict[str, Any], col_map: dict[str, str], *, default_request_id: str
) -> SongQuery:
    title = _cell_str(row.get(col_map["title"])) if "title" in col_map else ""
    artist = _cell_str(row.get(col_map["artist"])) if "artist" in col_map else ""
    album = (_cell_str(row.get(col_map["album"])) or None) if "album" in col_map else None
    version = (_cell_str(row.get(col_map["version"])) or None) if "version" in col_map else None
    req_id = (
        _cell_str(row.get(col_map["request_id"])) if "request_id" in col_map else ""
    ) or default_request_id
    known_id = (
        _cell_str(row.get(col_map["known_book_id"])) or None
        if "known_book_id" in col_map
        else None
    )
    if known_id is None and "flex_sid" in col_map:
        flex = _cell_str(row.get(col_map["flex_sid"]))
        if is_valid_id(flex):
            known_id = flex
    known_url = (
        _cell_str(row.get(col_map["known_track_url"])) or None
        if "known_track_url" in col_map
        else None
    )
    return SongQuery(
        title=title,
        artist=artist,
        request_id=req_id,
        album=album,
        version=version,
        known_book_id=known_id,
        known_track_url=known_url,
    )


def _cell_str(value: Any) -> str:
    return "" if value is None else str(value).strip()
