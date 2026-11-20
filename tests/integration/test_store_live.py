"""Opt-in checks of the MongoDB backend against a real replica set (transactions need one).

Set HUB_TEST_MONGO_URL to a disposable MongoDB 8 replica set, e.g. ``mongodb/mongodb-atlas-local``
(which also provides ``$vectorSearch``). Each test uses a fresh, randomly named database and drops it.
"""

from __future__ import annotations

import asyncio
import os
import secrets
from typing import Any

import pytest

from agent_hub.audit.models import AuditActor, AuditEvent
from agent_hub.audit.verify import verify_tenant
from agent_hub.audit.writer import AuditWriter
from agent_hub.common.errors import Conflict
from agent_hub.common.ids import new_id
from agent_hub.common.run_types import RunMode, empty_usage
from agent_hub.common.time import utcnow
from agent_hub.runs.manager import RunManager
from agent_hub.runs.models import Claimed
from agent_hub.runs.queue import RunQueue
from agent_hub.store import txops
from agent_hub.store.backend import store_classes
from agent_hub.store.db import AppendOnlyViolation, MongoDatabase, TenantViolation
from agent_hub.store.migrate import migrate
from agent_hub.store.repositories import ActiveRunExists, IdempotencyKeyTaken
from fakes import (
    AGENT,
    OTHER_TENANT,
    TENANT,
    FakeAgentStore,
    FakeSessionStore,
    FakeSettings,
    RecordingPublisher,
    enabled_agent,
    principal,
)

pytestmark = pytest.mark.skipif(not os.getenv("HUB_TEST_MONGO_URL"), reason="requires HUB_TEST_MONGO_URL")


@pytest.fixture
async def db() -> Any:
    url = os.environ["HUB_TEST_MONGO_URL"]
    name = "hub_test_" + secrets.token_hex(4)
    database = MongoDatabase(url, database=name, platform_url=url, pool_size=8)
    await migrate(database)
    try:
        yield database
    finally:
        await database.client.drop_database(name)
        await database.close()


def run_values(tenant: str = TENANT, **overrides: Any) -> dict[str, Any]:
    return {
        "id": new_id("run"),
        "tenant_id": tenant,
        "agent_id": AGENT,
        "agent_version": 1,
        "user_id": "u1",
        "principal": {"user_id": "u1"},
        "mode": "async",
        "input": {"message": "$not-a-field-path"},
        **overrides,
    }


async def test_schema_is_idempotent(db: MongoDatabase) -> None:
    again = await migrate(db)
    assert not [c for c in again if c.startswith(("collection", "index"))]


async def test_tenant_isolation_on_every_path(db: MongoDatabase) -> None:
    S = store_classes(db)
    sessions, runs = S.SessionStore(db), S.RunStore(db)
    mine = await sessions.create(tenant_id=TENANT, agent_id=AGENT, user_id="u1", title=None, metadata={})
    run = await runs.insert(run_values(session_id=mine.id))
    assert run.input == {"message": "$not-a-field-path"}
    assert await sessions.get(OTHER_TENANT, mine.id) is None
    assert await runs.get(OTHER_TENANT, run.id) is None
    assert await runs.list(OTHER_TENANT) == []
    assert await runs.update_fields(OTHER_TENANT, run.id, {"status": "cancelled"}) is None
    assert (
        await runs.transition(OTHER_TENANT, run.id, to="running", allowed_from=["queued"], values={}) is None
    )
    assert (await runs.get(TENANT, run.id)).status == "queued"  # type: ignore[union-attr]
    with pytest.raises(TenantViolation):
        async with db.tenant_session(TENANT) as tx:
            await tx.coll("runs").insert_one(run_values(tenant=OTHER_TENANT))


async def test_run_constraints_transitions_and_usage(db: MongoDatabase) -> None:
    S = store_classes(db)
    sessions, runs = S.SessionStore(db), S.RunStore(db)
    session = await sessions.create(tenant_id=TENANT, agent_id=AGENT, user_id="u1", title=None, metadata={})
    first = await runs.insert(run_values(session_id=session.id, idempotency_key="k1"))
    with pytest.raises(ActiveRunExists) as active:
        await runs.insert(run_values(session_id=session.id))
    assert active.value.active_run_id == first.id
    with pytest.raises(IdempotencyKeyTaken):
        await runs.insert(run_values(idempotency_key="k1"))
    claimed = await runs.claim(TENANT, first.id, "w1")
    assert claimed and claimed.status == "running" and claimed.started_at is not None
    assert await runs.claim(TENANT, first.id, "w2") is None
    await runs.add_usage(
        TENANT, first.id, {"input_tokens": 5, "output_tokens": 2, "llm_calls": 1, "cost_usd": 0.01}
    )
    used = await runs.add_usage(TENANT, first.id, {"input_tokens": 1})
    assert used and used.usage["input_tokens"] == 6 and used.usage["llm_calls"] == 1
    await runs.bump_event_seq(TENANT, first.id, 7)
    await runs.bump_event_seq(TENANT, first.id, 3)
    assert (await runs.get(TENANT, first.id)).last_event_seq == 7  # type: ignore[union-attr]
    done = await runs.transition(
        TENANT, first.id, to="succeeded", allowed_from=["running"], values={"finished_at": utcnow()}
    )
    assert done and done.status == "succeeded"
    second = await runs.insert(run_values(session_id=session.id))  # the session is free again
    assert second.status == "queued"


async def test_run_tree_with_real_manager(db: MongoDatabase, redis: Any) -> None:
    S = store_classes(db)
    queue = RunQueue(redis)
    await queue.ensure_group()
    runs, tree = S.RunStore(db), S.RunTreeStore(db)
    manager = RunManager(
        runs,
        FakeSessionStore(),
        FakeAgentStore(enabled_agent()),
        FakeSettings(max_concurrent_runs=1),
        queue,
        RecordingPublisher(),
        tree=tree,
    )
    root = (
        await manager.create_run(
            principal(),
            agent_id=AGENT,
            session_id=None,
            input={"message": "test"},
            mode=RunMode.ASYNC,
            metadata={},
            idempotency_key=None,
            request_hash=None,
        )
    ).run
    [msg] = await queue.read("w1", 1, 0)
    claimed = await manager.claim(msg, "w1")
    assert isinstance(claimed, Claimed)
    task = [{"id": "one", "agent_id": AGENT, "input": {"message": "child"}}]
    first, second = await asyncio.gather(
        manager.spawn_children(TENANT, root.id, "batch", task),
        manager.spawn_children(TENANT, root.id, "batch", task),
    )
    assert first[0]["id"] == second[0]["id"]
    child = await runs.get(TENANT, first[0]["id"])
    assert child and child.session_id is None and child.depth == 1 and child.root_run_id == root.id
    await manager.wait_children(claimed.run, "w1", [child.id], dict(empty_usage()))
    [child_msg] = await queue.read("w2", 1, 0)
    child_claimed = await manager.claim(child_msg, "w2")
    assert isinstance(child_claimed, Claimed)
    await manager.complete(child_claimed.run, "w2", {"message": "ok"}, dict(empty_usage()))
    assert (await runs.get(TENANT, root.id)).status == "queued"  # type: ignore[union-attr]
    assert not await manager.resume_children(TENANT, root.id)
    assert {r.id for r in await tree.subtree(TENANT, root.id)} == {root.id, child.id}
    assert await runs.get(OTHER_TENANT, child.id) is None


async def test_audit_chain_under_concurrency(db: MongoDatabase) -> None:
    writer = AuditWriter(db.tenant_session)
    events = [
        AuditEvent(
            action="test.event",
            actor=AuditActor(type="user", id=f"u{i}"),
            target_type="t",
            target_id=str(i),
            outcome="success",
        )
        for i in range(40)
    ]
    await asyncio.gather(*(writer.emit(TENANT, e) for e in events))
    check = await verify_tenant(store_classes(db).AuditStore(db), TENANT)
    assert check.ok and check.checked == 40 and check.last_seq == 40
    async with db.tenant_session(TENANT) as tx:
        with pytest.raises(AppendOnlyViolation):
            await tx.coll("audit_log").update_one({"seq": 1}, {"$set": {"action": "forged"}})


async def test_approval_resolution_wakes_run_in_one_transaction(db: MongoDatabase) -> None:
    S = store_classes(db)
    runs, approvals = S.RunStore(db), S.ApprovalStore(db)
    run = await runs.insert(run_values(status="waiting_approval"))
    call = {
        "id": new_id("tcl"),
        "tenant_id": TENANT,
        "run_id": run.id,
        "caller_kind": "agent",
        "user_id": "u1",
        "tool_name": "crm.update",
        "tool_version": 1,
        "args": {},
        "args_hash": "h",
        "exec_context_hash": "e",
        "effect_class": "write",
        "idempotency_key": "call-1",
        "status": "pending_approval",
    }
    approval_values = {
        "kind": "agent_tool_call",
        "run_id": run.id,
        "tool_name": "crm.update",
        "tool_version": 1,
        "args": {},
        "args_hash": "h",
        "reason_code": "POLICY",
        "requested_by": {"user_id": "u1"},
        "expires_at": utcnow(),
    }
    created, _, new = await approvals.create(TENANT, call_values=call, approval_values=approval_values)
    again, _, new_again = await approvals.create(TENANT, call_values=call, approval_values=approval_values)
    assert new and not new_again and again.id == created.id

    async def hook(conn: Any, record: Any) -> None:
        assert await txops.mark_run_resumable(conn, TENANT, run.id)

    resolved = await approvals.resolve(
        TENANT, created.id, status="approved", values={"decision": "approve"}, hook=hook
    )
    assert resolved and resolved.status == "approved"
    assert (await runs.get(TENANT, run.id)).status == "queued"  # type: ignore[union-attr]
    assert await approvals.resolve(TENANT, created.id, status="rejected", values={}) is None
    assert [d.approval_id for d in await approvals.find_due()] == []


async def test_extension_references_and_dedupe(db: MongoDatabase) -> None:
    store = store_classes(db).ExtensionStore(db)
    with pytest.raises(Conflict):
        await store.insert(
            "triggers",
            TENANT,
            {
                "id": "trg1",
                "name": "x",
                "event_type": "e",
                "agent_id": AGENT,
                "principal_id": "missing",
                "input_mapping": {},
            },
        )
    await store.insert(
        "service_principals",
        TENANT,
        {"id": "sp1", "name": "svc", "roles": [], "scopes": [], "created_by": "u"},
    )
    trigger = await store.insert(
        "triggers",
        TENANT,
        {
            "id": "trg1",
            "name": "x",
            "event_type": "e",
            "agent_id": AGENT,
            "principal_id": "sp1",
            "input_mapping": {},
        },
    )
    assert trigger and trigger["enabled"] is True
    assert (
        await store.insert(
            "service_principals",
            TENANT,
            {"id": "sp1", "name": "svc", "roles": [], "scopes": [], "created_by": "u"},
            dedupe=True,
        )
        is None
    )
    assert await store.list("triggers", OTHER_TENANT) == []


async def test_knowledge_vector_search(db: MongoDatabase) -> None:
    from agent_hub.common.errors import DependencyUnavailable

    store = store_classes(db).KnowledgeStore(db)
    try:
        collections = [
            await store.create_collection(t, "private", 2, AGENT, "embed") for t in (TENANT, OTHER_TENANT)
        ]
    except DependencyUnavailable:
        pytest.skip("this MongoDB deployment has no vector search")
    docs = []
    for tenant, collection in zip((TENANT, OTHER_TENANT), collections, strict=True):
        doc = await store.create_document(tenant, collection["id"], "private.txt", "remote", "text/plain")
        assert await store.replace_chunks(
            tenant, doc["id"], 1, [{"content": tenant, "embedding": [1.0, 0.0]}]
        )
        docs.append(doc)
    matches: list[dict[str, Any]] = []
    for _ in range(60):  # search indexes build asynchronously
        matches = await store.search(TENANT, collections[0]["id"], [1.0, 0.0], 5)
        if matches:
            break
        await asyncio.sleep(1)
    assert len(matches) == 1 and matches[0]["content"] == TENANT and matches[0]["score"] > 0.99
    assert await store.search(OTHER_TENANT, collections[0]["id"], [1.0, 0.0], 5) == []
    await store.reindex(TENANT, docs[0]["id"])
    assert await store.search(TENANT, collections[0]["id"], [1.0, 0.0], 5) == []
    await store.delete(TENANT, docs[0]["id"])
    assert not await store.replace_chunks(
        TENANT, docs[0]["id"], 2, [{"content": "stale", "embedding": [1.0, 0.0]}]
    )


async def test_mongo_checkpoint_survives_reconnect(db: MongoDatabase) -> None:
    from langgraph.checkpoint.mongodb import MongoDBSaver
    from langgraph.graph import END, START, StateGraph
    from pymongo import MongoClient
    from typing_extensions import TypedDict

    class State(TypedDict):
        value: int

    builder = StateGraph(State)
    builder.add_node("increment", lambda state: {"value": state["value"] + 1})
    builder.add_edge(START, "increment")
    builder.add_edge("increment", END)
    config = {"configurable": {"thread_id": TENANT + ":" + new_id("run")}}
    lg_name = db.name + "_lg"
    client: Any = MongoClient(os.environ["HUB_TEST_MONGO_URL"])
    try:
        await builder.compile(checkpointer=MongoDBSaver(client, db_name=lg_name)).ainvoke(
            {"value": 1}, config, durability="sync"
        )
        client.close()
        client = MongoClient(os.environ["HUB_TEST_MONGO_URL"])
        graph = builder.compile(checkpointer=MongoDBSaver(client, db_name=lg_name))
        assert (await graph.aget_state(config)).values["value"] == 2
    finally:
        client.drop_database(lg_name)
        client.close()


async def test_file_store_chunks_ttl_and_isolation(db: MongoDatabase) -> None:
    from agent_hub.store.files import CHUNK_BYTES, FileStore

    files = FileStore(db)
    data = secrets.token_bytes(CHUNK_BYTES * 2 + 123)  # three chunks
    stored = await files.put(TENANT, "big.bin", "application/octet-stream", data, ttl_s=60)
    assert stored.size == len(data)
    assert await files.read(TENANT, stored.id) == data
    assert await files.get(OTHER_TENANT, stored.id) is None
    assert await files.read(OTHER_TENANT, stored.id) is None
    with pytest.raises(ValueError):
        await files.read(TENANT, stored.id, max_bytes=10)
    ttl = {i["name"]: i for i in await (await db.platform_db["files"].list_indexes()).to_list()}
    assert ttl["files_ttl"]["expireAfterSeconds"] == 0
    assert await files.delete(TENANT, stored.id)
    assert await files.read(TENANT, stored.id) is None
    assert await db.platform_db["file_chunks"].count_documents({"file_id": stored.id}) == 0
