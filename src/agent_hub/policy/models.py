"""Policy inputs and outputs (LLD 11 section 3)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from agent_hub.common.tool_specs import SideEffect
from agent_hub.identity.principal import Principal

AutonomyLevel = Literal["read_only", "supervised", "autonomous_writes"]
CallerKind = Literal["agent", "direct"]


@dataclass(frozen=True)
class PolicySubject:
    """The live principal for API calls, or the run's principal snapshot for agent calls."""

    tenant_id: str
    user_id: str
    roles: frozenset[str]
    scopes: frozenset[str]
    client_app: str | None = None

    @classmethod
    def from_principal(cls, p: Principal) -> PolicySubject:
        return cls(
            tenant_id=p.tenant_id,
            user_id=p.user_id,
            roles=frozenset(str(r) for r in p.roles),
            scopes=frozenset(p.scopes),
            client_app=p.client_app,
        )

    @classmethod
    def from_snapshot(cls, tenant_id: str, user_id: str, snapshot: Mapping[str, Any]) -> PolicySubject:
        return cls(
            tenant_id=tenant_id,
            user_id=user_id,
            roles=frozenset(snapshot.get("roles") or ()),
            scopes=frozenset(snapshot.get("scopes") or ()),
            client_app=snapshot.get("client_app"),
        )


class Caller(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: CallerKind
    run_id: str | None = None
    session_id: str | None = None
    agent_id: str | None = None
    agent_version: int | None = None
    autonomy: AutonomyLevel | None = None
    offered: frozenset[str] | None = None


class ArgConstraint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(pattern=r"^(/[^/]*)+$")
    op: Literal["eq", "neq", "in", "not_in", "lte", "gte", "regex", "max_len"]
    value: Any


class ApprovalPolicy(BaseModel):
    approver_roles: list[str]
    reason_code: str


class Decision(BaseModel):
    effect: Literal["allow", "deny", "require_approval"]
    reason_code: str
    message: str
    matched_grant_id: str | None = None
    grant_token: str | None = None
    approval_policy: ApprovalPolicy | None = None
    effect_class: SideEffect | None = None
    warning: str | None = None

    @property
    def allowed(self) -> bool:
        return self.effect == "allow"


class CatalogHint(BaseModel):
    allowed: bool
    approval: Literal["never", "conditional", "always"]
    confirm_required: bool
    sync_timeout_ms: int
