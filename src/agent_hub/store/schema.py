"""Collection catalogue: keys, defaults, isolation mode, indexes and validators.

One collection per entity. ``key`` lists the fields of the natural key; ``_id`` is a
server-assigned ObjectId; natural-key uniqueness comes from ``key_index()``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from agent_hub.common.time import utcnow

NOW = object()  # default marker: current UTC time at insert


@dataclass(frozen=True)
class Index:
    keys: list[tuple[str, int]]
    name: str
    unique: bool = False
    partial: dict[str, Any] | None = None
    ttl_s: int | None = None  # TTL index: documents expire this many seconds after the indexed date


@dataclass(frozen=True)
class CollectionSpec:
    name: str
    key: tuple[str, ...] = ("id",)
    # "tenant": rows carry tenant_id and are visible only to that tenant (enforced by ScopedCollection).
    # "platform_visible": tenants also read rows with tenant_id = null (read_own_and_platform policy).
    # "global": no tenant column (tenants).
    isolation: str = "tenant"
    defaults: dict[str, Any] = field(default_factory=dict)
    touch: bool = False  # maintain updated_at on every update (hub_touch_updated_at trigger)
    append_only: bool = False  # no update/delete (audit_log, agent_versions, eval trigger guards)
    indexes: tuple[Index, ...] = ()
    enums: dict[str, tuple[str, ...]] = field(default_factory=dict)
    required: tuple[str, ...] = ()


def _u(name: str, *keys: str, partial: dict[str, Any] | None = None) -> Index:
    return Index([(k, 1) for k in keys], name, unique=True, partial=partial)


def _ttl(name: str, key: str) -> Index:
    """Expire each document at its own ``key`` date (``expireAfterSeconds=0``)."""
    return Index([(key, 1)], name, ttl_s=0)


def _i(name: str, *keys: str) -> Index:
    return Index([(k.lstrip("-"), -1 if k.startswith("-") else 1) for k in keys], name)


STRING = {"$type": "string"}
RUN_STATUSES = (
    "queued",
    "running",
    "waiting_approval",
    "waiting_children",
    "succeeded",
    "failed",
    "cancelled",
)
ACTIVE_SESSION_STATUSES = ("queued", "running", "waiting_approval", "waiting_children")

_SPECS: list[CollectionSpec] = [
    CollectionSpec(
        "tenants",
        isolation="global",
        defaults={"status": "provisioning", "litellm_team_id": None, "created_at": NOW, "updated_at": NOW},
        touch=True,
        indexes=(_u("tenants_external_ref_uq", "external_ref"),),
        enums={"status": ("provisioning", "active", "suspended", "deleted")},
        required=("id", "external_ref", "name", "status"),
    ),
    CollectionSpec(
        "tenant_settings",
        key=("tenant_id",),
        defaults={"version": 1, "updated_by": None, "updated_at": NOW},
        touch=True,
        required=("tenant_id", "settings", "version"),
    ),
    CollectionSpec(
        "agents",
        isolation="platform_visible",
        defaults={
            "description": "",
            "status": "active",
            "current_version": None,
            "capabilities": [],
            "created_at": NOW,
            "updated_at": NOW,
        },
        touch=True,
        indexes=(_u("agents_name_uq", "tenant_id", "name"),),
        enums={"status": ("active", "disabled")},
        required=("id", "name", "title", "status"),
    ),
    CollectionSpec(
        "agent_versions",
        key=("agent_id", "version"),
        isolation="platform_visible",
        defaults={"resolved_tools": [], "capabilities": [], "created_at": NOW},
        append_only=True,
        indexes=(_i("agent_versions_hash_idx", "agent_id", "spec_hash"),),
        required=("agent_id", "version", "spec", "spec_hash", "created_by"),
    ),
    CollectionSpec(
        "tenant_agents",
        key=("tenant_id", "agent_id"),
        defaults={"enabled": True, "pinned_version": None, "enabled_at": NOW, "updated_at": NOW},
        touch=True,
        required=("tenant_id", "agent_id", "enabled", "enabled_by"),
    ),
    CollectionSpec(
        "llm_keys",
        defaults={"status": "active", "created_at": NOW, "rotated_at": None},
        indexes=(_u("llm_keys_agent_uq", "tenant_id", "agent_id"),),
        enums={"status": ("active", "revoked")},
        required=(
            "id",
            "tenant_id",
            "agent_id",
            "litellm_team_id",
            "key_alias",
            "key_ciphertext",
            "kek_id",
            "status",
        ),
    ),
    CollectionSpec(
        "sessions",
        defaults={
            "status": "active",
            "metadata": {},
            "title": None,
            "last_run_at": None,
            "created_at": NOW,
            "updated_at": NOW,
        },
        touch=True,
        indexes=(_i("sessions_user_idx", "tenant_id", "user_id", "-id"),),
        enums={"status": ("active", "archived")},
        required=("id", "tenant_id", "agent_id", "user_id", "status"),
    ),
    CollectionSpec(
        "runs",
        defaults={
            "session_id": None,
            "parent_run_id": None,
            "root_run_id": None,
            "depth": 0,
            "child_key": None,
            "pending_children": [],
            "tree_usage": None,
            "tree_bounds": {},
            "budget_tokens": 64000,
            "budget_cost_usd": 1.0,
            "request_id": None,
            "status": "queued",
            "priority": "normal",
            "output": None,
            "error": None,
            "usage": {},
            "metadata": {},
            "labels": {},
            "idempotency_key": None,
            "request_hash": None,
            "attempt": 1,
            "max_attempts": 3,
            "worker_id": None,
            "deadline_s": None,
            "last_event_seq": 0,
            "enqueued_at": NOW,
            "available_at": NOW,
            "started_at": None,
            "finished_at": None,
            "cancel_requested_at": None,
            "created_at": NOW,
            "updated_at": NOW,
        },
        touch=True,
        indexes=(
            _u("runs_idem_uq", "tenant_id", "idempotency_key", partial={"idempotency_key": STRING}),
            # runs_one_active_per_session: active_session is set only while the run is active.
            _u("runs_one_active_per_session", "active_session", partial={"active_session": STRING}),
            _u("runs_child_key_uq", "tenant_id", "parent_run_id", "child_key", partial={"child_key": STRING}),
            _i("runs_parent_idx", "tenant_id", "parent_run_id"),
            _i("runs_root_idx", "tenant_id", "root_run_id"),
            _i("runs_session_idx", "tenant_id", "session_id", "status"),
            _i("runs_stale_idx", "status", "enqueued_at"),
            _i("runs_waiting_idx", "status", "updated_at"),
        ),
        enums={
            "status": RUN_STATUSES,
            "mode": ("stream", "async", "event", "scheduled"),
            "priority": ("normal", "low"),
        },
        required=(
            "id",
            "tenant_id",
            "agent_id",
            "agent_version",
            "user_id",
            "principal",
            "mode",
            "status",
            "input",
        ),
    ),
    CollectionSpec(
        "run_events",
        key=("tenant_id", "run_id", "seq"),
        defaults={"ts": NOW},
        required=("tenant_id", "run_id", "seq", "type", "payload"),
    ),
    CollectionSpec(
        "tool_specs",
        isolation="platform_visible",
        defaults={
            "output_schema": None,
            "requires_approval": "policy",
            "scopes": [],
            "timeout_ms": 15000,
            "sync_timeout_ms": 25000,
            "idempotent": False,
            "max_concurrency": None,
            "redact_paths": [],
            "approver_roles": None,
            "tags": [],
            "credential_refs": [],
            "source_config": {},
            "retry_owner": "executor",
            "interruptible": False,
            "runtime": "in_process",
            "max_response_bytes": None,
            "effect_classifier": None,
            "status": "active",
            "created_at": NOW,
            "updated_at": NOW,
        },
        touch=True,
        indexes=(
            _u("tool_specs_uq", "tenant_id", "name", "version"),
            _i("tool_specs_name_idx", "name", "-version"),
        ),
        enums={
            "status": ("active", "deprecated", "disabled"),
            "source": ("native", "mcp", "openapi", "plugin"),
            "side_effect": ("read", "write", "destructive"),
        },
        required=(
            "id",
            "name",
            "version",
            "title",
            "description",
            "source",
            "input_schema",
            "side_effect",
            "schema_hash",
        ),
    ),
    CollectionSpec(
        "mcp_servers",
        defaults={
            "credential_ref": None,
            "tool_overrides": {},
            "sync_interval_s": 21600,
            "last_synced_at": None,
            "last_sync_status": None,
            "last_sync_error": None,
            "status": "active",
            "created_at": NOW,
            "updated_at": NOW,
        },
        touch=True,
        indexes=(_u("mcp_servers_name_uq", "tenant_id", "name"),),
        enums={"status": ("active", "disabled"), "transport": ("streamable_http", "sse")},
        required=("id", "tenant_id", "name", "transport", "url"),
    ),
    CollectionSpec(
        "openapi_imports",
        defaults={"operation_allowlist": [], "credential_ref": None, "created_at": NOW},
        indexes=(_u("openapi_imports_service_uq", "tenant_id", "service"),),
        required=("id", "tenant_id", "service", "base_url", "document", "created_by"),
    ),
    CollectionSpec(
        "tool_credentials",
        defaults={"revision": 1, "created_at": NOW, "rotated_at": None},
        indexes=(_u("tool_credentials_name_uq", "tenant_id", "name"),),
        enums={"kind": ("api_key", "bearer", "basic", "oauth2_client_credentials", "postgresql")},
        required=("id", "tenant_id", "name", "kind", "secret_ciphertext", "kek_id", "created_by"),
    ),
    CollectionSpec(
        "tool_grants",
        defaults={
            "callers": [],
            "constraints": [],
            "approval": "inherit",
            "expires_at": None,
            "created_at": NOW,
        },
        indexes=(_i("tool_grants_tenant_idx", "tenant_id", "id"),),
        enums={
            "effect": ("allow", "deny"),
            "approval": ("inherit", "always", "never"),
            "subject_type": ("role", "user", "agent", "client_app"),
        },
        required=("id", "tenant_id", "subject_type", "subject", "tool_pattern", "effect", "created_by"),
    ),
    CollectionSpec(
        "tool_calls",
        defaults={
            "run_id": None,
            "session_id": None,
            "client_app": None,
            "agent_id": None,
            "exec_context": {},
            "request_id": None,
            "reason": None,
            "status": "queued",
            "policy_reason": None,
            "matched_grant_id": None,
            "approval_id": None,
            "attempt": 0,
            "deadline_at": None,
            "result": None,
            "result_ref": None,
            "error": None,
            "cancel_reason": None,
            "duration_ms": None,
            "created_at": NOW,
            "started_at": None,
            "finished_at": None,
            "updated_at": NOW,
        },
        touch=True,
        indexes=(
            _u("tool_calls_idem_uq", "tenant_id", "idempotency_key"),
            _i("tool_calls_run_idx", "tenant_id", "run_id"),
            _i("tool_calls_stale_idx", "status", "created_at"),
        ),
        enums={
            "status": ("queued", "pending_approval", "running", "succeeded", "failed", "cancelled"),
            "caller_kind": ("agent", "direct"),
            "effect_class": ("read", "write", "destructive"),
        },
        required=(
            "id",
            "tenant_id",
            "caller_kind",
            "user_id",
            "tool_name",
            "tool_version",
            "args",
            "idempotency_key",
            "args_hash",
            "effect_class",
            "exec_context_hash",
        ),
    ),
    CollectionSpec(
        "tool_artifacts",
        defaults={
            "run_id": None,
            "doc_id": None,
            "status": "pending",
            "expires_at": None,
            "created_at": NOW,
            "updated_at": NOW,
        },
        touch=True,
        indexes=(
            _u("tool_artifacts_name_uq", "tenant_id", "tool_call_id", "name"),
            _i("tool_artifacts_due_idx", "status", "expires_at"),
        ),
        enums={"status": ("pending", "stored", "deleted", "failed")},
        required=(
            "id",
            "tenant_id",
            "tool_call_id",
            "user_id",
            "name",
            "content_type",
            "size_bytes",
            "sha256",
        ),
    ),
    CollectionSpec(
        "approvals",
        defaults={
            "status": "pending",
            "run_id": None,
            "request_id": None,
            "request_note": None,
            "approver_roles": ["hub.approver"],
            "decision": None,
            "decided_by": None,
            "decision_note": None,
            "edited_args": None,
            "created_at": NOW,
            "decided_at": None,
        },
        indexes=(
            _i("approvals_call_idx", "tenant_id", "tool_call_id"),
            _i("approvals_run_idx", "tenant_id", "run_id", "status"),
            _i("approvals_due_idx", "status", "expires_at"),
        ),
        enums={
            "status": ("pending", "approved", "rejected", "expired", "cancelled"),
            "kind": ("agent_tool_call", "direct_tool_call"),
        },
        required=(
            "id",
            "tenant_id",
            "kind",
            "status",
            "tool_call_id",
            "tool_name",
            "args",
            "expires_at",
            "args_hash",
            "reason_code",
            "requested_by",
            "tool_version",
        ),
    ),
    CollectionSpec("audit_heads", key=("tenant_id",), required=("tenant_id", "seq", "hash")),
    CollectionSpec(
        "audit_log",
        key=("tenant_id", "seq"),
        defaults={"occurred_at": NOW, "details": {}, "reason_code": None, "request_id": None, "run_id": None},
        append_only=True,
        indexes=(
            _i("audit_log_time_idx", "tenant_id", "occurred_at"),
            _i("audit_log_target_idx", "tenant_id", "target_id"),
        ),
        required=(
            "id",
            "tenant_id",
            "seq",
            "action",
            "actor",
            "target_type",
            "target_id",
            "outcome",
            "prev_hash",
            "hash",
        ),
    ),
    CollectionSpec(
        "audit_exports",
        defaults={
            "doc_id": None,
            "size_bytes": None,
            "sha256": None,
            "expires_at": None,
            "created_at": NOW,
            "finished_at": None,
        },
        enums={"status": ("queued", "running", "succeeded", "failed", "expired")},
        required=("id", "tenant_id", "filters", "status", "created_by"),
    ),
    CollectionSpec(
        "webhook_subscriptions",
        defaults={
            "description": None,
            "events": [],
            "filters": {},
            "secret_prev_enc": None,
            "secret_prev_kek_id": None,
            "secret_prev_expires_at": None,
            "enabled": True,
            "disabled_reason": None,
            "consecutive_failures": 0,
            "created_at": NOW,
            "updated_at": NOW,
        },
        touch=True,
        indexes=(_i("webhook_subscriptions_event_idx", "tenant_id", "enabled", "events"),),
        required=("id", "tenant_id", "url", "secret_enc", "kek_id", "created_by"),
    ),
    CollectionSpec(
        "webhook_deliveries",
        defaults={
            "status": "pending",
            "attempt": 0,
            "next_attempt_at": None,
            "last_status_code": None,
            "last_error": None,
            "created_at": NOW,
            "delivered_at": None,
        },
        indexes=(
            _i("webhook_deliveries_sub_idx", "tenant_id", "subscription_id", "-id"),
            _i("webhook_deliveries_stale_idx", "status", "created_at"),
        ),
        enums={"status": ("pending", "delivering", "succeeded", "failed", "dead")},
        required=("id", "tenant_id", "subscription_id", "event", "payload", "status"),
    ),
    CollectionSpec(
        "kb_collections",
        defaults={"embedding_alias": "embed", "created_at": NOW},
        indexes=(_u("kb_collections_name_uq", "tenant_id", "name"),),
        required=("id", "tenant_id", "name", "embedding_agent_id", "dimensions"),
    ),
    CollectionSpec(
        "kb_documents",
        defaults={"status": "queued", "generation": 1, "error": None, "created_at": NOW, "updated_at": NOW},
        touch=True,
        indexes=(
            _i("kb_documents_pending_idx", "status", "updated_at"),
            _i("kb_documents_collection_idx", "tenant_id", "collection_id"),
        ),
        enums={"status": ("queued", "indexing", "ready", "failed", "deleted")},
        required=("id", "tenant_id", "collection_id", "name", "doc_id", "content_type", "status"),
    ),
    CollectionSpec(
        "kb_chunks",
        defaults={"source": {}},
        indexes=(
            _u("kb_chunks_ordinal_uq", "tenant_id", "document_id", "generation", "ordinal"),
            _i("kb_chunks_document_idx", "tenant_id", "document_id"),
        ),
        required=(
            "id",
            "tenant_id",
            "document_id",
            "collection_id",
            "generation",
            "ordinal",
            "content",
            "dimensions",
        ),
    ),
    # ----------------------------------------------------------------------------- R3 / R4 catalogs
    CollectionSpec(
        "sandbox_servers",
        key=("tenant_id", "id"),
        indexes=(_u("sandbox_servers_name_uq", "tenant_id", "name"),),
    ),
    CollectionSpec(
        "skills",
        key=("tenant_id", "id", "version"),
        indexes=(_u("skills_name_uq", "tenant_id", "name", "version"),),
    ),
    CollectionSpec("sql_sources", key=("tenant_id", "id"), defaults={"row_limit": 100, "timeout_ms": 5000}),
    CollectionSpec(
        "memory_records",
        key=("tenant_id", "id"),
        defaults={"created_at": NOW},
        indexes=(
            _u("memory_fingerprint_uq", "tenant_id", "kind", "scope", "scope_id", "fingerprint"),
            _i("memory_scope_idx", "tenant_id", "scope", "scope_id", "expires_at"),
            _i("memory_expiry_idx", "expires_at"),
        ),
        enums={"kind": ("semantic", "episodic"), "scope": ("user", "tenant", "agent")},
    ),
    CollectionSpec(
        "prompt_proposals",
        key=("tenant_id", "id"),
        defaults={
            "status": "pending",
            "decided_by": None,
            "decision_note": None,
            "published_version": None,
            "created_at": NOW,
        },
        enums={"status": ("pending", "approved", "rejected", "expired")},
    ),
    CollectionSpec(
        "prompt_versions", key=("tenant_id", "agent_id", "agent_version"), defaults={"created_at": NOW}
    ),
    CollectionSpec(
        "service_principals",
        key=("tenant_id", "id"),
        defaults={"enabled": True, "created_at": NOW},
        indexes=(_u("service_principals_name_uq", "tenant_id", "name"),),
    ),
    CollectionSpec(
        "partners",
        key=("tenant_id", "id"),
        defaults={"rpm": 60, "enabled": True, "created_at": NOW},
        indexes=(_i("partners_id_idx", "id"),),
    ),
    CollectionSpec(
        "triggers", key=("tenant_id", "id"), defaults={"conditions": {}, "enabled": True, "created_at": NOW}
    ),
    CollectionSpec(
        "schedules",
        key=("tenant_id", "id"),
        defaults={"misfire": "latest", "last_tick": NOW, "enabled": True, "created_at": NOW},
        enums={"misfire": ("latest", "skip", "catch_up")},
    ),
    CollectionSpec(
        "trigger_receipts",
        key=("tenant_id", "id"),
        defaults={"run_id": None, "created_at": NOW},
        indexes=(
            _u("receipts_event_uq", "tenant_id", "source_kind", "source_id", "event_id"),
            _i("receipts_pending_idx", "run_id", "created_at"),
        ),
    ),
    CollectionSpec(
        "a2a_tasks",
        key=("tenant_id", "id"),
        defaults={"created_at": NOW},
        indexes=(_u("a2a_partner_uq", "tenant_id", "partner_id", "id"),),
    ),
    CollectionSpec(
        "eval_datasets", key=("tenant_id", "id", "revision"), defaults={"created_at": NOW}, append_only=True
    ),
    CollectionSpec("eval_reports", key=("tenant_id", "id"), defaults={"created_at": NOW}, append_only=True),
    CollectionSpec(
        "eval_baselines",
        key=("tenant_id", "id"),
        defaults={"min_score": 0.9, "max_drop": 0, "created_at": NOW},
        indexes=(_u("eval_baselines_agent_uq", "tenant_id", "agent_id"),),
    ),
    # Uploaded documents and OCR page images, stored in 4 MB chunks; both collections expire together.
    CollectionSpec(
        "files",
        defaults={"created_at": NOW},
        indexes=(_ttl("files_ttl", "expires_at"),),
        required=("id", "tenant_id", "name", "content_type", "size", "sha256", "chunks", "expires_at"),
    ),
    CollectionSpec(
        "file_chunks",
        key=("file_id", "n"),
        indexes=(_ttl("file_chunks_ttl", "expires_at"),),
        required=("tenant_id", "file_id", "n", "data", "expires_at"),
    ),
    # Spreadsheet export formats drafted by the vehicle-service-history workflow (step T4) for headers no
    # packaged profile matched; a person approves or rejects them (/v1/format-profiles).
    # TO RECONSIDER: per-tenant drafts (a format is the same for every tenant; a shared registry would learn
    # faster but would let one tenant's mapping shape another's reads).
    CollectionSpec(
        "format_profiles",
        key=("tenant_id", "id"),
        defaults={
            "reviewed_by": None,
            "reviewed_at": None,
            "review_reason": None,
            "created_at": NOW,
            "updated_at": NOW,
        },
        touch=True,
        indexes=(_i("format_profiles_approval_idx", "tenant_id", "approval", "-created_at"),),
        enums={"approval": ("pending", "approved", "rejected")},
        required=("id", "tenant_id", "approval", "profile"),
    ),
]

SPECS: dict[str, CollectionSpec] = {spec.name: spec for spec in _SPECS}


def spec(name: str) -> CollectionSpec:
    try:
        return SPECS[name]
    except KeyError:
        raise ValueError(f"Unknown collection {name!r}") from None


def key_index(collection: CollectionSpec) -> Index:
    """Unique index on the natural key, so uniqueness no longer depends on the shape of ``_id``."""
    if collection.key == ("id",):
        return _u(f"{collection.name}_id_uq", "id")
    return _u(f"{collection.name}_key_uq", *collection.key)


def all_indexes(collection: CollectionSpec) -> tuple[Index, ...]:
    return (key_index(collection), *collection.indexes)


def apply_defaults(
    collection: CollectionSpec, values: dict[str, Any], now: Callable[[], Any] = utcnow
) -> dict[str, Any]:
    doc = dict(values)
    stamp = now()
    for key, default in collection.defaults.items():
        if key not in doc:
            if default is NOW:
                doc[key] = stamp
            elif isinstance(default, (dict, list)):
                doc[key] = type(default)(default)
            else:
                doc[key] = default
    return doc


def validator(collection: CollectionSpec) -> dict[str, Any] | None:
    """``$jsonSchema`` with the required fields and enum values of a collection."""
    required = list(collection.required)
    if collection.isolation == "tenant" and "tenant_id" not in required:
        required.append("tenant_id")
    properties: dict[str, Any] = {name: {"enum": list(values)} for name, values in collection.enums.items()}
    if collection.isolation == "tenant":
        properties["tenant_id"] = {"bsonType": "string"}
    if not required and not properties:
        return None
    schema: dict[str, Any] = {"bsonType": "object"}
    if required:
        schema["required"] = required
    if properties:
        schema["properties"] = properties
    return {"$jsonSchema": schema}
