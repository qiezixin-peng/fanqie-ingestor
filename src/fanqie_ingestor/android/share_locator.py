from __future__ import annotations

import contextlib
import time
from collections.abc import Callable
from urllib.parse import urljoin, urlparse

import httpx

from ..config import AndroidConfig
from ..links import extract_book_id
from ..matching import strip_search_parentheticals
from ..models import Candidate, IngestorError, SongQuery
from .adb import AdbClient, AdbError
from .share_recovery import (
    dismiss_foreign_overlay,
    ensure_app_running,
    has_foreign_overlay,
    is_foreign_window,
    read_clipboard_via_search_box,
    read_player_nodes,
    recover_failed_search,
    recover_ui_state,
    reset_app_process,
    should_exit_search_poll,
)
from .ui_helpers import search_cue, search_deeplink_uri
from .ui_xml import (
    UiNode,
    detect_search_ui_error,
    extract_share_hint,
    extract_share_url,
    find_mini_player_target,
    find_node_by_id_suffix,
    find_node_by_text,
    find_player_share_target,
    find_song_node,
    parse_ui_nodes,
)

_SHARE_ALLOWED_HOSTS = frozenset(
    {"novelfm.com", "www.novelfm.com", "m.novelfm.com", "changdunovel.com", "m.changdunovel.com"}
)
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 Chrome/131 Safari/537.36"
)
_SHARE_SHEET_MARKERS = ("复制链接", "微信", "朋友圈", "抖音好友", "QQ")
_SHARE_ROW_MARKERS = ("微信", "朋友圈", "抖音好友", "QQ", "微博", "QQ空间", "图片分享", "歌词分享")


def resolve_share_url_to_book_id(
    url: str,
    *,
    timeout_seconds: float = 10.0,
    trust_env: bool = True,
    max_hops: int = 3,
    retries: int = 1,
) -> str:
    """Resolve a Fanqie share short URL into a verified 10-30 digit book_id."""
    with contextlib.suppress(ValueError):
        return extract_book_id(url)

    current = url.strip()
    _validate_share_host(current)
    headers = {"User-Agent": _USER_AGENT}
    with httpx.Client(
        follow_redirects=False,
        timeout=timeout_seconds,
        trust_env=trust_env,
        headers=headers,
    ) as client:
        for _hop in range(max_hops):
            response: httpx.Response | None = None
            for attempt in range(max(0, retries) + 1):
                try:
                    response = client.head(current)
                    if response.status_code in {405, 501}:
                        response = client.get(current)
                    break
                except httpx.HTTPError as exc:
                    if attempt < retries:
                        time.sleep(0.5)
                        continue
                    raise IngestorError(
                        f"解析分享短链失败: {exc}",
                        error_code="share_link_resolve_failed",
                        retryable=True,
                    ) from exc
            location = response.headers.get("location", "").strip() if response else ""
            if not location:
                break
            next_url = urljoin(current, location)
            _validate_share_host(next_url)
            try:
                return extract_book_id(next_url)
            except ValueError:
                current = next_url
    raise IngestorError(
        "分享短链未重定向到包含 book_id 的地址",
        error_code="share_link_resolve_failed",
        retryable=True,
    )


def _share_err(message: str) -> IngestorError:
    return IngestorError(message, error_code="share_link_extract_failed", retryable=True)


def _validate_share_host(url: str) -> None:
    parsed = urlparse(url)
    host = (parsed.hostname or "").casefold()
    if parsed.scheme not in {"http", "https"} or host not in _SHARE_ALLOWED_HOSTS:
        raise IngestorError(
            f"分享短链域名不在白名单内: {host or url}",
            error_code="share_link_resolve_failed",
            retryable=False,
        )


class ShareLinkAndroidLocator:
    """Zero-Frida locator using UI search + Share Copy Link + HTTP redirect parsing."""

    def __init__(
        self,
        config: AndroidConfig | None = None,
        *,
        http_trust_env: bool = False,
        adb: AdbClient | None = None,
        resolve_url: Callable[[str], str] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config or AndroidConfig.from_env()
        self._http_trust_env = http_trust_env
        self._adb = adb
        self._resolve_url = resolve_url or (
            lambda url: resolve_share_url_to_book_id(
                url,
                timeout_seconds=self.config.share_timeout_seconds,
                trust_env=self._http_trust_env,
            )
        )
        self._sleep = sleep
        self._clock = clock
        self._display_size: tuple[int, int] | None = None
        self._locate_count = 0
        self._consecutive_not_found = 0

    def close(self) -> None:
        self._display_size = None
        self._consecutive_not_found = 0

    def locate(self, query: SongQuery) -> list[Candidate]:
        try:
            adb, display_size = self._ensure_device()
            return self._locate_with_adb(query, adb, display_size)
        except IngestorError as exc:
            if self._adb is not None and exc.error_code != "search_verification_required":
                self._recover_ui(self._adb)
            raise
        except AdbError as exc:
            if self._adb is not None:
                self._recover_ui(self._adb)
            raise IngestorError(str(exc), error_code="locator_adb_failed", retryable=True) from exc

    def _recover_ui(self, adb: AdbClient) -> None:
        recover_ui_state(
            adb, self.config.package_name, self._display_size or (1080, 2400), self._sleep
        )

    def _ensure_app_running(self, adb: AdbClient) -> None:
        ensure_app_running(
            adb, self.config.package_name, self.config.activity_name,
            app_start_seconds=self.config.app_start_seconds, clock=self._clock, sleep=self._sleep,
        )

    def _ensure_device(self) -> tuple[AdbClient, tuple[int, int]]:
        if self._adb is None:
            self._adb = AdbClient(self.config.adb_executable, self.config.adb_serial)
        adb = self._adb
        self._ensure_app_running(adb)
        if self._display_size is None:
            disable_fn = getattr(adb, "disable_animations", None)
            if callable(disable_fn):
                disable_fn()
            self._display_size = adb.display_size()
        if dismiss_foreign_overlay(adb, self.config.package_name, self._display_size, self._sleep):
            self._ensure_app_running(adb)
        return adb, self._display_size

    def _search_target(
        self, adb: AdbClient, cue: str, title: str, artist: str,
        display_size: tuple[int, int], timeout: float,
    ) -> tuple[int, int] | None:
        adb.open_uri(search_deeplink_uri(cue), self.config.package_name)
        return self._wait_for_song_target(adb, title, artist, display_size, timeout_seconds=timeout)

    def _locate_with_adb(
        self, query: SongQuery, adb: AdbClient, display_size: tuple[int, int]
    ) -> list[Candidate]:
        primary_query = search_cue(query.title, query.artist)
        used_fallback = False
        result_target = self._search_target(
            adb, primary_query, query.title, query.artist,
            display_size, self.config.search_results_seconds,
        )
        if result_target is None and recover_failed_search(
            adb, self.config.package_name, display_size, self._sleep
        ):
            self._ensure_app_running(adb)
            result_target = self._search_target(
                adb, primary_query, query.title, query.artist,
                display_size, self.config.search_results_seconds,
            )
        if result_target is None:
            stripped_title = strip_search_parentheticals(query.title)
            fallback_query = search_cue(stripped_title, query.artist)
            if stripped_title and fallback_query and fallback_query != primary_query:
                result_target = self._search_target(
                    adb, fallback_query, stripped_title, query.artist,
                    display_size, self.config.fallback_search_seconds,
                )
                used_fallback = result_target is not None
        if result_target is None:
            self._consecutive_not_found += 1
            with contextlib.suppress(AdbError):
                adb.press(4)
            self._after_locate(adb)
            if self._consecutive_not_found >= 3:
                wait = min(2.0, self.config.app_start_seconds)
                reset_app_process(adb, self.config.package_name, self._sleep, cooldown_seconds=wait)
                self._consecutive_not_found = 0
            return []

        adb.tap(*result_target)
        self._sleep(min(2.5, self.config.result_open_seconds))
        with contextlib.suppress(AdbError):
            adb.press(127)

        clipboard_text = self._extract_share_text(adb, display_size)
        share_url = extract_share_url(clipboard_text)
        if share_url is None:
            raise _share_err("未能从分享复制链接获取歌曲短链")
        book_id = self._resolve_url(share_url)
        self._consecutive_not_found = 0
        with contextlib.suppress(AdbError):
            adb.press(4)
        self._after_locate(adb)

        hint_title, hint_artist = extract_share_hint(clipboard_text)
        method = "fallback-stripped-search" if used_fallback else "auto-search-deeplink"
        return [
            Candidate(
                book_id=book_id, title=hint_title or query.title,
                artist=hint_artist or query.artist, album=query.album,
                version=query.version, source="android_share_link",
                evidence={
                    "source": "android-share-link", "package": self.config.package_name,
                    "method": method, "share_url": share_url,
                },
            )
        ]

    def _wait_for_song_target(
        self, adb: AdbClient, title: str, artist: str,
        display_size: tuple[int, int], *, timeout_seconds: float,
    ) -> tuple[int, int] | None:
        started = self._clock()
        deadline = started + max(0.0, timeout_seconds)
        if timeout_seconds > 0:
            self._sleep(min(1.2, timeout_seconds))
        step = max(0.6, self.config.poll_interval_seconds)
        net_error_count = 0
        null_root_retries = 0
        while True:
            try:
                nodes = parse_ui_nodes(adb.dump_ui_xml())
            except AdbError as exc:
                if "null root node" in str(exc).lower():
                    if has_foreign_overlay(adb, self.config.package_name):
                        return None
                    remaining = deadline - self._clock()
                    if remaining > 0 or null_root_retries < 2:
                        null_root_retries += 1
                        self._sleep(min(step, remaining) if remaining > 0 else 1.5)
                        deadline = max(deadline, self._clock() + min(4.0, timeout_seconds))
                        continue
                raise
            match = find_song_node(nodes, title, artist, display_size=display_size)
            if match is not None:
                return match
            if should_exit_search_poll(
                adb, self.config.package_name, elapsed=self._clock() - started
            ):
                return None
            ui_err = detect_search_ui_error(nodes, display_size=display_size)
            if ui_err is not None:
                code, message, retryable = ui_err
                if code == "search_verification_required":
                    raise IngestorError(message, error_code=code, retryable=retryable)
                net_error_count += 1
                if net_error_count >= 2 or (self._clock() - started) >= 2.0:
                    raise IngestorError(message, error_code=code, retryable=retryable)
            else:
                net_error_count = 0
            remaining = deadline - self._clock()
            if remaining <= 0:
                return None
            self._sleep(min(step, remaining))

    def _extract_share_text(self, adb: AdbClient, display_size: tuple[int, int]) -> str:
        nodes = self._open_share_sheet(adb, display_size)
        copy_node = find_node_by_text(nodes, ("复制链接",), display_size=display_size)
        if copy_node is None:
            anchor = find_node_by_text(nodes, _SHARE_ROW_MARKERS, display_size=display_size)
            screen_w, screen_h = display_size
            row_y = anchor.cy if anchor is not None else round(screen_h * 0.78)
            for _ in range(3):
                adb.swipe(round(screen_w * 0.85), row_y, round(screen_w * 0.15), row_y)
                self._sleep(0.6)
                nodes = parse_ui_nodes(adb.dump_ui_xml())
                copy_node = find_node_by_text(nodes, ("复制链接",), display_size=display_size)
                if copy_node is not None:
                    break
        if copy_node is None:
            raise _share_err("未能在分享面板找到复制链接按钮")
        adb.tap(copy_node.cx, copy_node.cy)
        self._sleep(0.6)
        return read_clipboard_via_search_box(
            adb, self.config.package_name, display_size, self._sleep
        )

    def _open_share_sheet(self, adb: AdbClient, display_size: tuple[int, int]) -> list[UiNode]:
        for attempt in range(2):
            focused = adb.focused_window()
            if is_foreign_window(focused, self.config.package_name):
                dismiss_foreign_overlay(
                    adb, self.config.package_name, display_size, self._sleep, focused=focused
                )
                focused = adb.focused_window()
            if "SearchActivity" in focused:
                search_nodes = parse_ui_nodes(adb.dump_ui_xml())
                adb.tap(*find_mini_player_target(search_nodes, display_size))
                self._sleep(1.0)
                with contextlib.suppress(AdbError):
                    adb.press(127)
                focused = adb.focused_window()
            player_nodes = read_player_nodes(adb, self.config.package_name, focused)
            if attempt == 0:
                pause_node = find_node_by_id_suffix(
                    player_nodes, ":id/ewx", display_size=display_size
                )
                if pause_node is not None:
                    adb.tap(pause_node.cx, pause_node.cy)
                    self._sleep(0.4)
            adb.tap(*find_player_share_target(player_nodes, display_size, attempt=attempt))
            self._sleep(0.8)
            sheet_nodes = parse_ui_nodes(adb.dump_ui_xml())
            if any(
                find_node_by_text(sheet_nodes, (label,), display_size=display_size) is not None
                for label in _SHARE_SHEET_MARKERS
            ):
                return sheet_nodes
        raise _share_err("未能打开歌曲分享面板")

    def _after_locate(self, adb: AdbClient) -> None:
        self._recover_ui(adb)
        self._locate_count += 1
        every = self.config.cache_clean_every
        if every > 0 and self._locate_count % every == 0:
            with contextlib.suppress(AdbError):
                adb.clear_app_cache(self.config.package_name)
        restart_every = self.config.app_restart_every
        if restart_every > 0 and self._locate_count % restart_every == 0:
            wait = min(1.5, self.config.app_start_seconds)
            reset_app_process(adb, self.config.package_name, self._sleep, cooldown_seconds=wait)
