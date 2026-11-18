"""Maintenance tasks run by the single leader worker (LLD 03 section 5.4)."""

from __future__ import annotations

from typing import Protocol

from agent_hub.common.run_types import TERMINAL_STATUSES, RunStatus
from agent_hub.common.time import now_ms
from agent_hub.observability.logging import get_logger
from agent_hub.runs.models import RunMessage
from agent_hub.runs.queue import RunQueue
from agent_hub.store.records import RunRecord
from agent_hub.store.repositories import StaleRun

log = get_logger(__name__)

STALE_QUEUED_AFTER_S = 60
INFLIGHT_GRACE_S = 600


class MaintenanceRunRepo(Protocol):
    async def get(self, tenant_id: str, run_id: str) -> RunRecord | None: ...
    async def find_stale_queued(self, older_than_s: int, max_rows: int = 500) -> list[StaleRun]: ...
    async def touch_enqueued(self, tenant_id: str, run_id: str) -> None: ...
    async def ensure_partitions(self, months_ahead: int = 3) -> None: ...


class MaxDurationProvider(Protocol):
    async def max_run_duration_s(self, tenant_id: str) -> int: ...


class RunMaintenance:
    def __init__(self, runs: MaintenanceRunRepo, queue: RunQueue) -> None:
        self._runs = runs
        self._queue = queue

    async def move_delayed(self) -> int:
        return await self._queue.move_due()

    async def requeue_orphans(self) -> int:
        """Repairs a crash between commit and XADD by re-adding stale ``queued`` runs."""
        count = 0
        for stale in await self._runs.find_stale_queued(STALE_QUEUED_AFTER_S):
            run = await self._runs.get(stale.tenant_id, stale.run_id)
            if run is None or run.status != RunStatus.QUEUED.value:
                continue
            await self._queue.enqueue(
                RunMessage(
                    run_id=run.id,
                    tenant_id=run.tenant_id,
                    kind="start",
                    attempt=run.attempt,
                    enqueued_at=now_ms(),
                    request_id=run.request_id or "",
                )
            )
            await self._runs.touch_enqueued(run.tenant_id, run.id)
            count += 1
        if count:
            log.info("orphan_runs_requeued", count=count)
        return count

    async def clean_inflight(self, durations: MaxDurationProvider) -> int:
        removed = 0
        for tenant_id in await self._queue.inflight_tenants():
            max_age_ms = (await durations.max_run_duration_s(tenant_id) + INFLIGHT_GRACE_S) * 1000
            for run_id in await self._queue.inflight_members_older_than(tenant_id, now_ms() - max_age_ms):
                run = await self._runs.get(tenant_id, run_id)
                if run is None or RunStatus(run.status) in TERMINAL_STATUSES:
                    await self._queue.remove_inflight(tenant_id, run_id)
                    removed += 1
        return removed

    async def ensure_partitions(self) -> None:
        await self._runs.ensure_partitions(3)
