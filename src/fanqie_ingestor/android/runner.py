from __future__ import annotations

import contextlib
import time
from collections.abc import Callable

from ..config import AndroidConfig
from ..matching import strip_search_parentheticals
from ..models import Candidate, IngestorError, SongQuery
from .ui_helpers import (
    first_music_result_target,
    open_search_and_fill,
    search_cue,
    search_deeplink_uri,
    wait_for_current_book_id,
    wait_for_metadata,
    wait_for_song_result,
)


def _make_adb(executable: str, serial: str | None) -> AdbClient:
    return AdbClient(executable, serial)


def _make_bridge(package_name: str, device_id: str | None) -> FridaBridge:
    return FridaBridge(package_name, device_id)


# Keep module-level imports of AdbClient/FridaBridge for runner monkeypatching & callers.
from .adb import AdbClient, AdbError  # noqa: E402
from .frida_bridge import (  # noqa: E402
    AndroidMusicMetadata,
    FridaBridge,
    FridaBridgeError,
    SearchStateError,
)


class AndroidLocator:
    """Drives Fanqie Android App UI + Frida to locate book_id and author_id."""

    def __init__(
        self,
        config: AndroidConfig | None = None,
        *,
        persistent: bool | None = None,
        on_locate_complete: Callable[[], object] | None = None,
    ) -> None:
        self.config = config or AndroidConfig.from_env()
        self._persistent = self.config.persistent if persistent is None else persistent
        self._on_locate_complete = on_locate_complete
        self._adb: AdbClient | None = None
        self._bridge: FridaBridge | None = None
        self._display_size: tuple[int, int] | None = None
        self._locate_count = 0

    def close(self) -> None:
        if self._bridge is not None:
            with contextlib.suppress(Exception):
                self._bridge.close()
            self._bridge = None
        self._display_size = None

    def locate(self, query: SongQuery) -> list[Candidate]:
        try:
            if not self._persistent:
                return self._locate_oneshot(query)
            for attempt in range(2):
                try:
                    adb, bridge, display_size = self._ensure_session()
                    return self._locate_with_bridge(query, adb, bridge, display_size)
                except FridaBridgeError:
                    self.close()
                    if attempt == 1:
                        raise
            raise AssertionError("unreachable")
        except SearchStateError as exc:
            raise IngestorError(
                str(exc), error_code=exc.error_code, retryable=exc.retryable
            ) from exc
        except AdbError as exc:
            raise IngestorError(
                str(exc), error_code="locator_adb_failed", retryable=True
            ) from exc
        except FridaBridgeError as exc:
            raise IngestorError(
                str(exc), error_code="locator_frida_failed", retryable=True
            ) from exc

    def _locate_oneshot(self, query: SongQuery) -> list[Candidate]:
        adb = AdbClient(self.config.adb_executable, self.config.adb_serial)
        launched = adb.start_app(self.config.package_name, self.config.activity_name)
        if launched and self.config.app_start_seconds > 0:
            time.sleep(self.config.app_start_seconds)
        with FridaBridge(self.config.package_name, self.config.frida_device_id) as bridge:
            bridge.connect(self.config.book_id_timeout_seconds)
            display_size = adb.display_size()
            return self._locate_with_bridge(query, adb, bridge, display_size)

    def _ensure_session(self) -> tuple[AdbClient, FridaBridge, tuple[int, int]]:
        if self._adb is None:
            self._adb = AdbClient(self.config.adb_executable, self.config.adb_serial)
        adb = self._adb
        if self._bridge is None:
            launched = adb.start_app(self.config.package_name, self.config.activity_name)
            if launched and self.config.app_start_seconds > 0:
                time.sleep(self.config.app_start_seconds)
            bridge = FridaBridge(self.config.package_name, self.config.frida_device_id)
            bridge.connect(self.config.book_id_timeout_seconds)
            self._bridge = bridge
        if self._display_size is None:
            self._display_size = adb.display_size()
        return adb, self._bridge, self._display_size

    def _locate_with_bridge(
        self,
        query: SongQuery,
        adb: AdbClient,
        bridge: FridaBridge,
        display_size: tuple[int, int],
    ) -> list[Candidate]:
        primary_query = search_cue(query.title, query.artist)
        self._trigger_search(adb, bridge, display_size, primary_query)
        match_title = query.title
        used_fallback = False
        result_target = wait_for_song_result(
            bridge,
            match_title,
            query.artist,
            timeout_seconds=self.config.search_results_seconds,
            poll_interval=self.config.poll_interval_seconds,
        )

        if result_target is None:
            stripped_title = strip_search_parentheticals(query.title)
            fallback_query = search_cue(stripped_title, query.artist)
            if stripped_title and fallback_query and fallback_query != primary_query:
                self._trigger_search(adb, bridge, display_size, fallback_query)
                result_target = wait_for_song_result(
                    bridge,
                    stripped_title,
                    query.artist,
                    timeout_seconds=self.config.fallback_search_seconds,
                    poll_interval=self.config.poll_interval_seconds,
                )
                if result_target is not None:
                    match_title = stripped_title
                    used_fallback = True

        if result_target is None:
            if not self.config.blind_tap_fallback:
                self._after_locate(adb)
                return []
            result_target = first_music_result_target(display_size)

        adb.tap(*result_target)
        current_book_id = wait_for_current_book_id(
            bridge,
            match_title,
            query.artist,
            timeout_seconds=self.config.result_open_seconds,
            poll_interval=self.config.poll_interval_seconds,
        )
        book_ids = (
            [current_book_id]
            if current_book_id is not None
            else bridge.collect_book_ids(
                self.config.book_id_timeout_seconds,
                settle_seconds=self.config.book_id_settle_seconds,
            )
        )
        target_id = current_book_id or (book_ids[0] if book_ids else None)
        metadata: AndroidMusicMetadata | None = wait_for_metadata(
            bridge,
            target_id,
            timeout_seconds=self.config.metadata_timeout_seconds,
            poll_interval=min(0.25, self.config.poll_interval_seconds),
        )
        with contextlib.suppress(Exception):
            adb.press(4)
        self._after_locate(adb)

        author_id = (
            metadata.author_id
            if metadata is not None and metadata.author_id and metadata.author_id.isdecimal()
            else None
        )
        method = "fallback-stripped-search" if used_fallback else "auto-search-deeplink"
        evidence: dict[str, object] = {
            "source": "android-app-ui",
            "package": self.config.package_name,
            "method": method,
        }
        if author_id is not None:
            evidence["author_id"] = author_id
        if metadata is not None and metadata.album_id:
            evidence["album_id"] = metadata.album_id

        candidates: list[Candidate] = []
        for book_id in book_ids:
            meta = metadata if metadata is not None and metadata.book_id == book_id else None
            candidates.append(
                Candidate(
                    book_id=book_id,
                    title=(meta.title if meta and meta.title else query.title),
                    artist=(meta.artist if meta and meta.artist else query.artist),
                    album=(meta.album_title if meta and meta.album_title else query.album),
                    version=(meta.version if meta and meta.version else query.version),
                    author_id=meta.author_id if meta else author_id,
                    source="android_app",
                    evidence=dict(evidence),
                )
            )
        return candidates

    def _trigger_search(
        self,
        adb: AdbClient,
        bridge: FridaBridge,
        display_size: tuple[int, int],
        search_cue_text: str,
    ) -> None:
        bridge.clear_observed_ids()
        if search_cue_text:
            try:
                adb.open_uri(search_deeplink_uri(search_cue_text), self.config.package_name)
                return
            except AdbError:
                pass
        open_search_and_fill(
            adb,
            bridge,
            display_size,
            search_cue_text,
            package_name=self.config.package_name,
            timeout_seconds=self.config.search_page_seconds,
            poll_interval=self.config.poll_interval_seconds,
        )
        bridge.clear_observed_ids()
        adb.press(66)

    def _after_locate(self, adb: AdbClient) -> None:
        self._locate_count += 1
        every = self.config.cache_clean_every
        if every > 0 and self._locate_count % every == 0:
            with contextlib.suppress(AdbError):
                adb.clear_app_cache(self.config.package_name)
        if self._on_locate_complete is not None:
            with contextlib.suppress(Exception):
                self._on_locate_complete()
