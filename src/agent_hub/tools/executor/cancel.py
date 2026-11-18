"""Cancellation of running interruptible calls (LLD 12 section 4.7)."""

from __future__ import annotations

import asyncio
import json
from typing import cast

from agent_hub.observability.logging import get_logger
from agent_hub.tools.context import CancelReason
from agent_hub.tools.queue import CANCEL_CHANNEL, ToolQueue

log = get_logger(__name__)


class CallCancelHandle:
    def __init__(self) -> None:
        self._event = asyncio.Event()
        self._shutdown = asyncio.Event()
        self.reason: CancelReason | None = None

    def set(self, reason: CancelReason) -> None:
        if self.reason is None or reason == "shutdown":
            self.reason = reason
        if reason == "shutdown":
            self._shutdown.set()
        self._event.set()

    def is_set(self) -> bool:
        return self._event.is_set()

    async def wait(self) -> CancelReason:
        await self._event.wait()
        assert self.reason is not None
        return self.reason

    async def wait_shutdown(self) -> CancelReason:
        await self._shutdown.wait()
        return "shutdown"


class CancelRegistry:
    """Map of in-flight tool call ids to handles, fed by ``hub:toolcancel`` and flag checks."""

    def __init__(self, queue: ToolQueue) -> None:
        self._queue = queue
        self._handles: dict[str, CallCancelHandle] = {}

    def register(self, tool_call_id: str) -> CallCancelHandle:
        handle = self._handles.setdefault(tool_call_id, CallCancelHandle())
        return handle

    def unregister(self, tool_call_id: str) -> None:
        self._handles.pop(tool_call_id, None)

    def shutdown_all(self) -> None:
        for handle in self._handles.values():
            handle.set("shutdown")

    @property
    def in_flight(self) -> int:
        return len(self._handles)

    def signal(self, tool_call_id: str, reason: str) -> bool:
        handle = self._handles.get(tool_call_id)
        if handle is None:
            return False
        handle.set(
            cast(CancelReason, reason if reason in ("user", "run", "deadline", "shutdown") else "user")
        )
        return True

    async def check_flag(self, tool_call_id: str) -> CancelReason | None:
        """The persisted flag, so a missed pub/sub message only delays cancellation."""
        reason = await self._queue.cancel_reason(tool_call_id)
        if reason is not None:
            self.signal(tool_call_id, reason)
        return cast(CancelReason | None, reason)

    async def listen(self, stop: asyncio.Event) -> None:
        pubsub = self._queue.redis.pubsub()
        await pubsub.subscribe(CANCEL_CHANNEL)
        try:
            while not stop.is_set():
                message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if message is None:
                    continue
                try:
                    body = json.loads(message["data"])
                    self.signal(str(body["tool_call_id"]), str(body.get("reason", "user")))
                except (ValueError, KeyError, TypeError):
                    log.warning("bad_cancel_message")
        finally:
            await pubsub.unsubscribe(CANCEL_CHANNEL)
            await pubsub.aclose()
