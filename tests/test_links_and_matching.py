from __future__ import annotations

import pytest

from fanqie_ingestor.links import (
    extract_author_id,
    extract_book_id,
    is_valid_id,
    normalize_author_url,
    normalize_track_url,
)
from fanqie_ingestor.matching import (
    artist_similarity,
    assess_candidate,
    has_version_conflict,
    is_unambiguous_match,
    strip_search_parentheticals,
)
from fanqie_ingestor.models import EvaluatedCandidate, SongQuery, VerifiedTrack


def test_links_extraction_and_normalization() -> None:
    book_id = "7709337678956743705"
    author_id = "7707950582270956825"
    assert is_valid_id(book_id)
    assert not is_valid_id("abc123")
    assert normalize_track_url(book_id) == f"https://www.novelfm.com/music/{book_id}"
    assert normalize_author_url(author_id) == f"https://www.novelfm.com/music-author/{author_id}"

    assert extract_book_id(book_id) == book_id
    assert extract_book_id(f"听歌推荐 https://m.novelfm.com/music/{book_id}/ 快听") == book_id
    assert (
        extract_book_id(f"https://www.novelfm.com/ug-lite-ssr/pages/music-share?bookId={book_id}")
        == book_id
    )
    assert extract_author_id(f"https://www.novelfm.com/music-author/{author_id}") == author_id

    with pytest.raises(ValueError, match="域名"):
        extract_book_id(f"https://example.com/music/{book_id}")
    with pytest.raises(ValueError, match="冲突"):
        extract_book_id(f"https://www.novelfm.com/music/{book_id}?book_id=7709337678956749999")


def test_artist_similarity_supports_multi_artist_and_reordering() -> None:
    assert artist_similarity("周杰伦 / 梁心颐", "梁心颐、周杰伦") == 1.0
    assert artist_similarity("张三 feat. 李四", "张三/李四") >= 0.95
    assert artist_similarity("晚霞随风", "早霞随风") < 0.9


def test_version_conflict_detection_precision() -> None:
    # Crucial: Fast/Live/DJ variants conflict while unrelated English words never false-trigger
    assert has_version_conflict("释怀比动心更难", "释怀比动心更难 (Fast)")
    assert has_version_conflict("晴天", "晴天Live")
    assert has_version_conflict("底线", "底线 (DJ版)")
    assert has_version_conflict("偏爱", "偏爱（伴奏）")
    assert has_version_conflict("偏爱", "偏爱 (Sped Up)")

    assert not has_version_conflict("Alive", "Alive")
    assert not has_version_conflict("Breakfast", "Breakfast (Album)")
    assert not has_version_conflict("Alive", "Alive (Acoustic)")
    assert not has_version_conflict("晴天 (Live)", "晴天Live")
    assert not has_version_conflict("偏爱 (Sped Up)", "偏爱(SpedUp)")


def test_strip_search_parentheticals() -> None:
    assert strip_search_parentheticals("晴天 (Live)") == "晴天"
    assert strip_search_parentheticals("告白气球（纯享版）(片段)") == "告白气球"
    assert strip_search_parentheticals("夜曲【伴奏】") == "夜曲"
    assert strip_search_parentheticals("(纯音乐)") == "(纯音乐)"


def test_assess_and_unambiguous_match() -> None:
    query = SongQuery(title="舍不得也要说清", artist="晚霞随风")
    exact = VerifiedTrack(
        book_id="7709337678956743705",
        title="舍不得也要说清",
        artist="晚霞随风",
        album="舍不得也要说清",
        author_id="7707950582270956825",
    )
    a1 = assess_candidate(query, exact)
    assert a1.auto_confirmable
    assert a1.confidence >= 0.9

    fast = VerifiedTrack(
        book_id="7709337678956743999",
        title="舍不得也要说清 (Fast)",
        artist="晚霞随风",
    )
    a2 = assess_candidate(query, fast)
    assert not a2.auto_confirmable
    assert a2.version_conflict

    e1 = EvaluatedCandidate(
        book_id=exact.book_id,
        track_url=normalize_track_url(exact.book_id),
        title=exact.title,
        artist=exact.artist,
        album=exact.album,
        version=exact.version,
        author_id=exact.author_id,
        confidence=0.95,
        title_score=1.0,
        artist_score=1.0,
        auto_confirmable=True,
        source="android_app",
    )
    e_close = EvaluatedCandidate(
        book_id="7709337678956743888",
        track_url=normalize_track_url("7709337678956743888"),
        title=exact.title,
        artist=exact.artist,
        album=exact.album,
        version=exact.version,
        author_id=None,
        confidence=0.94,
        title_score=1.0,
        artist_score=1.0,
        auto_confirmable=True,
        source="android_app",
    )
    assert is_unambiguous_match([e1])
    assert is_unambiguous_match([e1, e1])
    assert not is_unambiguous_match([e1, e_close])
