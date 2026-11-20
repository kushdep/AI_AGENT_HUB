"""Pure ASGI middleware: request id, access log, HTTP metrics and body limit (LLD 02, LLD 00 section 9a).

Pure ASGI (not ``BaseHTTPMiddleware``) so SSE responses stream without buffering.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from agent_hub.common.errors import HubError
from agent_hub.common.request_id import current_request_id, resolve_request_id
from agent_hub.observability.logging import bound_context, get_logger
from agent_hub.observability.metrics import http_request_duration_seconds, http_requests_total

log = get_logger("agent_hub.access")


class PayloadTooLarge(HubError):
    code = "PAYLOAD_TOO_LARGE"
    status = 413


UPLOAD_PATH = re.compile(r"^/v1/workflows/[^/]+/invoke$")


class RequestContextMiddleware:
    def __init__(
        self, app: ASGIApp, *, max_body_bytes: int = 1_048_576, max_upload_bytes: int | None = None
    ) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes
        self.max_upload_bytes = max_upload_bytes or max_body_bytes

    def _limit(self, path: str, content_type: str) -> int:
        """Multipart workflow invokes carry documents and get the larger upload limit."""
        if content_type.startswith("multipart/form-data") and UPLOAD_PATH.match(path):
            return max(self.max_upload_bytes, self.max_body_bytes)
        return self.max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        resolved = resolve_request_id(headers.get("x-request-id"))
        request_id = resolved.request_id
        scope.setdefault("state", {})["request_id"] = request_id
        token = current_request_id.set(request_id)
        started = time.perf_counter()
        status_holder = {"status": 500}

        async def send_wrapper(message: Message) -> None:
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
                raw_headers = list(message.get("headers", []))
                raw_headers = [(k, v) for k, v in raw_headers if k.lower() != b"x-request-id"]
                raw_headers.append((b"x-request-id", request_id.encode()))
                message["headers"] = raw_headers
            await send(message)

        with bound_context(request_id=request_id):
            if resolved.rejected_preview is not None:
                log.warning(
                    "request_id_rejected",
                    request_id_rejected=True,
                    rejected_preview=resolved.rejected_preview,
                )
            try:
                length = int(headers.get("content-length") or 0)
            except ValueError:
                length = 0
            limit = self._limit(scope.get("path", ""), headers.get("content-type", ""))
            try:
                if length > limit:
                    await self._reject(
                        send_wrapper, PayloadTooLarge("Request body is too large."), request_id
                    )
                else:
                    await self.app(scope, self._limited(receive, limit), send_wrapper)
            finally:
                current_request_id.reset(token)
                route = scope.get("route")
                route_path = getattr(route, "path", "unmatched")
                elapsed = time.perf_counter() - started
                status = status_holder["status"]
                http_requests_total.labels(route=route_path, method=scope["method"], status=str(status)).inc()
                http_request_duration_seconds.labels(route=route_path).observe(elapsed)
                state: dict[str, Any] = scope.get("state", {})
                log.info(
                    "http_request",
                    method=scope["method"],
                    route=route_path,
                    status=status,
                    duration_ms=round(elapsed * 1000, 1),
                    tenant_id=state.get("tenant_id"),
                    client_app=state.get("client_app"),
                )

    def _limited(self, receive: Receive, limit: int) -> Receive:
        received = 0

        async def wrapped() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise PayloadTooLarge("Request body is too large.")
            return message

        return wrapped

    @staticmethod
    async def _reject(send: Send, error: HubError, request_id: str) -> None:
        body = json.dumps(error.envelope(request_id)).encode()
        await send(
            {
                "type": "http.response.start",
                "status": error.status,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": body})
