"""Tools-layer implementation of ``approvals.models.ToolBridge`` (approvals sits below tools)."""

from __future__ import annotations

from typing import Any, cast

from agent_hub.audit.models import AuditActor
from agent_hub.common.tool_specs import SideEffect, ToolSpec
from agent_hub.store.records import ToolCallRecord
from agent_hub.tools.gateway import CancelReason, ToolGateway
from agent_hub.tools.queue import ToolQueue
from agent_hub.tools.registry import ToolRegistry
from agent_hub.tools.spec import redact, validate_args


class GatewayToolBridge:
    def __init__(self, registry: ToolRegistry, gateway: ToolGateway, queue: ToolQueue) -> None:
        self._registry = registry
        self._gateway = gateway
        self._queue = queue

    async def find(self, tenant_id: str, name: str, version: int) -> ToolSpec | None:
        return await self._registry.find(tenant_id, name, version)

    def validate(self, tool: ToolSpec, args: dict[str, Any]) -> dict[str, Any]:
        return validate_args(tool, args)

    def redact(self, tool: ToolSpec, args: dict[str, Any]) -> dict[str, Any]:
        return redact(args, tool.redact_paths)

    async def stash_pending_args(self, tool_call_id: str, args: dict[str, Any], ttl_s: int) -> None:
        await self._queue.stash_args(tool_call_id, args, ttl_s)

    async def pending_args(self, tool_call_id: str) -> dict[str, Any] | None:
        return await self._queue.load_args(tool_call_id)

    async def enqueue_approved(
        self,
        tenant_id: str,
        tool_call_id: str,
        *,
        grant_token: str,
        tool: ToolSpec,
        args: dict[str, Any],
        effect: SideEffect,
    ) -> ToolCallRecord:
        return await self._gateway.enqueue_approved(
            tenant_id, tool_call_id, grant_token=grant_token, tool=tool, args=args, effect=effect
        )

    async def cancel_pending(self, tenant_id: str, tool_call_id: str, reason: str, actor: AuditActor) -> None:
        record = await self._gateway.get(tenant_id, tool_call_id)
        if record.status == "pending_approval":
            await self._gateway.cancel(
                tenant_id, tool_call_id, cast(CancelReason, reason), interruptible=False, actor=actor
            )
