from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .batch_io import (
    BatchRow,
    export_aligned_xlsx,
    load_batch_rows,
    write_csv,
    write_jsonl,
)
from .engine import FanqieIngestor
from .models import AlignResult, AlignStatus

__all__ = [
    "BatchRow",
    "BatchRunSummary",
    "export_aligned_xlsx",
    "load_batch_rows",
    "run_batch_file",
    "write_csv",
    "write_jsonl",
]


@dataclass(frozen=True, slots=True)
class BatchRunSummary:
    batch_key: str
    total_rows: int
    processed_now: int
    reused_from_checkpoint: int
    aligned: int
    needs_review: int
    not_found: int
    error: int
    aborted: bool = False
    abort_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_key": self.batch_key,
            "total_rows": self.total_rows,
            "processed_now": self.processed_now,
            "reused_from_checkpoint": self.reused_from_checkpoint,
            "aligned": self.aligned,
            "needs_review": self.needs_review,
            "not_found": self.not_found,
            "error": self.error,
            "aborted": self.aborted,
            "abort_reason": self.abort_reason,
        }


def run_batch_file(
    ingestor: FanqieIngestor,
    input_path: Path,
    *,
    output_jsonl: Path | None = None,
    output_csv: Path | None = None,
    output_xlsx: Path | None = None,
    limit: int = 0,
    retry_errors: bool = True,
    retry_not_found: bool = False,
    use_cache: bool = True,
    max_consecutive_errors: int | None = None,
    on_progress: Callable[[int, int, AlignResult], object] | None = None,
) -> BatchRunSummary:
    if output_xlsx is not None and input_path.resolve() == output_xlsx.resolve():
        raise ValueError("导出 XLSX 路径不能覆盖原文件")
    batch_key, rows = load_batch_rows(input_path)
    checkpoints = ingestor.store.list_batch_items(batch_key)
    ordered_results: list[AlignResult | None] = []
    processed_now = 0
    reused = 0
    threshold = (
        ingestor.config.max_consecutive_errors
        if max_consecutive_errors is None
        else max_consecutive_errors
    )
    consecutive_errors = 0
    aborted = False
    abort_reason: str | None = None

    for idx, row in enumerate(rows, 1):
        existing = checkpoints.get(row.item_key)
        should_reuse = existing is not None and (
            existing.status in {AlignStatus.ALIGNED, AlignStatus.NEEDS_REVIEW}
            or (existing.status is AlignStatus.NOT_FOUND and not retry_not_found)
            or (existing.status is AlignStatus.ERROR and not retry_errors)
        )

        if should_reuse and existing is not None:
            reused += 1
            ordered_results.append(existing)
            continue

        if limit > 0 and processed_now >= limit:
            ordered_results.append(existing)
            continue

        result = ingestor.align_one(row.query, use_cache=use_cache)
        ingestor.store.save_batch_item(batch_key, row.item_key, result)
        ordered_results.append(result)
        processed_now += 1
        if on_progress is not None:
            on_progress(idx, len(rows), result)

        if result.status is AlignStatus.ERROR:
            consecutive_errors += 1
            if result.error_code == "search_verification_required":
                aborted = True
                abort_reason = f"触发人机验证立即熔断 ({result.reason})"
                break
            if threshold > 0 and consecutive_errors >= threshold:
                detail = result.error_code or result.reason
                aborted = True
                abort_reason = f"连续 {consecutive_errors} 次入库异常触发熔断 (last={detail})"
                break
        else:
            consecutive_errors = 0

    while len(ordered_results) < len(rows):
        rem_row = rows[len(ordered_results)]
        ordered_results.append(checkpoints.get(rem_row.item_key))

    if output_jsonl is not None:
        write_jsonl(output_jsonl, rows, ordered_results)
    if output_csv is not None:
        write_csv(output_csv, rows, ordered_results)
    if output_xlsx is not None:
        if input_path.suffix.casefold() not in {".xlsx", ".xlsm"}:
            raise ValueError("仅支持对 .xlsx/.xlsm 输入文件执行 --output-xlsx 回填")
        export_aligned_xlsx(input_path, output_xlsx, rows, ordered_results)

    completed = [item for item in ordered_results if item is not None]
    return BatchRunSummary(
        batch_key=batch_key,
        total_rows=len(rows),
        processed_now=processed_now,
        reused_from_checkpoint=reused,
        aligned=sum(item.status is AlignStatus.ALIGNED for item in completed),
        needs_review=sum(item.status is AlignStatus.NEEDS_REVIEW for item in completed),
        not_found=sum(item.status is AlignStatus.NOT_FOUND for item in completed),
        error=sum(item.status is AlignStatus.ERROR for item in completed),
        aborted=aborted,
        abort_reason=abort_reason,
    )
