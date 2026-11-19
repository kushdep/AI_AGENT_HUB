"""Backend-neutral operations that run inside a caller's transaction (``conn``).

Some writes must commit with another change: an audit row with the action it records, webhook outbox
rows with a run's terminal state, an approval with the run it wakes. Callers hold a ``conn`` from
``tenant_session`` (a SQLAlchemy connection for Postgres, a ``MongoTx`` for MongoDB); these helpers pick
the matching repository code from the type of that ``conn``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from agent_hub.store.records import WebhookSubscriptionRecord


def is_mongo(conn: Any) -> bool:
    return type(conn).__name__ == "MongoTx" and type(conn).__module__.startswith("agent_hub.store.mongo")


async def lock_audit_head(conn: Any, tenant_id: str) -> tuple[int, bytes]:
    if is_mongo(conn):
        from agent_hub.store.mongo.governance_repositories import AuditStore as MongoAudit

        return await MongoAudit.lock_head(conn, tenant_id)
    from agent_hub.store.governance_repositories import AuditStore

    return await AuditStore.lock_head(conn, tenant_id)


async def append_audit(conn: Any, values: dict[str, Any]) -> None:
    if is_mongo(conn):
        from agent_hub.store.mongo.governance_repositories import AuditStore as MongoAudit

        await MongoAudit.append(conn, values)
        return
    from agent_hub.store.governance_repositories import AuditStore

    await AuditStore.append(conn, values)


async def webhooks_for_event(conn: Any, event: str) -> list[WebhookSubscriptionRecord]:
    if is_mongo(conn):
        from agent_hub.store.mongo.governance_repositories import WebhookStore as MongoWebhooks

        return await MongoWebhooks.enabled_for_event(conn, event)
    from agent_hub.store.governance_repositories import WebhookStore

    return await WebhookStore.enabled_for_event(conn, event)


async def insert_webhook_deliveries(conn: Any, values: Sequence[dict[str, Any]]) -> None:
    if is_mongo(conn):
        from agent_hub.store.mongo.governance_repositories import WebhookStore as MongoWebhooks

        await MongoWebhooks.insert_deliveries(conn, values)
        return
    from agent_hub.store.governance_repositories import WebhookStore

    await WebhookStore.insert_deliveries(conn, values)


async def mark_run_resumable(conn: Any, tenant_id: str, run_id: str) -> bool:
    """``waiting_approval -> queued`` in the approval's transaction."""
    if is_mongo(conn):
        from agent_hub.store.mongo.repositories import RunStore as MongoRuns

        return await MongoRuns.mark_resumable(conn, tenant_id, run_id)
    from sqlalchemy import update

    from agent_hub.common.time import utcnow
    from agent_hub.store import tables as t

    row = (
        await conn.execute(
            update(t.runs)
            .where(
                t.runs.c.tenant_id == tenant_id, t.runs.c.id == run_id, t.runs.c.status == "waiting_approval"
            )
            .values(status="queued", available_at=utcnow(), enqueued_at=utcnow())
            .returning(t.runs.c.id)
        )
    ).first()
    return row is not None


async def sync_platform_agent(
    conn: Any,
    spec: dict[str, Any],
    spec_hash: str,
    created_by: str,
    resolved_tools: list[dict[str, Any]] | None = None,
) -> tuple[str, int, bool]:
    if is_mongo(conn):
        from agent_hub.store.mongo.repositories import sync_platform_agent as mongo_sync

        return await mongo_sync(conn, spec, spec_hash, created_by, resolved_tools)
    from agent_hub.store.repositories import sync_platform_agent as pg_sync

    return await pg_sync(conn, spec, spec_hash, created_by, resolved_tools)
