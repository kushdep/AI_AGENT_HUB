"""SQLAlchemy Core table definitions. Canonical DDL: alembic 0001 (R0) and 0002 (R1), LLD 90."""

from __future__ import annotations

from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    Integer,
    LargeBinary,
    MetaData,
    Numeric,
    Table,
    Text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.types import UserDefinedType

metadata = MetaData(schema="hub")


def _ts(name: str, nullable: bool = False) -> Column[Any]:
    return Column(name, DateTime(timezone=True), nullable=nullable)


tenants = Table(
    "tenants",
    metadata,
    Column("id", Text, primary_key=True),
    Column("external_ref", Text, nullable=False, unique=True),
    Column("name", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("litellm_team_id", Text),
    _ts("created_at"),
    _ts("updated_at"),
)

tenant_settings = Table(
    "tenant_settings",
    metadata,
    Column("tenant_id", Text, primary_key=True),
    Column("settings", JSONB, nullable=False),
    Column("version", Integer, nullable=False),
    Column("updated_by", Text),
    _ts("updated_at"),
)

agents = Table(
    "agents",
    metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text),
    Column("name", Text, nullable=False),
    Column("title", Text, nullable=False),
    Column("description", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("current_version", Integer),
    Column("capabilities", ARRAY(Text), nullable=False),
    _ts("created_at"),
    _ts("updated_at"),
)

agent_versions = Table(
    "agent_versions",
    metadata,
    Column("agent_id", Text, primary_key=True),
    Column("version", Integer, primary_key=True),
    Column("tenant_id", Text),
    Column("spec", JSONB, nullable=False),
    Column("spec_hash", Text, nullable=False),
    Column("capabilities", ARRAY(Text), nullable=False),
    Column("resolved_tools", JSONB, nullable=False),
    Column("created_by", Text, nullable=False),
    _ts("created_at"),
)

tenant_agents = Table(
    "tenant_agents",
    metadata,
    Column("tenant_id", Text, primary_key=True),
    Column("agent_id", Text, primary_key=True),
    Column("enabled", Boolean, nullable=False),
    Column("pinned_version", Integer),
    Column("enabled_by", Text, nullable=False),
    _ts("enabled_at"),
    _ts("updated_at"),
)

llm_keys = Table(
    "llm_keys",
    metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False),
    Column("agent_id", Text, nullable=False),
    Column("litellm_team_id", Text, nullable=False),
    Column("key_alias", Text, nullable=False),
    Column("key_ciphertext", LargeBinary, nullable=False),
    Column("kek_id", Text, nullable=False),
    Column("status", Text, nullable=False),
    _ts("created_at"),
    _ts("rotated_at", nullable=True),
)

sessions = Table(
    "sessions",
    metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False),
    Column("agent_id", Text, nullable=False),
    Column("user_id", Text, nullable=False),
    Column("title", Text),
    Column("status", Text, nullable=False),
    Column("metadata", JSONB, nullable=False),
    _ts("last_run_at", nullable=True),
    _ts("created_at"),
    _ts("updated_at"),
)

runs = Table(
    "runs",
    metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False),
    Column("session_id", Text),
    Column("parent_run_id", Text),
    Column("root_run_id", Text),
    Column("depth", Integer, nullable=False),
    Column("child_key", Text),
    Column("pending_children", JSONB, nullable=False),
    Column("tree_usage", JSONB),
    Column("tree_bounds", JSONB, nullable=False),
    Column("budget_tokens", Integer, nullable=False),
    Column("budget_cost_usd", Numeric(16, 8), nullable=False),
    Column("agent_id", Text, nullable=False),
    Column("agent_version", Integer, nullable=False),
    Column("user_id", Text, nullable=False),
    Column("principal", JSONB, nullable=False),
    Column("request_id", Text),
    Column("mode", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("priority", Text, nullable=False),
    Column("input", JSONB, nullable=False),
    Column("output", JSONB),
    Column("error", JSONB),
    Column("usage", JSONB, nullable=False),
    Column("metadata", JSONB, nullable=False),
    Column("labels", JSONB, nullable=False),
    Column("idempotency_key", Text),
    Column("request_hash", Text),
    Column("attempt", Integer, nullable=False),
    Column("max_attempts", Integer, nullable=False),
    Column("worker_id", Text),
    Column("deadline_s", Integer),
    Column("last_event_seq", BigInteger, nullable=False),
    _ts("enqueued_at"),
    _ts("available_at"),
    _ts("started_at", nullable=True),
    _ts("finished_at", nullable=True),
    _ts("cancel_requested_at", nullable=True),
    _ts("created_at"),
    _ts("updated_at"),
)

run_events = Table(
    "run_events",
    metadata,
    Column("tenant_id", Text, primary_key=True),
    Column("run_id", Text, primary_key=True),
    Column("seq", BigInteger, primary_key=True),
    Column("type", Text, nullable=False),
    _ts("ts"),
    Column("payload", JSONB, nullable=False),
)


def _texts(name: str, nullable: bool = False) -> Column[Any]:
    return Column(name, ARRAY(Text), nullable=nullable)


# ---------------------------------------------------------------------------------------------- R1

tool_specs = Table(
    "tool_specs",
    metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text),
    Column("name", Text, nullable=False),
    Column("version", Integer, nullable=False),
    Column("title", Text, nullable=False),
    Column("description", Text, nullable=False),
    Column("source", Text, nullable=False),
    Column("input_schema", JSONB, nullable=False),
    Column("output_schema", JSONB),
    Column("side_effect", Text, nullable=False),
    Column("requires_approval", Text, nullable=False),
    _texts("scopes"),
    Column("timeout_ms", Integer, nullable=False),
    Column("sync_timeout_ms", Integer, nullable=False),
    Column("idempotent", Boolean, nullable=False),
    Column("max_concurrency", Integer),
    _texts("redact_paths"),
    _texts("approver_roles", nullable=True),
    _texts("tags"),
    _texts("credential_refs"),
    Column("source_config", JSONB, nullable=False),
    Column("retry_owner", Text, nullable=False),
    Column("interruptible", Boolean, nullable=False),
    Column("runtime", Text, nullable=False),
    Column("max_response_bytes", Integer),
    Column("effect_classifier", Text),
    Column("schema_hash", Text, nullable=False),
    Column("status", Text, nullable=False),
    _ts("created_at"),
    _ts("updated_at"),
)

mcp_servers = Table(
    "mcp_servers",
    metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("transport", Text, nullable=False),
    Column("url", Text, nullable=False),
    Column("credential_ref", Text),
    Column("tool_overrides", JSONB, nullable=False),
    Column("sync_interval_s", Integer, nullable=False),
    _ts("last_synced_at", nullable=True),
    Column("last_sync_status", Text),
    Column("last_sync_error", Text),
    Column("status", Text, nullable=False),
    _ts("created_at"),
    _ts("updated_at"),
)

openapi_imports = Table(
    "openapi_imports",
    metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False),
    Column("service", Text, nullable=False),
    Column("base_url", Text, nullable=False),
    Column("document", JSONB, nullable=False),
    _texts("operation_allowlist"),
    Column("credential_ref", Text),
    Column("created_by", Text, nullable=False),
    _ts("created_at"),
)

tool_credentials = Table(
    "tool_credentials",
    metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("secret_ciphertext", LargeBinary, nullable=False),
    Column("kek_id", Text, nullable=False),
    Column("revision", Integer, nullable=False),
    Column("created_by", Text, nullable=False),
    _ts("created_at"),
    _ts("rotated_at", nullable=True),
)

tool_grants = Table(
    "tool_grants",
    metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False),
    Column("subject_type", Text, nullable=False),
    Column("subject", Text, nullable=False),
    Column("tool_pattern", Text, nullable=False),
    Column("effect", Text, nullable=False),
    _texts("callers"),
    Column("constraints", JSONB, nullable=False),
    Column("approval", Text, nullable=False),
    _ts("expires_at", nullable=True),
    Column("created_by", Text, nullable=False),
    _ts("created_at"),
)

tool_calls = Table(
    "tool_calls",
    metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False),
    Column("run_id", Text),
    Column("session_id", Text),
    Column("caller_kind", Text, nullable=False),
    Column("user_id", Text, nullable=False),
    Column("client_app", Text),
    Column("agent_id", Text),
    Column("tool_name", Text, nullable=False),
    Column("tool_version", Integer, nullable=False),
    Column("args", JSONB, nullable=False),
    Column("args_hash", Text, nullable=False),
    Column("exec_context", JSONB, nullable=False),
    Column("exec_context_hash", Text, nullable=False),
    Column("effect_class", Text, nullable=False),
    Column("idempotency_key", Text, nullable=False),
    Column("request_id", Text),
    Column("reason", Text),
    Column("status", Text, nullable=False),
    Column("policy_reason", Text),
    Column("matched_grant_id", Text),
    Column("approval_id", Text),
    Column("attempt", Integer, nullable=False),
    _ts("deadline_at", nullable=True),
    Column("result", JSONB),
    Column("result_ref", Text),
    Column("error", JSONB),
    Column("cancel_reason", Text),
    Column("duration_ms", Integer),
    _ts("created_at"),
    _ts("started_at", nullable=True),
    _ts("finished_at", nullable=True),
    _ts("updated_at"),
)

tool_artifacts = Table(
    "tool_artifacts",
    metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False),
    Column("tool_call_id", Text, nullable=False),
    Column("run_id", Text),
    Column("user_id", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("content_type", Text, nullable=False),
    Column("size_bytes", BigInteger, nullable=False),
    Column("sha256", Text, nullable=False),
    Column("doc_id", Text),
    Column("status", Text, nullable=False),
    _ts("expires_at", nullable=True),
    _ts("created_at"),
    _ts("updated_at"),
)

approvals = Table(
    "approvals",
    metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("run_id", Text),
    Column("request_id", Text),
    Column("tool_call_id", Text, nullable=False),
    Column("tool_name", Text, nullable=False),
    Column("tool_version", Integer, nullable=False),
    Column("args", JSONB, nullable=False),
    Column("args_hash", Text, nullable=False),
    Column("reason_code", Text, nullable=False),
    Column("requested_by", JSONB, nullable=False),
    Column("request_note", Text),
    _texts("approver_roles"),
    Column("decision", Text),
    Column("decided_by", Text),
    Column("decision_note", Text),
    Column("edited_args", JSONB),
    _ts("expires_at"),
    _ts("created_at"),
    _ts("decided_at", nullable=True),
)

audit_heads = Table(
    "audit_heads",
    metadata,
    Column("tenant_id", Text, primary_key=True),
    Column("seq", BigInteger, nullable=False),
    Column("hash", LargeBinary, nullable=False),
)

audit_log = Table(
    "audit_log",
    metadata,
    Column("id", Text, nullable=False),
    Column("tenant_id", Text, primary_key=True),
    Column("seq", BigInteger, primary_key=True),
    Column("occurred_at", DateTime(timezone=True), primary_key=True),
    Column("action", Text, nullable=False),
    Column("actor", JSONB, nullable=False),
    Column("target_type", Text, nullable=False),
    Column("target_id", Text, nullable=False),
    Column("outcome", Text, nullable=False),
    Column("reason_code", Text),
    Column("request_id", Text),
    Column("run_id", Text),
    Column("details", JSONB, nullable=False),
    Column("prev_hash", LargeBinary, nullable=False),
    Column("hash", LargeBinary, nullable=False),
)

audit_exports = Table(
    "audit_exports",
    metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False),
    Column("filters", JSONB, nullable=False),
    Column("status", Text, nullable=False),
    Column("doc_id", Text),
    Column("size_bytes", BigInteger),
    Column("sha256", Text),
    _ts("expires_at", nullable=True),
    Column("created_by", Text, nullable=False),
    _ts("created_at"),
    _ts("finished_at", nullable=True),
)

webhook_subscriptions = Table(
    "webhook_subscriptions",
    metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False),
    Column("url", Text, nullable=False),
    Column("description", Text),
    _texts("events"),
    Column("filters", JSONB, nullable=False),
    Column("secret_enc", LargeBinary, nullable=False),
    Column("secret_prev_enc", LargeBinary),
    Column("secret_prev_kek_id", Text),
    _ts("secret_prev_expires_at", nullable=True),
    Column("kek_id", Text, nullable=False),
    Column("enabled", Boolean, nullable=False),
    Column("disabled_reason", Text),
    Column("consecutive_failures", Integer, nullable=False),
    Column("created_by", Text, nullable=False),
    _ts("created_at"),
    _ts("updated_at"),
)

webhook_deliveries = Table(
    "webhook_deliveries",
    metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text, primary_key=True),
    Column("subscription_id", Text, nullable=False),
    Column("event", Text, nullable=False),
    Column("payload", JSONB, nullable=False),
    Column("status", Text, nullable=False),
    Column("attempt", Integer, nullable=False),
    _ts("next_attempt_at", nullable=True),
    Column("last_status_code", Integer),
    Column("last_error", Text),
    Column("created_at", DateTime(timezone=True), primary_key=True),
    _ts("delivered_at", nullable=True),
)


# R2 knowledge tables use explicit SQL vector casts in their repository.
class _Vector(UserDefinedType):
    cache_ok = True

    def get_col_spec(self, **kw: Any) -> str:
        return "public.vector"


kb_collections = Table(
    "kb_collections",
    metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("embedding_alias", Text, nullable=False),
    Column("embedding_agent_id", Text, nullable=False),
    Column("dimensions", Integer, nullable=False),
    _ts("created_at"),
)
kb_documents = Table(
    "kb_documents",
    metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False),
    Column("collection_id", Text, nullable=False),
    Column("name", Text, nullable=False),
    Column("doc_id", Text, nullable=False),
    Column("content_type", Text, nullable=False),
    Column("status", Text, nullable=False),
    Column("generation", Integer, nullable=False),
    Column("error", Text),
    _ts("created_at"),
    _ts("updated_at"),
)
kb_chunks = Table(
    "kb_chunks",
    metadata,
    Column("id", Text, primary_key=True),
    Column("tenant_id", Text, nullable=False),
    Column("document_id", Text, nullable=False),
    Column("generation", Integer, nullable=False),
    Column("ordinal", Integer, nullable=False),
    Column("content", Text, nullable=False),
    Column("embedding", _Vector, nullable=False),
    Column("source", JSONB, nullable=False),
)
