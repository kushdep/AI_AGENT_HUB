"""Transactional approval-to-run wake-up bridge."""

from __future__ import annotations

from typing import Any

from sqlalchemy import update

from agent_hub.common.time import now_ms, utcnow
from agent_hub.runs.models import RunMessage
from agent_hub.runs.queue import RunQueue
from agent_hub.store import tables as t


class ApprovalRunResumer:
    def __init__(self, queue: RunQueue) -> None:
        self._queue = queue

    async def mark_resumable(self, conn: Any, tenant_id: str, run_id: str) -> bool:
        row = (
            await conn.execute(
                update(t.runs)
                .where(
                    t.runs.c.tenant_id == tenant_id,
                    t.runs.c.id == run_id,
                    t.runs.c.status == "waiting_approval",
                )
                .values(status="queued", available_at=utcnow(), enqueued_at=utcnow())
                .returning(t.runs.c.id)
            )
        ).first()
        return row is not None

    async def enqueue_resume(self, tenant_id: str, run_id: str) -> None:
        await self._queue.enqueue(
            RunMessage(
                run_id=run_id,
                tenant_id=tenant_id,
                kind="resume",
                reason="approval",
                attempt=1,
                enqueued_at=now_ms(),
            )
        )
