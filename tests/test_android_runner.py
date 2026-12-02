from __future__ import annotations

import pytest

from fanqie_ingestor.android import runner
from fanqie_ingestor.android.adb import AdbClient, AdbError
from fanqie_ingestor.android.frida_bridge import (
    AndroidMusicMetadata,
    FridaBridge,
    FridaBridgeError,
    SearchStateError,
)
from fanqie_ingestor.config import AndroidConfig
from fanqie_ingestor.models import IngestorError, SongQuery


class _FakeAdb:
    def __init__(
        self, *, fail_search_deeplink: bool = False, fail_clear_cache: bool = False
    ) -> None:
        self.fail_search_deeplink = fail_search_deeplink
        self.fail_clear_cache = fail_clear_cache
        self.opened_uris: list[str] = []
        self.taps: list[tuple[int, int]] = []
        self.pressed: list[int] = []
        self.cache_cleared: list[str] = []

    def start_app(self, _pkg: str, _act: str) -> bool:
        return False

    def display_size(self) -> tuple[int, int]:
        return (1080, 1920)

    def open_uri(self, uri: str, _pkg: str) -> None:
        self.opened_uris.append(uri)
        if self.fail_search_deeplink and "auto_search=1" in uri:
            raise AdbError("deeplink failed")

    def tap(self, x: int, y: int) -> None:
        self.taps.append((x, y))

    def press(self, code: int) -> None:
        self.pressed.append(code)

    def clear_app_cache(self, package_name: str) -> None:
        self.cache_cleared.append(package_name)
        if self.fail_clear_cache:
            raise AdbError("cache cleanup blocked")


class _FakeBridge:
    def __init__(
        self,
        *,
        find_responses: list[tuple[int, int] | None],
        metadata: AndroidMusicMetadata | None = None,
        metadata_sequence: list[AndroidMusicMetadata | None] | None = None,
        collect_ids: list[str] | None = None,
        current_id_present: bool = True,
        fail_once: bool = False,
    ) -> None:
        self._find_responses = list(find_responses)
        self._metadata = metadata
        self._metadata_sequence = list(metadata_sequence) if metadata_sequence else []
        self._collect_ids = list(collect_ids) if collect_ids else []
        self._current_id_present = current_id_present
        self.fail_once = fail_once
        self.cleared = 0
        self.texts_set: list[str] = []
        self.find_calls: list[tuple[str, str]] = []
        self.metadata_calls: list[str] = []
        self.closed = False

    def connect(self, _timeout: float) -> None:
        return None

    def clear_observed_ids(self) -> None:
        self.cleared += 1

    def set_text(self, value: str) -> None:
        self.texts_set.append(value)

    def find_song(self, title: str, artist: str = "") -> tuple[int, int] | None:
        self.find_calls.append((title, artist))
        if self.fail_once:
            self.fail_once = False
            raise FridaBridgeError("session detached")
        if self._find_responses:
            return self._find_responses.pop(0)
        return None

    def current_book_id(self, _title: str, _artist: str = "") -> str | None:
        if not self._current_id_present:
            return None
        return self._metadata.book_id if self._metadata else None

    def current_metadata(self, book_id: str) -> AndroidMusicMetadata | None:
        self.metadata_calls.append(book_id)
        if self._metadata_sequence:
            return self._metadata_sequence.pop(0)
        return self._metadata

    def collect_book_ids(self, _timeout: float, **_kwargs: object) -> list[str]:
        return list(self._collect_ids)

    def close(self) -> None:
        self.closed = True


def _tiny_config(
    *,
    blind_tap_fallback: bool = False,
    metadata_timeout_seconds: float = 0.2,
    cache_clean_every: int = 25,
) -> AndroidConfig:
    return AndroidConfig(
        persistent=True,
        app_start_seconds=0.01,
        search_page_seconds=0.01,
        search_results_seconds=0.01,
        fallback_search_seconds=0.01,
        result_open_seconds=0.01,
        book_id_timeout_seconds=0.01,
        book_id_settle_seconds=0.01,
        poll_interval_seconds=0.01,
        metadata_timeout_seconds=metadata_timeout_seconds,
        cache_clean_every=cache_clean_every,
        blind_tap_fallback=blind_tap_fallback,
    )


def test_runner_deeplink_and_metadata_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    adb = _FakeAdb()
    meta = AndroidMusicMetadata(
        book_id="7709337678956743705",
        title="舍不得也要说清",
        artist="晚霞随风",
        album_id="7709337678956740001",
        album_title="舍不得",
        version=None,
        author_id="7707950582270956825",
    )
    bridge = _FakeBridge(find_responses=[(300, 420)], metadata=meta)
    monkeypatch.setattr(runner, "AdbClient", lambda *_a, **_kw: adb)
    monkeypatch.setattr(runner, "FridaBridge", lambda *_a, **_kw: bridge)

    locator = runner.AndroidLocator(_tiny_config())
    cands = locator.locate(SongQuery(title="舍不得也要说清", artist="晚霞随风"))
    assert len(cands) == 1
    assert cands[0].book_id == "7709337678956743705"
    assert cands[0].author_id == "7707950582270956825"
    assert cands[0].evidence["method"] == "auto-search-deeplink"
    assert "auto_search=1" in adb.opened_uris[0]
    assert adb.taps == [(300, 420)]
    assert 4 in adb.pressed


def test_runner_tier3_parenthetical_fallback_and_no_blind_tap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adb = _FakeAdb()
    meta = AndroidMusicMetadata(
        book_id="7701111111111111119",
        title="晴天",
        artist="周杰伦",
        album_id=None,
        album_title=None,
        version=None,
        author_id=None,
    )
    # 1st primary search misses UI, 2nd stripped-title fallback matches!
    bridge = _FakeBridge(find_responses=[None, (240, 500)], metadata=meta)
    monkeypatch.setattr(runner, "AdbClient", lambda *_a, **_kw: adb)
    monkeypatch.setattr(runner, "FridaBridge", lambda *_a, **_kw: bridge)

    locator = runner.AndroidLocator(_tiny_config())
    cands = locator.locate(SongQuery(title="晴天 (Live)", artist="周杰伦"))
    assert len(cands) == 1
    assert len(adb.opened_uris) == 2
    assert cands[0].evidence["method"] == "fallback-stripped-search"
    assert bridge.find_calls[-1] == ("晴天", "周杰伦")

    # No UI match & blind_tap_fallback=False -> clean empty list without random tap
    adb2 = _FakeAdb()
    bridge2 = _FakeBridge(find_responses=[None, None], metadata=None)
    monkeypatch.setattr(runner, "AdbClient", lambda *_a, **_kw: adb2)
    monkeypatch.setattr(runner, "FridaBridge", lambda *_a, **_kw: bridge2)
    locator2 = runner.AndroidLocator(_tiny_config(blind_tap_fallback=False))
    assert locator2.locate(SongQuery(title="无此歌", artist="无此人")) == []
    assert adb2.taps == []


def test_runner_adb_fallback_and_frida_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    adb = _FakeAdb(fail_search_deeplink=True)
    meta = AndroidMusicMetadata(
        book_id="7701111111111111120",
        title="夜曲",
        artist="周杰伦",
        album_id=None,
        album_title=None,
        version=None,
        author_id=None,
    )
    b1 = _FakeBridge(find_responses=[None], metadata=meta, fail_once=True)
    b2 = _FakeBridge(find_responses=[(300, 400)], metadata=meta, fail_once=False)
    bridges = [b1, b2]
    monkeypatch.setattr(runner, "AdbClient", lambda *_a, **_kw: adb)
    monkeypatch.setattr(runner, "FridaBridge", lambda *_a, **_kw: bridges.pop(0))

    locator = runner.AndroidLocator(_tiny_config())
    cands = locator.locate(SongQuery(title="夜曲", artist="周杰伦"))
    assert len(cands) == 1
    assert b1.closed is True
    assert 66 in adb.pressed


def test_runner_metadata_retry_collect_fallback_and_cache_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adb = _FakeAdb(fail_clear_cache=True)
    book_id = "7709337678956743705"
    meta_no_author = AndroidMusicMetadata(
        book_id=book_id,
        title="舍不得也要说清",
        artist="晚霞随风",
        album_id=None,
        album_title=None,
        version=None,
        author_id=None,
    )
    meta_with_author = AndroidMusicMetadata(
        book_id=book_id,
        title="舍不得也要说清",
        artist="晚霞随风",
        album_id=None,
        album_title=None,
        version=None,
        author_id="7707950582270956825",
    )
    # 1st locate: current_book_id is None -> falls back to collect_book_ids, AND
    # metadata retries until author_id arrives.
    bridge = _FakeBridge(
        find_responses=[(200, 300), (200, 300)],
        metadata=meta_with_author,
        metadata_sequence=[meta_no_author, meta_with_author, meta_with_author],
        collect_ids=[book_id],
        current_id_present=False,
    )
    monkeypatch.setattr(runner, "AdbClient", lambda *_a, **_kw: adb)
    monkeypatch.setattr(runner, "FridaBridge", lambda *_a, **_kw: bridge)

    locator = runner.AndroidLocator(_tiny_config(cache_clean_every=2))
    c1 = locator.locate(SongQuery(title="舍不得也要说清", artist="晚霞随风"))
    assert len(c1) == 1
    assert c1[0].author_id == "7707950582270956825"
    assert len(bridge.metadata_calls) >= 2
    assert adb.cache_cleared == []

    # 2nd locate triggers periodic cache cleanup and safely ignores AdbError
    c2 = locator.locate(SongQuery(title="舍不得也要说清", artist="晚霞随风"))
    assert len(c2) == 1
    assert adb.cache_cleared == ["com.xs.fm.lite"]


def test_frida_bridge_raises_search_state_errors() -> None:
    class _Exports:
        def __init__(self, reply: str) -> None:
            self.reply = reply

        def findsong(self, _title: str, _artist: str = "") -> str:
            return self.reply

    class _Script:
        def __init__(self, reply: str) -> None:
            self.exports_sync = _Exports(reply)

    bridge = FridaBridge("com.xs.fm.lite")
    bridge._script = _Script("search-network-error")
    with pytest.raises(SearchStateError) as exc1:
        bridge.find_song("底线", "桃之幺幺")
    assert exc1.value.error_code == "search_network_error"
    assert exc1.value.retryable is True

    bridge._script = _Script("search-verification-required")
    with pytest.raises(SearchStateError) as exc2:
        bridge.find_song("底线", "桃之幺幺")
    assert exc2.value.error_code == "search_verification_required"
    assert exc2.value.retryable is False


def test_runner_propagates_search_state_without_close_or_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _NetworkErrorBridge(_FakeBridge):
        def find_song(self, title: str, artist: str = "") -> tuple[int, int] | None:
            self.find_calls.append((title, artist))
            raise SearchStateError(
                "network error banner",
                error_code="search_network_error",
                retryable=True,
            )

    adb = _FakeAdb()
    bridge = _NetworkErrorBridge(find_responses=[])
    monkeypatch.setattr(runner, "AdbClient", lambda *_a, **_kw: adb)
    monkeypatch.setattr(runner, "FridaBridge", lambda *_a, **_kw: bridge)

    locator = runner.AndroidLocator(_tiny_config())
    with pytest.raises(IngestorError) as exc:
        locator.locate(SongQuery(title="晴天 (Live)", artist="周杰伦"))
    assert exc.value.error_code == "search_network_error"
    assert bridge.closed is False
    assert len(adb.opened_uris) == 1


def test_adb_clear_app_cache_uses_su0(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[object, ...]] = []
    client = AdbClient("adb", "127.0.0.1:15555")
    monkeypatch.setattr(
        client,
        "_run",
        lambda args, **_kw: calls.append(tuple(args)) or "",
    )
    client.clear_app_cache("com.xs.fm.lite")
    assert len(calls) == 1
    cmd_str = str(calls[0][-1])
    assert "su 0 sh -c" in cmd_str
    assert "/data/data/com.xs.fm.lite/cache/*" in cmd_str

    with pytest.raises(AdbError, match="无效的包名"):
        client.clear_app_cache("com.xs;rm -rf /")
