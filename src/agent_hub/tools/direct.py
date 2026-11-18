"""Direct tool execution without an LLM (LLD 13).

Same validation, policy, approval and audit path as agent tool calls; only ``Caller.kind`` differs.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from agent_hub.audit.models import AuditActor, AuditEmitter, AuditEvent
from agent_hub.common.errors import (
    ConfirmationRequired,
    DependencyUnavailable,
    IdempotencyKeyRequired,
    InputBlocked,
    NotFound,
    RateLimited,
    ToolForbidden,
)
from agent_hub.common.ids import derived_id, new_id
from agent_hub.common.tool_specs import ExecContext, SideEffect, ToolSpec, args_hash
from agent_hub.guardrails.models import GuardContext, GuardStage
from agent_hub.guardrails.pipeline import GuardPipeline
from agent_hub.policy.engine import PolicyEngine, SettingsSource
from agent_hub.policy.models import Caller, CatalogHint, Decision, PolicySubject
from agent_hub.store.records import ToolCallRecord
from agent_hub.tools.gateway import CancelReason, ToolCallResult, ToolGateway, call_values, check_replay
from agent_hub.tools.registry import ToolRegistry
from agent_hub.tools.spec import validate_args

RATE_LIMIT_RETRY_S = 60


class ApprovalRequester(Protocol):
    """Implemented by the approvals service (LLD 14); creates the call row and the approval together."""

    async def request_tool_approval(
        self,
        subject: PolicySubject,
        caller: Caller,
        tool: ToolSpec,
        args: dict[str, Any],
        *,
        call_values: dict[str, Any],
        decision: Decision,
        note: str | None,
    ) -> ToolCallRecord: ...

    async def cancel_for_tool_call(self, tenant_id: str, approval_id: str, actor: AuditActor) -> None: ...


class CallReader(Protocol):
    async def get(self, tenant_id: str, tool_call_id: str) -> ToolCallRecord | None: ...
    async def list(
        self,
        tenant_id: str,
        *,
        user_id: str | None = None,
        run_id: str | None = None,
        tool_name: str | None = None,
        status: str | None = None,
        before_id: str | None = None,
        limit: int = 50,
    ) -> list[ToolCallRecord]: ...


@dataclass(frozen=True)
class InvokeRequest:
    args: dict[str, Any]
    version: int | None = None
    confirm: bool = False
    mode: Literal["sync", "async"] = "sync"
    session_id: str | None = None
    reason: str | None = None
    exec_context: ExecContext = field(default_factory=ExecContext)


def direct_key(user_id: str, key: str) -> str:
    return f"direct:{user_id}:{key}"


def raise_for_denial(decision: Decision) -> None:
    code = decision.reason_code
    if code == "CONFIRMATION_REQUIRED":
        raise ConfirmationRequired(decision.message)
    if code == "RATE_LIMITED":
        raise RateLimited(decision.message, retry_after_s=RATE_LIMIT_RETRY_S)
    if code in ("DEPENDENCY_UNAVAILABLE", "POLICY_UNAVAILABLE"):
        raise DependencyUnavailable(decision.message)
    raise ToolForbidden(decision.message, details={"reason_code": code})


class DirectToolService:
    def __init__(
        self,
        *,
        registry: ToolRegistry,
        policy: PolicyEngine,
        gateway: ToolGateway,
        calls: CallReader,
        audit: AuditEmitter,
        approvals: ApprovalRequester | None = None,
        settings: SettingsSource | None = None,
    ) -> None:
        self._registry = registry
        self._policy = policy
        self._gateway = gateway
        self._calls = calls
        self._audit = audit
        self._approvals = approvals
        self._settings = settings

    # --- catalog --------------------------------------------------------------------------
    async def catalog(
        self, subject: PolicySubject, *, tags: Sequence[str] | None = None, q: str | None = None
    ) -> list[tuple[ToolSpec, CatalogHint]]:
        tools = await self._registry.list(subject.tenant_id, tags=tags, q=q)
        return sorted(await self._policy.filter_catalog(subject, tools), key=lambda pair: pair[0].name)

    async def describe(
        self, subject: PolicySubject, name: str, version: int | None = None
    ) -> tuple[ToolSpec, CatalogHint]:
        tool = await self._registry.get(subject.tenant_id, name, version)
        visible = await self._policy.filter_catalog(subject, [tool.model_copy(update={"status": "active"})])
        if not visible:
            raise NotFound("tool", name)
        return tool, visible[0][1]

    # --- invoke ---------------------------------------------------------------------------
    async def invoke(
        self,
        subject: PolicySubject,
        name: str,
        request: InvokeRequest,
        *,
        idempotency_key: str | None,
        request_id: str | None,
    ) -> ToolCallResult:
        tool = await self._registry.get(subject.tenant_id, name, request.version)
        args = validate_args(tool, request.args)
        if request.reason:
            await self._guard_reason(subject.tenant_id, request.reason)
        try:
            effect = self._policy.classify(tool, args)
        except ValueError:
            effect = tool.side_effect
        if idempotency_key is None and effect != SideEffect.READ:
            raise IdempotencyKeyRequired("Write and destructive tools need an Idempotency-Key header.")
        key = direct_key(subject.user_id, idempotency_key or f"auto:{new_id('req')}")
        tool_call_id = derived_id("tcl", subject.tenant_id, key)
        caller = Caller(kind="direct", session_id=request.session_id)
        values = call_values(
            subject,
            caller,
            tool,
            args,
            idempotency_key=key,
            effect=effect,
            exec_context=request.exec_context,
            request_id=request_id,
            reason=request.reason,
            tool_call_id=tool_call_id,
        )
        existing = await self._calls.get(subject.tenant_id, tool_call_id)
        if existing is not None:
            check_replay(existing, values)
            return await self._gateway.wait(existing, 0 if request.mode == "async" else tool.sync_timeout_ms)

        await self._audit.emit(
            subject.tenant_id, self._requested(subject, tool, tool_call_id, args, request, request_id)
        )
        decision = await self._policy.check(
            subject,
            caller,
            tool,
            args,
            tool_call_id=tool_call_id,
            exec_context=request.exec_context,
            confirmed=request.confirm,
            request_id=request_id,
        )
        if decision.effect == "deny":
            raise_for_denial(decision)
        values["effect_class"] = (decision.effect_class or effect).value
        values["policy_reason"] = decision.reason_code
        values["matched_grant_id"] = decision.matched_grant_id
        if decision.effect == "require_approval":
            if self._approvals is None:
                raise DependencyUnavailable("Approvals are not available.")
            values.update(status="pending_approval", deadline_at=None)
            record = await self._approvals.request_tool_approval(
                subject, caller, tool, args, call_values=values, decision=decision, note=request.reason
            )
            return ToolCallResult.from_record(record)
        assert decision.grant_token is not None
        record, created = await self._gateway.create(values)
        if created:
            await self._gateway.submit(record, decision.grant_token, args)
        return await self._gateway.wait(record, 0 if request.mode == "async" else tool.sync_timeout_ms)

    async def _guard_reason(self, tenant_id: str, reason: str) -> None:
        """Tenant baseline input guards on the free-text ``reason`` (LLD 15 section 2)."""
        if self._settings is None:
            return
        baseline = (await self._settings.get(tenant_id)).guardrails_baseline
        if baseline is None or not baseline.input:
            return
        result = await GuardPipeline(None, baseline, audit=self._audit).run(
            GuardStage.input, reason, GuardContext(tenant_id=tenant_id, stage=GuardStage.input)
        )
        if result.blocked:
            raise InputBlocked(
                result.user_message or "The reason was blocked by an input guard.",
                details={"findings": [f.public() for f in result.findings]},
            )

    @staticmethod
    def _requested(
        subject: PolicySubject,
        tool: ToolSpec,
        tool_call_id: str,
        args: dict[str, Any],
        request: InvokeRequest,
        request_id: str | None,
    ) -> AuditEvent:
        return AuditEvent(
            action="tool.invoke_requested",
            actor=AuditActor(
                type="user", id=subject.user_id, roles=sorted(subject.roles), client_app=subject.client_app
            ),
            target_type="tool",
            target_id=tool.name,
            outcome="success",
            request_id=request_id,
            details={
                "tool_call_id": tool_call_id,
                "version": tool.version,
                "args_hash": args_hash(args),
                "mode": request.mode,
                "confirm": request.confirm,
                "reason": (request.reason or "")[:500] or None,
            },
        )

    # --- tool call resource ---------------------------------------------------------------
    async def get_call(self, subject: PolicySubject, tool_call_id: str, *, is_admin: bool) -> ToolCallRecord:
        record = await self._calls.get(subject.tenant_id, tool_call_id)
        if record is None or (not is_admin and record.user_id != subject.user_id):
            raise NotFound("tool_call", tool_call_id)
        return record

    async def list_calls(self, tenant_id: str, **filters: Any) -> list[ToolCallRecord]:
        return await self._calls.list(tenant_id, **filters)

    async def cancel(
        self, subject: PolicySubject, tool_call_id: str, *, is_admin: bool, reason: CancelReason = "user"
    ) -> ToolCallRecord:
        record = await self.get_call(subject, tool_call_id, is_admin=is_admin)
        spec = await self._registry.find(subject.tenant_id, record.tool_name, record.tool_version)
        actor = AuditActor(
            type="user", id=subject.user_id, roles=sorted(subject.roles), client_app=subject.client_app
        )
        updated = await self._gateway.cancel(
            subject.tenant_id,
            tool_call_id,
            reason,
            interruptible=bool(spec and spec.interruptible),
            actor=actor,
        )
        if record.status == "pending_approval" and record.approval_id and self._approvals is not None:
            await self._approvals.cancel_for_tool_call(subject.tenant_id, record.approval_id, actor)
        return updated
