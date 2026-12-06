"""What a native tool sees while it runs (LLD 12 section 3.4).

Tools import only this module, never the executor, so they get no database session, no Redis client
and no access to credentials outside their ``credential_refs``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from agent_hub.common.egress import GuardedHttp
from agent_hub.common.specs import TenantSettings
from agent_hub.common.tool_specs import ExecContext
from agent_hub.store.records import CredentialMeta

CancelReason = Literal["user", "run", "deadline", "shutdown"]
CacheStatus = Literal["hit", "miss", "bypass", "off"]


class CancelHandle(Protocol):
    def is_set(self) -> bool: ...
    async def wait(self) -> CancelReason: ...


class ToolCredentialResolver(Protocol):
    def describe(self, name: str) -> CredentialMeta | None: ...
    def configured(self, prefix: str = "") -> list[str]: ...
    async def get(self, name: str) -> dict[str, Any]: ...


@dataclass(frozen=True)
class CacheResult:
    value: Any
    status: CacheStatus


class ScopedCache(Protocol):
    async def get_or_set(
        self,
        namespace: str,
        key_parts: Sequence[Any],
        ttl_s: float,
        producer: Callable[[], Awaitable[Any]],
        *,
        max_entries: int | None = None,
        scope: Literal["user", "tenant"] = "user",
        credential_names: Sequence[str] = (),
    ) -> CacheResult: ...


class HttpFactory(Protocol):
    def __call__(
        self,
        *,
        max_response_bytes: int | None = None,
        pinned_hosts: Sequence[str] = (),
        timeout_s: float | None = None,
        user_agent: str | None = None,
    ) -> GuardedHttp: ...


class FileAccess(Protocol):
    """Tenant-scoped uploaded files (``store.files.FileStore``)."""

    async def read(self, tenant_id: str, file_id: str, *, max_bytes: int | None = None) -> bytes | None: ...
    async def get(self, tenant_id: str, file_id: str) -> Any: ...
    async def put(
        self, tenant_id: str, name: str, content_type: str, data: bytes, *, ttl_s: int = ..., meta: Any = ...
    ) -> Any: ...


class FormatProfileAccess(Protocol):
    """Tenant-scoped drafted spreadsheet format profiles (``store.format_profiles.FormatProfileStore``)."""

    async def list(self, tenant_id: str, approvals: tuple[str, ...] = ..., *, limit: int = ...) -> Any: ...
    async def save_draft(
        self, tenant_id: str, profile_id: str, profile: dict[str, Any], source: dict[str, Any]
    ) -> Any: ...


class ServiceHistoryAccess(Protocol):
    """Saved vehicles, visits and report snapshots (``store.service_history.ServiceHistoryStore``)."""

    async def save(
        self,
        tenant_id: str,
        vehicle: dict[str, Any],
        visits: list[dict[str, Any]],
        documents: list[dict[str, Any]],
    ) -> dict[str, Any]: ...
    async def vehicle(self, tenant_id: str, vehicle_id: str) -> dict[str, Any] | None: ...
    async def visits(self, tenant_id: str, vehicle_id: str) -> list[dict[str, Any]]: ...
    async def add_report(self, tenant_id: str, report: dict[str, Any]) -> str: ...


class ArtifactStore(Protocol):
    async def put(self, name: str, data: bytes, content_type: str) -> str: ...
    async def read(self, artifact_id: str, offset: int = 0, limit: int | None = None) -> bytes: ...

    async def read_spill(self, artifact_id: str, *, offset: int, limit: int) -> tuple[str, str, str]:
        """Slice spill text plus the original ``url`` and ``finalUrl`` (LLD 20 section 3.3)."""
        ...


class UpstreamHealth(Protocol):
    """Provider-level breaker (``hub:cb:upstream:{host}``) for multi-provider native tools."""

    async def allow(self, host: str) -> bool: ...
    async def record(self, host: str, *, ok: bool, transient: bool = True) -> None: ...


@dataclass(frozen=True)
class InternalService:
    """A deployment-configured internal endpoint (such as docling-serve) and the client that reaches it.

    ``http`` may connect to the service's host even when it resolves to a private address; callers pin it
    to ``host``, so the exception never extends to other hosts or to model-chosen URLs.
    """

    base_url: str
    host: str
    http: HttpFactory
    headers: dict[str, str] = field(default_factory=dict)
    paths: dict[str, str] = field(default_factory=dict)  # named endpoint paths, e.g. {"convert": ...}


class _NeverCancelled:
    def is_set(self) -> bool:
        return False

    async def wait(self) -> CancelReason:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


class _AlwaysHealthy:
    async def allow(self, host: str) -> bool:
        return True

    async def record(self, host: str, *, ok: bool, transient: bool = True) -> None:
        return None


@dataclass
class ToolExecContext:
    tenant_id: str
    user_id: str
    tool_call_id: str
    agent_id: str | None = None
    knowledge: Any | None = None
    extensions: Any | None = None
    files: FileAccess | None = None
    format_profiles: FormatProfileAccess | None = None
    service_history: ServiceHistoryAccess | None = None
    run_id: str | None = None
    request_id: str | None = None
    attempt: int = 1
    deadline: float = 0.0
    exec_context: ExecContext = field(default_factory=ExecContext)
    http: HttpFactory | None = None
    credentials: ToolCredentialResolver | None = None
    cache: ScopedCache | None = None
    cancel: CancelHandle = field(default_factory=_NeverCancelled)
    artifacts: ArtifactStore | None = None
    tenant_settings: TenantSettings = field(default_factory=TenantSettings)
    upstream: UpstreamHealth = field(default_factory=_AlwaysHealthy)
    services: Mapping[str, InternalService] = field(default_factory=dict)
    audit_details: dict[str, Any] = field(default_factory=dict)

    def remaining(self) -> float:
        """Seconds left before the call's absolute deadline."""
        return self.deadline - asyncio.get_running_loop().time()

    def report(self, **details: Any) -> None:
        """Safe, small details for the ``tool.executed`` audit row (LLD 16 section 3.1)."""
        self.audit_details.update(details)
