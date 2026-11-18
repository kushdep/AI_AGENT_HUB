"""Egress client factory for tool calls (LLD 12 section 4.5)."""

from __future__ import annotations

from collections.abc import Sequence

import httpx

from agent_hub.common.egress import EgressPolicy, GuardedHttp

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
