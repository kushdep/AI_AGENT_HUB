"""Artifact retention and pending-upload reconciliation (LLD 12 section 4.9)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from agent_hub.common.errors import StorageUnavailable
from agent_hub.observability.logging import get_logger
from agent_hub.store.tool_repositories import ArtifactRepo
from agent_hub.tools.executor.artifacts import DocServiceClient
from agent_hub.tools.queue import SWEEPER_LOCK, ToolQueue

log = get_logger(__name__)
PENDING_MAX_AGE_S = 3600
SWEEP_INTERVAL_S = 600
LOCK_TTL_S = 120


class ArtifactSweeper:
    def __init__(
        self,
        queue: ToolQueue,
        repo: ArtifactRepo,
        client: DocServiceClient,
        *,
        executor_id: str,
        interval_s: float = SWEEP_INTERVAL_S,
        pending_older_than_s: int = PENDING_MAX_AGE_S,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._queue = queue
        self._repo = repo
        self._client = client
        self._executor_id = executor_id
        self._interval_s = interval_s
        self._pending_older_than_s = pending_older_than_s
        self._sleep = sleep

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                if await self._queue.try_lock(SWEEPER_LOCK, self._executor_id, ttl_s=LOCK_TTL_S):
                    await self.sweep_once()
            except Exception:
                log.exception("artifact_sweeper_failed")
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._interval_s)
            except TimeoutError:
                continue

    async def sweep_once(self) -> dict[str, int]:
        due = await self._repo.find_due(self._pending_older_than_s)
        deleted = failed = 0
        for item in due:
            record = await self._repo.get(item.tenant_id, item.artifact_id)
            if record is None:
                continue
            if record.status == "pending":
                await self._repo.set_status(item.tenant_id, item.artifact_id, "failed")
                failed += 1
                continue
            if record.status == "stored" and record.doc_id:
                try:
                    await self._client.delete(record.doc_id)
                except StorageUnavailable:
                    log.warning(
                        "artifact_delete_failed",
                        artifact_id=item.artifact_id,
                        tenant_id=item.tenant_id,
                    )
                    continue
                await self._repo.set_status(item.tenant_id, item.artifact_id, "deleted")
                deleted += 1
        if deleted or failed:
            log.info("artifact_sweeper_done", deleted=deleted, failed_pending=failed)
        return {"deleted": deleted, "failed_pending": failed}
