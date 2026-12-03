from __future__ import annotations

import ipaddress
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import Any

from .matching import query_cache_key
from .models import AlignResult, AlignStatus, SongQuery
from .store_schema import utc_now_iso

IpNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

_NON_LOCATOR_ERROR_CODES = frozenset(
    {
        "invalid_query",
        "invalid_known_identifier",
        "conflicting_known_ids",
        "ingestor_busy",
        "circuit_open",
    }
)


class AndroidCircuitBreaker:
    """Thread-safe process-level circuit breaker for Android locate requests."""

    def __init__(
        self,
        *,
        max_consecutive_errors: int = 3,
        cooldown_seconds: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_consecutive_errors = max(0, max_consecutive_errors)
        self.cooldown_seconds = max(0.0, cooldown_seconds)
        self._clock = clock
        self._lock = threading.RLock()
        self._open = False
        self._reason = ""
        self._opened_at: str | None = None
        self._opened_mono: float | None = None
        self._consecutive_errors = 0
        self._last_error_code: str | None = None

    def check_open(self) -> tuple[bool, str]:
        with self._lock:
            self._expire_if_due_locked()
            return self._open, self._reason

    def record_success(self) -> None:
        with self._lock:
            self._open = False
            self._reason = ""
            self._opened_at = None
            self._opened_mono = None
            self._consecutive_errors = 0
            self._last_error_code = None

    def record_error(self, error_code: str | None, reason: str) -> None:
        with self._lock:
            self._expire_if_due_locked()
            if error_code in _NON_LOCATOR_ERROR_CODES:
                return
            self._consecutive_errors += 1
            self._last_error_code = error_code
            if error_code == "search_verification_required":
                self._open_locked(f"触发人机验证立即熔断: {reason}")
            elif (
                self.max_consecutive_errors > 0
                and self._consecutive_errors >= self.max_consecutive_errors
            ):
                detail = error_code or reason
                self._open_locked(
                    f"连续 {self._consecutive_errors} 次定位异常触发熔断 (last={detail})"
                )

    def reset(self) -> dict[str, Any]:
        with self._lock:
            self._clear_locked()
            return self._snapshot_locked()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._expire_if_due_locked()
            return self._snapshot_locked()

    def _open_locked(self, reason: str) -> None:
        self._open = True
        self._reason = reason
        self._opened_at = utc_now_iso()
        self._opened_mono = self._clock()

    def _clear_locked(self) -> None:
        self._open = False
        self._reason = ""
        self._opened_at = None
        self._opened_mono = None
        self._consecutive_errors = 0
        self._last_error_code = None

    def _expire_if_due_locked(self) -> None:
        if not self._open or self.cooldown_seconds <= 0 or self._opened_mono is None:
            return
        if (self._clock() - self._opened_mono) >= self.cooldown_seconds:
            self._clear_locked()

    def _snapshot_locked(self) -> dict[str, Any]:
        return {
            "circuit_open": self._open,
            "circuit_reason": self._reason or None,
            "circuit_opened_at": self._opened_at,
            "consecutive_errors": self._consecutive_errors,
            "last_error_code": self._last_error_code,
        }


class MissResultCache:
    """Bounded in-memory short-TTL cache for completed non-error miss/review results."""

    def __init__(
        self,
        *,
        ttl_seconds: float = 600.0,
        max_entries: int = 1024,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ttl_seconds = max(0.0, ttl_seconds)
        self.max_entries = max(1, max_entries)
        self._clock = clock
        self._lock = threading.RLock()
        self._entries: dict[str, tuple[float, AlignResult]] = {}

    def get(self, query: SongQuery) -> AlignResult | None:
        if self.ttl_seconds <= 0:
            return None
        key = query_cache_key(query.title, query.artist, query.version)
        with self._lock:
            item = self._entries.get(key)
            if item is None:
                return None
            stored_at, cached = item
            if (self._clock() - stored_at) >= self.ttl_seconds:
                del self._entries[key]
                return None
            return replace(
                cached,
                request_id=query.request_id,
                query_title=query.title,
                query_artist=query.artist,
            )

    def put(self, query: SongQuery, result: AlignResult) -> None:
        if self.ttl_seconds <= 0:
            return
        if result.status not in {AlignStatus.NOT_FOUND, AlignStatus.NEEDS_REVIEW}:
            return
        if result.miss_reason == "android_disabled":
            return
        key = query_cache_key(query.title, query.artist, query.version)
        now = self._clock()
        with self._lock:
            self._purge_expired_locked(now)
            self._entries.pop(key, None)
            while len(self._entries) >= self.max_entries:
                oldest = min(self._entries, key=lambda k: self._entries[k][0])
                del self._entries[oldest]
            self._entries[key] = (now, result)

    def invalidate(self, query: SongQuery) -> None:
        key = query_cache_key(query.title, query.artist, query.version)
        with self._lock:
            self._entries.pop(key, None)

    def size(self) -> int:
        if self.ttl_seconds <= 0:
            return 0
        with self._lock:
            self._purge_expired_locked(self._clock())
            return len(self._entries)

    def _purge_expired_locked(self, now: float) -> None:
        expired = [
            key
            for key, (stored_at, _value) in self._entries.items()
            if (now - stored_at) >= self.ttl_seconds
        ]
        for key in expired:
            del self._entries[key]


def parse_allow_sources(raw: Sequence[str] | str) -> tuple[IpNetwork, ...]:
    """Parse IP or CIDR allowlist entries into validated network objects."""
    parts = raw.split(",") if isinstance(raw, str) else list(raw)
    networks: list[IpNetwork] = []
    for item in parts:
        token = item.strip()
        if not token:
            continue
        try:
            networks.append(ipaddress.ip_network(token, strict=False))
        except ValueError as exc:
            raise ValueError(f"无效的来源 IP/CIDR 配置: {token}") from exc
    return tuple(networks)


def is_source_allowed(client_host: str | None, networks: Sequence[IpNetwork]) -> bool:
    """Check whether a remote client IP is allowed by the configured IP/CIDR allowlist."""
    if not networks:
        return True
    if not client_host or not client_host.strip():
        return False
    try:
        addr = ipaddress.ip_address(client_host.strip())
    except ValueError:
        return False
    candidates = [addr]
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        candidates.append(addr.ipv4_mapped)
    return any(cand in net for net in networks for cand in candidates)
