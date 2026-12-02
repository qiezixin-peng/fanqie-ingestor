from __future__ import annotations

from pathlib import Path

from fanqie_ingestor.links import normalize_track_url
from fanqie_ingestor.models import AlignResult, AlignStatus, Candidate, SongQuery
from fanqie_ingestor.store import IngestStore


def test_store_aligned_authors_tracks_and_batches(tmp_path: Path) -> None:
    db_path = tmp_path / "ingest.sqlite3"
    store = IngestStore(db_path)
    store.initialize()
    try:
        query = SongQuery(title="底线", artist="桃之幺幺", request_id="r1")
        assert store.get_aligned(query) is None

        book_id = "7707950582270951234"
        author_id = "7707950582270956825"
        aligned = AlignResult(
            request_id="r1",
            query_title="底线",
            query_artist="桃之幺幺",
            status=AlignStatus.ALIGNED,
            book_id=book_id,
            track_url=normalize_track_url(book_id),
            author_id=author_id,
            matched_title="底线",
            matched_artist="桃之幺幺",
            confidence=0.95,
            match_source="android_app",
            reason="ok",
        )
        store.save_aligned(query, aligned)
        cached = store.get_aligned(query)
        assert cached is not None
        assert cached.book_id == book_id
        assert cached.match_source == "cache"
        assert cached.author_id == author_id

        store.upsert_author(
            author_id, artist_name="桃之幺幺", note="android-auto", mark_synced=True
        )
        assert store.find_author_ids("桃之幺幺") == [author_id]

        # Higher priority preserves metadata over lower priority updates
        store.upsert_public_tracks(
            [Candidate(book_id=book_id, title="底线", artist="桃之幺幺", author_id=author_id)],
            source_kind="verified",
            priority=10,
        )
        store.upsert_public_tracks(
            [Candidate(book_id=book_id, title="WrongTitle", artist="Other")],
            source_kind="recommend",
            priority=1,
        )
        found = store.search_public_tracks(query)
        assert len(found) == 1
        assert found[0].title == "底线"

        store.save_batch_item("batch-1", "row:2", aligned)
        restored = store.get_batch_item("batch-1", "row:2")
        assert restored is not None
        assert restored.book_id == book_id
        assert len(store.list_batch_items("batch-1")) == 1
        assert store.stats() == {
            "aligned_mappings": 1,
            "public_authors": 1,
            "public_tracks": 1,
            "batch_items": 1,
        }
        assert len(store.export_aligned_mappings()) == 1
    finally:
        store.close()
