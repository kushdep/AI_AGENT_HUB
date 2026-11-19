"""Operations that run inside a caller's transaction (``conn`` is a ``MongoTx``).

Some writes must commit with another change: an audit row with the action it records, webhook outbox
rows with a run's terminal state, an approval with the run it wakes. Services outside the store call
these helpers with the ``conn`` they got from ``tenant_session`` / ``run_tx``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from agent_hub.store.records import WebhookSubscriptionRecord


async def lock_audit_head(conn: Any, tenant_id: str) -> tuple[int, bytes]:
    from agent_hub.store.governance_repositories import AuditStore

    return await AuditStore.lock_head(conn, tenant_id)


async def append_audit(conn: Any, values: dict[str, Any]) -> None:
    from agent_hub.store.governance_repositories import AuditStore

    await AuditStore.append(conn, values)


async def webhooks_for_event(conn: Any, event: str) -> list[WebhookSubscriptionRecord]:
    from agent_hub.store.governance_repositories import WebhookStore

    return await WebhookStore.enabled_for_event(conn, event)


async def insert_webhook_deliveries(conn: Any, values: Sequence[dict[str, Any]]) -> None:
    from agent_hub.store.governance_repositories import WebhookStore

    await WebhookStore.insert_deliveries(conn, values)


async def mark_run_resumable(conn: Any, tenant_id: str, run_id: str) -> bool:
    """``waiting_approval -> queued`` in the approval's transaction."""
    from agent_hub.store.repositories import RunStore

    return await RunStore.mark_resumable(conn, tenant_id, run_id)


async def sync_platform_agent(
    conn: Any,
    spec: dict[str, Any],
    spec_hash: str,
    created_by: str,
    resolved_tools: list[dict[str, Any]] | None = None,
) -> tuple[str, int, bool]:
    from agent_hub.store.repositories import sync_platform_agent as sync

    return await sync(conn, spec, spec_hash, created_by, resolved_tools)
