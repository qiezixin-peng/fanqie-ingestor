from __future__ import annotations

import threading
from collections.abc import Callable, Sequence

from .evaluation import (
    build_aligned_result,
    classify_miss_reason,
    error_result,
    evaluate_candidates,
    needs_review_result,
)
from .guard import MissResultCache
from .links import extract_book_id, is_valid_id
from .matching import MIN_CANDIDATE_CONFIDENCE
from .models import (
    AlignResult,
    AlignStatus,
    Candidate,
    EvaluatedCandidate,
    IngestorError,
    MatchAssessment,
    SongQuery,
)
from .store import IngestStore
from .verifier import PublicPageVerifier


class CatalogCoordinator:
    """Handles known-ID verification, public catalog search, author syncing, and persistence."""

    def __init__(
        self,
        *,
        store: IngestStore,
        verifier: PublicPageVerifier,
        miss_cache: MissResultCache,
        verify_public_page: bool,
        author_sync_ttl_seconds: float,
        clock: Callable[[], float],
    ) -> None:
        self.store = store
        self.verifier = verifier
        self.miss_cache = miss_cache
        self.verify_public_page = verify_public_page
        self.author_sync_ttl_seconds = author_sync_ttl_seconds
        self._clock = clock
        self._author_sync_lock = threading.Lock()
        self._author_synced_at: dict[str, float] = {}

    def try_known_identifier(self, query: SongQuery) -> AlignResult | None:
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
            book_id=book_id,
            title=query.title.strip() or book_id,
            artist=query.artist.strip(),
            album=query.album,
            version=query.version,
            source="known_id",
        )
        known_assessments: list[MatchAssessment] = []
        evaluated, verify_err = self.evaluate(
            [seed],
            query,
            "known_id",
            min_confidence=0.0,
            max_items=1,
            assessments_out=known_assessments,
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
                self.persist_aligned(query, res)
            return res
        return needs_review_result(
            query,
            evaluated,
            "已知 ID 公开页校验未达到自动确认阈值",
            miss_reason=classify_miss_reason(known_assessments, evaluated),
        )

    def search_catalog_tier(
        self,
        query: SongQuery,
        *,
        assessments_out: list[MatchAssessment] | None = None,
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
                    author_id,
                    artist_name=author_name or query.artist,
                    has_more=has_more,
                    mark_synced=True,
                )
                self.store.upsert_public_tracks(tracks, source_kind="author", priority=2)
                self._mark_author_synced(author_id)
                synced_any = True
            if synced_any:
                candidates = self.store.search_public_tracks(query)
        if not candidates:
            return (), None
        return self.evaluate(
            candidates, query, "public_catalog", assessments_out=assessments_out
        )

    def evaluate(
        self,
        candidates: Sequence[Candidate],
        query: SongQuery,
        default_source: str,
        *,
        min_confidence: float = MIN_CANDIDATE_CONFIDENCE,
        max_items: int = 5,
        assessments_out: list[MatchAssessment] | None = None,
    ) -> tuple[tuple[EvaluatedCandidate, ...], IngestorError | None]:
        return evaluate_candidates(
            query,
            candidates,
            verifier=self.verifier,
            store=self.store,
            verify_public_page=self.verify_public_page,
            default_source=default_source,
            min_confidence=min_confidence,
            max_items=max_items,
            assessments_out=assessments_out,
        )

    def record_discovered_authors(self, candidates: Sequence[Candidate]) -> None:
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

    def persist_aligned(self, query: SongQuery, result: AlignResult) -> None:
        self.store.save_aligned(query, result)
        self.miss_cache.invalidate(query)
        if result.author_id and is_valid_id(result.author_id):
            self.store.upsert_author(
                result.author_id, artist_name=result.matched_artist or query.artist
            )

    def _is_author_sync_due(self, author_id: str) -> bool:
        if self.author_sync_ttl_seconds <= 0:
            return True
        with self._author_sync_lock:
            last = self._author_synced_at.get(author_id)
            return last is None or (self._clock() - last) >= self.author_sync_ttl_seconds

    def _mark_author_synced(self, author_id: str) -> None:
        with self._author_sync_lock:
            if len(self._author_synced_at) > 1000:
                self._author_synced_at.clear()
            self._author_synced_at[author_id] = self._clock()
