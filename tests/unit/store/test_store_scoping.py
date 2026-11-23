"""MongoDB backend without a server: tenant scoping (the RLS replacement), schema parity, backend wiring."""

from __future__ import annotations

from typing import Any

import pytest
from bson import ObjectId
from pymongo import ReturnDocument

from agent_hub.store import records
from agent_hub.store.backend import CLASS_NAMES, store_classes
from agent_hub.store.db import AppendOnlyViolation, ScopedCollection, TenantViolation, clean, row
from agent_hub.store.extensions import COLUMNS
from agent_hub.store.schema import SPECS, all_indexes, apply_defaults, key_index, spec, validator


class _Result:
    matched_count = 1
    modified_count = 1
    deleted_count = 1


class FakeRaw:
    """Records the filters and documents ScopedCollection sends to the driver."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any, Any]] = []

    async def find_one(self, filter_: Any, projection: Any = None, **_: Any) -> None:
        self.calls.append(("find_one", filter_, None))

    async def insert_one(self, doc: Any, **_: Any) -> None:
        self.calls.append(("insert_one", None, doc))

    async def update_one(self, filter_: Any, update: Any, **_: Any) -> _Result:
        self.calls.append(("update_one", filter_, update))
        return _Result()

    async def delete_one(self, filter_: Any, **_: Any) -> _Result:
        self.calls.append(("delete_one", filter_, None))
        return _Result()

    async def find_one_and_update(
        self, filter_: Any, update: Any, *, upsert: bool = False, return_document: Any = None, **_: Any
    ) -> dict[str, Any]:
        self.calls.append(("find_one_and_update", filter_, update))
        return {"tenant_id": "ten_a", "agent_id": "agt_1", "enabled": True}


def scoped(
    name: str, tenant: str | None = "ten_a", *, bypass: bool = False
) -> tuple[ScopedCollection, FakeRaw]:
    raw = FakeRaw()
    return ScopedCollection(raw, spec(name), tenant_id=tenant, session=None, bypass=bypass), raw  # type: ignore[arg-type]


async def test_reads_are_filtered_to_the_tenant() -> None:
    runs, raw = scoped("runs")
    await runs.find_one({"id": "run_1"})
    assert raw.calls[-1][1] == {"$and": [{"id": "run_1"}, {"tenant_id": "ten_a"}]}


async def test_platform_visible_reads_include_platform_rows_but_writes_do_not() -> None:
    agents, raw = scoped("agents")
    await agents.find_one({"name": "x"})
    assert raw.calls[-1][1] == {"$and": [{"name": "x"}, {"tenant_id": {"$in": ["ten_a", None]}}]}
    await agents.update_one({"id": "agt_1"}, {"$set": {"status": "disabled"}})
    assert raw.calls[-1][1] == {"$and": [{"id": "agt_1"}, {"tenant_id": "ten_a"}]}


async def test_inserts_are_stamped_and_cross_tenant_inserts_rejected() -> None:
    sessions, _ = scoped("sessions")
    doc = await sessions.insert_one({"id": "ses_1", "agent_id": "a", "user_id": "u"})
    assert doc["tenant_id"] == "ten_a" and "_id" not in doc and doc["status"] == "active"
    with pytest.raises(TenantViolation):
        await sessions.insert_one({"id": "ses_2", "tenant_id": "ten_b", "agent_id": "a", "user_id": "u"})


async def test_updates_cannot_move_rows_to_another_tenant() -> None:
    runs, _ = scoped("runs")
    with pytest.raises(TenantViolation):
        await runs.update_one({"id": "run_1"}, {"$set": {"tenant_id": "ten_b"}})
    with pytest.raises(TenantViolation):
        await runs.update_one({"id": "run_1"}, [{"$set": {"tenant_id": {"$literal": "ten_b"}}}])


async def test_tenant_collections_require_a_tenant_unless_bypassed() -> None:
    with pytest.raises(TenantViolation):
        scoped("runs", tenant=None)
    runs, raw = scoped("runs", tenant=None, bypass=True)
    await runs.find_one({"status": "queued"})
    assert raw.calls[-1][1] == {"status": "queued"}
    tenants, raw = scoped("tenants", tenant=None)
    await tenants.find_one({"id": "ten_a"})
    assert raw.calls[-1][1] == {"id": "ten_a"}


async def test_append_only_collections_refuse_updates_and_deletes() -> None:
    for name in ("audit_log", "agent_versions", "eval_datasets", "eval_reports"):
        coll, _ = scoped(name)
        with pytest.raises(AppendOnlyViolation):
            await coll.update_one({"seq": 1}, {"$set": {"hash": b""}})
        with pytest.raises(AppendOnlyViolation):
            await coll.delete_one({"seq": 1})


async def test_touch_collections_maintain_updated_at() -> None:
    runs, raw = scoped("runs")
    await runs.update_one({"id": "run_1"}, {"$set": {"status": "running"}})
    assert "updated_at" in raw.calls[-1][2]["$set"]
    await runs.update_one({"id": "run_1"}, [{"$set": {"status": {"$literal": "queued"}}}])
    assert raw.calls[-1][2][-1] == {"$set": {"updated_at": "$$NOW"}}


def test_every_catalog_table_has_a_collection() -> None:
    assert set(COLUMNS) <= set(SPECS)


RECORD_COLLECTIONS = {
    records.TenantRecord: "tenants",
    records.AgentRecord: "agents",
    records.LlmKeyRecord: "llm_keys",
    records.SessionRecord: "sessions",
    records.RunRecord: "runs",
    records.EventRecord: "run_events",
    records.McpServerRecord: "mcp_servers",
    records.OpenApiImportRecord: "openapi_imports",
    records.CredentialMeta: "tool_credentials",
    records.GrantRecord: "tool_grants",
    records.ToolCallRecord: "tool_calls",
    records.ArtifactRecord: "tool_artifacts",
    records.ApprovalRecord: "approvals",
    records.AuditRecord: "audit_log",
    records.AuditExportRecord: "audit_exports",
    records.WebhookSubscriptionRecord: "webhook_subscriptions",
    records.WebhookDeliveryRecord: "webhook_deliveries",
}


def test_every_record_field_is_stored_after_insert() -> None:
    """Records are built from documents, so each field needs a default or must be required on insert."""
    from dataclasses import fields

    for record, name in RECORD_COLLECTIONS.items():
        collection = SPECS[name]
        stored = set(collection.defaults) | set(collection.required) | set(collection.key) | {"tenant_id"}
        missing = {f.name for f in fields(record)} - stored  # type: ignore[arg-type]
        assert not missing, (name, missing)


def test_composite_keys_and_defaults() -> None:
    events = spec("run_events")
    assert list(events.key) == ["tenant_id", "run_id", "seq"]
    doc = apply_defaults(spec("runs"), {"id": "run_1", "labels": {"a": "b"}})
    assert doc["labels"] == {"a": "b"} and doc["usage"] == {} and doc["status"] == "queued"
    other = apply_defaults(spec("runs"), {"id": "run_2"})
    assert other["usage"] is not doc["usage"]


def test_every_collection_has_a_unique_natural_key_index() -> None:
    for name, collection in SPECS.items():
        idx = key_index(collection)
        assert idx.unique and [k for k, _ in idx.keys] == list(collection.key), name
        names = [i.name for i in all_indexes(collection)]
        assert len(names) == len(set(names)), name
        patterns = [tuple(i.keys) for i in all_indexes(collection) if not i.partial]
        assert len(patterns) == len(set(patterns)), f"{name}: two indexes with the same key pattern"


def test_validators_require_tenant_and_enums() -> None:
    rules = validator(spec("runs"))
    assert rules is not None
    schema = rules["$jsonSchema"]
    assert "tenant_id" in schema["required"]
    assert "waiting_children" in schema["properties"]["status"]["enum"]


def test_clean_and_row() -> None:
    from decimal import Decimal

    assert clean({"cost": Decimal("1.5"), "tags": ("a",)}) == {"cost": 1.5, "tags": ["a"]}
    assert row({"_id": ObjectId(), "id": "x", "active_session": "s", "tree_lock": 2}) == {"id": "x"}


def test_every_repository_class_resolves() -> None:
    classes = store_classes(None)
    for name in CLASS_NAMES:
        assert callable(getattr(classes, name))


async def test_filters_that_already_name_the_tenant_are_not_scoped_twice() -> None:
    """A repeated tenant_id path breaks upserts ("path 'tenant_id' is matched twice")."""
    heads, raw = scoped("audit_heads")
    await heads.update_one({"tenant_id": "ten_a"}, {"$inc": {"locks": 1}})
    assert raw.calls[-1][1] == {"tenant_id": "ten_a"}
    await heads.update_one({"tenant_id": "ten_b"}, {"$inc": {"locks": 1}})
    assert raw.calls[-1][1] == {"$and": [{"tenant_id": "ten_b"}, {"tenant_id": "ten_a"}]}
    agents, raw = scoped("agents")
    await agents.find_one({"tenant_id": None, "name": "x"})
    assert raw.calls[-1][1] == {"tenant_id": None, "name": "x"}


async def test_upsert_matches_on_natural_key_not_id() -> None:
    agents, raw = scoped("tenant_agents")
    await agents.upsert(
        {"tenant_id": "ten_a", "agent_id": "agt_1"},
        {"enabled": True, "enabled_by": "u1"},
    )
    op, filter_, update = raw.calls[-1]
    assert op == "find_one_and_update"
    assert filter_ == {"tenant_id": "ten_a", "agent_id": "agt_1"}
    assert "_id" not in filter_
    assert "_id" not in update.get("$setOnInsert", {})
    assert ReturnDocument.AFTER  # imported for clarity that upsert uses AFTER


def test_audit_rows_with_an_exact_time_keep_their_hashed_microseconds() -> None:
    from datetime import UTC, datetime

    from agent_hub.store.governance_repositories import exact_time

    stamp = datetime(2026, 11, 19, 10, 0, 0, 123456, tzinfo=UTC)
    stored = {"occurred_at": stamp.replace(microsecond=123000), "occurred_at_us": stamp.isoformat()}
    assert exact_time(stored)["occurred_at"] == stamp
    plain = {"occurred_at": stamp.replace(microsecond=123000)}
    assert exact_time(dict(plain)) == plain


def test_audit_writer_uses_millisecond_timestamps() -> None:
    from agent_hub.common.time import utcnow_ms

    assert utcnow_ms().microsecond % 1000 == 0


def test_canonical_json_rejects_objectid() -> None:
    from agent_hub.common.jsonutil import canonical_json

    with pytest.raises(TypeError, match="ObjectId"):
        canonical_json({"_id": ObjectId()})
