"""Approval domain types (LLD 14 section 3.1)."""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agent_hub.audit.models import AuditActor
from agent_hub.common.tool_specs import SideEffect, ToolSpec
from agent_hub.store.records import ToolCallRecord

DEFAULT_APPROVER_ROLES = ["hub.approver"]


class ApprovalKind(StrEnum):
    agent_tool_call = "agent_tool_call"
    direct_tool_call = "direct_tool_call"


class ApprovalStatus(StrEnum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"
    expired = "expired"
    cancelled = "cancelled"


DecisionKind = Literal["approve", "reject", "edit"]
DECISION_STATUS: dict[str, ApprovalStatus] = {
    "approve": ApprovalStatus.approved,
    "edit": ApprovalStatus.approved,
    "reject": ApprovalStatus.rejected,
}


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    decision: DecisionKind
    edited_args: dict[str, Any] | None = None
    note: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def _edit_needs_args(self) -> DecisionIn:
        if (self.decision == "edit") != (self.edited_args is not None):
            raise ValueError("edited_args is required for decision 'edit' and only allowed there")
        return self


class ToolBridge(Protocol):
    """The tools-layer operations approvals need; implemented in ``tools/approval_bridge.py``."""

    async def find(self, tenant_id: str, name: str, version: int) -> ToolSpec | None: ...
    def validate(self, tool: ToolSpec, args: dict[str, Any]) -> dict[str, Any]: ...
    def redact(self, tool: ToolSpec, args: dict[str, Any]) -> dict[str, Any]: ...
    async def stash_pending_args(self, tool_call_id: str, args: dict[str, Any], ttl_s: int) -> None: ...
    async def pending_args(self, tool_call_id: str) -> dict[str, Any] | None: ...
    async def enqueue_approved(
        self,
        tenant_id: str,
        tool_call_id: str,
        *,
        grant_token: str,
        tool: ToolSpec,
        args: dict[str, Any],
        effect: SideEffect,
    ) -> ToolCallRecord: ...
    async def cancel_pending(
        self, tenant_id: str, tool_call_id: str, reason: str, actor: AuditActor
    ) -> None: ...


class RunResumer(Protocol):
    """Implemented by the runs layer: ``waiting_approval -> queued`` inside the decision transaction."""

    async def mark_resumable(self, conn: Any, tenant_id: str, run_id: str) -> bool: ...
    async def enqueue_resume(self, tenant_id: str, run_id: str) -> None: ...
