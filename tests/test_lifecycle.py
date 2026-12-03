from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from fanqie_ingestor.config import IngestorConfig
from fanqie_ingestor.engine import FanqieIngestor
from fanqie_ingestor.lifecycle import OnDemandRuntimeManager
from fanqie_ingestor.models import AlignStatus, Candidate, IngestorError, SongQuery
from fanqie_ingestor.verifier import PublicPageVerifier


class _CountingLocator:
    def __init__(self, book_id: str) -> None:
        self.book_id = book_id
        self.closed = 0
        self.queries: list[str] = []

    def locate(self, query: SongQuery) -> list[Candidate]:
        self.queries.append(query.title)
        return [
            Candidate(
                book_id=self.book_id,
                title=query.title,
                artist=query.artist,
                author_id="7707950582270956825",
            )
        ]

    def close(self) -> None:
        self.closed += 1


def _verifier_for(book_id: str, title: str, artist: str) -> PublicPageVerifier:
    def _fetch(url: str) -> str:
        if "/music-author/" in url:
            payload = {
                "loaderData": {
                    "music-author_(author_id)/page": {
                        "pageData": {
                            "author_info": {"author_id": "7707950582270956825", "name": artist},
                            "video_list": [],
                            "has_more": False,
                        }
                    }
                }
            }
            return f"<script>window._ROUTER_DATA = {json.dumps(payload)};</script>"
        payload = {
            "loaderData": {
                "music_(id)/page": {
                    "pageData": {
                        "api_book_info": {
                            "book_id": book_id,
                            "book_name": title,
                            "author": artist,
                        }
                    }
                }
            }
        }
        return f"<script>window._ROUTER_DATA = {json.dumps(payload)};</script>"

    return PublicPageVerifier(fetch=_fetch, min_interval_seconds=0.0)


def test_ondemand_runtime_skips_cache_hits_and_auto_stops_on_idle(tmp_path: Path) -> None:
    events: list[list[str]] = []
    locator = _CountingLocator("7709337678956743705")
    runtime = OnDemandRuntimeManager(
        start_cmd="start-redroid --port 15555",
        stop_cmd="stop-redroid --port 15555",
        idle_stop_seconds=0.08,
        stop_on_close=False,
        on_before_stop=locator.close,
        runner=lambda argv, _timeout: events.append(argv),
    )
    cfg = IngestorConfig(
        db_path=tmp_path / "ingest.sqlite3",
        min_request_interval_seconds=0.0,
        verify_public_page=False,
    )
    with FanqieIngestor(
        cfg,
        verifier=_verifier_for("7709337678956743705", "底线", "桃之幺幺"),
        locator=locator,
        runtime=runtime,
    ) as ingestor:
        # 1) First uncached song starts runtime once
        r1 = ingestor.align_one(SongQuery(title="底线", artist="桃之幺幺"))
        assert r1.status is AlignStatus.ALIGNED
        assert events == [["start-redroid", "--port", "15555"]]
        assert runtime.is_active is True

        # 2) Cached song reuses SQLite and doesn't touch start again
        r1_cached = ingestor.align_one(SongQuery(title="底线", artist="桃之幺幺"))
        assert r1_cached.match_source == "cache"
        assert events == [["start-redroid", "--port", "15555"]]

        # 3) Wait past idle_stop_seconds -> locator closes and runtime stops automatically
        deadline = time.monotonic() + 2.0
        while runtime.is_active and time.monotonic() < deadline:
            time.sleep(0.02)
        assert runtime.is_active is False
        assert locator.closed >= 1
        assert events[-1] == ["stop-redroid", "--port", "15555"]

        # 4) Cache hit while runtime stopped keeps runtime stopped!
        r1_still_cached = ingestor.align_one(SongQuery(title="底线", artist="桃之幺幺"))
        assert r1_still_cached.status is AlignStatus.ALIGNED
        assert runtime.is_active is False
        assert len(events) == 2

        # 5) Another uncached song restarts runtime cleanly
        r2 = ingestor.align_one(SongQuery(title="新歌", artist="某人"))
        assert r2.status is AlignStatus.ALIGNED
        assert events[-1] == ["start-redroid", "--port", "15555"]
        assert runtime.is_active is True

    runtime.stop_now()
    assert runtime.is_active is False


def test_stop_on_close_stops_active_runtime(tmp_path: Path) -> None:
    events: list[list[str]] = []
    locator = _CountingLocator("7709337678956743705")
    runtime = OnDemandRuntimeManager(
        start_cmd="start-redroid",
        stop_cmd="stop-redroid",
        stop_on_close=True,
        on_before_stop=locator.close,
        runner=lambda argv, _timeout: events.append(argv),
    )
    cfg = IngestorConfig(
        db_path=tmp_path / "ingest.sqlite3",
        verify_public_page=False,
    )
    with FanqieIngestor(cfg, locator=locator, runtime=runtime) as ingestor:
        res = ingestor.align_one(SongQuery(title="底线", artist="桃之幺幺"))
        assert res.status is AlignStatus.ALIGNED
        assert runtime.is_active is True
    assert runtime.is_active is False
    assert events == [["start-redroid"], ["stop-redroid"]]


def test_runtime_state_nonblocking_during_slow_start_and_stop() -> None:
    start_entered = threading.Event()
    start_release = threading.Event()
    stop_entered = threading.Event()
    stop_release = threading.Event()
    should_fail = False

    def _runner(argv: list[str], _timeout: float) -> None:
        if argv == ["start-avd"]:
            start_entered.set()
            assert start_release.wait(timeout=5.0)
            if should_fail:
                raise RuntimeError("boot fail")
        elif argv == ["stop-avd"]:
            stop_entered.set()
            assert stop_release.wait(timeout=5.0)

    runtime = OnDemandRuntimeManager(
        start_cmd="start-avd",
        stop_cmd="stop-avd",
        runner=_runner,
    )
    assert runtime.state == "stopped" and runtime.is_active is False

    start_thread = threading.Thread(target=runtime.ensure_started)
    start_thread.start()
    assert start_entered.wait(timeout=3.0)
    t0 = time.monotonic()
    assert runtime.state == "starting"
    assert runtime.is_active is False
    assert (time.monotonic() - t0) < 0.5
    start_release.set()
    start_thread.join(timeout=3.0)
    assert runtime.state == "running" and runtime.is_active is True

    stop_thread = threading.Thread(target=runtime.stop_now)
    stop_thread.start()
    assert stop_entered.wait(timeout=3.0)
    t1 = time.monotonic()
    assert runtime.state == "stopping"
    assert runtime.is_active is False
    assert (time.monotonic() - t1) < 0.5
    stop_release.set()
    stop_thread.join(timeout=3.0)
    assert runtime.state == "stopped" and runtime.is_active is False

    should_fail = True
    start_entered.clear()
    start_release.set()
    with pytest.raises(IngestorError, match="按需启动运行时失败"):
        runtime.ensure_started()
    assert runtime.state == "stopped" and runtime.is_active is False
