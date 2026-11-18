"""In-memory stand-ins for the R1 tool, approval, audit and webhook repositories."""

from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Sequence
from datetime import timedelta
from typing import Any

from agent_hub.common.ids import new_id
from agent_hub.common.time import utcnow
from agent_hub.common.tool_specs import ToolSpec
from agent_hub.store.records import (
    ApprovalRecord,
    ArtifactRecord,
    CredentialMeta,
    GrantRecord,
    McpServerRecord,
    ToolCallRecord,
    WebhookDeliveryRecord,
    WebhookSubscriptionRecord,
)
from fakes import _defaults


class FakeSpecStore:
    def __init__(self, *specs: ToolSpec) -> None:
        self.rows: list[ToolSpec] = []
        for spec in specs:
            self.rows.append(spec.with_hash().model_copy(update={"id": spec.id or new_id("tsp")}))

    def _visible(self, tenant_id: str) -> list[ToolSpec]:
        return [s for s in self.rows if s.tenant_id in (None, tenant_id)]

    async def get(self, tenant_id: str, name: str, version: int | None = None) -> ToolSpec | None:
        rows = [s for s in self._visible(tenant_id) if s.name == name]
        rows = (
            [s for s in rows if s.version == version]
            if version is not None
            else [s for s in rows if s.status != "disabled"]
        )
        return max(rows, key=lambda s: s.version) if rows else None

    async def list_visible(self, tenant_id: str) -> list[ToolSpec]:
        latest: dict[str, ToolSpec] = {}
        for spec in sorted(self._visible(tenant_id), key=lambda s: (s.name, -s.version)):
            if spec.status != "disabled":
                latest.setdefault(spec.name, spec)
        return list(latest.values())

    async def list_by_prefix(self, tenant_id: str, prefix: str) -> list[ToolSpec]:
        return [s for s in self.rows if s.tenant_id == tenant_id and s.name.startswith(prefix)]

    async def platform_name_exists(self, tenant_id: str, name: str) -> bool:
        return any(s.tenant_id is None and s.name == name for s in self.rows)

    async def upsert_version(self, spec: ToolSpec) -> tuple[ToolSpec, bool]:
        spec = spec.with_hash()
        same = [s for s in self.rows if s.tenant_id == spec.tenant_id and s.name == spec.name]
        latest = max(same, key=lambda s: s.version) if same else None
        if latest is not None and latest.schema_hash == spec.schema_hash:
            return latest, False
        stored = spec.model_copy(
            update={"id": new_id("tsp"), "version": (latest.version + 1) if latest else 1}
        )
        self.rows.append(stored)
        return stored, True

    async def set_status(self, tenant_id: str | None, name: str, status: str) -> int:
        count = 0
        for i, spec in enumerate(self.rows):
            if spec.tenant_id == tenant_id and spec.name == name:
                self.rows[i] = spec.model_copy(update={"status": status})
                count += 1
        return count


class FakeCredentialRepo:
    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], tuple[bytes, CredentialMeta]] = {}
        self.ciphertext_reads = 0

    async def put(
        self, tenant_id: str, *, name: str, kind: str, ciphertext: bytes, kek_id: str, actor: str
    ) -> CredentialMeta:
        now = utcnow()
        existing = self.rows.get((tenant_id, name))
        meta = CredentialMeta(
            id=existing[1].id if existing else new_id("crd"),
            tenant_id=tenant_id,
            name=name,
            kind=kind,
            kek_id=kek_id,
            revision=existing[1].revision + 1 if existing else 1,
            created_by=actor,
            created_at=existing[1].created_at if existing else now,
            rotated_at=now if existing else None,
        )
        self.rows[(tenant_id, name)] = (ciphertext, meta)
        return meta

    async def describe(self, tenant_id: str, names: Iterable[str] | None = None) -> dict[str, CredentialMeta]:
        wanted = set(names) if names is not None else None
        return {
            n: m for (t, n), (_, m) in self.rows.items() if t == tenant_id and (wanted is None or n in wanted)
        }

    async def describe_prefix(self, tenant_id: str, prefix: str) -> dict[str, CredentialMeta]:
        return {n: m for (t, n), (_, m) in self.rows.items() if t == tenant_id and n.startswith(prefix)}

    async def get_ciphertext(self, tenant_id: str, name: str) -> tuple[bytes, CredentialMeta] | None:
        self.ciphertext_reads += 1
        return self.rows.get((tenant_id, name))

    async def delete(self, tenant_id: str, name: str) -> bool:
        return self.rows.pop((tenant_id, name), None) is not None


class FakeGrantStore:
    def __init__(self, *grants: dict[str, Any]) -> None:
        self.rows: list[GrantRecord] = []
        for g in grants:
            self.add(**g)

    def add(self, tenant_id: str = "ten_01aaaaaaaaaaaaaaaaaaaaaaaa", **values: Any) -> GrantRecord:
        base = {
            "id": new_id("grt"),
            "tenant_id": tenant_id,
            "subject_type": "role",
            "subject": "hub.user",
            "tool_pattern": "*",
            "effect": "allow",
            "callers": ["agent", "direct"],
            "constraints": [],
            "approval": "inherit",
            "expires_at": None,
            "created_by": "admin",
            "created_at": utcnow(),
        }
        record = GrantRecord(**{**base, **values})
        self.rows.append(record)
        return record

    async def list_active(self, tenant_id: str) -> list[GrantRecord]:
        now = utcnow()
        return [
            g for g in self.rows if g.tenant_id == tenant_id and (g.expires_at is None or g.expires_at > now)
        ]

    async def list(
        self, tenant_id: str, *, before_id: str | None = None, limit: int = 50
    ) -> list[GrantRecord]:
        rows = [g for g in self.rows if g.tenant_id == tenant_id and (before_id is None or g.id < before_id)]
        return sorted(rows, key=lambda g: g.id, reverse=True)[:limit]

    async def create(self, tenant_id: str, values: dict[str, Any]) -> GrantRecord:
        return self.add(tenant_id=tenant_id, **values)

    async def delete(self, tenant_id: str, grant_id: str) -> bool:
        before = len(self.rows)
        self.rows = [g for g in self.rows if not (g.tenant_id == tenant_id and g.id == grant_id)]
        return len(self.rows) < before


class FakeToolCallStore:
    def __init__(self) -> None:
        self.rows: dict[str, ToolCallRecord] = {}

    def _new(self, values: dict[str, Any]) -> ToolCallRecord:
        base = {"status": "queued", "attempt": 0, "exec_context": {}, "args": {}}
        return ToolCallRecord(**_defaults(ToolCallRecord, {**base, **values}))

    async def insert(self, values: dict[str, Any]) -> tuple[ToolCallRecord, bool]:
        for row in self.rows.values():
            if row.tenant_id == values["tenant_id"] and row.idempotency_key == values["idempotency_key"]:
                return row, False
        record = self._new(values)
        self.rows[record.id] = record
        return record, True

    async def get(self, tenant_id: str, tool_call_id: str) -> ToolCallRecord | None:
        row = self.rows.get(tool_call_id)
        return row if row is not None and row.tenant_id == tenant_id else None

    async def list(self, tenant_id: str, **filters: Any) -> list[ToolCallRecord]:
        limit = filters.pop("limit", 50)
        before_id = filters.pop("before_id", None)
        rows = [
            r
            for r in self.rows.values()
            if r.tenant_id == tenant_id
            and all(
                v is None or getattr(r, k if k != "tool_name" else "tool_name") == v
                for k, v in filters.items()
            )
            and (before_id is None or r.id < before_id)
        ]
        return sorted(rows, key=lambda r: r.id, reverse=True)[:limit]

    def _put(self, row: ToolCallRecord, values: dict[str, Any]) -> ToolCallRecord:
        updated = dataclasses.replace(row, **values, updated_at=utcnow())
        self.rows[row.id] = updated
        return updated

    @staticmethod
    def _resolve(row: ToolCallRecord, values: dict[str, Any]) -> dict[str, Any]:
        out = {}
        for key, value in values.items():
            if key == "started_at" and not hasattr(value, "year"):
                out[key] = row.started_at or utcnow()
            elif key == "finished_at" and not hasattr(value, "year"):
                out[key] = utcnow()
            else:
                out[key] = value
        return out

    async def transition(
        self,
        tenant_id: str,
        tool_call_id: str,
        *,
        to: str,
        allowed_from: Sequence[str],
        values: dict[str, Any] | None = None,
        attempt: int | None = None,
        hook: Any = None,
    ) -> ToolCallRecord | None:
        row = await self.get(tenant_id, tool_call_id)
        if row is None or row.status not in allowed_from or (attempt is not None and row.attempt != attempt):
            return None
        updated = self._put(row, {**self._resolve(row, values or {}), "status": to})
        if hook is not None:
            await hook(None, updated)
        return updated

    async def start_attempt(
        self, tenant_id: str, tool_call_id: str, expected_attempt: int
    ) -> ToolCallRecord | None:
        row = await self.get(tenant_id, tool_call_id)
        if row is None or row.status not in ("queued", "running") or row.attempt != expected_attempt:
            return None
        return self._put(
            row, {"status": "running", "attempt": row.attempt + 1, "started_at": row.started_at or utcnow()}
        )

    async def update_fields(self, tenant_id: str, tool_call_id: str, values: dict[str, Any]) -> None:
        row = await self.get(tenant_id, tool_call_id)
        if row is not None:
            self._put(row, self._resolve(row, values))


class FakeArtifactRepo:
    def __init__(self) -> None:
        self.rows: dict[str, ArtifactRecord] = {}

    async def insert_pending(self, tenant_id: str, values: dict[str, Any]) -> ArtifactRecord:
        for row in self.rows.values():
            if (row.tenant_id, row.tool_call_id, row.name) == (
                tenant_id,
                values["tool_call_id"],
                values["name"],
            ):
                updated = dataclasses.replace(
                    row,
                    status="pending",
                    doc_id=None,
                    **{k: values[k] for k in ("size_bytes", "sha256", "content_type")},
                )
                self.rows[row.id] = updated
                return updated
        record = ArtifactRecord(
            **_defaults(
                ArtifactRecord, {"id": new_id("art"), "tenant_id": tenant_id, "status": "pending", **values}
            )
        )
        self.rows[record.id] = record
        return record

    async def get(self, tenant_id: str, artifact_id: str) -> ArtifactRecord | None:
        row = self.rows.get(artifact_id)
        return row if row is not None and row.tenant_id == tenant_id else None

    async def get_by_name(self, tenant_id: str, tool_call_id: str, name: str) -> ArtifactRecord | None:
        for row in self.rows.values():
            if (row.tenant_id, row.tool_call_id, row.name) == (tenant_id, tool_call_id, name):
                return row
        return None

    async def list_for_call(self, tenant_id: str, tool_call_id: str) -> list[ArtifactRecord]:
        return [r for r in self.rows.values() if r.tenant_id == tenant_id and r.tool_call_id == tool_call_id]

    async def set_status(
        self, tenant_id: str, artifact_id: str, status: str, values: dict[str, Any] | None = None
    ) -> None:
        row = await self.get(tenant_id, artifact_id)
        if row is not None:
            self.rows[artifact_id] = dataclasses.replace(row, status=status, **(values or {}))

    async def find_due(self, pending_older_than_s: int, max_rows: int = 500) -> list[Any]:
        from agent_hub.store.tool_repositories import DueArtifact

        now = utcnow()
        due = []
        for row in self.rows.values():
            expired = row.status == "stored" and row.expires_at is not None and row.expires_at <= now
            stale = row.status == "pending" and row.created_at < now - timedelta(seconds=pending_older_than_s)
            if expired or stale:
                due.append(DueArtifact(row.tenant_id, row.id, row.status))
        return due[:max_rows]


class FakeApprovalStore:
    def __init__(self, calls: FakeToolCallStore) -> None:
        self.calls = calls
        self.rows: dict[str, ApprovalRecord] = {}

    async def create(
        self,
        tenant_id: str,
        *,
        call_values: dict[str, Any],
        approval_values: dict[str, Any],
        hook: Any = None,
    ) -> tuple[ApprovalRecord, ToolCallRecord, bool]:
        call, _ = await self.calls.insert(call_values)
        for row in self.rows.values():
            if row.tool_call_id == call.id:
                return row, call, False
        record = ApprovalRecord(
            **_defaults(
                ApprovalRecord,
                {
                    "id": new_id("apr"),
                    "tenant_id": tenant_id,
                    "tool_call_id": call.id,
                    "status": "pending",
                    "approver_roles": ["hub.approver"],
                    **approval_values,
                },
            )
        )
        self.rows[record.id] = record
        await self.calls.update_fields(tenant_id, call.id, {"approval_id": record.id})
        if hook is not None:
            await hook(None, record)
        return record, self.calls.rows[call.id], True

    async def get(self, tenant_id: str, approval_id: str) -> ApprovalRecord | None:
        row = self.rows.get(approval_id)
        return row if row is not None and row.tenant_id == tenant_id else None

    async def list(self, tenant_id: str, **filters: Any) -> list[ApprovalRecord]:
        limit = filters.pop("limit", 50)
        requester = filters.pop("requester", None)
        filters.pop("before_id", None)
        rows = [
            r
            for r in self.rows.values()
            if r.tenant_id == tenant_id
            and all(v is None or getattr(r, k) == v for k, v in filters.items())
            and (requester is None or r.requested_by.get("user_id") == requester)
        ]
        return sorted(rows, key=lambda r: r.id, reverse=True)[:limit]

    async def resolve(
        self, tenant_id: str, approval_id: str, *, status: str, values: dict[str, Any], hook: Any = None
    ) -> ApprovalRecord | None:
        row = await self.get(tenant_id, approval_id)
        if row is None or row.status != "pending":
            return None
        updated = dataclasses.replace(row, status=status, decided_at=utcnow(), **values)
        self.rows[approval_id] = updated
        if hook is not None:
            await hook(None, updated)
        return updated

    async def pending_ids_for_run(self, tenant_id: str, run_id: str) -> list[str]:
        return [r.id for r in self.rows.values() if r.run_id == run_id and r.status == "pending"]

    def pending_count(self, run_id: str) -> int:
        return sum(1 for r in self.rows.values() if r.run_id == run_id and r.status == "pending")

    async def pending_for_run(self, conn: Any, run_id: str) -> int:
        return self.pending_count(run_id)

    async def find_due(self, max_rows: int = 500) -> list[Any]:
        from agent_hub.store.governance_repositories import DueApproval

        now = utcnow()
        return [
            DueApproval(r.tenant_id, r.id)
            for r in self.rows.values()
            if r.status == "pending" and r.expires_at <= now
        ][:max_rows]


class FakeWebhookStore:
    def __init__(self) -> None:
        self.subs: dict[str, WebhookSubscriptionRecord] = {}
        self.deliveries: dict[str, WebhookDeliveryRecord] = {}

    async def count(self, tenant_id: str) -> int:
        return sum(1 for s in self.subs.values() if s.tenant_id == tenant_id)

    async def create(self, tenant_id: str, values: dict[str, Any]) -> WebhookSubscriptionRecord:
        now = utcnow()
        row = WebhookSubscriptionRecord(
            id=new_id("whk"),
            tenant_id=tenant_id,
            url=values["url"],
            description=values.get("description"),
            events=list(values.get("events") or []),
            filters=values.get("filters") or {},
            secret_enc=values["secret_enc"],
            secret_prev_enc=values.get("secret_prev_enc"),
            secret_prev_expires_at=values.get("secret_prev_expires_at"),
            kek_id=values["kek_id"],
            enabled=bool(values.get("enabled", True)),
            disabled_reason=values.get("disabled_reason"),
            consecutive_failures=int(values.get("consecutive_failures", 0)),
            created_by=values.get("created_by", "admin"),
            created_at=now,
            updated_at=now,
        )
        self.subs[row.id] = row
        return row

    async def get(self, tenant_id: str, webhook_id: str) -> WebhookSubscriptionRecord | None:
        row = self.subs.get(webhook_id)
        return row if row is not None and row.tenant_id == tenant_id else None

    async def list(self, tenant_id: str) -> list[WebhookSubscriptionRecord]:
        return sorted(
            [s for s in self.subs.values() if s.tenant_id == tenant_id], key=lambda s: s.id, reverse=True
        )

    async def update(
        self, tenant_id: str, webhook_id: str, values: dict[str, Any]
    ) -> WebhookSubscriptionRecord | None:
        row = await self.get(tenant_id, webhook_id)
        if row is None:
            return None
        updated = dataclasses.replace(row, **values, updated_at=utcnow())
        self.subs[webhook_id] = updated
        return updated

    async def delete(self, tenant_id: str, webhook_id: str) -> bool:
        row = await self.get(tenant_id, webhook_id)
        if row is None:
            return False
        del self.subs[webhook_id]
        return True

    @staticmethod
    async def enabled_for_event(conn: Any, event: str) -> list[WebhookSubscriptionRecord]:
        store = conn
        return [s for s in store.subs.values() if s.enabled and event in s.events]

    @staticmethod
    async def insert_deliveries(conn: Any, rows: Sequence[dict[str, Any]]) -> None:
        store = conn
        for values in rows:
            record = WebhookDeliveryRecord(
                id=values["id"],
                tenant_id=values["tenant_id"],
                subscription_id=values["subscription_id"],
                event=values["event"],
                payload=values["payload"],
                status=values.get("status", "pending"),
                attempt=int(values.get("attempt", 0)),
                next_attempt_at=values.get("next_attempt_at"),
                last_status_code=values.get("last_status_code"),
                last_error=values.get("last_error"),
                created_at=values.get("created_at", utcnow()),
                delivered_at=values.get("delivered_at"),
            )
            store.deliveries[record.id] = record

    async def get_delivery(self, tenant_id: str, delivery_id: str) -> WebhookDeliveryRecord | None:
        row = self.deliveries.get(delivery_id)
        return row if row is not None and row.tenant_id == tenant_id else None

    async def list_deliveries(
        self, tenant_id: str, webhook_id: str, *, status: str | None = None, limit: int = 50
    ) -> list[WebhookDeliveryRecord]:
        rows = [
            d
            for d in self.deliveries.values()
            if d.tenant_id == tenant_id
            and d.subscription_id == webhook_id
            and (status is None or d.status == status)
        ]
        return sorted(rows, key=lambda d: d.id, reverse=True)[:limit]

    async def transition_delivery(
        self,
        tenant_id: str,
        delivery_id: str,
        *,
        to: str,
        allowed_from: Sequence[str],
        values: dict[str, Any] | None = None,
    ) -> WebhookDeliveryRecord | None:
        row = await self.get_delivery(tenant_id, delivery_id)
        if row is None or row.status not in allowed_from:
            return None
        updated = dataclasses.replace(row, status=to, **(values or {}))
        self.deliveries[delivery_id] = updated
        return updated

    async def record_outcome(self, tenant_id: str, webhook_id: str, *, success: bool) -> int:
        row = await self.get(tenant_id, webhook_id)
        if row is None:
            return 0
        count = 0 if success else row.consecutive_failures + 1
        self.subs[webhook_id] = dataclasses.replace(row, consecutive_failures=count)
        return count

    async def insert_deliveries_rows(self, rows: Sequence[dict[str, Any]]) -> None:
        await FakeWebhookStore.insert_deliveries(self, rows)

    async def find_stale(self, older_than_s: int, max_rows: int = 1000) -> list[Any]:
        from agent_hub.store.governance_repositories import StaleDelivery

        now = utcnow()
        rows = [
            StaleDelivery(d.tenant_id, d.id)
            for d in self.deliveries.values()
            if d.status == "pending" and (now - d.created_at).total_seconds() > older_than_s
        ]
        return rows[:max_rows]


def mcp_server(tenant_id: str, **values: Any) -> McpServerRecord:
    now = utcnow()
    base = {
        "id": new_id("mcp"),
        "tenant_id": tenant_id,
        "name": "files",
        "transport": "streamable_http",
        "url": "https://mcp.example.com/mcp",
        "credential_ref": None,
        "tool_overrides": {},
        "sync_interval_s": 21600,
        "last_synced_at": None,
        "last_sync_status": None,
        "last_sync_error": None,
        "status": "active",
        "created_at": now,
        "updated_at": now,
    }
    return McpServerRecord(**{**base, **values})
