from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .guard import IpNetwork, is_source_allowed

DEFAULT_MAX_BODY_BYTES = 1_048_576  # 1 MiB
_NO_STORE_HEADER = {"Cache-Control": "no-store"}


def _payload_too_large() -> dict[str, Any]:
    return {
        "status": "error",
        "error_code": "payload_too_large",
        "retryable": False,
        "reason": "请求体超过大小限制",
    }


async def _send_json(send: Send, *, status_code: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status_code,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body, "more_body": False})


class HttpSecurityMiddleware:
    """Enforce source allowlist, 1 MiB body limit, and Cache-Control: no-store on all HTTP calls."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        allow_networks: tuple[IpNetwork, ...],
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    ) -> None:
        self.app = app
        self.allow_networks = allow_networks
        self.max_body_bytes = max(1, max_body_bytes)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        client = scope.get("client")
        client_host = (
            str(client[0]) if isinstance(client, tuple | list) and client and client[0] else None
        )
        if not is_source_allowed(client_host, self.allow_networks):
            await _send_json(
                send,
                status_code=403,
                payload={
                    "status": "error",
                    "error_code": "forbidden_source",
                    "retryable": False,
                    "reason": "来源 IP 不在允许列表",
                    "detail": "来源 IP 不在允许列表",
                },
            )
            return

        raw_headers: Iterable[tuple[bytes, bytes]] = scope.get("headers", ())
        for name, value in raw_headers:
            if name.lower() != b"content-length":
                continue
            try:
                content_length = int(value.decode("ascii").strip())
            except (UnicodeDecodeError, ValueError):
                content_length = -1
            if content_length < 0:
                await _send_json(
                    send,
                    status_code=400,
                    payload={
                        "status": "error",
                        "error_code": "invalid_content_length",
                        "retryable": False,
                        "reason": "无效的 Content-Length 请求头",
                    },
                )
                return
            if content_length > self.max_body_bytes:
                await _send_json(send, status_code=413, payload=_payload_too_large())
                return

        buffered: list[Message] = []
        total_bytes = 0
        while True:
            message = await receive()
            if message.get("type") != "http.request":
                buffered.append(message)
                break
            chunk = message.get("body", b"")
            if isinstance(chunk, bytes | bytearray):
                total_bytes += len(chunk)
                if total_bytes > self.max_body_bytes:
                    await _send_json(send, status_code=413, payload=_payload_too_large())
                    return
            buffered.append(message)
            if not message.get("more_body", False):
                break

        idx = 0

        async def replay_receive() -> Message:
            nonlocal idx
            if idx < len(buffered):
                msg = buffered[idx]
                idx += 1
                return msg
            return await receive()

        async def guarded_send(message: Message) -> None:
            if message.get("type") == "http.response.start":
                headers = [
                    (k, v)
                    for k, v in message.get("headers", ())
                    if k.lower() != b"cache-control"
                ]
                headers.append((b"cache-control", b"no-store"))
                updated = dict(message)
                updated["headers"] = headers
                await send(updated)
                return
            await send(message)

        await self.app(scope, replay_receive, guarded_send)


def install_security_and_error_handlers(
    app: FastAPI,
    *,
    allow_networks: tuple[IpNetwork, ...],
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
) -> None:
    """Attach global ASGI security middleware and structured JSON error handlers."""
    app.add_middleware(
        HttpSecurityMiddleware,
        allow_networks=allow_networks,
        max_body_bytes=max_body_bytes,
    )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(_request: Request, exc: Exception) -> JSONResponse:
        detail = jsonable_encoder(exc.errors()) if isinstance(exc, RequestValidationError) else []
        return JSONResponse(
            status_code=422,
            headers=_NO_STORE_HEADER,
            content={
                "status": "error",
                "error_code": "validation_error",
                "retryable": False,
                "reason": "请求参数校验失败",
                "detail": detail,
            },
        )

    @app.exception_handler(Exception)
    async def handle_internal_error(_request: Request, _exc: Exception) -> JSONResponse:
        return JSONResponse(
            status_code=500,
            headers=_NO_STORE_HEADER,
            content={
                "status": "error",
                "error_code": "internal_error",
                "retryable": False,
                "reason": "服务内部错误",
            },
        )
