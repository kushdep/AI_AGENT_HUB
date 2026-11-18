"""Typed rows returned by repositories."""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from datetime import datetime
from typing import Any, Self


class _Record:
    @classmethod
    def from_row(cls, row: Any) -> Self:
        mapping = row._mapping if hasattr(row, "_mapping") else row
        names = {f.name for f in fields(cls)}  # type: ignore[arg-type]
        return cls(**{k: v for k, v in mapping.items() if k in names})


@dataclass(frozen=True)
class TenantRecord(_Record):
    id: str
    external_ref: str
    name: str
    status: str
    litellm_team_id: str | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class AgentRecord(_Record):
    id: str
    tenant_id: str | None
    name: str
    title: str
    description: str
    status: str
    current_version: int | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class EnabledAgent:
    agent: AgentRecord
    version: int
    spec: dict[str, Any]


@dataclass(frozen=True)
class LlmKeyRecord(_Record):
    id: str
    tenant_id: str
    agent_id: str
    litellm_team_id: str
    key_alias: str
    key_ciphertext: bytes
    kek_id: str
    status: str
    created_at: datetime
    rotated_at: datetime | None


@dataclass(frozen=True)
class SessionRecord(_Record):
    id: str
    tenant_id: str
    agent_id: str
    user_id: str
    title: str | None
    status: str
    metadata: dict[str, Any]
    last_run_at: datetime | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class RunRecord(_Record):
    id: str
    tenant_id: str
    session_id: str | None
    agent_id: str
    agent_version: int
    user_id: str
    principal: dict[str, Any]
    request_id: str | None
    mode: str
    status: str
    priority: str
    input: dict[str, Any]
    output: dict[str, Any] | None
    error: dict[str, Any] | None
    usage: dict[str, Any]
    metadata: dict[str, Any]
    labels: dict[str, Any]
    idempotency_key: str | None
    request_hash: str | None
    attempt: int
    max_attempts: int
    worker_id: str | None
    deadline_s: int | None
    last_event_seq: int
    enqueued_at: datetime
    available_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    cancel_requested_at: datetime | None
    created_at: datetime
    updated_at: datetime

    tree_usage: dict[str, Any] | None = None
    parent_run_id: str | None = None
    root_run_id: str | None = None
    depth: int = 0
    child_key: str | None = None
    pending_children: list[str] = field(default_factory=list)
    tree_bounds: dict[str, Any] = field(default_factory=dict)
    budget_tokens: int = 64000
    budget_cost_usd: float = 1.0


@dataclass(frozen=True)
class EventRecord(_Record):
    tenant_id: str
    run_id: str
    seq: int
    type: str
    ts: datetime
    payload: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------------------------------------- R1


@dataclass(frozen=True)
class McpServerRecord(_Record):
    id: str
    tenant_id: str
    name: str
    transport: str
    url: str
    credential_ref: str | None
    tool_overrides: dict[str, Any]
    sync_interval_s: int
    last_synced_at: datetime | None
    last_sync_status: str | None
    last_sync_error: str | None
    status: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class OpenApiImportRecord(_Record):
    id: str
    tenant_id: str
    service: str
    base_url: str
    document: dict[str, Any]
    operation_allowlist: list[str]
    credential_ref: str | None
    created_by: str
    created_at: datetime


@dataclass(frozen=True)
class CredentialMeta(_Record):
    id: str
    tenant_id: str
    name: str
    kind: str
    kek_id: str
    revision: int
    created_by: str
    created_at: datetime
    rotated_at: datetime | None


@dataclass(frozen=True)
class GrantRecord(_Record):
    id: str
    tenant_id: str
    subject_type: str
    subject: str
    tool_pattern: str
    effect: str
    callers: list[str]
    constraints: list[dict[str, Any]]
    approval: str
    expires_at: datetime | None
    created_by: str
    created_at: datetime


@dataclass(frozen=True)
class ToolCallRecord(_Record):
    id: str
    tenant_id: str
    run_id: str | None
    session_id: str | None
    caller_kind: str
    user_id: str
    client_app: str | None
    agent_id: str | None
    tool_name: str
    tool_version: int
    args: dict[str, Any]
    args_hash: str
    exec_context: dict[str, Any]
    exec_context_hash: str
    effect_class: str
    idempotency_key: str
    request_id: str | None
    reason: str | None
    status: str
    policy_reason: str | None
    matched_grant_id: str | None
    approval_id: str | None
    attempt: int
    deadline_at: datetime | None
    result: Any
    result_ref: str | None
    error: dict[str, Any] | None
    cancel_reason: str | None
    duration_ms: int | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    updated_at: datetime

    @property
    def terminal(self) -> bool:
        return self.status in ("succeeded", "failed", "cancelled")


@dataclass(frozen=True)
class ArtifactRecord(_Record):
    id: str
    tenant_id: str
    tool_call_id: str
    run_id: str | None
    user_id: str
    name: str
    content_type: str
    size_bytes: int
    sha256: str
    doc_id: str | None
    status: str
    expires_at: datetime | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class ApprovalRecord(_Record):
    id: str
    tenant_id: str
    kind: str
    status: str
    run_id: str | None
    request_id: str | None
    tool_call_id: str
    tool_name: str
    tool_version: int
    args: dict[str, Any]
    args_hash: str
    reason_code: str
    requested_by: dict[str, Any]
    request_note: str | None
    approver_roles: list[str]
    decision: str | None
    decided_by: str | None
    decision_note: str | None
    edited_args: dict[str, Any] | None
    expires_at: datetime
    created_at: datetime
    decided_at: datetime | None


@dataclass(frozen=True)
class AuditRecord(_Record):
    id: str
    tenant_id: str
    seq: int
    occurred_at: datetime
    action: str
    actor: dict[str, Any]
    target_type: str
    target_id: str
    outcome: str
    reason_code: str | None
    request_id: str | None
    run_id: str | None
    details: dict[str, Any]
    prev_hash: bytes
    hash: bytes


@dataclass(frozen=True)
class AuditExportRecord(_Record):
    id: str
    tenant_id: str
    filters: dict[str, Any]
    status: str
    doc_id: str | None
    size_bytes: int | None
    sha256: str | None
    expires_at: datetime | None
    created_by: str
    created_at: datetime
    finished_at: datetime | None


@dataclass(frozen=True)
class WebhookSubscriptionRecord(_Record):
    id: str
    tenant_id: str
    url: str
    description: str | None
    events: list[str]
    filters: dict[str, Any]
    secret_enc: bytes
    secret_prev_enc: bytes | None
    secret_prev_expires_at: datetime | None
    kek_id: str
    enabled: bool
    disabled_reason: str | None
    consecutive_failures: int
    created_by: str
    created_at: datetime
    updated_at: datetime
    secret_prev_kek_id: str | None = None


@dataclass(frozen=True)
class WebhookDeliveryRecord(_Record):
    id: str
    tenant_id: str
    subscription_id: str
    event: str
    payload: dict[str, Any]
    status: str
    attempt: int
    next_attempt_at: datetime | None
    last_status_code: int | None
    last_error: str | None
    created_at: datetime
    delivered_at: datetime | None
