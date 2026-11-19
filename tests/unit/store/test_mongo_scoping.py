"""MongoDB backend without a server: tenant scoping (the RLS replacement), schema parity, backend wiring."""

from __future__ import annotations

from typing import Any

import pytest

from agent_hub.store import tables as t
from agent_hub.store.backend import CLASS_NAMES, _mongo, _postgres
from agent_hub.store.extensions import COLUMNS
from agent_hub.store.mongo.db import AppendOnlyViolation, ScopedCollection, TenantViolation, clean, row
from agent_hub.store.mongo.schema import KEY_SEPARATOR, SPECS, apply_defaults, make_id, spec, validator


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
    assert doc["tenant_id"] == "ten_a" and doc["_id"] == "ses_1" and doc["status"] == "active"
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


def test_every_postgres_table_has_a_collection() -> None:
    assert set(t.metadata.tables.keys()) - {f"hub.{name}" for name in SPECS} == set()
    assert set(COLUMNS) <= set(SPECS)


def test_defaults_cover_every_nullable_or_defaulted_core_column() -> None:
    """Records are built from documents, so every Postgres column must exist after insert."""
    for table in t.metadata.tables.values():
        collection = SPECS[table.name]
        names = {c.name for c in table.columns}
        missing = {
            c.name
            for c in table.columns
            if c.name not in collection.defaults
            and c.name not in collection.key
            and c.name not in collection.required
            and c.name not in ("tenant_id",)
        }
        # Columns callers always supply (NOT NULL without a DB default) are listed as required instead.
        assert missing <= names
        assert not {n for n in missing if table.columns[n].nullable}, (table.name, missing)


def test_composite_keys_and_defaults() -> None:
    events = spec("run_events")
    assert make_id(events, {"tenant_id": "t", "run_id": "r", "seq": 3}) == KEY_SEPARATOR.join(["t", "r", "3"])
    doc = apply_defaults(spec("runs"), {"id": "run_1", "labels": {"a": "b"}})
    assert doc["labels"] == {"a": "b"} and doc["usage"] == {} and doc["status"] == "queued"
    other = apply_defaults(spec("runs"), {"id": "run_2"})
    assert other["usage"] is not doc["usage"]


def test_validators_require_tenant_and_enums() -> None:
    rules = validator(spec("runs"))
    assert rules is not None
    schema = rules["$jsonSchema"]
    assert "tenant_id" in schema["required"]
    assert "waiting_children" in schema["properties"]["status"]["enum"]


def test_clean_and_row() -> None:
    from decimal import Decimal

    assert clean({"cost": Decimal("1.5"), "tags": ("a",)}) == {"cost": 1.5, "tags": ["a"]}
    assert row({"_id": "x", "id": "x", "active_session": "s", "tree_lock": 2}) == {"id": "x"}


def test_both_backends_expose_the_same_repositories() -> None:
    pg, mongo = _postgres(), _mongo()
    for name in CLASS_NAMES:
        pg_cls, mongo_cls = getattr(pg, name), getattr(mongo, name)
        pg_methods = {m for m in dir(pg_cls) if not m.startswith("_")}
        mongo_methods = {m for m in dir(mongo_cls) if not m.startswith("_")}
        assert pg_methods <= mongo_methods, (name, pg_methods - mongo_methods)


async def test_filters_that_already_name_the_tenant_are_not_scoped_twice() -> None:
    """A repeated tenant_id path breaks upserts ("path 'tenant_id' is matched twice")."""
    heads, raw = scoped("audit_heads")
    await heads.update_one({"_id": "ten_a", "tenant_id": "ten_a"}, {"$inc": {"locks": 1}})
    assert raw.calls[-1][1] == {"_id": "ten_a", "tenant_id": "ten_a"}
    await heads.update_one({"_id": "ten_b", "tenant_id": "ten_b"}, {"$inc": {"locks": 1}})
    assert raw.calls[-1][1] == {"$and": [{"_id": "ten_b", "tenant_id": "ten_b"}, {"tenant_id": "ten_a"}]}
    agents, raw = scoped("agents")
    await agents.find_one({"tenant_id": None, "name": "x"})
    assert raw.calls[-1][1] == {"tenant_id": None, "name": "x"}


def test_copied_audit_rows_keep_their_hashed_microseconds() -> None:
    from datetime import UTC, datetime

    from agent_hub.operations.mongo_etl import to_document
    from agent_hub.store.mongo.governance_repositories import exact_time

    stamp = datetime(2026, 11, 19, 10, 0, 0, 123456, tzinfo=UTC)
    doc = to_document("audit_log", {"id": "aud_1", "tenant_id": "ten_a", "seq": 1, "occurred_at": stamp})
    assert doc["_id"] and doc["occurred_at_us"] == "2026-11-19T10:00:00.123456+00:00"
    stored = {k: v for k, v in doc.items() if k != "_id"} | {"occurred_at": stamp.replace(microsecond=123000)}
    assert exact_time(stored)["occurred_at"] == stamp


def test_audit_writer_uses_millisecond_timestamps() -> None:
    from agent_hub.common.time import utcnow_ms

    assert utcnow_ms().microsecond % 1000 == 0
