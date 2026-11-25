"""Egress client factory for tool calls (LLD 12 section 4.5)."""

from __future__ import annotations

from collections.abc import Sequence

import httpx

from agent_hub.common.egress import EgressPolicy, GuardedHttp, Resolver
from agent_hub.common.settings import Settings
from agent_hub.tools.context import InternalService

USER_AGENT = "AgentHub-Tools/1"


class EgressFactory:
    """``ctx.http(...)``: one guarded client per use, defaulting to the spec's response cap."""

    def __init__(
        self,
        policy: EgressPolicy,
        *,
        default_max_bytes: int,
        proxy: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        request_id: str | None = None,
    ) -> None:
        self._policy = policy
        self._default = default_max_bytes
        self._proxy = proxy
        self._transport = transport
        self._request_id = request_id

    def with_defaults(self, *, default_max_bytes: int, request_id: str | None) -> EgressFactory:
        return EgressFactory(
            self._policy,
            default_max_bytes=default_max_bytes,
            proxy=self._proxy,
            transport=self._transport,
            request_id=request_id,
        )

    def __call__(
        self,
        *,
        max_response_bytes: int | None = None,
        pinned_hosts: Sequence[str] = (),
        timeout_s: float | None = None,
        user_agent: str | None = None,
    ) -> GuardedHttp:
        return GuardedHttp(
            self._policy,
            max_response_bytes=max_response_bytes or self._default,
            pinned_hosts=pinned_hosts,
            proxy=self._proxy,
            timeout_s=timeout_s or 30,
            transport=self._transport,
            user_agent=user_agent or USER_AGENT,
        )


DOCLING_MAX_RESPONSE_BYTES = 64 * 1024 * 1024


class PinnedFactory:
    """An ``HttpFactory`` that only ever reaches ``host``, whatever the caller asks for."""

    def __init__(self, factory: EgressFactory, host: str) -> None:
        self._factory = factory
        self._host = host

    def __call__(
        self,
        *,
        max_response_bytes: int | None = None,
        pinned_hosts: Sequence[str] = (),
        timeout_s: float | None = None,
        user_agent: str | None = None,
    ) -> GuardedHttp:
        return self._factory(
            max_response_bytes=max_response_bytes,
            pinned_hosts=(self._host,),
            timeout_s=timeout_s,
            user_agent=user_agent,
        )


def internal_service(
    base_url: str,
    *,
    env: str,
    max_response_bytes: int,
    headers: dict[str, str] | None = None,
    paths: dict[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    resolver: Resolver | None = None,
) -> InternalService:
    """A client for one configured internal service.

    Its own egress policy allows only the service's host to resolve to a private address (the shared
    policy keeps blocking it), redirects are refused and no outbound proxy is used.
    """
    url = httpx.URL(base_url)
    if url.scheme not in ("http", "https") or not url.host:
        raise ValueError(f"invalid internal service URL: {base_url!r}")
    host = url.host.lower()
    policy = EgressPolicy.from_settings(host, max_redirects=0, env=env)
    if resolver is not None:
        policy = EgressPolicy(
            allow_private=policy.allow_private,
            max_redirects=0,
            require_tls=policy.require_tls,
            resolver=resolver,
        )
    factory = EgressFactory(policy, default_max_bytes=max_response_bytes, transport=transport)
    return InternalService(
        base_url=str(url).rstrip("/"),
        host=host,
        http=PinnedFactory(factory, host),
        headers=headers or {},
        paths=paths or {},
    )


def internal_services(settings: Settings) -> dict[str, InternalService]:
    """Named internal services the tool executor passes to native tools (``ctx.services``)."""
    services: dict[str, InternalService] = {}
    if settings.docling_base_url:
        services["docling"] = internal_service(
            settings.docling_base_url,
            env=settings.env,
            max_response_bytes=DOCLING_MAX_RESPONSE_BYTES,
            headers={"X-Api-Key": settings.docling_api_key} if settings.docling_api_key else None,
            paths={"convert": settings.docling_convert_path},
        )
    return services
