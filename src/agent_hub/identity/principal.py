from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class HubRole(StrEnum):
    USER = "hub.user"
    TOOL_INVOKER = "hub.tool_invoker"
    APPROVER = "hub.approver"
    ADMIN = "hub.admin"
    PLATFORM_ADMIN = "hub.platform_admin"


@dataclass(frozen=True)
class GatewayIdentity:
    gateway_id: str
    token_id: str | None


@dataclass(frozen=True)
class Principal:
    tenant_id: str
    tenant_external_id: str
    user_id: str
    roles: frozenset[HubRole]
    scopes: frozenset[str]
    client_app: str | None
    request_id: str
    gateway_id: str

    def has_role(self, *roles: HubRole) -> bool:
        return any(role in self.roles for role in roles)

    @property
    def is_admin(self) -> bool:
        return HubRole.ADMIN in self.roles

    def snapshot(self) -> dict[str, Any]:
        """Stored on ``runs.principal``; approvals can resume a run when no request exists."""
        return {
            "roles": sorted(self.roles),
            "scopes": sorted(self.scopes),
            "client_app": self.client_app,
            "gateway_id": self.gateway_id,
        }


current_principal: ContextVar[Principal | None] = ContextVar("current_principal", default=None)
