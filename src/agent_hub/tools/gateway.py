"""ToolGateway: the caller side of tool execution, used by api and worker (LLD 12 section 3.1)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import timedelta
from typing import Any, Literal, Protocol

from pydantic import BaseModel

from agent_hub.audit.models import AuditActor, AuditEmitter, AuditEvent
from agent_hub.common.errors import IdempotencyKeyReused, InvalidStateTransition, McpSyncFailed, NotFound
from agent_hub.common.ids import new_id
from agent_hub.common.time import utcnow
from agent_hub.common.tool_specs import ExecContext, SideEffect, ToolSpec, args_hash
from agent_hub.policy.models import Caller, PolicySubject
from agent_hub.store.records import ToolCallRecord
from agent_hub.tools.errors import ToolError
from agent_hub.tools.queue import ToolMessage, ToolQueue
from agent_hub.tools.spec import redact

CancelReason = Literal["user", "run", "deadline", "shutdown", "rejected", "expired"]
TERMINAL = ("succeeded", "failed", "cancelled")
REPLY_SLACK_MS = 2000
ARGS_TTL_SLACK_S = 3600


class ToolCallResult(BaseModel):
    tool_call_id: str
    status: str
    result: Any = None
    result_ref: str | None = None
    error: ToolError | None = None
    duration_ms: int | None = None
    approval_id: str | None = None

    @classmethod
    def from_record(cls, record: ToolCallRecord) -> ToolCallResult:
        return cls(
            tool_call_id=record.id,
            status=record.status,
            result=record.result,
            result_ref=record.result_ref,
            error=ToolError.model_validate(record.error) if record.error else None,
            duration_ms=record.duration_ms,
            approval_id=record.approval_id,
        )


class CallStore(Protocol):
    async def insert(self, values: dict[str, Any]) -> tuple[ToolCallRecord, bool]: ...
    async def get(self, tenant_id: str, tool_call_id: str) -> ToolCallRecord | None: ...
    async def transition(
        self,
        tenant_id: str,
        tool_call_id: str,
        *,
        to: str,
        allowed_from: Sequence[str],
        values: dict[str, Any] | None = None,
        attempt: int | None = None,
        hook: Any = None,
    ) -> ToolCallRecord | None: ...


def call_values(
    subject: PolicySubject,
    caller: Caller,
    tool: ToolSpec,
    args: dict[str, Any],
    *,
    idempotency_key: str,
    effect: SideEffect,
    exec_context: ExecContext,
    request_id: str | None,
    reason: str | None = None,
    status: str = "queued",
    policy_reason: str | None = None,
    matched_grant_id: str | None = None,
    tool_call_id: str | None = None,
) -> dict[str, Any]:
    """Row values for a new ``tool_calls`` row; ``args`` are stored redacted (LLD 12 section 5)."""
    deadline = utcnow() + timedelta(milliseconds=tool.timeout_ms) if status == "queued" else None
    return {
        "id": tool_call_id or new_id("tcl"),
        "tenant_id": subject.tenant_id,
        "run_id": caller.run_id,
        "session_id": caller.session_id,
        "caller_kind": caller.kind,
        "user_id": subject.user_id,
        "client_app": subject.client_app,
        "agent_id": caller.agent_id,
        "tool_name": tool.name,
        "tool_version": tool.version,
        "args": redact(args, tool.redact_paths),
        "args_hash": args_hash(args),
        "exec_context": exec_context.wire(),
        "exec_context_hash": exec_context.hash(),
        "effect_class": effect.value,
        "idempotency_key": idempotency_key,
        "request_id": request_id,
        "reason": reason,
        "status": status,
        "policy_reason": policy_reason,
        "matched_grant_id": matched_grant_id,
        "attempt": 0,
        "deadline_at": deadline,
    }


def check_replay(record: ToolCallRecord, values: dict[str, Any]) -> None:
    if record.args_hash != values["args_hash"] or record.exec_context_hash != values["exec_context_hash"]:
        raise IdempotencyKeyReused("Idempotency key was used with different arguments.")


async def request_mcp_sync(
    queue: ToolQueue, tenant_id: str, server_id: str, *, timeout_s: float = 60
) -> dict[str, Any]:
    """Ask an executor to run ``tools/list`` for a server and wait for the summary."""
    request_id = new_id("req")
    await queue.enqueue(
        ToolMessage(
            tool_call_id=request_id,
            tenant_id=tenant_id,
            kind="mcp_sync",
            payload=json.dumps({"server_id": server_id}),
        )
    )
    reply = await queue.wait_reply(request_id, timeout_s)
    if reply is None:
        raise McpSyncFailed("No tool executor answered the sync request in time.")
    if reply.get("status") != "succeeded":
        error = reply.get("error") or {}
        raise McpSyncFailed(
            str(error.get("message") or "MCP sync failed."), details={"code": error.get("code")}
        )
    summary: dict[str, Any] = reply.get("summary") or {}
    return summary


class ToolGateway:
    def __init__(self, calls: CallStore, queue: ToolQueue, *, audit: AuditEmitter | None = None) -> None:
        self._calls = calls
        self._queue = queue
        self._audit = audit

    async def get(self, tenant_id: str, tool_call_id: str) -> ToolCallRecord:
        record = await self._calls.get(tenant_id, tool_call_id)
        if record is None:
            raise NotFound("tool_call", tool_call_id)
        return record

    async def create(self, values: dict[str, Any]) -> tuple[ToolCallRecord, bool]:
        record, created = await self._calls.insert(values)
        if not created:
            check_replay(record, values)
        return record, created

    async def submit(self, record: ToolCallRecord, grant_token: str, args: dict[str, Any]) -> None:
        deadline_ms = int(record.deadline_at.timestamp() * 1000) if record.deadline_at else 0
        ttl_s = max(60, int((deadline_ms / 1000) - utcnow().timestamp()) + ARGS_TTL_SLACK_S)
        await self._queue.stash_args(record.id, args, ttl_s)
        await self._queue.enqueue(
            ToolMessage(
                tool_call_id=record.id,
                tenant_id=record.tenant_id,
                grant_token=grant_token,
                deadline_ms=deadline_ms,
                request_id=record.request_id or "",
            )
        )

    async def invoke(
        self,
        subject: PolicySubject,
        caller: Caller,
        tool: ToolSpec,
        args: dict[str, Any],
        *,
        idempotency_key: str,
        grant_token: str,
        wait_ms: int,
        effect: SideEffect,
        exec_context: ExecContext | None = None,
        request_id: str | None = None,
        reason: str | None = None,
        matched_grant_id: str | None = None,
        tool_call_id: str | None = None,
    ) -> ToolCallResult:
        values = call_values(
            subject,
            caller,
            tool,
            args,
            idempotency_key=idempotency_key,
            effect=effect,
            exec_context=exec_context or ExecContext(),
            request_id=request_id,
            reason=reason,
            matched_grant_id=matched_grant_id,
            tool_call_id=tool_call_id,
        )
        record, created = await self.create(values)
        if created:
            await self.submit(record, grant_token, args)
        elif record.status in TERMINAL or record.status == "pending_approval":
            return ToolCallResult.from_record(record)
        return await self.wait(record, wait_ms)

    async def wait(self, record: ToolCallRecord, wait_ms: int) -> ToolCallResult:
        """Wait up to ``min(wait_ms, deadline + 2 s)``; a timeout returns the current (running) state."""
        if record.status not in TERMINAL:
            budget_ms = wait_ms
            if record.deadline_at is not None:
                remaining = int((record.deadline_at - utcnow()).total_seconds() * 1000) + REPLY_SLACK_MS
                budget_ms = min(wait_ms, max(remaining, 0))
            if budget_ms > 0:
                await self._queue.wait_reply(record.id, budget_ms / 1000)
            record = await self.get(record.tenant_id, record.id)
        result = ToolCallResult.from_record(record)
        if result.status == "queued":
            result.status = "running"
        return result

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
        """``pending_approval -> queued`` with a fresh deadline and the final (possibly edited) args."""
        record = await self._calls.transition(
            tenant_id,
            tool_call_id,
            to="queued",
            allowed_from=["pending_approval"],
            values={
                "deadline_at": utcnow() + timedelta(milliseconds=tool.timeout_ms),
                "args": redact(args, tool.redact_paths),
                "args_hash": args_hash(args),
                "effect_class": effect.value,
            },
        )
        if record is None:
            current = await self.get(tenant_id, tool_call_id)
            if current.status == "queued":
                record = current
            else:
                raise InvalidStateTransition(f"Tool call is {current.status}.")
        await self.submit(record, grant_token, args)
        return record

    async def cancel(
        self,
        tenant_id: str,
        tool_call_id: str,
        reason: CancelReason,
        *,
        interruptible: bool,
        actor: AuditActor | None = None,
    ) -> ToolCallRecord:
        record = await self.get(tenant_id, tool_call_id)
        if record.status in ("queued", "pending_approval"):
            cancelled = await self._calls.transition(
                tenant_id,
                tool_call_id,
                to="cancelled",
                allowed_from=["queued", "pending_approval"],
                values={
                    "cancel_reason": reason,
                    "error": {
                        "code": "TOOL_CANCELLED",
                        "message": "Tool call was cancelled.",
                        "details": {"reason": reason},
                    },
                    "finished_at": utcnow(),
                },
            )
            if cancelled is not None:
                await self._queue.request_cancel(tool_call_id, reason)
                await self._queue.publish_reply(tool_call_id, {"status": "cancelled"})
                return cancelled
            record = await self.get(tenant_id, tool_call_id)
        if record.status == "running":
            if not interruptible:
                raise InvalidStateTransition("This tool cannot be cancelled while it runs.")
            await self._queue.request_cancel(tool_call_id, reason)
            if self._audit is not None:
                await self._audit.emit(
                    tenant_id,
                    AuditEvent(
                        action="tool.cancel_requested",
                        actor=actor or AuditActor(type="user", id=record.user_id),
                        target_type="tool_call",
                        target_id=tool_call_id,
                        outcome="success",
                        request_id=record.request_id,
                        run_id=record.run_id,
                        details={"reason": reason, "tool": record.tool_name},
                    ),
                )
            return record
        raise InvalidStateTransition(f"Tool call is already {record.status}.")
