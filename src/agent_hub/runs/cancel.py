"""Cooperative cancellation token backed by ``hub:run:{id}:cancel`` (LLD 03 section 5.6)."""

from __future__ import annotations

import time

from agent_hub.common.errors import RunCancelled
from agent_hub.runs.queue import RunQueue


class RedisCancelToken:
    def __init__(self, queue: RunQueue, run_id: str, *, min_interval_s: float = 0.5) -> None:
        self._queue = queue
        self._run_id = run_id
        self._min_interval = min_interval_s
        self._last_check = 0.0
        self._reason: str | None = None
        self._cancelled = False

    async def raise_if_cancelled(self) -> None:
        """Checks the flag; called before every graph node."""
        self._last_check = time.monotonic()
        if not self._cancelled:
            reason = await self._queue.cancel_reason(self._run_id)
            if reason is not None:
                self._cancelled, self._reason = True, reason
        if self._cancelled:
            raise RunCancelled(self._reason)

    async def check_throttled(self) -> None:
        """Checks at most every 0.5 s; called while streaming model tokens."""
        if self._cancelled or time.monotonic() - self._last_check >= self._min_interval:
            await self.raise_if_cancelled()
