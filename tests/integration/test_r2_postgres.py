"""Opt-in checks against an EMPTY disposable PostgreSQL database with pgvector.

Set HUB_TEST_POSTGRES_URL to a database-owner connection. Existing hub schemas are
refused; this suite only cleans up schemas it created itself. No Docker daemon is used.
"""

from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from agent_hub.common.ids import new_id
from agent_hub.common.run_types import RunMode, empty_usage
from agent_hub.runs.manager import RunManager
from agent_hub.runs.models import Claimed
from agent_hub.runs.queue import RunQueue
from agent_hub.store.db import Database, with_driver
from agent_hub.store.knowledge import KnowledgeStore
from agent_hub.store.repositories import RunStore
from agent_hub.store.run_tree import RunTreeStore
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

REPO_ROOT = Path(__file__).resolve().parents[2]

pytestmark = pytest.mark.skipif(
    not os.getenv("HUB_TEST_POSTGRES_URL"),
    reason="requires an empty disposable HUB_TEST_POSTGRES_URL database",
)


class RlsDatabase(Database):
    @asynccontextmanager
    async def tenant_session(self, tenant_id: str) -> Any:
        async with super().tenant_session(tenant_id) as conn:
            await conn.execute(text("SET LOCAL ROLE hub_app"))
            yield conn

    @asynccontextmanager
    async def app_session(self) -> Any:
        async with super().app_session() as conn:
            await conn.execute(text("SET LOCAL ROLE hub_app"))
            yield conn


@pytest.fixture
async def db() -> Any:
    url = os.environ["HUB_TEST_POSTGRES_URL"]
    db = RlsDatabase(url, platform_url=url, pool_size=4)
    async with db.platform_session() as conn:
        exists = (
            await conn.execute(text("SELECT coalesce(to_regnamespace('hub'),to_regnamespace('lg'))"))
        ).scalar_one()
        if exists is not None:
            await db.close()
            pytest.fail("Refusing to modify an existing hub schema; use an empty disposable database.")
    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    await asyncio.to_thread(command.upgrade, config, "head")
    try:
        yield db
    finally:
        async with db.platform_session() as conn:
            await conn.execute(text("DROP SCHEMA hub CASCADE"))
            await conn.execute(text("DROP SCHEMA lg CASCADE"))
        await db.close()


async def test_migrations_rls_vectors_and_deletion(db: RlsDatabase) -> None:
    async with db.platform_session() as conn:
        assert (
            await conn.execute(text("SELECT version_num FROM hub.alembic_version"))
        ).scalar_one() == "0005_r4"
        policies = (
            await conn.execute(
                text("""SELECT c.relname,c.relrowsecurity,c.relforcerowsecurity
           FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
           WHERE n.nspname='hub' AND c.relname IN ('runs','kb_collections','kb_documents','kb_chunks')""")
            )
        ).all()
        assert len(policies) == 4 and all(r.relrowsecurity and r.relforcerowsecurity for r in policies)
        for tenant in (TENANT, OTHER_TENANT):
            await conn.execute(
                text("INSERT INTO hub.tenants(id,external_ref,name,status) VALUES(:id,:id,:id,'active')"),
                {"id": tenant},
            )
    store = KnowledgeStore(db)
    ids = []
    for tenant in (TENANT, OTHER_TENANT):
        collection = await store.create_collection(tenant, "private", 2, AGENT, "embed")
        doc = await store.create_document(tenant, collection["id"], "private.txt", "remote-id", "text/plain")
        assert await store.replace_chunks(
            tenant, doc["id"], 1, [{"content": tenant, "embedding": [1.0, 0.0]}]
        )
        ids.append((collection, doc))
    collection, doc = ids[0]
    matches = await store.search(TENANT, collection["id"], [1.0, 0.0], 5)
    assert len(matches) == 1 and matches[0]["content"] == TENANT
    assert await store.search(OTHER_TENANT, collection["id"], [1.0, 0.0], 5) == []
    async with db.app_session() as conn:
        assert (await conn.execute(text("SELECT count(*) FROM hub.kb_chunks"))).scalar_one() == 0
    await store.delete(TENANT, doc["id"])
    assert not await store.replace_chunks(
        TENANT, doc["id"], 1, [{"content": "stale", "embedding": [1.0, 0.0]}]
    )
    assert await store.search(TENANT, collection["id"], [1.0, 0.0], 5) == []


async def test_real_parent_wait_and_duplicate_fanin(db: RlsDatabase, redis: Any) -> None:
    # Runs have tenant RLS without depending on provider credentials.
    async with db.platform_session() as conn:
        await conn.execute(
            text("INSERT INTO hub.tenants(id,external_ref,name,status) VALUES(:id,:id,:id,'active')"),
            {"id": TENANT},
        )
    queue = RunQueue(redis)
    await queue.ensure_group()
    runs = RunStore(db)
    tree = RunTreeStore(db)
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
    assert child and child.session_id is None and child.depth == 1
    await manager.wait_children(claimed.run, "w1", [child.id], dict(empty_usage()))
    [child_msg] = await queue.read("w2", 1, 0)
    child_claimed = await manager.claim(child_msg, "w2")
    assert isinstance(child_claimed, Claimed)
    await manager.complete(child_claimed.run, "w2", {"message": "ok"}, dict(empty_usage()))
    assert (await runs.get(TENANT, root.id)).status == "queued"
    assert not await manager.resume_children(TENANT, root.id)
    assert await runs.get(OTHER_TENANT, child.id) is None


async def test_postgres_checkpoint_survives_reconnect(db: RlsDatabase) -> None:
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from langgraph.graph import END, START, StateGraph
    from psycopg import AsyncConnection
    from psycopg.rows import dict_row
    from typing_extensions import TypedDict

    class State(TypedDict):
        value: int

    builder = StateGraph(State)
    builder.add_node("increment", lambda state: {"value": state["value"] + 1})
    builder.add_edge(START, "increment")
    builder.add_edge("increment", END)
    config = {"configurable": {"thread_id": TENANT + ":" + new_id("run")}}

    async def connect() -> Any:
        return await AsyncConnection.connect(
            with_driver(os.environ["HUB_TEST_POSTGRES_URL"], None),
            autocommit=True,
            prepare_threshold=0,
            row_factory=dict_row,
            options="-c search_path=lg",
        )

    async with await connect() as conn:
        saver = AsyncPostgresSaver(conn)
        await saver.setup()
        await builder.compile(checkpointer=saver).ainvoke({"value": 1}, config, durability="sync")
    async with await connect() as conn:
        graph = builder.compile(checkpointer=AsyncPostgresSaver(conn))
        assert (await graph.aget_state(config)).values["value"] == 2
