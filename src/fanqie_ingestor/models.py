from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class IngestorError(RuntimeError):
    """Operational error with a stable error code for external callers."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "ingestor_error",
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.retryable = retryable


class AlignStatus(StrEnum):
    ALIGNED = "aligned"
    NEEDS_REVIEW = "needs_review"
    NOT_FOUND = "not_found"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class SongQuery:
    title: str
    artist: str
    request_id: str = ""
    album: str | None = None
    version: str | None = None
    known_book_id: str | None = None
    known_track_url: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Candidate:
    book_id: str
    title: str
    artist: str
    album: str | None = None
    version: str | None = None
    author_id: str | None = None
    source: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class VerifiedTrack:
    """Public identity metadata returned by novelfm.com/music/<book_id>."""

    book_id: str
    title: str
    artist: str
    album: str | None = None
    version: str | None = None
    genre: str | None = None
    author_id: str | None = None


@dataclass(frozen=True, slots=True)
class VerifiedTrackEvidence:
    """Public track verification result with raw HTML digest and cache origin."""

    track: VerifiedTrack
    response_sha256: str
    from_cache: bool


@dataclass(frozen=True, slots=True)
class MatchAssessment:
    confidence: float
    title_score: float
    artist_score: float
    album_score: float
    version_score: float
    auto_confirmable: bool
    version_conflict: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class EvaluatedCandidate:
    book_id: str
    track_url: str
    title: str
    artist: str
    album: str | None
    version: str | None
    author_id: str | None
    confidence: float
    title_score: float
    artist_score: float
    auto_confirmable: bool
    source: str
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "book_id": self.book_id,
            "track_url": self.track_url,
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "version": self.version,
            "author_id": self.author_id,
            "confidence": self.confidence,
            "title_score": self.title_score,
            "artist_score": self.artist_score,
            "auto_confirmable": self.auto_confirmable,
            "source": self.source,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True, slots=True)
class AlignResult:
    request_id: str
    query_title: str
    query_artist: str
    status: AlignStatus
    book_id: str | None = None
    track_url: str | None = None
    author_id: str | None = None
    matched_title: str | None = None
    matched_artist: str | None = None
    matched_album: str | None = None
    matched_version: str | None = None
    confidence: float = 0.0
    title_score: float = 0.0
    artist_score: float = 0.0
    match_source: str | None = None
    reason: str = ""
    reasons: tuple[str, ...] = ()
    error_code: str | None = None
    candidates: tuple[EvaluatedCandidate, ...] = ()
    retryable: bool = False
    miss_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "query_title": self.query_title,
            "query_artist": self.query_artist,
            "status": self.status.value,
            "book_id": self.book_id,
            "track_url": self.track_url,
            "author_id": self.author_id,
            "matched_title": self.matched_title,
            "matched_artist": self.matched_artist,
            "matched_album": self.matched_album,
            "matched_version": self.matched_version,
            "confidence": self.confidence,
            "title_score": self.title_score,
            "artist_score": self.artist_score,
            "match_source": self.match_source,
            "reason": self.reason,
            "reasons": list(self.reasons),
            "error_code": self.error_code,
            "retryable": self.retryable,
            "miss_reason": self.miss_reason,
            "candidates": [item.to_dict() for item in self.candidates],
        }
