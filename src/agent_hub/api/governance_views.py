"""JSON views for approvals and audit records."""

from __future__ import annotations

from typing import Any

from agent_hub.common.tool_specs import ToolSpec
from agent_hub.store.records import ApprovalRecord, AuditRecord
from agent_hub.webhooks.resources import approval_resource


def _iso(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


def approval_view(a: ApprovalRecord, tool: ToolSpec | None = None) -> dict[str, Any]:
    return approval_resource(a, tool)


def audit_view(r: AuditRecord) -> dict[str, Any]:
    return {
        "id": r.id,
        "tenant_id": r.tenant_id,
        "seq": r.seq,
        "occurred_at": _iso(r.occurred_at),
        "action": r.action,
        "actor": r.actor,
        "target_type": r.target_type,
        "target_id": r.target_id,
        "outcome": r.outcome,
        "reason_code": r.reason_code,
        "request_id": r.request_id,
        "run_id": r.run_id,
        "details": r.details,
        "hash": r.hash.hex(),
    }
