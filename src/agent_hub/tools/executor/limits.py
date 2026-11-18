"""Per-tool and per-tenant concurrency limits (LLD 12 section 4.4)."""

from __future__ import annotations

from agent_hub.tools.queue import ToolQueue, tenant_sem_key, tool_sem_key


class ToolLimits:
    def __init__(self, queue: ToolQueue) -> None:
        self._queue = queue

    async def acquire(
        self,
        tenant_id: str,
        tool: str,
        tool_call_id: str,
        *,
        tool_limit: int | None,
        tenant_limit: int,
        ttl_ms: int,
    ) -> bool:
        if not await self._queue.acquire_sem(tenant_sem_key(tenant_id), tool_call_id, tenant_limit, ttl_ms):
            return False
        if tool_limit is not None and not await self._queue.acquire_sem(
            tool_sem_key(tenant_id, tool), tool_call_id, tool_limit, ttl_ms
        ):
            await self._queue.release_sem(tenant_sem_key(tenant_id), tool_call_id)
            return False
        return True

    async def release(self, tenant_id: str, tool: str, tool_call_id: str) -> None:
        await self._queue.release_sem(tenant_sem_key(tenant_id), tool_call_id)
        await self._queue.release_sem(tool_sem_key(tenant_id, tool), tool_call_id)
