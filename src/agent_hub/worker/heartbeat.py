"""Per-run heartbeat: lease, tenant slot and pending-entry idle time (LLD 03 section 5.2)."""

from __future__ import annotations

import asyncio

from agent_hub.observability.logging import get_logger
from agent_hub.runs.queue import RunQueue

log = get_logger(__name__)


async def heartbeat(
    queue: RunQueue, *, tenant_id: str, run_id: str, msg_id: str, worker_id: str, interval_s: float
) -> None:
    while True:
        await asyncio.sleep(interval_s)
        try:
            if not await queue.refresh_lease(run_id, worker_id):
                log.warning("run_lease_lost", run_id=run_id, tenant_id=tenant_id)
            await queue.refresh_slot(tenant_id, run_id)
            await queue.touch_message(worker_id, msg_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("run_heartbeat_failed", run_id=run_id, exc_info=True)
