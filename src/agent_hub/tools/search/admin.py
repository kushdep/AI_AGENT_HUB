"""Operator status and governed test helpers (LLD 19 section 7.3)."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any, Protocol

from agent_hub.audit.models import AuditActor, AuditEmitter, AuditEvent
from agent_hub.common.specs import TenantSettings
from agent_hub.common.tool_specs import ExecContext
from agent_hub.policy.models import PolicySubject
from agent_hub.store.records import CredentialMeta
from agent_hub.tools.direct import DirectToolService, InvokeRequest
from agent_hub.tools.gateway import ToolCallResult
from agent_hub.tools.search.config import SearchConfig
from agent_hub.tools.search.registry import DESCRIPTORS, all_provider_ids


class SettingsSource(Protocol):
    async def get(self, tenant_id: str) -> TenantSettings: ...


class CredentialSource(Protocol):
    async def describe(self, tenant_id: str, refs: Iterable[str]) -> dict[str, CredentialMeta]: ...


class BreakerSource(Protocol):
    async def state(self, host: str) -> str: ...


class SearchAdminService:
    def __init__(
        self,
        *,
        settings: SettingsSource,
        credentials: CredentialSource,
        breaker: BreakerSource | None = None,
        direct_tools: DirectToolService | None = None,
        audit: AuditEmitter | None = None,
    ) -> None:
        self._settings = settings
        self._credentials = credentials
        self._breaker = breaker
        self._direct = direct_tools
        self._audit = audit

    async def status(self, tenant_id: str) -> dict[str, Any]:
        settings = await self._settings.get(tenant_id)
        config = SearchConfig.from_settings(settings)
        described = await self._credentials.describe(tenant_id, ["web_*"])
        providers: list[dict[str, Any]] = []
        for pid in all_provider_ids():
            desc = DESCRIPTORS[pid]
            cfg = config.providers.get(pid)
            enabled = cfg is not None and config.enabled
            configured = False
            if pid == "searxng" and cfg is not None:
                configured = bool(cfg.base_url)
            elif pid == "duckduckgo":
                configured = enabled
            elif cfg and cfg.credential_ref:
                configured = cfg.credential_ref in described
            breaker_state = "closed"
            if self._breaker and desc.pinned_hosts:
                breaker_state = await self._breaker.state(desc.pinned_hosts[0])
            providers.append(
                {
                    "id": pid,
                    "enabled": enabled,
                    "configured": configured,
                    "explicit_only": desc.explicit_only,
                    "breaker_state": breaker_state,
                }
            )
        automatic = [p["id"] for p in providers if p["configured"] and not p["explicit_only"]]
        route = (
            {"mode": "explicit", "provider": config.explicit_provider}
            if config.explicit_provider
            else {"mode": "automatic", "order": automatic}
        )
        return {"enabled": config.enabled, "providers": providers, "route": route}

    async def test(
        self,
        subject: PolicySubject,
        *,
        provider: str,
        query: str,
        idempotency_key: str,
        request_id: str | None,
        actor: AuditActor | None = None,
    ) -> ToolCallResult:
        if self._direct is None:
            raise RuntimeError("Direct tool service is not configured")
        result = await self._direct.invoke(
            subject,
            "web.search",
            InvokeRequest(
                args={"query": query},
                exec_context=ExecContext(provider=provider, cache="bypass"),
                mode="sync",
            ),
            idempotency_key=idempotency_key,
            request_id=request_id,
        )
        if self._audit is not None and actor is not None:
            await self._audit.emit(
                subject.tenant_id,
                AuditEvent(
                    action="search.tested",
                    actor=actor,
                    target_type="search_provider",
                    target_id=provider,
                    outcome="success" if result.status == "succeeded" else "failure",
                    request_id=request_id,
                    details={"provider": provider, "tool_call_id": result.tool_call_id},
                ),
            )
        return result
