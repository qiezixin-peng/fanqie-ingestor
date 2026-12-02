from __future__ import annotations

import contextlib
import re
import time
from collections.abc import Callable
from urllib.parse import urljoin, urlparse

import httpx

from ..config import AndroidConfig
from ..links import extract_book_id
from ..matching import strip_search_parentheticals
from ..models import Candidate, IngestorError, SongQuery
from .adb import AdbClient, AdbError
from .ui_helpers import search_cue, search_deeplink_uri
from .ui_xml import (
    UiNode,
    detect_search_ui_error,
    extract_share_hint,
    extract_share_url,
    find_edit_text_value,
    find_mini_player_target,
    find_node_by_id_suffix,
    find_node_by_text,
    find_player_share_target,
    find_song_node,
    parse_dumpsys_view_hierarchy,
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
        http_trust_env: bool = True,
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

    def close(self) -> None:
        self._display_size = None

    def locate(self, query: SongQuery) -> list[Candidate]:
        try:
            adb, display_size = self._ensure_device()
            return self._locate_with_adb(query, adb, display_size)
        except AdbError as exc:
            if self._adb is not None:
                self._leave_player_if_focused(self._adb)
            raise IngestorError(
                str(exc), error_code="locator_adb_failed", retryable=True
            ) from exc

    def _ensure_device(self) -> tuple[AdbClient, tuple[int, int]]:
        if self._adb is None:
            self._adb = AdbClient(self.config.adb_executable, self.config.adb_serial)
        adb = self._adb
        launched = adb.start_app(self.config.package_name, self.config.activity_name)
        if launched and self.config.app_start_seconds > 0:
            self._sleep(self.config.app_start_seconds)
        if self._display_size is None:
            disable_fn = getattr(adb, "disable_animations", None)
            if callable(disable_fn):
                disable_fn()
            self._display_size = adb.display_size()
        return adb, self._display_size

    def _locate_with_adb(
        self, query: SongQuery, adb: AdbClient, display_size: tuple[int, int]
    ) -> list[Candidate]:
        primary_query = search_cue(query.title, query.artist)
        adb.open_uri(search_deeplink_uri(primary_query), self.config.package_name)
        used_fallback = False
        result_target = self._wait_for_song_target(
            adb,
            query.title,
            query.artist,
            display_size,
            timeout_seconds=self.config.search_results_seconds,
        )
        if result_target is None:
            stripped_title = strip_search_parentheticals(query.title)
            fallback_query = search_cue(stripped_title, query.artist)
            if stripped_title and fallback_query and fallback_query != primary_query:
                adb.open_uri(search_deeplink_uri(fallback_query), self.config.package_name)
                result_target = self._wait_for_song_target(
                    adb,
                    stripped_title,
                    query.artist,
                    display_size,
                    timeout_seconds=self.config.fallback_search_seconds,
                )
                if result_target is not None:
                    used_fallback = True
        if result_target is None:
            with contextlib.suppress(AdbError):
                adb.press(4)
            self._after_locate(adb)
            return []

        adb.tap(*result_target)
        self._sleep(min(2.5, self.config.result_open_seconds))
        with contextlib.suppress(AdbError):
            adb.press(127)

        clipboard_text = self._extract_share_text(adb, display_size)
        share_url = extract_share_url(clipboard_text)
        if share_url is None:
            raise IngestorError(
                "未能从分享复制链接获取歌曲短链",
                error_code="share_link_extract_failed",
                retryable=True,
            )
        book_id = self._resolve_url(share_url)
        with contextlib.suppress(AdbError):
            adb.press(4)
        self._after_locate(adb)

        hint_title, hint_artist = extract_share_hint(clipboard_text)
        method = "fallback-stripped-search" if used_fallback else "auto-search-deeplink"
        return [
            Candidate(
                book_id=book_id,
                title=hint_title or query.title,
                artist=hint_artist or query.artist,
                album=query.album,
                version=query.version,
                source="android_share_link",
                evidence={
                    "source": "android-share-link",
                    "package": self.config.package_name,
                    "method": method,
                    "share_url": share_url,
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
        while True:
            nodes = parse_ui_nodes(adb.dump_ui_xml())
            match = find_song_node(nodes, title, artist, display_size=display_size)
            if match is not None:
                return match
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
            raise IngestorError(
                "未能在分享面板找到复制链接按钮",
                error_code="share_link_extract_failed",
                retryable=True,
            )
        adb.tap(copy_node.cx, copy_node.cy)
        self._sleep(0.6)
        return self._read_clipboard_via_search_box(adb, display_size)

    def _read_player_nodes(self, adb: AdbClient, focused: str) -> list[UiNode]:
        comp_match = re.search(rf"{re.escape(self.config.package_name)}/[A-Za-z0-9_.$]+", focused)
        component = comp_match.group(0) if comp_match else None
        dumpsys_fn = getattr(adb, "dumpsys_activity", None)
        if callable(dumpsys_fn):
            with contextlib.suppress(AdbError):
                raw = dumpsys_fn(component)
                if isinstance(raw, str):
                    nodes = parse_dumpsys_view_hierarchy(raw)
                    if nodes and (
                        find_node_by_id_suffix(nodes, ":id/g43") is not None
                        or find_node_by_id_suffix(nodes, ":id/d67") is not None
                        or any(node.clickable for node in nodes)
                    ):
                        return nodes
        return parse_ui_nodes(adb.dump_ui_xml())

    def _open_share_sheet(self, adb: AdbClient, display_size: tuple[int, int]) -> list[UiNode]:
        for attempt in range(2):
            focused = adb.focused_window()
            if "SearchActivity" in focused:
                search_nodes = parse_ui_nodes(adb.dump_ui_xml())
                adb.tap(*find_mini_player_target(search_nodes, display_size))
                self._sleep(1.0)
                with contextlib.suppress(AdbError):
                    adb.press(127)
                focused = adb.focused_window()
            player_nodes = self._read_player_nodes(adb, focused)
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
        raise IngestorError(
            "未能打开歌曲分享面板", error_code="share_link_extract_failed", retryable=True
        )

    def _read_clipboard_via_search_box(
        self, adb: AdbClient, display_size: tuple[int, int]
    ) -> str:
        adb.open_uri("novelfm8661://search", self.config.package_name)
        self._sleep(0.8)
        adb.press(279)
        self._sleep(0.4)
        nodes = parse_ui_nodes(adb.dump_ui_xml())
        value = find_edit_text_value(nodes)
        if extract_share_url(value) is not None:
            return value
        screen_w, screen_h = display_size
        edit_node = find_node_by_id_suffix(nodes, ":id/fp3") or next(
            (n for n in nodes if "EditText" in n.class_name), None
        )
        target = (
            (edit_node.cx, edit_node.cy)
            if edit_node is not None
            else (round(screen_w * 0.45), round(screen_h * 0.097))
        )
        adb.tap(*target)
        adb.press(279)
        self._sleep(0.4)
        return find_edit_text_value(parse_ui_nodes(adb.dump_ui_xml()))

    def _leave_player_if_focused(self, adb: AdbClient) -> None:
        with contextlib.suppress(AdbError):
            adb.press(127)
        focused = ""
        with contextlib.suppress(AdbError):
            focused = adb.focused_window()
        if "AudioPlaySingleActivity" in focused:
            with contextlib.suppress(AdbError):
                adb.press(4)

    def _after_locate(self, adb: AdbClient) -> None:
        self._leave_player_if_focused(adb)
        self._locate_count += 1
        every = self.config.cache_clean_every
        if every > 0 and self._locate_count % every == 0:
            with contextlib.suppress(AdbError):
                adb.clear_app_cache(self.config.package_name)
