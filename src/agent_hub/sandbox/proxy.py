"""Public-only HTTP/CONNECT proxy. Every tunnel resolves and pins checked IPs."""

from __future__ import annotations

import asyncio
import contextlib
from urllib.parse import urlsplit

from agent_hub.common.egress import EgressPolicy


async def checked_target(target: str, connect: bool, policy: EgressPolicy) -> tuple[str, int, list[str], str]:
    url = urlsplit("https://" + target if connect else target)
    port = url.port or (443 if url.scheme == "https" else 80)
    if url.scheme not in {"http", "https"} or port not in {80, 443} or (connect and port != 443):
        raise ValueError("Proxy permits HTTP and HTTPS only")
    addresses = await policy.check_url(url.geturl())
    return url.hostname or "", port, addresses, (url.path or "/") + ("?" + url.query if url.query else "")


async def pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    transferred = 0
    while data := await reader.read(16384):
        transferred += len(data)
        if transferred > 10 * 1024 * 1024:
            raise ValueError("Proxy connection byte limit exceeded")
        writer.write(data)
        await writer.drain()


async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, policy: EgressPolicy) -> None:
    remote = None
    try:
        async with asyncio.timeout(60):
            header = await reader.readuntil(b"\r\n\r\n")
            if len(header) > 16384:
                raise ValueError("Header too large")
            lines = header.decode("latin-1").split("\r\n")
            method, target, _version = lines[0].split(" ", 2)
            host, port, addresses, path = await checked_target(target, method == "CONNECT", policy)
            upstream, remote = await asyncio.open_connection(addresses[0], port)
            if method == "CONNECT":
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
            else:
                if method not in {"GET", "HEAD"}:
                    raise ValueError("Browser proxy accepts read requests only")
                filtered = [
                    line
                    for line in lines[1:]
                    if line
                    and line.split(":", 1)[0].lower()
                    not in {"host", "proxy-authorization", "proxy-connection", "connection"}
                ]
                remote.write(
                    (
                        f"{method} {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n"
                        + "\r\n".join(filtered)
                        + "\r\n\r\n"
                    ).encode("latin-1")
                )
                await remote.drain()
            tasks = [asyncio.create_task(pipe(reader, remote)), asyncio.create_task(pipe(upstream, writer))]
            try:
                done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
    except Exception:
        with contextlib.suppress(Exception):
            writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            await writer.drain()
    finally:
        if remote:
            remote.close()
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()


async def run_proxy(port: int = 3128) -> None:
    policy = EgressPolicy()
    semaphore = asyncio.Semaphore(128)

    async def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async with semaphore:
            await handle(reader, writer, policy)

    server = await asyncio.start_server(accept, "0.0.0.0", port, limit=16384)  # noqa: S104 - private sandbox network
    async with server:
        await server.serve_forever()
