from __future__ import annotations

import secrets
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from . import __version__
from .config import IngestorConfig
from .engine import FanqieIngestor
from .models import AlignResult, AlignStatus, IngestorError, SongQuery


class AlignRequestItem(BaseModel):
    request_id: str = ""
    title: str = ""
    artist: str = ""
    album: str | None = None
    version: str | None = None
    known_book_id: str | None = None
    known_track_url: str | None = None
    use_cache: bool = True


class AlignBatchRequest(BaseModel):
    items: list[AlignRequestItem] = Field(min_length=1, max_length=50)
    use_cache: bool = True


class _CompatSongInput(BaseModel):
    song_id: str = Field(min_length=1, max_length=100)
    title: str = Field(min_length=1, max_length=300)
    artists: str = Field(min_length=1, max_length=300)
    album: str | None = None
    version: str | None = None


class _CompatResolveRequest(BaseModel):
    protocol_version: int = 1
    song: _CompatSongInput


def _to_song_query(item: AlignRequestItem) -> SongQuery:
    return SongQuery(
        title=item.title,
        artist=item.artist,
        request_id=item.request_id,
        album=item.album,
        version=item.version,
        known_book_id=item.known_book_id,
        known_track_url=item.known_track_url,
    )


def create_app(
    config: IngestorConfig | None = None,
    *,
    ingestor: FanqieIngestor | None = None,
) -> FastAPI:
    active_config = config or IngestorConfig.from_env()
    token = active_config.server_token.strip()
    if not token or token == "replace-with-a-random-local-token":
        raise ValueError("启动入库 HTTP 服务前必须配置有效的 FANQIE_INGEST_TOKEN")

    owns_ingestor = ingestor is None
    active_ingestor = ingestor or FanqieIngestor(active_config)
    align_lock = threading.Lock()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            if owns_ingestor:
                active_ingestor.close()

    app = FastAPI(
        title="番茄音乐独立入库组件",
        version=__version__,
        lifespan=lifespan,
    )

    def require_token(
        x_ingestor_token: Annotated[str | None, Header()] = None,
        x_resolver_token: Annotated[str | None, Header()] = None,
    ) -> None:
        supplied = (x_ingestor_token or x_resolver_token or "").strip()
        if not supplied or not secrets.compare_digest(supplied, token):
            raise HTTPException(status_code=403, detail="入库服务令牌无效")

    @app.get("/v1/health", dependencies=[Depends(require_token)])
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": __version__,
            "locator_mode": active_config.locator_mode,
            "extract_mode": active_config.android.extract_mode,
            "verify_public_page": active_config.verify_public_page,
            "on_demand_configured": active_ingestor.runtime.configured,
            "runtime_active": active_ingestor.runtime.is_active,
            "idle_stop_seconds": active_config.idle_stop_seconds,
            "stop_on_close": active_config.stop_on_close,
            "stats": active_ingestor.store.stats(),
        }

    @app.get("/v1/stats", dependencies=[Depends(require_token)])
    def stats() -> dict[str, Any]:
        return {"status": "ok", "stats": active_ingestor.store.stats()}

    @app.post("/v1/runtime/stop", dependencies=[Depends(require_token)])
    def stop_runtime() -> dict[str, Any]:
        with align_lock:
            try:
                active_ingestor.runtime.stop_now(raise_on_error=True)
            except IngestorError as exc:
                raise HTTPException(status_code=500, detail=str(exc)) from exc
        return {
            "status": "ok",
            "on_demand_configured": active_ingestor.runtime.configured,
            "runtime_active": active_ingestor.runtime.is_active,
        }

    @app.post("/v1/align", dependencies=[Depends(require_token)])
    def align_one(payload: AlignRequestItem) -> dict[str, Any]:
        query = _to_song_query(payload)
        with align_lock:
            result = active_ingestor.align_one(query, use_cache=payload.use_cache)
        return result.to_dict()

    @app.post("/v1/align/batch", dependencies=[Depends(require_token)])
    def align_batch(payload: AlignBatchRequest) -> dict[str, Any]:
        threshold = active_config.max_consecutive_errors
        results: list[AlignResult] = []
        consecutive_errors = 0
        aborted = False
        abort_reason: str | None = None
        with align_lock:
            for item in payload.items:
                result = active_ingestor.align_one(
                    _to_song_query(item), use_cache=payload.use_cache
                )
                results.append(result)
                if result.status is AlignStatus.ERROR:
                    consecutive_errors += 1
                    if result.error_code == "search_verification_required":
                        aborted = True
                        abort_reason = f"触发人机验证立即熔断 ({result.reason})"
                        break
                    if threshold > 0 and consecutive_errors >= threshold:
                        detail = result.error_code or result.reason
                        aborted = True
                        abort_reason = (
                            f"连续 {consecutive_errors} 次入库异常触发熔断 (last={detail})"
                        )
                        break
                else:
                    consecutive_errors = 0
        return {
            "total": len(payload.items),
            "processed": len(results),
            "aligned": sum(r.status is AlignStatus.ALIGNED for r in results),
            "needs_review": sum(r.status is AlignStatus.NEEDS_REVIEW for r in results),
            "not_found": sum(r.status is AlignStatus.NOT_FOUND for r in results),
            "error": sum(r.status is AlignStatus.ERROR for r in results),
            "aborted": aborted,
            "abort_reason": abort_reason,
            "results": [r.to_dict() for r in results],
        }

    @app.post("/v1/resolve", dependencies=[Depends(require_token)])
    def compat_resolve(payload: _CompatResolveRequest) -> dict[str, Any]:
        if payload.protocol_version != 1:
            raise HTTPException(status_code=400, detail="不支持的协议版本")
        query = SongQuery(
            title=payload.song.title,
            artist=payload.song.artists,
            request_id=payload.song.song_id,
            album=payload.song.album,
            version=payload.song.version,
        )
        with align_lock:
            result = active_ingestor.align_one(query)
        return {
            "protocol_version": 1,
            "status": result.status.value,
            "book_id": result.book_id,
            "track_url": result.track_url,
            "author_id": result.author_id,
            "candidates": [
                {
                    "book_id": cand.book_id,
                    "title": cand.title,
                    "artist": cand.artist,
                    "album": cand.album,
                    "version": cand.version,
                    "author_id": cand.author_id,
                    "evidence": {
                        "source": cand.source,
                        "confidence": cand.confidence,
                        "author_id": cand.author_id,
                    },
                }
                for cand in result.candidates
            ],
        }

    return app
