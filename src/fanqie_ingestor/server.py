from __future__ import annotations

import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field

from . import __version__
from .config import IngestorConfig
from .engine import FanqieIngestor
from .guard import parse_allow_sources
from .http_security import install_security_and_error_handlers
from .links import is_valid_id, normalize_track_url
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
    allow_android: bool = True


class AlignBatchRequest(BaseModel):
    items: list[AlignRequestItem] = Field(min_length=1, max_length=50)
    use_cache: bool = True
    allow_android: bool = True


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


def _busy_response(reason: str = "Android 定位器正忙，请稍后重试") -> JSONResponse:
    return JSONResponse(
        status_code=503,
        headers={"Retry-After": "5"},
        content={
            "status": "error",
            "error_code": "ingestor_busy",
            "retryable": True,
            "reason": reason,
        },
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
    allow_networks = parse_allow_sources(active_config.allow_sources)

    owns_ingestor = ingestor is None
    active_ingestor = ingestor or FanqieIngestor(active_config)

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
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    install_security_and_error_handlers(app, allow_networks=allow_networks)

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
            "runtime_state": active_ingestor.runtime.state,
            "idle_stop_seconds": active_config.idle_stop_seconds,
            "stop_on_close": active_config.stop_on_close,
            **active_ingestor.health_diagnostics(),
            "stats": active_ingestor.store.stats(),
        }

    @app.get("/v1/stats", dependencies=[Depends(require_token)])
    def stats() -> dict[str, Any]:
        return {"status": "ok", "stats": active_ingestor.store.stats()}

    @app.get("/v1/tracks/{book_id}", dependencies=[Depends(require_token)], response_model=None)
    def verify_track(book_id: str, fresh: bool = False) -> dict[str, Any] | Response:
        clean_id = book_id.strip()
        if not is_valid_id(clean_id):
            return JSONResponse(
                status_code=400,
                content={
                    "status": "error",
                    "error_code": "invalid_book_id",
                    "retryable": False,
                    "reason": "book_id 必须是 10-30 位纯数字",
                },
            )
        try:
            evidence = active_ingestor.verify_track(clean_id, fresh=fresh)
        except IngestorError as exc:
            status_code = 504 if exc.error_code == "public_page_timeout" else 502
            return JSONResponse(
                status_code=status_code,
                content={
                    "status": "error",
                    "error_code": exc.error_code,
                    "retryable": exc.retryable,
                    "reason": str(exc),
                },
            )
        track = evidence.track
        return {
            "status": "ok",
            "book_id": track.book_id,
            "track_url": normalize_track_url(track.book_id),
            "title": track.title,
            "artist": track.artist,
            "album": track.album,
            "version": track.version,
            "genre": track.genre,
            "author_id": track.author_id,
            "response_sha256": evidence.response_sha256,
            "from_cache": evidence.from_cache,
        }

    @app.post("/v1/runtime/start", dependencies=[Depends(require_token)], response_model=None)
    def start_runtime() -> dict[str, Any] | Response:
        try:
            active_ingestor.start_runtime()
        except IngestorError as exc:
            if exc.error_code == "ingestor_busy":
                return _busy_response(str(exc))
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        return {
            "status": "ok",
            "on_demand_configured": active_ingestor.runtime.configured,
            "runtime_active": active_ingestor.runtime.is_active,
        }

    @app.post("/v1/runtime/stop", dependencies=[Depends(require_token)], response_model=None)
    def stop_runtime() -> dict[str, Any] | Response:
        try:
            active_ingestor.stop_runtime()
        except IngestorError as exc:
            if exc.error_code == "ingestor_busy":
                return _busy_response(str(exc))
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        return {
            "status": "ok",
            "on_demand_configured": active_ingestor.runtime.configured,
            "runtime_active": active_ingestor.runtime.is_active,
        }

    @app.post("/v1/circuit/reset", dependencies=[Depends(require_token)])
    def reset_circuit() -> dict[str, Any]:
        return {"status": "ok", **active_ingestor.reset_circuit()}

    @app.post("/v1/align", dependencies=[Depends(require_token)], response_model=None)
    def align_one(payload: AlignRequestItem) -> dict[str, Any] | Response:
        query = _to_song_query(payload)
        result = active_ingestor.align_one(
            query,
            use_cache=payload.use_cache,
            allow_android=payload.allow_android,
        )
        if result.error_code == "ingestor_busy":
            return _busy_response(result.reason)
        return result.to_dict()

    @app.post("/v1/align/batch", dependencies=[Depends(require_token)])
    def align_batch(payload: AlignBatchRequest) -> dict[str, Any]:
        threshold = active_config.max_consecutive_errors
        results: list[AlignResult] = []
        consecutive_errors = 0
        aborted = False
        abort_reason: str | None = None
        for item in payload.items:
            result = active_ingestor.align_one(
                _to_song_query(item),
                use_cache=payload.use_cache and item.use_cache,
                allow_android=payload.allow_android and item.allow_android,
            )
            results.append(result)
            if result.status is AlignStatus.ERROR:
                if result.error_code == "search_verification_required":
                    aborted = True
                    abort_reason = f"触发人机验证立即熔断 ({result.reason})"
                    break
                if result.error_code in {"ingestor_busy", "circuit_open"}:
                    continue
                consecutive_errors += 1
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
            "circuit_open": bool(active_ingestor.circuit.snapshot()["circuit_open"]),
            "results": [r.to_dict() for r in results],
        }

    @app.post("/v1/resolve", dependencies=[Depends(require_token)], response_model=None)
    def compat_resolve(payload: _CompatResolveRequest) -> dict[str, Any] | Response:
        if payload.protocol_version != 1:
            raise HTTPException(status_code=400, detail="不支持的协议版本")
        query = SongQuery(
            title=payload.song.title,
            artist=payload.song.artists,
            request_id=payload.song.song_id,
            album=payload.song.album,
            version=payload.song.version,
        )
        result = active_ingestor.align_one(query)
        if result.error_code == "ingestor_busy":
            return _busy_response(result.reason)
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
