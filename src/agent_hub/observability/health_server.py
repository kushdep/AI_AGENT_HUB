"""Minimal internal HTTP server for non-API processes: ``/healthz``, ``/readyz``, ``/metrics``."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable

from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

ReadinessCheck = Callable[[], Awaitable[dict[str, bool]]]


class HealthServer:
    def __init__(self, port: int, readiness: ReadinessCheck, host: str = "0.0.0.0") -> None:  # noqa: S104
        self._port = port
        self._host = host
        self._readiness = readiness
        self._server: asyncio.Server | None = None

    async def _respond(
        self, writer: asyncio.StreamWriter, status: str, body: bytes, content_type: str
    ) -> None:
        writer.write(
            f"HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\nContent-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n".encode()
            + body
        )
        await writer.drain()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request_line = (await asyncio.wait_for(reader.readline(), timeout=5)).decode(errors="replace")
            path = request_line.split(" ")[1] if " " in request_line else "/"
            if path == "/healthz":
                await self._respond(writer, "200 OK", b'{"status":"ok"}', "application/json")
            elif path == "/readyz":
                checks = await self._readiness()
                ok = all(checks.values())
                body = json.dumps({"ready": ok, "checks": checks}).encode()
                await self._respond(
                    writer, "200 OK" if ok else "503 Service Unavailable", body, "application/json"
                )
            elif path == "/metrics":
                await self._respond(writer, "200 OK", generate_latest(), CONTENT_TYPE_LATEST)
            else:
                await self._respond(writer, "404 Not Found", b"", "text/plain")
        except (TimeoutError, ConnectionError, IndexError):
            pass
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, self._host, self._port)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
