from __future__ import annotations

import contextlib
import time
from collections.abc import Callable, Sequence
from typing import Protocol

from .android.http_locator import RemoteHttpLocator
from .android.runner import AndroidLocator
from .android.share_locator import ShareLinkAndroidLocator
from .config import IngestorConfig
from .evaluation import (
    build_aligned_result,
    error_result,
    evaluate_candidates,
    merge_evaluated,
    needs_review_result,
)
from .lifecycle import OnDemandRuntimeManager
from .links import extract_book_id, is_valid_id
from .matching import MIN_CANDIDATE_CONFIDENCE, is_unambiguous_match
from .models import (
    AlignResult,
    AlignStatus,
    Candidate,
    EvaluatedCandidate,
    IngestorError,
    SongQuery,
)
from .store import IngestStore
from .verifier import PublicPageVerifier


class CandidateLocator(Protocol):
    def locate(self, query: SongQuery) -> list[Candidate]: ...
    def close(self) -> None: ...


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
        if locator is not None:
            self.locator: CandidateLocator | None = locator
        elif config.locator_mode == "catalog_only":
            self.locator = None
        elif config.locator_mode == "remote_http":
            if not config.remote_url:
                raise ValueError("locator_mode=remote_http 时必须配置 FANQIE_INGEST_REMOTE_URL")
            self.locator = RemoteHttpLocator(
                config.remote_url,
                config.remote_token,
                timeout_seconds=config.remote_timeout_seconds,
                trust_env=config.http_trust_env,
            )
        elif config.android.extract_mode == "share_link":
            self.locator = ShareLinkAndroidLocator(
                config.android, http_trust_env=config.http_trust_env
            )
        else:
            self.locator = AndroidLocator(config.android)
        self.runtime = runtime or OnDemandRuntimeManager(
            start_cmd=config.start_cmd,
            stop_cmd=config.stop_cmd,
            idle_stop_seconds=config.idle_stop_seconds,
            stop_on_close=config.stop_on_close,
            on_before_stop=self._close_locator,
        )
        self._author_synced_at: dict[str, float] = {}
        self._last_locate_at: float | None = None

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

    def align_batch(
        self,
        queries: Sequence[SongQuery],
        *,
        use_cache: bool = True,
        on_progress: Callable[[int, int, AlignResult], object] | None = None,
    ) -> list[AlignResult]:
        total = len(queries)
        results: list[AlignResult] = []
        for idx, query in enumerate(queries, 1):
            result = self.align_one(query, use_cache=use_cache)
            results.append(result)
            if on_progress is not None:
                on_progress(idx, total, result)
        return results

    def align_one(self, query: SongQuery, *, use_cache: bool = True) -> AlignResult:
        known_result = self._try_known_identifier(query)
        if known_result is not None:
            return known_result
        if not query.title.strip() or not query.artist.strip():
            return AlignResult(
                request_id=query.request_id,
                query_title=query.title,
                query_artist=query.artist,
                status=AlignStatus.ERROR,
                error_code="invalid_query",
                reason="未提供已知番茄 ID/链接时，歌名和歌手不能为空",
            )
        if use_cache:
            cached = self.store.get_aligned(query)
            if cached is not None:
                return cached

        catalog_cands: tuple[EvaluatedCandidate, ...] = ()
        catalog_err: IngestorError | None = None
        if use_cache or self.locator is None:
            catalog_cands, catalog_err = self._search_catalog_tier(query)
            if is_unambiguous_match(catalog_cands):
                result = build_aligned_result(
                    query, catalog_cands[0], catalog_cands,
                    match_source="public_catalog", reason="公开曲库与身份核验命中",
                )
                self._persist_aligned(query, result)
                return result

        if self.locator is None:
            if catalog_cands:
                return needs_review_result(query, catalog_cands, "公开曲库候选需人工复核")
            if catalog_err is not None:
                return error_result(query, catalog_err)
            return AlignResult(
                request_id=query.request_id,
                query_title=query.title,
                query_artist=query.artist,
                status=AlignStatus.NOT_FOUND,
                reason="仅曲库模式未命中且未启用定位器",
            )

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
            return error_result(query, exc)
        except Exception as exc:
            return AlignResult(
                request_id=query.request_id,
                query_title=query.title,
                query_artist=query.artist,
                status=AlignStatus.ERROR,
                error_code="locator_unexpected_error",
                reason=f"定位器执行异常: {exc}",
            )
        finally:
            if locate_started:
                self._last_locate_at = self._clock()
            self.runtime.mark_activity()

        self._record_discovered_authors(located)
        locator_cands, verify_err = self._evaluate(located, query, self.config.locator_mode)
        merged = merge_evaluated(locator_cands, catalog_cands)
        if not merged:
            if verify_err is not None:
                return error_result(query, verify_err)
            return AlignResult(
                request_id=query.request_id,
                query_title=query.title,
                query_artist=query.artist,
                status=AlignStatus.NOT_FOUND,
                reason="未在公开曲库或 App 搜索中找到匹配曲目",
            )
        if is_unambiguous_match(merged):
            top = merged[0]
            result = build_aligned_result(
                query,
                top,
                merged,
                match_source=top.source or self.config.locator_mode,
                reason="App 定位并经公开页核验一致",
            )
            self._persist_aligned(query, result)
            return result
        return needs_review_result(
            query, merged, "存在候选结果但未满足自动确认条件（标题/歌手偏差或版本冲突）"
        )

    def _try_known_identifier(self, query: SongQuery) -> AlignResult | None:
        raw_id = (query.known_book_id or "").strip()
        raw_url = (query.known_track_url or "").strip()
        if not raw_id and not raw_url:
            return None
        try:
            book_from_id = extract_book_id(raw_id) if raw_id else None
            book_from_url = extract_book_id(raw_url) if raw_url else None
        except ValueError as exc:
            return AlignResult(
                request_id=query.request_id,
                query_title=query.title,
                query_artist=query.artist,
                status=AlignStatus.ERROR,
                error_code="invalid_known_identifier",
                reason=str(exc),
            )
        if book_from_id and book_from_url and book_from_id != book_from_url:
            return AlignResult(
                request_id=query.request_id,
                query_title=query.title,
                query_artist=query.artist,
                status=AlignStatus.ERROR,
                error_code="conflicting_known_ids",
                reason="已知 book_id 与链接中的 book_id 不一致",
            )
        book_id = book_from_id or book_from_url
        assert book_id is not None
        seed = Candidate(
            book_id=book_id, title=query.title.strip() or book_id, artist=query.artist.strip(),
            album=query.album, version=query.version, source="known_id",
        )
        evaluated, verify_err = self._evaluate(
            [seed], query, "known_id", min_confidence=0.0, max_items=1
        )
        if not evaluated:
            assert verify_err is not None
            return error_result(query, verify_err)
        top = evaluated[0]
        if not query.title.strip() or not query.artist.strip() or top.auto_confirmable:
            res = build_aligned_result(
                query, top, evaluated, match_source="known_id", reason="已知番茄标识核验通过"
            )
            if query.title.strip() and query.artist.strip():
                self._persist_aligned(query, res)
            return res
        return needs_review_result(query, evaluated, "已知 ID 公开页校验未达到自动确认阈值")

    def _search_catalog_tier(
        self, query: SongQuery
    ) -> tuple[tuple[EvaluatedCandidate, ...], IngestorError | None]:
        candidates = self.store.search_public_tracks(query)
        if not candidates:
            author_ids = self.store.find_author_ids(query.artist, limit=3)
            synced_any = False
            for author_id in author_ids:
                if not self._is_author_sync_due(author_id):
                    continue
                try:
                    author_name, tracks, has_more = self.verifier.fetch_author_tracks(author_id)
                except IngestorError:
                    continue
                self.store.upsert_author(
                    author_id, artist_name=author_name or query.artist,
                    has_more=has_more, mark_synced=True,
                )
                self.store.upsert_public_tracks(tracks, source_kind="author", priority=2)
                self._mark_author_synced(author_id)
                synced_any = True
            if synced_any:
                candidates = self.store.search_public_tracks(query)
        if not candidates:
            return (), None
        return self._evaluate(candidates, query, "public_catalog")

    def _evaluate(
        self,
        candidates: Sequence[Candidate],
        query: SongQuery,
        default_source: str,
        *,
        min_confidence: float = MIN_CANDIDATE_CONFIDENCE,
        max_items: int = 5,
    ) -> tuple[tuple[EvaluatedCandidate, ...], IngestorError | None]:
        return evaluate_candidates(
            query,
            candidates,
            verifier=self.verifier,
            store=self.store,
            verify_public_page=self.config.verify_public_page,
            default_source=default_source,
            min_confidence=min_confidence,
            max_items=max_items,
        )

    def _record_discovered_authors(self, candidates: Sequence[Candidate]) -> None:
        for cand in candidates:
            raw_author = cand.author_id or cand.evidence.get("author_id")
            if not isinstance(raw_author, str) or not is_valid_id(raw_author):
                continue
            author_id = raw_author.strip()
            artist_hint = cand.artist.strip() or None
            self.store.upsert_author(author_id, artist_name=artist_hint, note="android-auto")
            if not self._is_author_sync_due(author_id):
                continue
            try:
                author_name, tracks, has_more = self.verifier.fetch_author_tracks(author_id)
            except IngestorError:
                continue
            self.store.upsert_author(
                author_id,
                artist_name=author_name or artist_hint,
                note="android-auto",
                has_more=has_more,
                mark_synced=True,
            )
            self.store.upsert_public_tracks(tracks, source_kind="author", priority=2)
            self._mark_author_synced(author_id)

    def _is_author_sync_due(self, author_id: str) -> bool:
        if self.config.author_sync_ttl_seconds <= 0:
            return True
        last = self._author_synced_at.get(author_id)
        return last is None or (self._clock() - last) >= self.config.author_sync_ttl_seconds

    def _mark_author_synced(self, author_id: str) -> None:
        if len(self._author_synced_at) > 1000:
            self._author_synced_at.clear()
        self._author_synced_at[author_id] = self._clock()

    def _persist_aligned(self, query: SongQuery, result: AlignResult) -> None:
        self.store.save_aligned(query, result)
        if result.author_id and is_valid_id(result.author_id):
            self.store.upsert_author(
                result.author_id, artist_name=result.matched_artist or query.artist
            )
