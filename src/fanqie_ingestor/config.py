from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from pathlib import Path

from .guard import parse_allow_sources

_VALID_LOCATOR_MODES = frozenset({"local_android", "remote_http", "catalog_only"})
_VALID_ANDROID_EXTRACT_MODES = frozenset({"frida", "share_link"})


@dataclass(frozen=True, slots=True)
class AndroidConfig:
    package_name: str = "com.xs.fm.lite"
    activity_name: str = "com.dragon.read.pages.splash.SplashActivity"
    adb_executable: str = "adb"
    adb_serial: str | None = None
    extract_mode: str = "frida"
    frida_device_id: str | None = None
    persistent: bool = True
    app_start_seconds: float = 4.0
    search_page_seconds: float = 3.0
    search_results_seconds: float = 10.0
    fallback_search_seconds: float = 5.0
    result_open_seconds: float = 4.0
    share_timeout_seconds: float = 6.0
    book_id_timeout_seconds: float = 10.0
    book_id_settle_seconds: float = 6.0
    poll_interval_seconds: float = 0.4
    metadata_timeout_seconds: float = 1.5
    cache_clean_every: int = 25
    app_restart_every: int = 40
    blind_tap_fallback: bool = False

    @classmethod
    def from_env(cls) -> AndroidConfig:
        extract_mode = (
            os.environ.get("FANQIE_ANDROID_EXTRACT_MODE", "frida").strip().casefold() or "frida"
        )
        if extract_mode not in _VALID_ANDROID_EXTRACT_MODES:
            raise ValueError(f"不支持的 Android 提取模式: {extract_mode}")
        return cls(
            package_name=os.environ.get("FANQIE_ANDROID_PACKAGE", "com.xs.fm.lite"),
            activity_name=os.environ.get(
                "FANQIE_ANDROID_ACTIVITY",
                "com.dragon.read.pages.splash.SplashActivity",
            ),
            adb_executable=os.environ.get("FANQIE_ANDROID_ADB_PATH", "adb"),
            adb_serial=os.environ.get("FANQIE_ANDROID_ADB_SERIAL") or None,
            extract_mode=extract_mode,
            frida_device_id=os.environ.get("FANQIE_ANDROID_FRIDA_DEVICE_ID") or None,
            persistent=_env_bool("FANQIE_ANDROID_PERSISTENT", True),
            app_start_seconds=_env_positive_float(
                "FANQIE_ANDROID_APP_START_SECONDS", 4.0
            ),
            search_page_seconds=_env_positive_float(
                "FANQIE_ANDROID_SEARCH_PAGE_SECONDS", 3.0
            ),
            search_results_seconds=_env_positive_float(
                "FANQIE_ANDROID_SEARCH_RESULTS_SECONDS", 10.0
            ),
            fallback_search_seconds=_env_positive_float(
                "FANQIE_ANDROID_FALLBACK_SEARCH_SECONDS", 5.0
            ),
            result_open_seconds=_env_positive_float(
                "FANQIE_ANDROID_RESULT_OPEN_SECONDS", 4.0
            ),
            share_timeout_seconds=_env_positive_float(
                "FANQIE_ANDROID_SHARE_TIMEOUT_SECONDS", 6.0
            ),
            book_id_timeout_seconds=_env_positive_float(
                "FANQIE_ANDROID_BOOK_ID_TIMEOUT_SECONDS", 10.0
            ),
            book_id_settle_seconds=_env_positive_float(
                "FANQIE_ANDROID_BOOK_ID_SETTLE_SECONDS", 6.0
            ),
            poll_interval_seconds=_env_positive_float(
                "FANQIE_ANDROID_POLL_INTERVAL_SECONDS", 0.4
            ),
            metadata_timeout_seconds=_env_non_negative_float(
                "FANQIE_ANDROID_METADATA_TIMEOUT_SECONDS", 1.5
            ),
            cache_clean_every=_env_int(
                "FANQIE_ANDROID_CACHE_CLEAN_EVERY", 25, minimum=0, maximum=1000
            ),
            app_restart_every=_env_int(
                "FANQIE_ANDROID_APP_RESTART_EVERY", 40, minimum=0, maximum=1000
            ),
            blind_tap_fallback=_env_bool("FANQIE_ANDROID_BLIND_TAP_FALLBACK", False),
        )


@dataclass(frozen=True, slots=True)
class IngestorConfig:
    db_path: Path = field(default_factory=lambda: Path("./data/fanqie-ingestor.sqlite3"))
    bind_host: str = "127.0.0.1"
    bind_port: int = 8775
    server_token: str = ""
    verify_public_page: bool = True
    min_request_interval_seconds: float = 1.5
    request_timeout_seconds: float = 20.0
    request_max_retries: int = 2
    request_retry_backoff_seconds: float = 1.5
    page_cache_ttl_seconds: float = 60.0
    author_sync_ttl_seconds: float = 300.0
    http_trust_env: bool = False
    locator_mode: str = "local_android"
    remote_url: str | None = None
    remote_token: str = ""
    remote_timeout_seconds: float = 45.0
    start_cmd: str | None = None
    stop_cmd: str | None = None
    idle_stop_seconds: float = 0.0
    stop_on_close: bool = False
    max_consecutive_errors: int = 3
    min_locate_interval_seconds: float = 0.0
    align_lock_timeout_seconds: float = 5.0
    circuit_cooldown_seconds: float = 0.0
    miss_cache_ttl_seconds: float = 600.0
    runtime_cmd_timeout_seconds: float = 180.0
    allow_sources: tuple[str, ...] = ()
    android: AndroidConfig = field(default_factory=AndroidConfig)

    @classmethod
    def from_env(cls) -> IngestorConfig:
        mode = (
            os.environ.get("FANQIE_INGEST_LOCATOR_MODE", "").strip().casefold()
            or (
                "remote_http"
                if (
                    os.environ.get("FANQIE_INGEST_REMOTE_URL")
                    or os.environ.get("FANQIE_RESOLVER_URL")
                )
                else "local_android"
            )
        )
        if mode not in _VALID_LOCATOR_MODES:
            raise ValueError(f"不支持的定位模式: {mode}")
        remote_url = (
            os.environ.get("FANQIE_INGEST_REMOTE_URL")
            or os.environ.get("FANQIE_RESOLVER_URL")
            or ""
        ).strip() or None
        remote_token = (
            os.environ.get("FANQIE_INGEST_REMOTE_TOKEN")
            or os.environ.get("FANQIE_RESOLVER_TOKEN")
            or ""
        ).strip()
        server_token = (
            os.environ.get("FANQIE_INGEST_TOKEN")
            or os.environ.get("FANQIE_RESOLVER_TOKEN")
            or ""
        ).strip()
        raw_sources = os.environ.get("FANQIE_INGEST_ALLOW_SOURCES", "").strip()
        parse_allow_sources(raw_sources)
        allow_sources = tuple(part.strip() for part in raw_sources.split(",") if part.strip())
        return cls(
            db_path=Path(
                os.environ.get("FANQIE_INGEST_DB_PATH", "./data/fanqie-ingestor.sqlite3")
            ),
            bind_host=os.environ.get("FANQIE_INGEST_HOST", "127.0.0.1"),
            bind_port=_env_int("FANQIE_INGEST_PORT", 8775, minimum=1, maximum=65535),
            server_token=server_token,
            verify_public_page=_env_bool("FANQIE_INGEST_VERIFY_PUBLIC_PAGE", True),
            min_request_interval_seconds=_env_non_negative_float(
                "FANQIE_INGEST_MIN_INTERVAL_SECONDS", 1.5
            ),
            request_timeout_seconds=_env_positive_float(
                "FANQIE_INGEST_REQUEST_TIMEOUT_SECONDS", 20.0
            ),
            request_max_retries=_env_int(
                "FANQIE_INGEST_REQUEST_MAX_RETRIES", 2, minimum=0, maximum=10
            ),
            request_retry_backoff_seconds=_env_non_negative_float(
                "FANQIE_INGEST_REQUEST_RETRY_BACKOFF_SECONDS", 1.5
            ),
            page_cache_ttl_seconds=_env_non_negative_float(
                "FANQIE_INGEST_PAGE_CACHE_TTL_SECONDS", 60.0
            ),
            author_sync_ttl_seconds=_env_non_negative_float(
                "FANQIE_INGEST_AUTHOR_SYNC_TTL_SECONDS", 300.0
            ),
            http_trust_env=_env_bool("FANQIE_INGEST_HTTP_TRUST_ENV", False),
            locator_mode=mode,
            remote_url=remote_url,
            remote_token=remote_token,
            remote_timeout_seconds=_env_positive_float(
                "FANQIE_INGEST_REMOTE_TIMEOUT_SECONDS", 45.0
            ),
            start_cmd=os.environ.get("FANQIE_INGEST_START_CMD", "").strip() or None,
            stop_cmd=os.environ.get("FANQIE_INGEST_STOP_CMD", "").strip() or None,
            idle_stop_seconds=_env_non_negative_float(
                "FANQIE_INGEST_IDLE_STOP_SECONDS", 0.0
            ),
            stop_on_close=_env_bool("FANQIE_INGEST_STOP_ON_CLOSE", False),
            max_consecutive_errors=_env_int(
                "FANQIE_INGEST_MAX_CONSECUTIVE_ERRORS", 3, minimum=0, maximum=1000
            ),
            min_locate_interval_seconds=_env_non_negative_float(
                "FANQIE_INGEST_MIN_LOCATE_INTERVAL_SECONDS", 0.0
            ),
            align_lock_timeout_seconds=_env_non_negative_float(
                "FANQIE_INGEST_LOCK_TIMEOUT_SECONDS", 5.0
            ),
            circuit_cooldown_seconds=_env_non_negative_float(
                "FANQIE_INGEST_CIRCUIT_COOLDOWN_SECONDS", 0.0
            ),
            miss_cache_ttl_seconds=_env_non_negative_float(
                "FANQIE_INGEST_MISS_CACHE_TTL_SECONDS", 600.0
            ),
            runtime_cmd_timeout_seconds=_env_positive_float(
                "FANQIE_INGEST_RUNTIME_CMD_TIMEOUT_SECONDS", 180.0
            ),
            allow_sources=allow_sources,
            android=AndroidConfig.from_env(),
        )


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().casefold()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} 必须是布尔值")


def _env_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} 必须是整数") from exc
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} 必须位于 {minimum}..{maximum}")
    return value


def _env_positive_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} 必须是正数") from exc
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} 必须是正数")
    return value


def _env_non_negative_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} 不能为负数") from exc
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} 不能为负数")
    return value
