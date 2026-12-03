from __future__ import annotations

from collections.abc import Sequence

from .links import is_valid_id, normalize_track_url
from .matching import MIN_CANDIDATE_CONFIDENCE, assess_candidate
from .models import (
    AlignResult,
    AlignStatus,
    Candidate,
    EvaluatedCandidate,
    IngestorError,
    MatchAssessment,
    SongQuery,
    VerifiedTrack,
)
from .store import IngestStore
from .verifier import PublicPageVerifier


def evaluate_candidates(
    query: SongQuery,
    raw_candidates: Sequence[Candidate],
    *,
    verifier: PublicPageVerifier,
    store: IngestStore,
    verify_public_page: bool,
    default_source: str,
    min_confidence: float = MIN_CANDIDATE_CONFIDENCE,
    max_items: int = 5,
    assessments_out: list[MatchAssessment] | None = None,
) -> tuple[tuple[EvaluatedCandidate, ...], IngestorError | None]:
    evaluated: list[EvaluatedCandidate] = []
    seen: set[str] = set()
    last_error: IngestorError | None = None
    for cand in raw_candidates:
        book_id = cand.book_id.strip()
        if not is_valid_id(book_id) or book_id in seen:
            continue
        seen.add(book_id)
        if len(seen) > max_items:
            break
        if verify_public_page:
            try:
                verified = verifier.fetch_track(book_id)
            except IngestorError as exc:
                last_error = exc
                continue
            author_id = verified.author_id or cand.author_id
            track = VerifiedTrack(
                book_id=verified.book_id,
                title=verified.title,
                artist=verified.artist,
                album=verified.album,
                version=verified.version,
                genre=verified.genre,
                author_id=author_id,
            )
            store.upsert_public_tracks(
                [
                    Candidate(
                        book_id=track.book_id,
                        title=track.title,
                        artist=track.artist,
                        album=track.album,
                        version=track.version,
                        author_id=track.author_id,
                    )
                ],
                source_kind="verified",
                priority=10,
            )
        else:
            track = VerifiedTrack(
                book_id=book_id,
                title=cand.title,
                artist=cand.artist,
                album=cand.album,
                version=cand.version,
                author_id=cand.author_id,
            )
        assessment = assess_candidate(query, track)
        if assessments_out is not None:
            assessments_out.append(assessment)
        if min_confidence > 0 and assessment.confidence < min_confidence:
            continue
        evaluated.append(
            EvaluatedCandidate(
                book_id=track.book_id,
                track_url=normalize_track_url(track.book_id),
                title=track.title,
                artist=track.artist,
                album=track.album,
                version=track.version,
                author_id=track.author_id,
                confidence=assessment.confidence,
                title_score=assessment.title_score,
                artist_score=assessment.artist_score,
                auto_confirmable=assessment.auto_confirmable,
                source=cand.source or default_source,
                reasons=assessment.reasons,
            )
        )
    evaluated.sort(key=lambda item: (item.auto_confirmable, item.confidence), reverse=True)
    return tuple(evaluated), last_error


def build_aligned_result(
    query: SongQuery,
    top: EvaluatedCandidate,
    candidates: tuple[EvaluatedCandidate, ...],
    *,
    match_source: str,
    reason: str,
) -> AlignResult:
    return AlignResult(
        request_id=query.request_id,
        query_title=query.title,
        query_artist=query.artist,
        status=AlignStatus.ALIGNED,
        book_id=top.book_id,
        track_url=top.track_url,
        author_id=top.author_id,
        matched_title=top.title,
        matched_artist=top.artist,
        matched_album=top.album,
        matched_version=top.version,
        confidence=top.confidence,
        title_score=top.title_score,
        artist_score=top.artist_score,
        match_source=match_source,
        reason=reason,
        reasons=top.reasons,
        candidates=candidates,
    )


def classify_miss_reason(
    assessments: Sequence[MatchAssessment],
    kept: Sequence[EvaluatedCandidate] = (),
) -> str:
    """Summarize why search/catalog candidates did not auto-confirm into a canonical enum."""
    unique_kept_ids = {item.book_id for item in kept}
    if len(unique_kept_ids) >= 2 and kept[0].auto_confirmable:
        return "ambiguous_candidates"
    if any(item.version_conflict for item in assessments) or any(
        "版本词存在冲突" in cand.reasons for cand in kept
    ):
        return "version_mismatch"
    if kept:
        top = kept[0]
        if top.title_score >= 0.98 and top.artist_score < 0.95:
            return "title_ok_singer_mismatch"
        if top.artist_score >= 0.95 and top.title_score < 0.98:
            return "singer_ok_title_mismatch"
        if top.title_score >= 0.85 and top.artist_score < 0.80:
            return "title_ok_singer_mismatch"
        if top.artist_score >= 0.80 and top.title_score < 0.85:
            return "singer_ok_title_mismatch"
        if len(unique_kept_ids) >= 2:
            return "ambiguous_candidates"
        return "no_title_no_singer_match"
    if not assessments:
        return "empty_search"
    if any(item.title_score >= 0.85 and item.artist_score < 0.80 for item in assessments):
        return "title_ok_singer_mismatch"
    if any(item.artist_score >= 0.80 and item.title_score < 0.85 for item in assessments):
        return "singer_ok_title_mismatch"
    return "no_title_no_singer_match"


def needs_review_result(
    query: SongQuery,
    candidates: tuple[EvaluatedCandidate, ...],
    reason: str,
    *,
    miss_reason: str | None = None,
) -> AlignResult:
    top = candidates[0]
    return AlignResult(
        request_id=query.request_id,
        query_title=query.title,
        query_artist=query.artist,
        status=AlignStatus.NEEDS_REVIEW,
        book_id=top.book_id,
        track_url=top.track_url,
        author_id=top.author_id,
        matched_title=top.title,
        matched_artist=top.artist,
        matched_album=top.album,
        matched_version=top.version,
        confidence=top.confidence,
        title_score=top.title_score,
        artist_score=top.artist_score,
        match_source=top.source,
        reason=reason,
        reasons=top.reasons,
        miss_reason=miss_reason,
        candidates=candidates,
    )


def error_result(query: SongQuery, exc: IngestorError) -> AlignResult:
    return AlignResult(
        request_id=query.request_id,
        query_title=query.title,
        query_artist=query.artist,
        status=AlignStatus.ERROR,
        error_code=exc.error_code,
        retryable=exc.retryable,
        reason=str(exc),
    )


def merge_evaluated(
    primary: tuple[EvaluatedCandidate, ...],
    secondary: tuple[EvaluatedCandidate, ...],
) -> tuple[EvaluatedCandidate, ...]:
    by_id: dict[str, EvaluatedCandidate] = {}
    for cand in (*primary, *secondary):
        existing = by_id.get(cand.book_id)
        if existing is None or cand.confidence > existing.confidence:
            by_id[cand.book_id] = cand
    merged = sorted(
        by_id.values(), key=lambda item: (item.auto_confirmable, item.confidence), reverse=True
    )
    return tuple(merged)
