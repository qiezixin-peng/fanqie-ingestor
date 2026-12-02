from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .links import is_valid_id
from .matching import MIN_CANDIDATE_CONFIDENCE, assess_candidate, normalize, query_cache_key
from .models import AlignResult, Candidate, SongQuery, VerifiedTrack
from .store_schema import SCHEMA_SQL, cached_row_to_result, opt_str, result_from_json, utc_now_iso


class IngestStore:
    """SQLite persistence strictly scoped to alignment mappings and public track cache."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=5000")

    def initialize(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(SCHEMA_SQL)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_aligned(self, query: SongQuery) -> AlignResult | None:
        key = query_cache_key(query.title, query.artist, query.version)
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM aligned_mappings WHERE cache_key = ?", (key,)
            ).fetchone()
        if row is None:
            return None
        return cached_row_to_result(
            row,
            request_id=query.request_id,
            query_title=query.title,
            query_artist=query.artist,
        )

    def save_aligned(self, query: SongQuery, result: AlignResult) -> None:
        if not result.book_id or not result.track_url:
            raise ValueError("只能缓存已确认的 book_id 和 track_url")
        key = query_cache_key(query.title, query.artist, query.version)
        now = utc_now_iso()
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO aligned_mappings (
                    cache_key, title, artist, version, book_id, track_url,
                    author_id, matched_title, matched_artist, matched_album,
                    matched_version, confidence, match_source, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    book_id = excluded.book_id,
                    track_url = excluded.track_url,
                    author_id = COALESCE(excluded.author_id, aligned_mappings.author_id),
                    matched_title = excluded.matched_title,
                    matched_artist = excluded.matched_artist,
                    matched_album = COALESCE(
                        excluded.matched_album, aligned_mappings.matched_album
                    ),
                    matched_version = COALESCE(
                        excluded.matched_version, aligned_mappings.matched_version
                    ),
                    confidence = excluded.confidence,
                    match_source = excluded.match_source,
                    updated_at = excluded.updated_at
                """,
                (
                    key,
                    query.title.strip(),
                    query.artist.strip(),
                    query.version,
                    result.book_id,
                    result.track_url,
                    result.author_id,
                    result.matched_title or query.title.strip(),
                    result.matched_artist or query.artist.strip(),
                    result.matched_album,
                    result.matched_version,
                    float(result.confidence),
                    result.match_source or "unknown",
                    now,
                ),
            )

    def upsert_author(
        self,
        author_id: str,
        *,
        artist_name: str | None = None,
        note: str | None = None,
        has_more: bool | None = None,
        mark_synced: bool = False,
    ) -> None:
        if not is_valid_id(author_id):
            return
        now = utc_now_iso()
        norm_artist = normalize(artist_name) if artist_name else None
        synced_at = now if mark_synced else None
        has_more_int = int(has_more) if has_more is not None else 0
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO public_authors (
                    author_id, artist_name, normalized_artist, note,
                    has_more, last_synced_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(author_id) DO UPDATE SET
                    artist_name = COALESCE(excluded.artist_name, public_authors.artist_name),
                    normalized_artist = COALESCE(
                        excluded.normalized_artist, public_authors.normalized_artist
                    ),
                    note = COALESCE(excluded.note, public_authors.note),
                    has_more = CASE
                        WHEN ? IS NULL THEN public_authors.has_more
                        ELSE excluded.has_more
                    END,
                    last_synced_at = COALESCE(
                        excluded.last_synced_at, public_authors.last_synced_at
                    ),
                    updated_at = excluded.updated_at
                """,
                (
                    author_id.strip(),
                    artist_name,
                    norm_artist,
                    note,
                    has_more_int,
                    synced_at,
                    now,
                    has_more,
                ),
            )

    def find_author_ids(self, artist: str, *, limit: int = 3) -> list[str]:
        target = normalize(artist)
        if not target:
            return []
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT author_id, normalized_artist
                FROM public_authors
                WHERE normalized_artist IS NOT NULL AND normalized_artist != ''
                """
            ).fetchall()
        exact = [str(r["author_id"]) for r in rows if str(r["normalized_artist"]) == target]
        if exact:
            return exact[:limit]
        partial = [
            str(r["author_id"])
            for r in rows
            if target in str(r["normalized_artist"]) or str(r["normalized_artist"]) in target
        ]
        return partial[:limit]

    def upsert_public_tracks(
        self,
        tracks: Sequence[Candidate],
        *,
        source_kind: str,
        priority: int = 0,
    ) -> int:
        now = utc_now_iso()
        stored = 0
        with self._lock, self._conn:
            for item in tracks:
                if not is_valid_id(item.book_id) or not item.title.strip():
                    continue
                self._conn.execute(
                    """
                    INSERT INTO public_tracks (
                        book_id, title, normalized_title, artist, normalized_artist,
                        album, version, author_id, source_kind, priority, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(book_id) DO UPDATE SET
                        title = CASE
                            WHEN excluded.priority >= public_tracks.priority
                            THEN excluded.title ELSE public_tracks.title
                        END,
                        normalized_title = CASE
                            WHEN excluded.priority >= public_tracks.priority
                            THEN excluded.normalized_title ELSE public_tracks.normalized_title
                        END,
                        artist = CASE
                            WHEN excluded.priority >= public_tracks.priority
                            THEN excluded.artist ELSE public_tracks.artist
                        END,
                        normalized_artist = CASE
                            WHEN excluded.priority >= public_tracks.priority
                            THEN excluded.normalized_artist ELSE public_tracks.normalized_artist
                        END,
                        album = COALESCE(excluded.album, public_tracks.album),
                        version = COALESCE(excluded.version, public_tracks.version),
                        author_id = COALESCE(excluded.author_id, public_tracks.author_id),
                        source_kind = CASE
                            WHEN excluded.priority >= public_tracks.priority
                            THEN excluded.source_kind ELSE public_tracks.source_kind
                        END,
                        priority = MAX(public_tracks.priority, excluded.priority),
                        updated_at = excluded.updated_at
                    """,
                    (
                        item.book_id.strip(),
                        item.title.strip(),
                        normalize(item.title),
                        item.artist.strip(),
                        normalize(item.artist),
                        item.album,
                        item.version,
                        item.author_id,
                        source_kind,
                        priority,
                        now,
                    ),
                )
                stored += 1
        return stored

    def search_public_tracks(self, query: SongQuery, *, limit: int = 10) -> list[Candidate]:
        norm_title = normalize(query.title)
        norm_artist = normalize(query.artist)
        if not norm_title:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM public_tracks WHERE normalized_title = ?",
                (norm_title,),
            ).fetchall()
            if not rows and norm_artist:
                rows = self._conn.execute(
                    "SELECT * FROM public_tracks WHERE normalized_artist = ?",
                    (norm_artist,),
                ).fetchall()
        scored: list[tuple[float, Candidate]] = []
        for row in rows:
            verified = VerifiedTrack(
                book_id=str(row["book_id"]),
                title=str(row["title"]),
                artist=str(row["artist"]),
                album=opt_str(row["album"]),
                version=opt_str(row["version"]),
                author_id=opt_str(row["author_id"]),
            )
            assessment = assess_candidate(query, verified)
            if assessment.confidence < MIN_CANDIDATE_CONFIDENCE:
                continue
            cand = Candidate(
                book_id=verified.book_id,
                title=verified.title,
                artist=verified.artist,
                album=verified.album,
                version=verified.version,
                author_id=verified.author_id,
                source=f"public_catalog:{row['source_kind']}",
                evidence={"catalog_confidence": assessment.confidence},
            )
            scored.append((assessment.confidence, cand))
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [cand for _score, cand in scored[:limit]]

    def get_batch_item(self, batch_key: str, item_key: str) -> AlignResult | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT result_json FROM batch_items WHERE batch_key = ? AND item_key = ?",
                (batch_key, item_key),
            ).fetchone()
        return None if row is None else result_from_json(str(row["result_json"]))

    def save_batch_item(self, batch_key: str, item_key: str, result: AlignResult) -> None:
        now = utc_now_iso()
        serialized = json.dumps(result.to_dict(), ensure_ascii=False)
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO batch_items (
                    batch_key, item_key, request_id, title, artist, status,
                    book_id, track_url, author_id, confidence, match_source,
                    reason, error_code, result_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(batch_key, item_key) DO UPDATE SET
                    status = excluded.status,
                    book_id = excluded.book_id,
                    track_url = excluded.track_url,
                    author_id = excluded.author_id,
                    confidence = excluded.confidence,
                    match_source = excluded.match_source,
                    reason = excluded.reason,
                    error_code = excluded.error_code,
                    result_json = excluded.result_json,
                    updated_at = excluded.updated_at
                """,
                (
                    batch_key,
                    item_key,
                    result.request_id,
                    result.query_title,
                    result.query_artist,
                    result.status.value,
                    result.book_id,
                    result.track_url,
                    result.author_id,
                    float(result.confidence),
                    result.match_source,
                    result.reason,
                    result.error_code,
                    serialized,
                    now,
                ),
            )

    def list_batch_items(self, batch_key: str) -> dict[str, AlignResult]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT item_key, result_json FROM batch_items WHERE batch_key = ?",
                (batch_key,),
            ).fetchall()
        return {str(r["item_key"]): result_from_json(str(r["result_json"])) for r in rows}

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                table: int(self._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                for table in ("aligned_mappings", "public_authors", "public_tracks", "batch_items")
            }

    def export_aligned_mappings(self, *, limit: int = 0) -> list[dict[str, Any]]:
        sql = "SELECT * FROM aligned_mappings ORDER BY updated_at DESC"
        params: tuple[Any, ...] = (limit,) if limit > 0 else ()
        if limit > 0:
            sql += " LIMIT ?"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]
