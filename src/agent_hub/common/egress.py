"""Guarded outbound HTTP shared by the tool executor and the webhook dispatcher (LLD 12 section 4.5).

Every hop is resolved and checked before the request is sent, and the connection itself is made to
the checked address (DNS pinning), so a rebinding DNS answer between the check and the connect
cannot reach a private address. Redirects are followed manually, re-checked per hop, and
credential headers are dropped when the origin changes.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import ssl
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

import certifi
import httpcore
import httpx

DEFAULT_MAX_RESPONSE_BYTES = 5 * 1024 * 1024
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
SENSITIVE_HEADERS = frozenset(
    {"authorization", "proxy-authorization", "cookie", "x-api-key", "x-subscription-token", "api-key"}
)

_METADATA_IPS = frozenset(
    ipaddress.ip_address(a) for a in ("169.254.169.254", "169.254.170.2", "100.100.100.200", "fd00:ec2::254")
)
_BLOCKED_NETWORKS = tuple(
    ipaddress.ip_network(n)
    for n in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.0.2.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "224.0.0.0/4",
        "240.0.0.0/4",
        "::/128",
        "::1/128",
        "64:ff9b::/96",
        "100::/64",
        "2001:db8::/32",
        "fc00::/7",
        "fe80::/10",
        "ff00::/8",
    )
)


class EgressBlocked(Exception):
    """The target or a redirect hop is not allowed. ``reason`` is safe to show and to audit."""

    def __init__(self, reason: str, host: str = "", *, hop: int = 0) -> None:
        super().__init__(f"egress blocked: {reason}")
        self.reason = "redirect" if hop and reason in ("private_address", "metadata") else reason
        self.target_reason = reason
        self.host = host
        self.hop = hop


class TooManyRedirects(Exception):
    def __init__(self, limit: int) -> None:
        super().__init__(f"more than {limit} redirects")
        self.limit = limit


class ResponseTooLarge(Exception):
    def __init__(self, limit: int) -> None:
        super().__init__(f"response body exceeded {limit} bytes")
        self.limit = limit


class Resolver(Protocol):
    async def resolve(self, host: str, port: int) -> list[str]: ...


class SystemResolver:
    async def resolve(self, host: str, port: int) -> list[str]:
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        seen: list[str] = []
        for info in infos:
            address = str(info[4][0])
            if address not in seen:
                seen.append(address)
        return seen


def _ip_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str | None:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip in _METADATA_IPS:
        return "metadata"
    if any(ip in net for net in _BLOCKED_NETWORKS):
        return "private_address"
    return None


@dataclass(frozen=True)
class EgressPolicy:
    """``allow_private`` holds hostnames and CIDRs that may resolve to otherwise blocked ranges."""

    allow_private: tuple[str, ...] = ()
    max_redirects: int = 3
    require_tls: bool = False
    resolver: Resolver = field(default_factory=SystemResolver)

    @classmethod
    def from_settings(cls, allow_private: str, *, max_redirects: int, env: str) -> EgressPolicy:
        entries = tuple(e.strip().lower() for e in allow_private.split(",") if e.strip())
        return cls(allow_private=entries, max_redirects=max_redirects, require_tls=env == "prod")

    def _host_allowlisted(self, host: str) -> bool:
        return host.lower() in self.allow_private

    def _ip_allowlisted(self, ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        for entry in self.allow_private:
            try:
                if ip in ipaddress.ip_network(entry, strict=False):
                    return True
            except ValueError:
                continue
        return False

    def check_static(self, url: httpx.URL, *, hop: int = 0) -> None:
        """Checks that need no DNS: scheme, userinfo, host, TLS requirement, literal addresses."""
        if url.scheme not in ("http", "https"):
            raise EgressBlocked("scheme", url.host, hop=hop)
        if url.userinfo:
            raise EgressBlocked("userinfo", url.host, hop=hop)
        if not url.host:
            raise EgressBlocked("host", "", hop=hop)
        if self.require_tls and url.scheme == "http" and not self._host_allowlisted(url.host):
            raise EgressBlocked("tls_required", url.host, hop=hop)

    async def resolve_checked(self, host: str, port: int, *, hop: int = 0) -> list[str]:
        """Resolved addresses of ``host``; raises when any of them is blocked (no partial use)."""
        try:
            literal = ipaddress.ip_address(host.strip("[]"))
        except ValueError:
            literal = None
        if literal is not None:
            addresses = [str(literal)]
        else:
            try:
                addresses = await self.resolver.resolve(host, port)
            except OSError as exc:
                raise EgressBlocked("dns", host, hop=hop) from exc
            if not addresses:
                raise EgressBlocked("dns", host, hop=hop)
        host_ok = self._host_allowlisted(host)
        for address in addresses:
            ip = ipaddress.ip_address(address)
            reason = _ip_blocked(ip)
            if reason is None:
                continue
            if reason == "metadata":
                raise EgressBlocked("metadata", host, hop=hop)
            if not (host_ok or self._ip_allowlisted(ip)):
                raise EgressBlocked(reason, host, hop=hop)
        return addresses

    async def check_url(self, url: httpx.URL | str, *, hop: int = 0) -> list[str]:
        parsed = httpx.URL(url) if isinstance(url, str) else url
        self.check_static(parsed, hop=hop)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        return await self.resolve_checked(parsed.host, port, hop=hop)


class _PinnedBackend(httpcore.AsyncNetworkBackend):
    """Connects to the checked address of the host, never to a second DNS answer."""

    def __init__(self, policy: EgressPolicy) -> None:
        self._policy = policy
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 - httpcore interface
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        addresses = await self._policy.resolve_checked(host, port)
        error: Exception | None = None
        for address in addresses:
            try:
                return await self._inner.connect_tcp(address, port, timeout, local_address, socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                error = exc
        raise error or httpcore.ConnectError(f"no address for {host}")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109 - httpcore interface
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise EgressBlocked("unix_socket", path)

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def guarded_transport(policy: EgressPolicy, proxy: str | None = None) -> httpx.AsyncBaseTransport:
    if proxy:
        # The proxy resolves the target; the per-hop pre-check still runs before every request.
        return httpx.AsyncHTTPTransport(proxy=proxy, trust_env=False)
    transport = httpx.AsyncHTTPTransport(trust_env=False)
    transport._pool = httpcore.AsyncConnectionPool(
        ssl_context=ssl.create_default_context(cafile=certifi.where()),
        max_connections=100,
        max_keepalive_connections=20,
        keepalive_expiry=5.0,
        network_backend=_PinnedBackend(policy),
    )
    return transport


@dataclass(frozen=True)
class HttpResult:
    status: int
    headers: httpx.Headers
    url: str
    content: bytes
    truncated: bool = False
    hops: int = 0

    def json(self) -> Any:
        import json

        return json.loads(self.content.decode("utf-8", errors="replace") or "null")

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")


def _origin(url: httpx.URL) -> tuple[str, str, int | None]:
    return url.scheme, url.host.lower(), url.port


class GuardedHttp:
    """One guarded client per tool call or per webhook delivery batch."""

    def __init__(
        self,
        policy: EgressPolicy,
        *,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        pinned_hosts: Sequence[str] = (),
        proxy: str | None = None,
        timeout_s: float = 30,
        transport: httpx.AsyncBaseTransport | None = None,
        user_agent: str | None = None,
    ) -> None:
        self.policy = policy
        self.max_response_bytes = max_response_bytes
        self.pinned_hosts = frozenset(h.lower() for h in pinned_hosts)
        headers = {"User-Agent": user_agent} if user_agent else None
        self._client = httpx.AsyncClient(
            transport=transport or guarded_transport(policy, proxy),
            timeout=httpx.Timeout(timeout_s, connect=min(10.0, timeout_s)),
            follow_redirects=False,
            trust_env=False,
            headers=headers,
        )

    async def __aenter__(self) -> GuardedHttp:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _check(self, url: httpx.URL, hop: int) -> None:
        if self.pinned_hosts and url.host.lower() not in self.pinned_hosts:
            raise EgressBlocked("pinned_host", url.host, hop=hop)
        await self.policy.check_url(url, hop=hop)

    async def request(
        self,
        method: str,
        url: str | httpx.URL,
        *,
        headers: Mapping[str, str] | None = None,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        data: Mapping[str, Any] | None = None,
        content: bytes | None = None,
        timeout_s: float | None = None,
        max_bytes: int | None = None,
        allow_truncate: bool = False,
        follow_redirects: bool = True,
        max_redirects: int | None = None,
    ) -> HttpResult:
        current = httpx.URL(url, params=params) if params else httpx.URL(url)
        send_headers = dict(headers or {})
        body: dict[str, Any] = {"json": json, "data": data, "content": content}
        cap = max_bytes or self.max_response_bytes
        limit = self.policy.max_redirects if max_redirects is None else max_redirects
        hops = 0
        while True:
            await self._check(current, hops)
            request = self._client.build_request(
                method,
                current,
                headers=send_headers,
                timeout=timeout_s if timeout_s is not None else httpx.USE_CLIENT_DEFAULT,
                **{k: v for k, v in body.items() if v is not None},
            )
            response = await self._client.send(request, stream=True)
            try:
                location = response.headers.get("location")
                if follow_redirects and response.status_code in REDIRECT_STATUSES and location:
                    if hops >= limit:
                        raise TooManyRedirects(limit)
                    target = current.join(location)
                    if _origin(target) != _origin(current):
                        send_headers = {
                            k: v for k, v in send_headers.items() if k.lower() not in SENSITIVE_HEADERS
                        }
                    if response.status_code == 303 or (
                        response.status_code in (301, 302) and method.upper() == "POST"
                    ):
                        method, body = "GET", {"json": None, "data": None, "content": None}
                    hops += 1
                    current = target
                    continue
                payload, truncated = await _read_capped(response, cap, allow_truncate)
                return HttpResult(
                    status=response.status_code,
                    headers=response.headers,
                    url=str(current),
                    content=payload,
                    truncated=truncated,
                    hops=hops,
                )
            finally:
                await response.aclose()

    async def get(self, url: str | httpx.URL, **kwargs: Any) -> HttpResult:
        return await self.request("GET", url, **kwargs)

    async def post(self, url: str | httpx.URL, **kwargs: Any) -> HttpResult:
        return await self.request("POST", url, **kwargs)


async def _read_capped(response: httpx.Response, cap: int, allow_truncate: bool) -> tuple[bytes, bool]:
    declared = response.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > cap and not allow_truncate:
        raise ResponseTooLarge(cap)
    buffer = bytearray()
    async for chunk in response.aiter_bytes():
        room = cap - len(buffer)
        if len(chunk) > room:
            if not allow_truncate:
                raise ResponseTooLarge(cap)
            buffer.extend(chunk[:room])
            return bytes(buffer), True
        buffer.extend(chunk)
    return bytes(buffer), False


def registrable_domain(host: str) -> str:
    """Registrable domain for audit records (``www.news.example.co.uk`` -> ``example.co.uk``)."""
    host = host.lower().strip(".")
    try:
        ipaddress.ip_address(host.strip("[]"))
        return host
    except ValueError:
        pass
    try:
        from tld import get_fld

        return str(get_fld(host, fix_protocol=True, fail_silently=True) or host)
    except Exception:
        parts = host.split(".")
        return ".".join(parts[-2:]) if len(parts) >= 2 else host
