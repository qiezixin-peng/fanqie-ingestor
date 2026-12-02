from __future__ import annotations

import argparse
import csv
import importlib.util
import json
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from .android.adb import AdbClient, AdbError
from .android.frida_bridge import FridaBridgeError, probe_frida_device
from .android.http_locator import RemoteHttpLocator
from .batch import run_batch_file
from .config import IngestorConfig
from .engine import FanqieIngestor
from .models import AlignStatus, SongQuery
from .store import IngestStore


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fanqie-ingestor",
        description="番茄音乐独立入库对齐组件（仅对齐 ID/URL，不做指标/媒体采集）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    one = sub.add_parser("align-one", help="单首歌曲入库对齐")
    one.add_argument("--title", default="")
    one.add_argument("--artist", default="")
    one.add_argument("--album")
    one.add_argument("--version")
    one.add_argument("--known-id")
    one.add_argument("--known-url")
    one.add_argument("--request-id", default="")
    one.add_argument("--no-cache", action="store_true")
    one.add_argument("--auto-stop", action="store_true")

    file_cmd = sub.add_parser("align-file", help="批量读取表格/JSONL 并断点续跑入库")
    file_cmd.add_argument("input_path")
    file_cmd.add_argument("--output-xlsx")
    file_cmd.add_argument("--output-jsonl")
    file_cmd.add_argument("--output-csv")
    file_cmd.add_argument("--limit", type=int, default=0)
    file_cmd.add_argument("--retry-errors", action="store_true", default=True)
    file_cmd.add_argument("--no-retry-errors", dest="retry_errors", action="store_false")
    file_cmd.add_argument("--retry-not-found", action="store_true")
    file_cmd.add_argument("--no-cache", action="store_true")
    file_cmd.add_argument("--auto-stop", action="store_true")
    file_cmd.add_argument("--max-consecutive-errors", type=int, default=None)

    serve = sub.add_parser("serve", help="启动 HTTP 入库微服务")
    serve.add_argument("--host")
    serve.add_argument("--port", type=int)

    doc = sub.add_parser("doctor", help="只读检查入库运行环境")
    doc.add_argument("--json", action="store_true", dest="json_output")

    sub.add_parser("stats", help="输出本地对齐缓存与曲库统计")

    exp = sub.add_parser("cache-export", help="导出本地已对齐缓存映射表")
    exp.add_argument("output_path")
    exp.add_argument("--limit", type=int, default=0)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    _configure_utf8()
    args = build_parser().parse_args(argv)
    config = IngestorConfig.from_env()

    if args.command == "serve":
        import uvicorn

        uvicorn.run(
            "fanqie_ingestor.server:create_app",
            factory=True,
            host=args.host or config.bind_host,
            port=args.port or config.bind_port,
        )
        return 0

    if args.command == "doctor":
        checks = run_doctor(config)
        if args.json_output:
            print(json.dumps({"checks": checks}, ensure_ascii=False, indent=2))
        else:
            for item in checks:
                print(f"{str(item['status']).upper()} {item['code']}: {item['message']}")
        return 1 if any(item["status"] == "fail" for item in checks) else 0

    if args.command == "stats":
        store = IngestStore(config.db_path)
        store.initialize()
        try:
            print(json.dumps(store.stats(), ensure_ascii=False, indent=2))
        finally:
            store.close()
        return 0

    if args.command == "cache-export":
        return _export_cache(config, Path(args.output_path), limit=args.limit)

    if args.command == "align-one":
        active_config = replace(config, stop_on_close=True) if args.auto_stop else config
        query = SongQuery(
            title=args.title,
            artist=args.artist,
            request_id=args.request_id,
            album=args.album,
            version=args.version,
            known_book_id=args.known_id,
            known_track_url=args.known_url,
        )
        with FanqieIngestor(active_config) as ingestor:
            result = ingestor.align_one(query, use_cache=not args.no_cache)
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
        return 1 if result.status is AlignStatus.ERROR else 0

    if args.command == "align-file":
        active_config = replace(config, stop_on_close=True) if args.auto_stop else config
        with FanqieIngestor(active_config) as ingestor:
            summary = run_batch_file(
                ingestor,
                Path(args.input_path),
                output_jsonl=Path(args.output_jsonl) if args.output_jsonl else None,
                output_csv=Path(args.output_csv) if args.output_csv else None,
                output_xlsx=Path(args.output_xlsx) if args.output_xlsx else None,
                limit=args.limit,
                retry_errors=args.retry_errors,
                retry_not_found=args.retry_not_found,
                use_cache=not args.no_cache,
                max_consecutive_errors=args.max_consecutive_errors,
            )
        print(json.dumps(summary.to_dict(), ensure_ascii=False, indent=2))
        return 2 if summary.aborted else 0

    return 1


def run_doctor(config: IngestorConfig) -> list[dict[str, str]]:
    checks: list[dict[str, str]] = []
    store = IngestStore(config.db_path)
    try:
        store.initialize()
        stats = store.stats()
        checks.append(
            {
                "status": "ok",
                "code": "sqlite_store",
                "message": f"SQLite 可用 ({config.db_path}), aligned={stats['aligned_mappings']}",
            }
        )
    except Exception as exc:
        checks.append({"status": "fail", "code": "sqlite_store", "message": str(exc)})
    finally:
        store.close()

    token = config.server_token.strip()
    if token and token != "replace-with-a-random-local-token":
        checks.append({"status": "ok", "code": "server_token", "message": "HTTP 令牌已配置"})
    else:
        checks.append(
            {
                "status": "warn",
                "code": "server_token",
                "message": "未配置 FANQIE_INGEST_TOKEN（仅影响 serve 模式）",
            }
        )

    if config.locator_mode == "catalog_only":
        checks.append(
            {"status": "ok", "code": "locator_mode", "message": "catalog_only 仅查询公开曲库与缓存"}
        )
        return checks

    if config.locator_mode == "remote_http":
        if not config.remote_url:
            checks.append(
                {
                    "status": "fail",
                    "code": "remote_locator",
                    "message": "缺少 FANQIE_INGEST_REMOTE_URL",
                }
            )
            return checks
        try:
            payload = RemoteHttpLocator(
                config.remote_url,
                config.remote_token,
                trust_env=config.http_trust_env,
            ).health()
            checks.append(
                {
                    "status": "ok",
                    "code": "remote_locator",
                    "message": f"远程定位服务可达 ({payload.get('status')})",
                }
            )
        except Exception as exc:
            checks.append({"status": "fail", "code": "remote_locator", "message": str(exc)})
        return checks

    if config.android.extract_mode == "share_link":
        checks.append(
            {
                "status": "ok",
                "code": "extract_mode",
                "message": "share_link 零 Frida 模式（无需 frida-server）",
            }
        )
        try:
            state = AdbClient(
                config.android.adb_executable, config.android.adb_serial
            ).device_state()
            checks.append({"status": "ok", "code": "adb_device", "message": f"ADB 在线 ({state})"})
        except AdbError as exc:
            checks.append({"status": "warn", "code": "adb_device", "message": str(exc)})
        return checks

    has_frida = importlib.util.find_spec("frida") is not None
    checks.append(
        {
            "status": "ok" if has_frida else "warn",
            "code": "frida_python",
            "message": "frida Python 包已就绪" if has_frida else "未安装 frida 可选依赖",
        }
    )
    try:
        state = AdbClient(config.android.adb_executable, config.android.adb_serial).device_state()
        checks.append({"status": "ok", "code": "adb_device", "message": f"ADB 在线 ({state})"})
    except AdbError as exc:
        checks.append({"status": "warn", "code": "adb_device", "message": str(exc)})
    if has_frida:
        try:
            dev_name = probe_frida_device(config.android.frida_device_id)
            checks.append(
                {"status": "ok", "code": "frida_device", "message": f"Frida 可达 ({dev_name})"}
            )
        except FridaBridgeError as exc:
            checks.append({"status": "warn", "code": "frida_device", "message": str(exc)})
    return checks


def _export_cache(config: IngestorConfig, output_path: Path, *, limit: int) -> int:
    store = IngestStore(config.db_path)
    store.initialize()
    try:
        rows = store.export_aligned_mappings(limit=limit)
    finally:
        store.close()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    suffix = output_path.suffix.casefold()
    if suffix == ".csv":
        fieldnames = [
            "title",
            "artist",
            "version",
            "book_id",
            "track_url",
            "author_id",
            "matched_title",
            "matched_artist",
            "matched_album",
            "matched_version",
            "confidence",
            "match_source",
            "updated_at",
        ]
        with output_path.open("w", encoding="utf-8-sig", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            for item in rows:
                writer.writerow({k: item.get(k, "") for k in fieldnames})
    elif suffix == ".jsonl":
        lines = [json.dumps(item, ensure_ascii=False) for item in rows]
        output_path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    else:
        output_path.write_text(
            json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    print(json.dumps({"exported": len(rows), "path": str(output_path)}, ensure_ascii=False))
    return 0


def _configure_utf8() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
