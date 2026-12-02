from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

_ALLOWED_HOSTS = frozenset(
    {
        "novelfm.com",
        "www.novelfm.com",
        "m.novelfm.com",
        "changdunovel.com",
        "m.changdunovel.com",
    }
)
_ID_RE = re.compile(r"^[0-9]{10,30}$")
_MUSIC_PATH_RE = re.compile(r"^/music/([0-9]{10,30})/?$")
_AUTHOR_PATH_RE = re.compile(r"^/music-author/([0-9]{10,30})/?$")
_URL_CANDIDATE_RE = re.compile(r"https?://[^\s<>\"'\]\x00-\x1f\x7f-\U0010ffff]+")

_BOOK_QUERY_PATHS = frozenset(
    {
        "/music",
        "/music-share",
        "/ug-lite-ssr/pages/music-share",
        "/ug-ssr/pages/music-share",
    }
)
_AUTHOR_QUERY_PATHS = frozenset(
    {
        "/music-author",
        "/music-author-share",
        "/ug-lite-ssr/pages/music-author-share",
        "/ug-ssr/pages/music-author-share",
    }
)
_TRAILING_PUNCTUATION = ".,;:!?)"


def is_valid_id(value: str | None) -> bool:
    """Return True when value is a 10-30 digit Fanqie numeric identifier."""
    return isinstance(value, str) and bool(_ID_RE.fullmatch(value.strip()))


def normalize_track_url(book_id: str) -> str:
    """Build the canonical Fanqie public track URL."""
    stripped = book_id.strip()
    if not _ID_RE.fullmatch(stripped):
        raise ValueError("番茄 book_id 必须是 10 到 30 位数字")
    return f"https://www.novelfm.com/music/{stripped}"


def normalize_author_url(author_id: str) -> str:
    """Build the canonical Fanqie public author URL."""
    stripped = author_id.strip()
    if not _ID_RE.fullmatch(stripped):
        raise ValueError("番茄 author_id 必须是 10 到 30 位数字")
    return f"https://www.novelfm.com/music-author/{stripped}"


def extract_book_id(raw: str) -> str:
    """Accept either a bare 10-30 digit book_id or a Fanqie track share URL/text."""
    stripped = raw.strip()
    if _ID_RE.fullmatch(stripped):
        return stripped
    return _extract_id_from_text(
        stripped,
        path_pattern=_MUSIC_PATH_RE,
        query_paths=_BOOK_QUERY_PATHS,
        query_keys=("book_id", "bookId", "music_id"),
        kind_label="歌曲",
        id_field="book_id",
    )


def extract_author_id(raw: str) -> str:
    """Accept either a bare 10-30 digit author_id or a Fanqie author share URL/text."""
    stripped = raw.strip()
    if _ID_RE.fullmatch(stripped):
        return stripped
    return _extract_id_from_text(
        stripped,
        path_pattern=_AUTHOR_PATH_RE,
        query_paths=_AUTHOR_QUERY_PATHS,
        query_keys=("author_id", "authorId"),
        kind_label="歌手主页",
        id_field="author_id",
    )


def _extract_id_from_text(
    raw: str,
    *,
    path_pattern: re.Pattern[str],
    query_paths: frozenset[str],
    query_keys: tuple[str, ...],
    kind_label: str,
    id_field: str,
) -> str:
    if not raw:
        raise ValueError(f"番茄{kind_label}链接不能为空")
    urls = [
        match.group(0).rstrip(_TRAILING_PUNCTUATION)
        for match in _URL_CANDIDATE_RE.finditer(raw)
    ]
    if not urls:
        parsed_direct = urlparse(raw)
        if parsed_direct.scheme and parsed_direct.scheme not in {"http", "https"}:
            raise ValueError(f"番茄{kind_label}链接协议无效")
        raise ValueError(f"番茄{kind_label}链接缺少有效 http/https 地址")
    last_error: ValueError | None = None
    for candidate_url in urls:
        try:
            return _extract_id_from_single_url(
                candidate_url,
                path_pattern=path_pattern,
                query_paths=query_paths,
                query_keys=query_keys,
                kind_label=kind_label,
                id_field=id_field,
            )
        except ValueError as exc:
            last_error = exc
    assert last_error is not None
    raise last_error


def _extract_id_from_single_url(
    url: str,
    *,
    path_pattern: re.Pattern[str],
    query_paths: frozenset[str],
    query_keys: tuple[str, ...],
    kind_label: str,
    id_field: str,
) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError(f"番茄{kind_label}链接协议无效")
    host = (parsed.hostname or "").casefold()
    if host not in _ALLOWED_HOSTS:
        raise ValueError(f"番茄{kind_label}链接域名不受支持")
    path_match = path_pattern.fullmatch(parsed.path)
    path_id = path_match.group(1) if path_match else ""
    normalized_path = parsed.path.rstrip("/") or "/"
    query_id = ""
    if normalized_path in query_paths or path_id:
        query_map = parse_qs(parsed.query)
        for key in query_keys:
            values = query_map.get(key, [])
            if len(values) == 1 and _ID_RE.fullmatch(values[0].strip()):
                query_id = values[0].strip()
                break
    if path_id and query_id and path_id != query_id:
        raise ValueError(f"番茄{kind_label}链接中的 {id_field} 前后冲突")
    resolved = path_id or query_id
    if not _ID_RE.fullmatch(resolved):
        raise ValueError(f"番茄{kind_label}链接缺少有效 {id_field}")
    return resolved
