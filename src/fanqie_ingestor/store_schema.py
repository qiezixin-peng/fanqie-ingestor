from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

from .links import normalize_track_url
from .models import AlignResult, AlignStatus, EvaluatedCandidate

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS aligned_mappings (
    cache_key TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    artist TEXT NOT NULL,
    version TEXT,
    book_id TEXT NOT NULL,
    track_url TEXT NOT NULL,
    author_id TEXT,
    matched_title TEXT NOT NULL,
    matched_artist TEXT NOT NULL,
    matched_album TEXT,
    matched_version TEXT,
    confidence REAL NOT NULL,
    match_source TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS public_authors (
    author_id TEXT PRIMARY KEY,
    artist_name TEXT,
    normalized_artist TEXT,
    note TEXT,
    has_more INTEGER NOT NULL DEFAULT 0,
    last_synced_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS public_tracks (
    book_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    normalized_title TEXT NOT NULL,
    artist TEXT NOT NULL,
    normalized_artist TEXT NOT NULL,
    album TEXT,
    version TEXT,
    author_id TEXT,
    source_kind TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_public_tracks_norm_title
    ON public_tracks(normalized_title);
CREATE INDEX IF NOT EXISTS idx_public_tracks_norm_artist
    ON public_tracks(normalized_artist);
CREATE TABLE IF NOT EXISTS batch_items (
    batch_key TEXT NOT NULL,
    item_key TEXT NOT NULL,
    request_id TEXT NOT NULL,
    title TEXT NOT NULL,
    artist TEXT NOT NULL,
    status TEXT NOT NULL,
    book_id TEXT,
    track_url TEXT,
    author_id TEXT,
    confidence REAL NOT NULL,
    match_source TEXT,
    reason TEXT NOT NULL,
    error_code TEXT,
    result_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (batch_key, item_key)
);
"""


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def opt_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def cached_row_to_result(
    row: sqlite3.Row,
    *,
    request_id: str,
    query_title: str,
    query_artist: str,
) -> AlignResult:
    book_id = str(row["book_id"])
    track_url = str(row["track_url"])
    author_id = opt_str(row["author_id"])
    matched_title = str(row["matched_title"])
    matched_artist = str(row["matched_artist"])
    matched_album = opt_str(row["matched_album"])
    matched_version = opt_str(row["matched_version"])
    confidence = float(row["confidence"])
    cached_candidate = EvaluatedCandidate(
        book_id=book_id,
        track_url=track_url,
        title=matched_title,
        artist=matched_artist,
        album=matched_album,
        version=matched_version,
        author_id=author_id,
        confidence=confidence,
        title_score=1.0,
        artist_score=1.0,
        auto_confirmable=True,
        source="cache",
        reasons=("命中本地对齐缓存",),
    )
    return AlignResult(
        request_id=request_id,
        query_title=query_title,
        query_artist=query_artist,
        status=AlignStatus.ALIGNED,
        book_id=book_id,
        track_url=track_url,
        author_id=author_id,
        matched_title=matched_title,
        matched_artist=matched_artist,
        matched_album=matched_album,
        matched_version=matched_version,
        confidence=confidence,
        title_score=1.0,
        artist_score=1.0,
        match_source="cache",
        reason=f"命中本地对齐缓存 ({row['match_source']})",
        reasons=("命中本地对齐缓存",),
        candidates=(cached_candidate,),
    )


def result_from_json(raw: str) -> AlignResult:
    data = json.loads(raw)
    candidates = tuple(
        EvaluatedCandidate(
            book_id=str(item["book_id"]),
            track_url=str(item.get("track_url") or normalize_track_url(str(item["book_id"]))),
            title=str(item["title"]),
            artist=str(item["artist"]),
            album=item.get("album"),
            version=item.get("version"),
            author_id=item.get("author_id"),
            confidence=float(item.get("confidence", 0.0)),
            title_score=float(item.get("title_score", 0.0)),
            artist_score=float(item.get("artist_score", 0.0)),
            auto_confirmable=bool(item.get("auto_confirmable", False)),
            source=str(item.get("source", "")),
            reasons=tuple(str(r) for r in item.get("reasons", [])),
        )
        for item in data.get("candidates", [])
        if isinstance(item, dict)
    )
    return AlignResult(
        request_id=str(data.get("request_id", "")),
        query_title=str(data.get("query_title", "")),
        query_artist=str(data.get("query_artist", "")),
        status=AlignStatus(str(data["status"])),
        book_id=data.get("book_id"),
        track_url=data.get("track_url"),
        author_id=data.get("author_id"),
        matched_title=data.get("matched_title"),
        matched_artist=data.get("matched_artist"),
        matched_album=data.get("matched_album"),
        matched_version=data.get("matched_version"),
        confidence=float(data.get("confidence", 0.0)),
        title_score=float(data.get("title_score", 0.0)),
        artist_score=float(data.get("artist_score", 0.0)),
        match_source=data.get("match_source"),
        reason=str(data.get("reason", "")),
        reasons=tuple(str(r) for r in data.get("reasons", [])),
        error_code=data.get("error_code"),
        candidates=candidates,
        retryable=bool(data.get("retryable", False)),
        miss_reason=opt_str(data.get("miss_reason")),
    )
