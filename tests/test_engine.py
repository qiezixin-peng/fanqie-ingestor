from __future__ import annotations

import json
from pathlib import Path

from fanqie_ingestor.config import IngestorConfig
from fanqie_ingestor.engine import FanqieIngestor
from fanqie_ingestor.lifecycle import OnDemandRuntimeManager
from fanqie_ingestor.models import AlignStatus, Candidate, IngestorError, SongQuery
from fanqie_ingestor.verifier import PublicPageVerifier


class _FakeLocator:
    def __init__(
        self,
        mapping: dict[str, list[Candidate]] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.mapping = mapping or {}
        self.error = error
        self.calls: list[str] = []

    def locate(self, query: SongQuery) -> list[Candidate]:
        self.calls.append(query.title)
        if self.error is not None:
            raise self.error
        return list(self.mapping.get(query.title, []))

    def close(self) -> None:
        return None


def _page_map_fetcher(
    tracks: dict[str, tuple[str, str, str | None]],
    authors: dict[str, tuple[str, list[tuple[str, str]]]] | None = None,
):
    authors = authors or {}

    def _fetch(url: str) -> str:
        if "/music-author/" in url:
            author_id = url.rsplit("/", 1)[-1]
            artist, items = authors[author_id]
            data = {
                "loaderData": {
                    "music-author_(author_id)/page": {
                        "pageData": {
                            "author_info": {"author_id": author_id, "name": artist},
                            "video_list": [
                                {"book_id": bid, "title": title, "subtitle": artist}
                                for bid, title in items
                            ],
                            "has_more": False,
                        }
                    }
                }
            }
            return f"<script>window._ROUTER_DATA = {json.dumps(data)};</script>"
        book_id = url.rsplit("/", 1)[-1]
        if book_id not in tracks:
            raise IngestorError("404", error_code="public_page_http_error")
        title, artist, author_id = tracks[book_id]
        info: dict[str, object] = {
            "book_id": book_id,
            "book_name": title,
            "author": artist,
        }
        if author_id:
            info["author_id"] = author_id
        data = {"loaderData": {"music_(id)/page": {"pageData": {"api_book_info": info}}}}
        return f"<script>window._ROUTER_DATA = {json.dumps(data)};</script>"

    return _fetch


def test_engine_four_tier_resolution_and_author_ttl(tmp_path: Path) -> None:
    cfg = IngestorConfig(
        db_path=tmp_path / "ingest.sqlite3",
        min_request_interval_seconds=0.0,
        author_sync_ttl_seconds=300.0,
    )
    now = [10.0]
    b1 = "7709337678956743705"
    b2 = "7709337678956743706"
    a1 = "7707950582270956825"
    verifier = PublicPageVerifier(
        fetch=_page_map_fetcher(
            tracks={b1: ("舍不得也要说清", "晚霞随风", a1), b2: ("歌手另一首", "晚霞随风", a1)},
            authors={a1: ("晚霞随风", [(b2, "歌手另一首")])},
        ),
        min_interval_seconds=0.0,
    )
    locator = _FakeLocator(
        mapping={
            "舍不得也要说清": [
                Candidate(book_id=b1, title="舍不得也要说清", artist="晚霞随风", author_id=a1)
            ]
        }
    )
    with FanqieIngestor(
        cfg, verifier=verifier, locator=locator, clock=lambda: now[0]
    ) as ingestor:
        # 1) Misses cache/catalog -> hits Android locator -> discovers author_id & author track
        r1 = ingestor.align_one(SongQuery(title="舍不得也要说清", artist="晚霞随风"))
        assert r1.status is AlignStatus.ALIGNED
        assert r1.book_id == b1
        assert r1.track_url == f"https://www.novelfm.com/music/{b1}"
        assert r1.author_id == a1
        assert len(locator.calls) == 1

        # 2) Repeat song hits Tier 0b cache -> zero locator call
        r1_cached = ingestor.align_one(SongQuery(title="舍不得也要说清", artist="晚霞随风"))
        assert r1_cached.status is AlignStatus.ALIGNED
        assert r1_cached.match_source == "cache"
        assert len(locator.calls) == 1

        # 3) Second song from synced author hits Tier 1 public_catalog -> zero locator call!
        r2 = ingestor.align_one(SongQuery(title="歌手另一首", artist="晚霞随风"))
        assert r2.status is AlignStatus.ALIGNED
        assert r2.book_id == b2
        assert r2.match_source == "public_catalog"
        assert len(locator.calls) == 1


def test_engine_known_id_version_guard_and_error_isolation(tmp_path: Path) -> None:
    cfg = IngestorConfig(db_path=tmp_path / "ingest.sqlite3", min_request_interval_seconds=0.0)
    b_known = "7701111111111111111"
    b_fast = "7701111111111111112"
    verifier = PublicPageVerifier(
        fetch=_page_map_fetcher(
            tracks={
                b_known: ("底线", "桃之幺幺", None),
                b_fast: ("释怀比动心更难 (Fast)", "蜜桃电量", None),
            }
        ),
        min_interval_seconds=0.0,
    )
    locator = _FakeLocator(
        mapping={
            "释怀比动心更难": [
                Candidate(book_id=b_fast, title="释怀比动心更难 (Fast)", artist="蜜桃电量")
            ]
        }
    )
    with FanqieIngestor(cfg, verifier=verifier, locator=locator) as ingestor:
        # Known track URL verifies cleanly
        res_known = ingestor.align_one(
            SongQuery(
                title="底线",
                artist="桃之幺幺",
                known_track_url=f"https://www.novelfm.com/music/{b_known}",
            )
        )
        assert res_known.status is AlignStatus.ALIGNED
        assert res_known.match_source == "known_id"

        # Conflicting known_id vs known_url returns ERROR without raising
        res_conflict = ingestor.align_one(
            SongQuery(
                title="底线",
                artist="桃之幺幺",
                known_book_id=b_known,
                known_track_url=f"https://www.novelfm.com/music/{b_fast}",
            )
        )
        assert res_conflict.status is AlignStatus.ERROR
        assert res_conflict.error_code == "conflicting_known_ids"

        # Fast version returned by locator does NOT auto-confirm -> NEEDS_REVIEW
        res_fast = ingestor.align_one(SongQuery(title="释怀比动心更难", artist="蜜桃电量"))
        assert res_fast.status is AlignStatus.NEEDS_REVIEW
        assert res_fast.book_id == b_fast

    # Failing locator returns ERROR instead of crashing batch
    failing = _FakeLocator(error=IngestorError("adb offline", error_code="locator_adb_failed"))
    with FanqieIngestor(cfg, verifier=verifier, locator=failing) as ingestor:
        results = ingestor.align_batch(
            [SongQuery(title="未知曲", artist="某歌手", request_id="x1")]
        )
        assert len(results) == 1
        assert results[0].status is AlignStatus.ERROR
        assert results[0].error_code == "locator_adb_failed"


def test_engine_polite_pacing_skips_cache_hits(tmp_path: Path) -> None:
    now = [100.0]
    sleeps: list[float] = []
    cfg = IngestorConfig(
        db_path=tmp_path / "pacing.sqlite3",
        verify_public_page=False,
        min_locate_interval_seconds=5.0,
    )
    locator = _FakeLocator(
        mapping={
            "歌A": [Candidate(book_id="7701111111111111111", title="歌A", artist="歌手")],
            "歌B": [Candidate(book_id="7701111111111111112", title="歌B", artist="歌手")],
        }
    )

    def _sleep(sec: float) -> None:
        sleeps.append(sec)
        now[0] += sec

    with FanqieIngestor(
        cfg, locator=locator, clock=lambda: now[0], sleep=_sleep
    ) as ingestor:
        res_a = ingestor.align_one(SongQuery(title="歌A", artist="歌手"))
        assert res_a.status is AlignStatus.ALIGNED
        assert sleeps == []

        # Cache hit does NOT sleep
        assert (
            ingestor.align_one(SongQuery(title="歌A", artist="歌手")).match_source == "cache"
        )
        assert sleeps == []

        # Advance 1.0s then call 2nd uncached locate -> sleeps remaining 4.0s
        now[0] += 1.0
        res_b = ingestor.align_one(SongQuery(title="歌B", artist="歌手"))
        assert res_b.status is AlignStatus.ALIGNED
        assert sleeps == [4.0]


def test_engine_use_cache_false_bypasses_public_catalog_and_wakes_runtime(
    tmp_path: Path,
) -> None:
    events: list[list[str]] = []
    b1 = "7709337678893812761"
    cfg = IngestorConfig(
        db_path=tmp_path / "nocache.sqlite3",
        min_request_interval_seconds=0.0,
        start_cmd="./start.sh",
        stop_cmd="./stop.sh",
    )
    verifier = PublicPageVerifier(
        fetch=_page_map_fetcher(tracks={b1: ("底线", "桃之幺幺", None)}),
        min_interval_seconds=0.0,
    )
    locator = _FakeLocator(
        mapping={"底线": [Candidate(book_id=b1, title="底线", artist="桃之幺幺")]}
    )
    runtime = OnDemandRuntimeManager(
        start_cmd=cfg.start_cmd,
        stop_cmd=cfg.stop_cmd,
        runner=lambda argv, _t: events.append(argv),
    )
    q = SongQuery(title="底线", artist="桃之幺幺")
    with FanqieIngestor(cfg, verifier=verifier, locator=locator, runtime=runtime) as ing:
        # Warm both aligned_mappings and public_tracks, then stop runtime
        first = ing.align_one(q, use_cache=True)
        assert first.status is AlignStatus.ALIGNED and len(locator.calls) == 1
        ing.runtime.stop_now()
        assert ing.runtime.is_active is False
        events.clear()
        locator.calls.clear()

        # Default use_cache=True uses aligned_mappings without waking runtime
        cached = ing.align_one(q, use_cache=True)
        assert cached.match_source == "cache"
        assert events == [] and locator.calls == [] and ing.runtime.is_active is False

        # use_cache=False skips both aligned_mappings and public_tracks, waking runtime + locator
        forced = ing.align_one(q, use_cache=False)
        assert forced.status is AlignStatus.ALIGNED
        assert forced.match_source == "local_android"
        assert events == [["./start.sh"]] and locator.calls == ["底线"]
        assert ing.runtime.is_active is True

    # catalog_only (locator=None) still searches public_tracks even when use_cache=False
    cat_cfg = IngestorConfig(
        db_path=tmp_path / "nocache.sqlite3",
        locator_mode="catalog_only",
        min_request_interval_seconds=0.0,
    )
    with FanqieIngestor(cat_cfg, verifier=verifier) as cat_ing:
        cat_res = cat_ing.align_one(q, use_cache=False)
        assert cat_res.status is AlignStatus.ALIGNED
        assert cat_res.match_source == "public_catalog"
