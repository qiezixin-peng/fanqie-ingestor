from __future__ import annotations

import json
from dataclasses import fields

from fanqie_ingestor.models import Candidate, VerifiedTrack
from fanqie_ingestor.verifier import PublicPageVerifier


def _track_html(book_id: str, title: str, artist: str, author_id: str) -> str:
    payload = {
        "loaderData": {
            "music_(id)/page": {
                "pageData": {
                    "api_book_info": {
                        "book_id": book_id,
                        "book_name": title,
                        "author": artist,
                        "author_id": author_id,
                        "album_title": f"{title} 专辑",
                        "singing_version_name": "正式版",
                        "genre": "流行",
                        "play_num": 12345,
                        "collect_num": 678,
                    },
                    "recommend_books": [
                        {
                            "book_id": "7701111111111111111",
                            "book_name": "推荐歌",
                            "author": artist,
                            "author_id": author_id,
                        }
                    ],
                }
            }
        }
    }
    return f"<script>window._ROUTER_DATA = {json.dumps(payload, ensure_ascii=False)};</script>"


def _author_html(author_id: str, artist: str) -> str:
    payload = {
        "loaderData": {
            "music-author_(author_id)/page": {
                "pageData": {
                    "author_info": {"author_id": author_id, "name": artist},
                    "video_list": [
                        {
                            "book_id": "7702222222222222222",
                            "title": "作者新歌",
                            "subtitle": f"{artist} · 流行",
                        }
                    ],
                    "has_more": True,
                }
            }
        }
    }
    return f"<script>window._ROUTER_DATA = {json.dumps(payload, ensure_ascii=False)};</script>"


def test_verified_track_has_no_metric_fields() -> None:
    names = {f.name for f in fields(VerifiedTrack)}
    assert "play_num" not in names
    assert "collect_num" not in names


def test_verifier_fetches_caches_and_emits_recommendations() -> None:
    calls: list[str] = []
    discovered: list[Candidate] = []
    book_id = "7709337678956743705"
    author_id = "7707950582270956825"

    def fake_fetch(url: str) -> str:
        calls.append(url)
        if "/music-author/" in url:
            return _author_html(author_id, "晚霞随风")
        return _track_html(book_id, "舍不得也要说清", "晚霞随风", author_id)

    verifier = PublicPageVerifier(
        fetch=fake_fetch,
        min_interval_seconds=0.0,
        page_cache_ttl_seconds=60.0,
        on_tracks_discovered=discovered.extend,
    )
    track = verifier.fetch_track(book_id)
    assert track.book_id == book_id
    assert track.title == "舍不得也要说清"
    assert track.artist == "晚霞随风"
    assert track.author_id == author_id
    assert len(discovered) == 2

    # Second call uses TTL cache
    track2 = verifier.fetch_track(book_id)
    assert track2 == track
    assert len(calls) == 1

    name, author_tracks, has_more = verifier.fetch_author_tracks(author_id)
    assert name == "晚霞随风"
    assert has_more is True
    assert len(author_tracks) == 1
    assert author_tracks[0].book_id == "7702222222222222222"
