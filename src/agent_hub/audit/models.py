"""Audit event shapes (LLD 16 section 3)."""

from __future__ import annotations

from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

PLATFORM_SCOPE = "_platform"
MAX_DETAILS_BYTES = 4096
# Keys that must never reach audit details (LLD 16 section 3.1).
FORBIDDEN_DETAIL_KEYS = frozenset(
    {"args", "query", "url", "urls", "content", "secret", "token", "password", "api_key", "body", "result"}
)


class AuditActor(BaseModel):
    type: Literal["user", "service", "agent", "system", "platform_admin"]
    id: str
    roles: list[str] = Field(default_factory=list)
    client_app: str | None = None


class AuditEvent(BaseModel):
    action: str
    actor: AuditActor
    target_type: str
    target_id: str
    outcome: Literal["success", "denied", "failure"]
    reason_code: str | None = None
    request_id: str | None = None
    run_id: str | None = None
    details: dict[str, Any] = Field(default_factory=dict)


class AuditEmitter(Protocol):
    async def emit(self, tenant_id: str | None, event: AuditEvent) -> None: ...


class NullAudit:
    def __init__(self) -> None:
        self.events: list[tuple[str | None, AuditEvent]] = []

    async def emit(self, tenant_id: str | None, event: AuditEvent) -> None:
        self.events.append((tenant_id, event))

    async def record(self, conn: Any, tenant_id: str | None, event: AuditEvent) -> str:
        self.events.append((tenant_id, event))
        return f"aud_{len(self.events)}"

    def actions(self) -> list[str]:
        return [e.action for _, e in self.events]


def system_actor(name: str = "maintenance") -> AuditActor:
    return AuditActor(type="system", id=name)
