from __future__ import annotations

from urllib.parse import urlparse

import httpx

from ..links import is_valid_id
from ..models import Candidate, IngestorError, SongQuery


class RemoteHttpLocator:
    """Calls a remote Android locator node over HTTP using protocol v1."""

    def __init__(
        self,
        url: str,
        token: str = "",
        *,
        timeout_seconds: float = 45.0,
        trust_env: bool = True,
    ) -> None:
        normalized = url.strip().rstrip("/")
        parsed = urlparse(normalized)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("远程定位器 URL 必须是有效的 http/https 地址")
        self.base_url = normalized
        self.endpoint = (
            normalized
            if normalized.endswith(("/v1/resolve", "/v1/align"))
            else f"{normalized}/v1/resolve"
        )
        self.token = token.strip()
        self.timeout_seconds = timeout_seconds
        self.trust_env = trust_env

    def close(self) -> None:
        return None

    def _headers(self) -> dict[str, str]:
        if not self.token:
            return {}
        return {
            "X-Ingestor-Token": self.token,
            "X-Resolver-Token": self.token,
        }

    def locate(self, query: SongQuery) -> list[Candidate]:
        payload = {
            "protocol_version": 1,
            "song": {
                "song_id": query.request_id or f"{query.title}|{query.artist}",
                "title": query.title,
                "artists": query.artist,
                "album": query.album,
                "version": query.version,
                "identifiers": [],
            },
        }
        try:
            response = httpx.post(
                self.endpoint,
                json=payload,
                headers=self._headers(),
                timeout=self.timeout_seconds,
                trust_env=self.trust_env,
            )
            response.raise_for_status()
            body = response.json()
        except httpx.TimeoutException as exc:
            raise IngestorError(
                f"远程定位器请求超时: {exc}", error_code="remote_locator_timeout", retryable=True
            ) from exc
        except httpx.HTTPStatusError as exc:
            code = (
                "remote_locator_auth_failed"
                if exc.response.status_code == 403
                else "remote_locator_unavailable"
            )
            raise IngestorError(
                f"远程定位器返回错误: {exc}",
                error_code=code,
                retryable=exc.response.status_code >= 500,
            ) from exc
        except httpx.HTTPError as exc:
            raise IngestorError(
                f"远程定位器网络异常: {exc}",
                error_code="remote_locator_unavailable",
                retryable=True,
            ) from exc
        except ValueError as exc:
            raise IngestorError(
                f"远程定位器返回无效 JSON: {exc}",
                error_code="remote_locator_protocol_error",
                retryable=False,
            ) from exc

        raw_candidates = body.get("candidates") if isinstance(body, dict) else None
        if not isinstance(raw_candidates, list):
            raise IngestorError(
                "远程定位器缺少 candidates 列表",
                error_code="remote_locator_protocol_error",
                retryable=False,
            )
        results: list[Candidate] = []
        for item in raw_candidates:
            if not isinstance(item, dict):
                continue
            book_id = str(item.get("book_id") or "").strip()
            if not is_valid_id(book_id):
                continue
            evidence = item.get("evidence")
            ev_dict = dict(evidence) if isinstance(evidence, dict) else {}
            raw_author = item.get("author_id") or ev_dict.get("author_id")
            author_id = str(raw_author).strip() if raw_author else None
            results.append(
                Candidate(
                    book_id=book_id,
                    title=str(item.get("title") or query.title).strip(),
                    artist=str(item.get("artist") or query.artist).strip(),
                    album=_opt_text(item.get("album")),
                    version=_opt_text(item.get("version")),
                    author_id=author_id if is_valid_id(author_id) else None,
                    source="remote_http",
                    evidence=ev_dict,
                )
            )
        return results

    def health(self, timeout_seconds: float = 5.0) -> dict[str, object]:
        root = (
            self.base_url[: -len("/v1/resolve")]
            if self.base_url.endswith("/v1/resolve")
            else self.base_url[: -len("/v1/align")]
            if self.base_url.endswith("/v1/align")
            else self.base_url
        )
        try:
            response = httpx.get(
                f"{root}/v1/health",
                headers=self._headers(),
                timeout=timeout_seconds,
                trust_env=self.trust_env,
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise IngestorError(
                f"远程定位器健康检查失败: {exc}",
                error_code="remote_locator_unavailable",
                retryable=True,
            ) from exc
        if not isinstance(payload, dict) or payload.get("status") != "ok":
            raise IngestorError(
                "远程定位器健康响应无效",
                error_code="remote_locator_protocol_error",
                retryable=False,
            )
        return {str(k): v for k, v in payload.items()}


def _opt_text(value: object) -> str | None:
    if value in (None, ""):
        return None
    text = str(value).strip()
    return text or None
