from __future__ import annotations

import hashlib
import json
import math
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any

import httpx

from .links import is_valid_id
from .models import Candidate, IngestorError, VerifiedTrack, VerifiedTrackEvidence

_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 Chrome/131 Safari/537.36"
)
_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
_MAX_PAGE_CACHE_ENTRIES = 256


class PublicPageVerifier:
    """Fetches public novelfm.com pages strictly for track/author identity verification."""

    base_url = "https://www.novelfm.com/music/{book_id}"
    author_base_url = "https://www.novelfm.com/music-author/{author_id}"

    def __init__(
        self,
        timeout_seconds: float = 20.0,
        min_interval_seconds: float = 1.5,
        fetch: Callable[[str], str] | None = None,
        *,
        max_retries: int = 2,
        retry_backoff_seconds: float = 1.5,
        page_cache_ttl_seconds: float = 60.0,
        trust_env: bool = False,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        on_tracks_discovered: Callable[[Sequence[Candidate]], object] | None = None,
    ) -> None:
        if max_retries < 0:
            raise ValueError("max_retries 不能为负数")
        if not math.isfinite(retry_backoff_seconds) or retry_backoff_seconds < 0:
            raise ValueError("retry_backoff_seconds 不能为负数")
        if not math.isfinite(page_cache_ttl_seconds) or page_cache_ttl_seconds < 0:
            raise ValueError("page_cache_ttl_seconds 不能为负数")
        self.timeout_seconds = timeout_seconds
        self.min_interval_seconds = min_interval_seconds
        self._fetch_override = fetch
        self.max_retries = max_retries
        self.retry_backoff_seconds = retry_backoff_seconds
        self.page_cache_ttl_seconds = page_cache_ttl_seconds
        self.trust_env = trust_env
        self._sleep = sleep
        self._clock = clock
        self._lock = threading.Lock()
        self._last_request_at = 0.0
        self._page_cache: dict[str, tuple[float, str]] = {}
        self._on_tracks_discovered = on_tracks_discovered

    def clear_cache(self) -> None:
        with self._lock:
            self._page_cache.clear()

    def fetch_track(self, book_id: str) -> VerifiedTrack:
        return self.fetch_track_with_evidence(book_id).track

    def fetch_track_with_evidence(
        self, book_id: str, *, fresh: bool = False
    ) -> VerifiedTrackEvidence:
        if not book_id.isdecimal():
            raise ValueError("book_id 必须是纯数字")
        url = self.base_url.format(book_id=book_id)
        html, from_cache = self._fetch_with_cache_flag(url, fresh=fresh)
        track = self.parse_track_html(html, expected_book_id=book_id)
        self._emit_discovered_tracks(html)
        digest = hashlib.sha256(html.encode("utf-8")).hexdigest()
        return VerifiedTrackEvidence(
            track=track,
            response_sha256=digest,
            from_cache=from_cache,
        )

    def fetch_author_tracks(
        self, author_id: str
    ) -> tuple[str | None, list[Candidate], bool]:
        if not author_id.isdecimal():
            raise ValueError("author_id 必须是纯数字")
        url = self.author_base_url.format(author_id=author_id)
        html = self._fetch(url)
        return self.parse_author_html(html, expected_author_id=author_id)

    def _fetch(self, url: str) -> str:
        html, _from_cache = self._fetch_with_cache_flag(url)
        return html

    def _fetch_with_cache_flag(self, url: str, *, fresh: bool = False) -> tuple[str, bool]:
        with self._lock:
            if not fresh:
                cached = self._cached_html(url)
                if cached is not None:
                    return cached, True
            if self._fetch_override is not None:
                html = self._fetch_override(url)
                self._store_cached_html(url, html)
                return html, False
            for attempt in range(self.max_retries + 1):
                self._wait_min_interval()
                try:
                    response = httpx.get(
                        url,
                        timeout=self.timeout_seconds,
                        follow_redirects=True,
                        trust_env=self.trust_env,
                        headers={"User-Agent": _USER_AGENT},
                    )
                    response.raise_for_status()
                    html = response.text
                except httpx.HTTPError as exc:
                    retryable, wrapped = _classify_httpx_error(exc)
                    if not retryable or attempt >= self.max_retries:
                        raise wrapped from exc
                else:
                    self._store_cached_html(url, html)
                    return html, False
                finally:
                    self._last_request_at = self._clock()
                delay = self.retry_backoff_seconds * (2**attempt)
                if delay > 0:
                    self._sleep(delay)
        raise IngestorError(
            "番茄公开页请求失败", error_code="public_page_fetch_failed", retryable=True
        )

    def _wait_min_interval(self) -> None:
        wait = self.min_interval_seconds - (self._clock() - self._last_request_at)
        if wait > 0:
            self._sleep(wait)

    def _cached_html(self, url: str) -> str | None:
        if self.page_cache_ttl_seconds <= 0:
            return None
        entry = self._page_cache.get(url)
        if entry is None:
            return None
        cached_at, html = entry
        if (self._clock() - cached_at) < self.page_cache_ttl_seconds:
            return html
        del self._page_cache[url]
        return None

    def _store_cached_html(self, url: str, html: str) -> None:
        if self.page_cache_ttl_seconds <= 0:
            return
        now = self._clock()
        expired = [
            key
            for key, (cached_at, _value) in self._page_cache.items()
            if (now - cached_at) >= self.page_cache_ttl_seconds
        ]
        for key in expired:
            del self._page_cache[key]
        self._page_cache.pop(url, None)
        while len(self._page_cache) >= _MAX_PAGE_CACHE_ENTRIES:
            oldest_key = min(self._page_cache, key=lambda key: self._page_cache[key][0])
            del self._page_cache[oldest_key]
        self._page_cache[url] = (now, html)

    def _emit_discovered_tracks(self, html: str) -> None:
        if self._on_tracks_discovered is None:
            return
        try:
            tracks = self.parse_recommended_tracks(html)
            if tracks:
                self._on_tracks_discovered(tracks)
        except Exception:
            pass

    @staticmethod
    def parse_track_html(html: str, expected_book_id: str) -> VerifiedTrack:
        info = _extract_book_info(html, expected_book_id)
        raw_author_id = _optional_text(info.get("author_id"))
        author_id = raw_author_id if is_valid_id(raw_author_id) else None
        return VerifiedTrack(
            book_id=str(info.get("book_id", "")),
            title=str(info.get("book_name", "")),
            artist=str(info.get("author", "")),
            album=_optional_text(info.get("album_title")),
            version=_optional_text(info.get("singing_version_name")),
            genre=_optional_text(info.get("genre")),
            author_id=author_id,
        )

    @staticmethod
    def parse_recommended_tracks(html: str) -> list[Candidate]:
        router_data = _extract_router_data(html)
        pd = router_data.get("loaderData", {}).get("music_(id)/page", {}).get("pageData", {})
        if not isinstance(pd, dict):
            return []
        recs = pd.get("recommend_books")
        raw_items = [pd.get("api_book_info"), *(recs if isinstance(recs, list) else ())]
        seen: set[str] = set()
        tracks: list[Candidate] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            book_id = str(item.get("book_id") or "").strip()
            title = str(item.get("book_name") or "").strip()
            artist = str(item.get("author") or "").strip()
            if not (book_id.isdecimal() and title and artist) or book_id in seen:
                continue
            seen.add(book_id)
            raw_author_id = _optional_text(item.get("author_id"))
            author_id = raw_author_id if is_valid_id(raw_author_id) else None
            tracks.append(
                Candidate(
                    book_id=book_id,
                    title=title,
                    artist=artist,
                    album=_optional_text(item.get("album_title")),
                    version=_optional_text(item.get("singing_version_name")),
                    author_id=author_id,
                    source="public-track-recommend",
                )
            )
        return tracks

    @staticmethod
    def parse_author_html(
        html: str, expected_author_id: str
    ) -> tuple[str | None, list[Candidate], bool]:
        router_data = _extract_router_data(html)
        loader_data = router_data.get("loaderData")
        if not isinstance(loader_data, dict):
            raise IngestorError("歌手页缺少 loaderData", error_code="public_page_parse_error")
        entry = (
            loader_data.get("music-author_(author_id)/page")
            or loader_data.get("music-author-share_page")
        )
        page_data = entry.get("pageData") if isinstance(entry, dict) else None
        if not isinstance(page_data, dict):
            raise IngestorError("歌手页缺少 pageData", error_code="public_page_parse_error")
        author_info = page_data.get("author_info")
        author_name: str | None = None
        if isinstance(author_info, dict):
            actual_id = str(author_info.get("author_id") or "").strip()
            if actual_id and actual_id != expected_author_id:
                raise IngestorError(
                    f"author_id 不匹配: expected={expected_author_id} actual={actual_id}",
                    error_code="public_page_parse_error",
                )
            author_name = _optional_text(author_info.get("name"))
        raw_list = page_data.get("video_list")
        video_list = raw_list if isinstance(raw_list, list) else []
        tracks: list[Candidate] = []
        for item in video_list:
            if not isinstance(item, dict):
                continue
            book_id = str(item.get("book_id") or "").strip()
            title = str(item.get("title") or "").strip()
            subtitle = _optional_text(item.get("subtitle"))
            fallback_artist = subtitle.split("·", 1)[0].strip() if subtitle else ""
            artist = (author_name or fallback_artist).strip()
            if not (book_id.isdecimal() and title and artist):
                continue
            tracks.append(
                Candidate(
                    book_id=book_id,
                    title=title,
                    artist=artist,
                    author_id=expected_author_id,
                    source="public-author-page",
                    evidence={"author_id": expected_author_id},
                )
            )
        return author_name, tracks, bool(page_data.get("has_more"))


def _classify_httpx_error(exc: httpx.HTTPError) -> tuple[bool, IngestorError]:
    if isinstance(exc, httpx.TimeoutException):
        return True, IngestorError(
            f"番茄公开页超时: {exc}", error_code="public_page_timeout", retryable=True
        )
    if isinstance(exc, httpx.HTTPStatusError):
        retryable = exc.response.status_code in _RETRYABLE_STATUS_CODES
        return retryable, IngestorError(
            f"番茄公开页状态异常: {exc}",
            error_code="public_page_http_error",
            retryable=retryable,
        )
    if isinstance(exc, httpx.TransportError):
        return True, IngestorError(
            f"番茄公开页网络错误: {exc}",
            error_code="public_page_network_error",
            retryable=True,
        )
    return False, IngestorError(
        f"番茄公开页请求失败: {exc}",
        error_code="public_page_fetch_failed",
        retryable=False,
    )


def _extract_router_data(html: str) -> dict[str, Any]:
    marker = "window._ROUTER_DATA"
    marker_index = html.find(marker)
    if marker_index < 0:
        raise IngestorError("页面缺少 window._ROUTER_DATA", error_code="public_page_parse_error")
    object_index = html.find("{", marker_index)
    if object_index < 0:
        raise IngestorError("页面路由数据不是 JSON 对象", error_code="public_page_parse_error")
    try:
        router_data, _ = json.JSONDecoder().raw_decode(html[object_index:])
    except json.JSONDecodeError as exc:
        raise IngestorError("页面路由数据无法解析", error_code="public_page_parse_error") from exc
    if not isinstance(router_data, dict):
        raise IngestorError("页面路由数据格式无效", error_code="public_page_parse_error")
    return router_data


def _extract_book_info(html: str, expected_book_id: str) -> dict[str, Any]:
    router_data = _extract_router_data(html)
    page_data = router_data.get("loaderData", {}).get("music_(id)/page", {}).get("pageData", {})
    if not isinstance(page_data, dict):
        raise IngestorError("页面缺少 pageData", error_code="public_page_parse_error")
    info = page_data.get("api_book_info")
    if not isinstance(info, dict):
        raise IngestorError("页面缺少 api_book_info", error_code="public_page_parse_error")
    actual_book_id = str(info.get("book_id", ""))
    if actual_book_id != expected_book_id:
        raise IngestorError(
            f"book_id 不匹配: expected={expected_book_id} actual={actual_book_id}",
            error_code="public_page_parse_error",
        )
    return info


def _optional_text(value: Any) -> str | None:
    if value in (None, ""):
        return None
    text = str(value).strip()
    return text or None
