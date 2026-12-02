from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from difflib import SequenceMatcher

from .models import EvaluatedCandidate, MatchAssessment, SongQuery, VerifiedTrack

AUTO_CONFIRM_THRESHOLD = 0.9
MIN_CANDIDATE_CONFIDENCE = 0.72

_NOISE = re.compile(r"[\s\-—_·•,，.。!！?？'\"“”‘’()（）\[\]【】{}《》<>]+")
_ARTIST_SPLIT_RE = re.compile(
    r"(?:\s*[,，、/&;\uff1b\u00d7+\\]\s*|\s+(?:feat\.?|ft\.?)\s+)",
    re.IGNORECASE,
)
_PARENTHETICAL_SUFFIX_RE = re.compile(
    r"(?:[\s\-—_]*(?:\([^)]*\)|（[^）]*）|【[^】]*】|\[[^\]]*\]))+\s*$"
)
_CJK_VERSION_TERMS = (
    "伴奏",
    "纯音乐",
    "加速",
    "降速",
    "翻唱",
    "吉他版",
    "钢琴版",
    "高潮版",
    "片段",
    "弹唱",
    "纯享",
)
_ASCII_VERSION_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        r"(?<![a-z])dj(?![a-z])",
        r"(?<![a-z])live(?![a-z])",
        r"(?<![a-z])remix(?![a-z])",
        r"(?<![a-z])fast(?![a-z])",
        r"(?<![a-z])sped\s*up(?![a-z])",
        r"(?<![a-z])slowed(?![a-z])",
    )
)


def normalize(value: str | None) -> str:
    text = unicodedata.normalize("NFKC", value or "").casefold()
    return _NOISE.sub("", text)


def similarity(left: str | None, right: str | None) -> float:
    a, b = normalize(left), normalize(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


def artist_similarity(left: str | None, right: str | None) -> float:
    raw = similarity(left, right)
    if not left or not right:
        return raw
    left_tokens = [
        tok for tok in (normalize(part) for part in _ARTIST_SPLIT_RE.split(left)) if tok
    ]
    right_tokens = [
        tok for tok in (normalize(part) for part in _ARTIST_SPLIT_RE.split(right)) if tok
    ]
    if not left_tokens or not right_tokens:
        return raw
    if set(left_tokens) == set(right_tokens):
        return 1.0
    left_best = sum(
        max(_normalized_ratio(a, b) for b in right_tokens) for a in left_tokens
    ) / len(left_tokens)
    right_best = sum(
        max(_normalized_ratio(b, a) for a in left_tokens) for b in right_tokens
    ) / len(right_tokens)
    return max(raw, (left_best + right_best) / 2)


def query_cache_key(title: str, artist: str, version: str | None = None) -> str:
    return f"{normalize(title)}||{normalize(artist)}||{normalize(version)}"


def strip_search_parentheticals(title: str) -> str:
    """Strip trailing parenthetical suffixes for Tier 3 fallback search queries."""
    stripped = _PARENTHETICAL_SUFFIX_RE.sub("", title.strip()).strip()
    return stripped or title.strip()


def has_version_conflict(query_text: str, candidate_text: str) -> bool:
    """Detect mismatched edition qualifiers without false positives inside ASCII words."""
    left_norm = normalize(query_text)
    right_norm = normalize(candidate_text)
    if any((term in left_norm) != (term in right_norm) for term in _CJK_VERSION_TERMS):
        return True
    left_ascii = unicodedata.normalize("NFKC", query_text).casefold()
    right_ascii = unicodedata.normalize("NFKC", candidate_text).casefold()
    return any(
        bool(pattern.search(left_ascii)) != bool(pattern.search(right_ascii))
        for pattern in _ASCII_VERSION_PATTERNS
    )


def assess_candidate(query: SongQuery, track: VerifiedTrack) -> MatchAssessment:
    title_score = similarity(query.title, track.title)
    artist_score = artist_similarity(query.artist, track.artist)
    album_score = similarity(query.album, track.album) if query.album else 0.0
    version_score = similarity(query.version, track.version) if query.version else 0.0

    optional_parts = [score for score in (album_score, version_score) if score > 0]
    optional_score = sum(optional_parts) / len(optional_parts) if optional_parts else 0.0
    confidence = round(
        title_score * 0.55 + artist_score * 0.35 + optional_score * 0.10,
        4,
    )

    version_conflict = has_version_conflict(
        f"{query.title} {query.version or ''}",
        f"{track.title} {track.version or ''}",
    )
    reasons: list[str] = []
    if title_score == 1:
        reasons.append("歌名完全一致")
    elif title_score >= 0.9:
        reasons.append("歌名高度相似")
    if artist_score == 1:
        reasons.append("艺人完全一致")
    elif artist_score >= 0.85:
        reasons.append("艺人高度相似")
    if version_conflict:
        reasons.append("版本词存在冲突")

    auto_confirmable = (
        confidence >= AUTO_CONFIRM_THRESHOLD
        and title_score >= 0.98
        and artist_score >= 0.95
        and not version_conflict
    )
    return MatchAssessment(
        confidence=confidence,
        title_score=round(title_score, 4),
        artist_score=round(artist_score, 4),
        album_score=round(album_score, 4),
        version_score=round(version_score, 4),
        auto_confirmable=auto_confirmable,
        version_conflict=version_conflict,
        reasons=tuple(reasons),
    )


def is_unambiguous_match(candidates: Sequence[EvaluatedCandidate]) -> bool:
    if not candidates:
        return False
    top = candidates[0]
    if not top.auto_confirmable:
        return False
    unique_ids = {item.book_id for item in candidates}
    if len(unique_ids) == 1:
        return True
    for other in candidates[1:]:
        if other.book_id == top.book_id:
            continue
        return (top.confidence - other.confidence) >= 0.05
    return True


def _normalized_ratio(left: str, right: str) -> float:
    if left == right:
        return 1.0
    return SequenceMatcher(None, left, right).ratio()
