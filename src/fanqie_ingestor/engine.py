from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any, Protocol

from .android.http_locator import RemoteHttpLocator
from .android.runner import AndroidLocator
from .android.share_locator import ShareLinkAndroidLocator
from .catalog import CatalogCoordinator
from .config import IngestorConfig
from .evaluation import (
    build_aligned_result,
    classify_miss_reason,
    error_result,
    merge_evaluated,
    needs_review_result,
)
from .guard import AndroidCircuitBreaker, MissResultCache
from .lifecycle import OnDemandRuntimeManager
from .matching import is_unambiguous_match
from .models import (
    AlignResult,
    AlignStatus,
    Candidate,
    EvaluatedCandidate,
    IngestorError,
    MatchAssessment,
    SongQuery,
    VerifiedTrackEvidence,
)
from .store import IngestStore
from .store_schema import utc_now_iso
from .verifier import PublicPageVerifier


class CandidateLocator(Protocol):
    def locate(self, query: SongQuery) -> list[Candidate]: ...
    def close(self) -> None: ...


def _build_locator(config: IngestorConfig) -> CandidateLocator | None:
    if config.locator_mode == "catalog_only":
        return None
    if config.locator_mode == "remote_http":
        if not config.remote_url:
            raise ValueError("locator_mode=remote_http 时必须配置 FANQIE_INGEST_REMOTE_URL")
        return RemoteHttpLocator(
            config.remote_url,
            config.remote_token,
            timeout_seconds=config.remote_timeout_seconds,
            trust_env=config.http_trust_env,
        )
    if config.android.extract_mode == "share_link":
        return ShareLinkAndroidLocator(config.android, http_trust_env=config.http_trust_env)
    return AndroidLocator(config.android)


class FanqieIngestor:
    """Four-tier Fanqie ingestion engine (known ID -> cache -> author catalog -> Android)."""

    def __init__(
        self,
        config: IngestorConfig,
        *,
        store: IngestStore | None = None,
        verifier: PublicPageVerifier | None = None,
        locator: CandidateLocator | None = None,
        runtime: OnDemandRuntimeManager | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self._clock = clock
        self._sleep = sleep
        self._owns_store = store is None
        self.store = store or IngestStore(config.db_path)
        self.store.initialize()
        if verifier is not None:
            self.verifier = verifier
        else:
            self.verifier = PublicPageVerifier(
                timeout_seconds=config.request_timeout_seconds,
                min_interval_seconds=config.min_request_interval_seconds,
                max_retries=config.request_max_retries,
                retry_backoff_seconds=config.request_retry_backoff_seconds,
                page_cache_ttl_seconds=config.page_cache_ttl_seconds,
                trust_env=config.http_trust_env,
                clock=clock,
                on_tracks_discovered=lambda tracks: self.store.upsert_public_tracks(
                    tracks, source_kind="recommend", priority=1
                ),
            )
        self.locator: CandidateLocator | None = (
            locator if locator is not None else _build_locator(config)
        )
        self.android_lock = threading.Lock()
        self.circuit = AndroidCircuitBreaker(
            max_consecutive_errors=config.max_consecutive_errors,
            cooldown_seconds=config.circuit_cooldown_seconds,
            clock=clock,
        )
        self.miss_cache = MissResultCache(
            ttl_seconds=config.miss_cache_ttl_seconds, clock=clock
        )
        self._catalog = CatalogCoordinator(
            store=self.store,
            verifier=self.verifier,
            miss_cache=self.miss_cache,
            verify_public_page=config.verify_public_page,
            author_sync_ttl_seconds=config.author_sync_ttl_seconds,
            clock=clock,
        )
        self.runtime = runtime or OnDemandRuntimeManager(
            start_cmd=config.start_cmd,
            stop_cmd=config.stop_cmd,
            idle_stop_seconds=config.idle_stop_seconds,
            stop_on_close=config.stop_on_close,
            command_timeout_seconds=config.runtime_cmd_timeout_seconds,
            android_lock=self.android_lock,
            on_before_stop=self._close_locator,
        )
        self._last_locate_at: float | None = None
        self._last_locate_utc: str | None = None

    @classmethod
    def from_env(cls, config: IngestorConfig | None = None) -> FanqieIngestor:
        return cls(config or IngestorConfig.from_env())

    def _close_locator(self) -> None:
        if self.locator is not None:
            with contextlib.suppress(Exception):
                self.locator.close()

    def close(self) -> None:
        self._close_locator()
        with contextlib.suppress(Exception):
            self.runtime.close()
        if self._owns_store:
            with contextlib.suppress(Exception):
                self.store.close()

    def __enter__(self) -> FanqieIngestor:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()

    def verify_track(self, book_id: str, *, fresh: bool = False) -> VerifiedTrackEvidence:
        return self.verifier.fetch_track_with_evidence(book_id, fresh=fresh)

    def health_diagnostics(self) -> dict[str, Any]:
        return {
            "busy": self.android_lock.locked(),
            **self.circuit.snapshot(),
            "last_locate_at": self._last_locate_utc,
            "miss_cache_size": self.miss_cache.size(),
        }

    def reset_circuit(self) -> dict[str, Any]:
        return self.circuit.reset()

    def start_runtime(self, *, timeout_seconds: float | None = None) -> None:
        if not self._acquire_android_lock(timeout_seconds):
            raise IngestorError(
                "Android 定位器正忙，请稍后重试", error_code="ingestor_busy", retryable=True
            )
        try:
            self.runtime.ensure_started()
            self.runtime.mark_activity()
        finally:
            self.android_lock.release()

    def stop_runtime(self, *, timeout_seconds: float | None = None) -> None:
        if not self._acquire_android_lock(timeout_seconds):
            raise IngestorError(
                "Android 定位器正忙，请稍后重试", error_code="ingestor_busy", retryable=True
            )
        try:
            self.runtime.stop_now(raise_on_error=True)
        finally:
            self.android_lock.release()

    def align_batch(
        self,
        queries: Sequence[SongQuery],
        *,
        use_cache: bool = True,
        allow_android: bool = True,
        on_progress: Callable[[int, int, AlignResult], object] | None = None,
    ) -> list[AlignResult]:
        total = len(queries)
        results: list[AlignResult] = []
        for idx, query in enumerate(queries, 1):
            result = self.align_one(query, use_cache=use_cache, allow_android=allow_android)
            results.append(result)
            if on_progress is not None:
                on_progress(idx, total, result)
        return results

    def align_one(
        self, query: SongQuery, *, use_cache: bool = True, allow_android: bool = True
    ) -> AlignResult:
        known_result = self._catalog.try_known_identifier(query)
        if known_result is not None:
            return known_result
        if not query.title.strip() or not query.artist.strip():
            return AlignResult(
                request_id=query.request_id, query_title=query.title, query_artist=query.artist,
                status=AlignStatus.ERROR, error_code="invalid_query",
                reason="未提供已知番茄 ID/链接时，歌名和歌手不能为空",
            )
        if use_cache:
            cached = self.store.get_aligned(query)
            if cached is not None:
                return cached

        catalog_cands: tuple[EvaluatedCandidate, ...] = ()
        catalog_err: IngestorError | None = None
        catalog_assessments: list[MatchAssessment] = []
        if use_cache or self.locator is None or not allow_android:
            catalog_cands, catalog_err = self._catalog.search_catalog_tier(
                query, assessments_out=catalog_assessments
            )
            if is_unambiguous_match(catalog_cands):
                result = build_aligned_result(
                    query, catalog_cands[0], catalog_cands,
                    match_source="public_catalog", reason="公开曲库与身份核验命中",
                )
                self._catalog.persist_aligned(query, result)
                return result

        if not allow_android or self.locator is None:
            return self._offline_miss_result(
                query, allow_android, catalog_cands, catalog_err, catalog_assessments
            )

        if use_cache:
            missed = self.miss_cache.get(query)
            if missed is not None:
                return missed
        is_open, open_reason = self.circuit.check_open()
        if is_open:
            return self._circuit_open_result(query, open_reason)
        if not self._acquire_android_lock():
            return AlignResult(
                request_id=query.request_id, query_title=query.title, query_artist=query.artist,
                status=AlignStatus.ERROR, error_code="ingestor_busy", retryable=True,
                reason="Android 定位器正忙，请稍后重试",
            )
        try:
            located, early_result = self._locate_locked(query, use_cache=use_cache)
        finally:
            self.android_lock.release()
        if early_result is not None:
            return early_result

        self._catalog.record_discovered_authors(located)
        locator_assessments: list[MatchAssessment] = []
        locator_cands, verify_err = self._catalog.evaluate(
            located, query, self.config.locator_mode, assessments_out=locator_assessments
        )
        all_assessments = [*locator_assessments, *catalog_assessments]
        merged = merge_evaluated(locator_cands, catalog_cands)
        if not merged:
            if verify_err is not None:
                return error_result(query, verify_err)
            miss_res = AlignResult(
                request_id=query.request_id, query_title=query.title, query_artist=query.artist,
                status=AlignStatus.NOT_FOUND, reason="未在公开曲库或 App 搜索中找到匹配曲目",
                miss_reason=classify_miss_reason(all_assessments),
            )
            self.miss_cache.put(query, miss_res)
            return miss_res
        if is_unambiguous_match(merged):
            top = merged[0]
            result = build_aligned_result(
                query, top, merged, match_source=top.source or self.config.locator_mode,
                reason="App 定位并经公开页核验一致",
            )
            self._catalog.persist_aligned(query, result)
            return result
        review_res = needs_review_result(
            query, merged, "存在候选结果但未满足自动确认条件（标题/歌手偏差或版本冲突）",
            miss_reason=classify_miss_reason(all_assessments, merged),
        )
        self.miss_cache.put(query, review_res)
        return review_res

    def _offline_miss_result(
        self, query: SongQuery, allow_android: bool,
        catalog_cands: tuple[EvaluatedCandidate, ...],
        catalog_err: IngestorError | None,
        catalog_assessments: Sequence[MatchAssessment],
    ) -> AlignResult:
        if catalog_cands:
            return needs_review_result(
                query, catalog_cands, "公开曲库候选需人工复核",
                miss_reason=classify_miss_reason(catalog_assessments, catalog_cands),
            )
        if catalog_err is not None:
            return error_result(query, catalog_err)
        miss = (
            "android_disabled"
            if not allow_android
            else classify_miss_reason(catalog_assessments)
        )
        reason = (
            "已禁用 Android 搜索且未命中公开曲库或缓存"
            if not allow_android
            else "仅曲库模式未命中且未启用定位器"
        )
        return AlignResult(
            request_id=query.request_id, query_title=query.title, query_artist=query.artist,
            status=AlignStatus.NOT_FOUND, reason=reason, miss_reason=miss,
        )

    def _acquire_android_lock(self, timeout_seconds: float | None = None) -> bool:
        wait = (
            self.config.align_lock_timeout_seconds
            if timeout_seconds is None
            else timeout_seconds
        )
        if wait <= 0:
            return self.android_lock.acquire(blocking=False)
        return self.android_lock.acquire(timeout=wait)

    def _circuit_open_result(self, query: SongQuery, open_reason: str) -> AlignResult:
        return AlignResult(
            request_id=query.request_id, query_title=query.title, query_artist=query.artist,
            status=AlignStatus.ERROR, error_code="circuit_open", retryable=False,
            reason=open_reason or "Android 定位熔断已触发，请先处理风险并重置熔断器",
        )

    def _locate_locked(
        self, query: SongQuery, *, use_cache: bool
    ) -> tuple[list[Candidate], AlignResult | None]:
        assert self.locator is not None
        if use_cache:
            cached = self.store.get_aligned(query)
            if cached is not None:
                return [], cached
            missed = self.miss_cache.get(query)
            if missed is not None:
                return [], missed
        is_open, open_reason = self.circuit.check_open()
        if is_open:
            return [], self._circuit_open_result(query, open_reason)
        locate_started = False
        try:
            self.runtime.ensure_started()
            locate_started = True
            interval = self.config.min_locate_interval_seconds
            if interval > 0 and self._last_locate_at is not None:
                wait = interval - (self._clock() - self._last_locate_at)
                if wait > 0:
                    self._sleep(wait)
            located = self.locator.locate(query)
        except IngestorError as exc:
            self.circuit.record_error(exc.error_code, str(exc))
            return [], error_result(query, exc)
        except Exception as exc:
            msg = f"定位器执行异常: {exc}"
            self.circuit.record_error("locator_unexpected_error", msg)
            return [], AlignResult(
                request_id=query.request_id, query_title=query.title, query_artist=query.artist,
                status=AlignStatus.ERROR, error_code="locator_unexpected_error",
                retryable=True, reason=msg,
            )
        finally:
            if locate_started:
                self._last_locate_at = self._clock()
                self._last_locate_utc = utc_now_iso()
            self.runtime.mark_activity()
        self.circuit.record_success()
        return located, None
