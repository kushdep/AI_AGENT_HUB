"""ApprovalService: create, decide, expire, cancel (LLD 14).

Decisions are conditional on ``status = 'pending'``, so concurrent approvers race safely; the audit row and
the run resume marker commit in the same transaction as the decision.
"""

from __future__ import annotations

import builtins
from collections.abc import Awaitable, Callable, Sequence
from datetime import timedelta
from typing import Any, Protocol

from agent_hub.approvals.models import (
    DECISION_STATUS,
    DEFAULT_APPROVER_ROLES,
    ApprovalKind,
    ApprovalStatus,
    DecisionIn,
    RunResumer,
    ToolBridge,
)
from agent_hub.audit.models import AuditActor, AuditEvent, system_actor
from agent_hub.common.errors import (
    ApprovalAlreadyDecided,
    DependencyUnavailable,
    Forbidden,
    InvalidStateTransition,
    NotFound,
    ToolForbidden,
)
from agent_hub.common.time import utcnow
from agent_hub.common.tool_specs import ToolSpec, args_hash
from agent_hub.identity.principal import HubRole, Principal
from agent_hub.observability import metrics
from agent_hub.observability.logging import get_logger
from agent_hub.policy.engine import PolicyEngine, SettingsSource
from agent_hub.policy.models import Caller, Decision, PolicySubject
from agent_hub.store.governance_repositories import DueApproval
from agent_hub.store.records import ApprovalRecord, ToolCallRecord

log = get_logger(__name__)

TxHook = Callable[[Any, Any], Awaitable[None]]
ARGS_STASH_SLACK_S = 3600


class ApprovalRepo(Protocol):
    async def create(
        self,
        tenant_id: str,
        *,
        call_values: dict[str, Any],
        approval_values: dict[str, Any],
        hook: TxHook | None = None,
    ) -> tuple[ApprovalRecord, ToolCallRecord, bool]: ...
    async def get(self, tenant_id: str, approval_id: str) -> ApprovalRecord | None: ...
    async def list(
        self,
        tenant_id: str,
        *,
        status: str | None = None,
        tool_name: str | None = None,
        run_id: str | None = None,
        requester: str | None = None,
        before_id: str | None = None,
        limit: int = 50,
    ) -> builtins.list[ApprovalRecord]: ...
    async def resolve(
        self,
        tenant_id: str,
        approval_id: str,
        *,
        status: str,
        values: dict[str, Any],
        hook: TxHook | None = None,
    ) -> ApprovalRecord | None: ...
    async def pending_for_run(self, conn: Any, run_id: str) -> int: ...
    async def pending_ids_for_run(self, tenant_id: str, run_id: str) -> builtins.list[str]: ...
    async def find_due(self, max_rows: int = 500) -> builtins.list[DueApproval]: ...


class TxAudit(Protocol):
    async def record(self, conn: Any, tenant_id: str | None, event: AuditEvent) -> str: ...


class ApprovalNotifier(Protocol):
    """Webhook outbox hook (LLD 17): ``approval.required`` and ``approval.resolved``."""

    async def approval_event(self, conn: Any, approval: ApprovalRecord, event_type: str) -> None: ...


def principal_actor(p: Principal) -> AuditActor:
    return AuditActor(
        type="user", id=p.user_id, roles=sorted(str(r) for r in p.roles), client_app=p.client_app
    )


def requester_snapshot(subject: PolicySubject, caller: Caller) -> dict[str, Any]:
    """Enough of the requester to re-run policy at decision time (no secrets)."""
    return {
        "user_id": subject.user_id,
        "client_app": subject.client_app,
        "roles": sorted(subject.roles),
        "scopes": sorted(subject.scopes),
        "agent_id": caller.agent_id,
        "agent_version": caller.agent_version,
        "autonomy": caller.autonomy,
        "session_id": caller.session_id,
    }


class ApprovalService:
    def __init__(
        self,
        *,
        store: ApprovalRepo,
        bridge: ToolBridge,
        policy: PolicyEngine,
        settings: SettingsSource,
        audit: TxAudit,
        resumer: RunResumer | None = None,
        notifier: ApprovalNotifier | None = None,
    ) -> None:
        self._store = store
        self._bridge = bridge
        self._policy = policy
        self._settings = settings
        self._audit = audit
        self._resumer = resumer
        self._notifier = notifier

    # --- create ---------------------------------------------------------------------------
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
    ) -> ToolCallRecord:
        """Insert the ``pending_approval`` call and its approval; idempotent by tool call id."""
        settings = await self._settings.get(subject.tenant_id)
        policy = decision.approval_policy
        kind = ApprovalKind.agent_tool_call if caller.kind == "agent" else ApprovalKind.direct_tool_call
        values = {
            "kind": kind.value,
            "status": ApprovalStatus.pending.value,
            "run_id": caller.run_id,
            "request_id": call_values.get("request_id"),
            "tool_name": tool.name,
            "tool_version": tool.version,
            "args": call_values["args"],
            "args_hash": call_values["args_hash"],
            "reason_code": policy.reason_code if policy else decision.reason_code,
            "requested_by": requester_snapshot(subject, caller),
            "request_note": (note or "")[:2000] or None,
            "approver_roles": list(policy.approver_roles) if policy else list(DEFAULT_APPROVER_ROLES),
            "expires_at": utcnow() + timedelta(seconds=settings.approval_ttl_s),
        }

        async def hook(conn: Any, approval: ApprovalRecord) -> None:
            await self._audit.record(
                conn,
                subject.tenant_id,
                AuditEvent(
                    action="approval.requested",
                    actor=AuditActor(
                        type="agent" if caller.kind == "agent" else "user",
                        id=caller.agent_id if caller.kind == "agent" and caller.agent_id else subject.user_id,
                        roles=sorted(subject.roles),
                        client_app=subject.client_app,
                    ),
                    target_type="approval",
                    target_id=approval.id,
                    outcome="success",
                    reason_code=approval.reason_code,
                    request_id=approval.request_id,
                    run_id=approval.run_id,
                    details={
                        "tool_call_id": approval.tool_call_id,
                        "tool": tool.name,
                        "args_hash": approval.args_hash,
                    },
                ),
            )
            if self._notifier is not None:
                await self._notifier.approval_event(conn, approval, "approval.required")

        _, call, created = await self._store.create(
            subject.tenant_id, call_values=call_values, approval_values=values, hook=hook
        )
        if created and kind == ApprovalKind.direct_tool_call:
            await self._bridge.stash_pending_args(call.id, args, settings.approval_ttl_s + ARGS_STASH_SLACK_S)
        return call

    # --- read -----------------------------------------------------------------------------
    async def get(self, p: Principal, approval_id: str) -> ApprovalRecord:
        approval = await self._store.get(p.tenant_id, approval_id)
        if approval is None or not self._may_view(p, approval):
            raise NotFound("approval", approval_id)
        return approval

    async def detail(self, p: Principal, approval_id: str) -> tuple[ApprovalRecord, ToolSpec | None]:
        approval = await self.get(p, approval_id)
        return approval, await self._bridge.find(p.tenant_id, approval.tool_name, approval.tool_version)

    async def list(
        self,
        p: Principal,
        *,
        status: str | None = None,
        tool_name: str | None = None,
        run_id: str | None = None,
        before_id: str | None = None,
        limit: int = 50,
    ) -> list[ApprovalRecord]:
        requester = None if self._is_approver(p) else p.user_id
        return await self._store.list(
            p.tenant_id,
            status=status,
            tool_name=tool_name,
            run_id=run_id,
            requester=requester,
            before_id=before_id,
            limit=limit,
        )

    async def resume_payload(self, tenant_id: str, approval_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        """``Command(resume=...)`` value for a run: ``{approval_id: {decision, args, note}}``."""
        payload: dict[str, dict[str, Any]] = {}
        for approval_id in approval_ids:
            approval = await self._store.get(tenant_id, approval_id)
            if approval is None:
                continue
            payload[approval_id] = {
                "decision": approval.decision or approval.status,
                "args": approval.edited_args,
                "note": approval.decision_note,
            }
        return payload

    # --- decide ---------------------------------------------------------------------------
    async def decide(
        self, p: Principal, approval_id: str, body: DecisionIn, *, request_id: str | None = None
    ) -> ApprovalRecord:
        approval = await self._store.get(p.tenant_id, approval_id)
        if approval is None or not self._may_view(p, approval):
            raise NotFound("approval", approval_id)
        if approval.status != ApprovalStatus.pending:
            if approval.decided_by == p.user_id and approval.decision == body.decision:
                return approval
            raise ApprovalAlreadyDecided(f"Approval is {approval.status}.")
        if approval.expires_at <= utcnow():
            raise ApprovalAlreadyDecided("Approval has expired.")
        await self._authorize(p, approval)

        tool = await self._bridge.find(p.tenant_id, approval.tool_name, approval.tool_version)
        if tool is None:
            raise InvalidStateTransition("The tool version is no longer available.")
        final_args: dict[str, Any] | None = None
        grant: Decision | None = None
        if body.decision == "edit":
            assert body.edited_args is not None
            final_args = self._bridge.validate(tool, body.edited_args)
        elif body.decision == "approve" and approval.kind == ApprovalKind.direct_tool_call:
            final_args = await self._bridge.pending_args(approval.tool_call_id)
            if final_args is None and tool.redact_paths:
                raise InvalidStateTransition("The original arguments expired; approve with edited_args.")
            if final_args is None:
                final_args = approval.args
        if final_args is not None:
            grant = await self._recheck(approval, tool, final_args, request_id)

        status = DECISION_STATUS[body.decision]
        values = {
            "decision": body.decision,
            "decided_by": p.user_id,
            "decision_note": body.note,
            "edited_args": self._bridge.redact(tool, final_args)
            if body.decision == "edit" and final_args
            else None,
        }
        details: dict[str, Any] = {"decision": body.decision, "tool_call_id": approval.tool_call_id}
        if body.decision == "edit" and final_args is not None:
            details["diff_hash"] = args_hash({"from": approval.args_hash, "to": args_hash(final_args)})
        resolved, marked = await self._resolve(
            approval,
            status=status,
            values=values,
            event=AuditEvent(
                action="approval.decided",
                actor=principal_actor(p),
                target_type="approval",
                target_id=approval.id,
                outcome="success",
                request_id=request_id,
                run_id=approval.run_id,
                details=details,
            ),
        )
        if resolved is None:
            current = await self._store.get(p.tenant_id, approval_id)
            if current is not None and current.decided_by == p.user_id and current.decision == body.decision:
                return current
            raise ApprovalAlreadyDecided("Approval was decided concurrently.")

        metrics.approvals_total.labels(body.decision).inc()
        metrics.approval_decision_seconds.observe((utcnow() - approval.created_at).total_seconds())
        if approval.kind == ApprovalKind.direct_tool_call:
            if status == ApprovalStatus.approved:
                assert grant is not None and grant.grant_token and final_args is not None
                effect = grant.effect_class or tool.side_effect
                await self._bridge.enqueue_approved(
                    p.tenant_id,
                    approval.tool_call_id,
                    grant_token=grant.grant_token,
                    tool=tool,
                    args=final_args,
                    effect=effect,
                )
            else:
                await self._bridge.cancel_pending(
                    p.tenant_id, approval.tool_call_id, "rejected", principal_actor(p)
                )
        await self._after_run_decision(resolved, marked)
        return resolved

    # --- expiry and cancellation ----------------------------------------------------------
    async def expire_due(self, limit: int = 500) -> int:
        expired = 0
        for due in await self._store.find_due(limit):
            approval = await self._store.get(due.tenant_id, due.approval_id)
            if approval is None:
                continue
            resolved, marked = await self._resolve(
                approval,
                status=ApprovalStatus.expired,
                values={"decision": None},
                event=AuditEvent(
                    action="approval.expired",
                    actor=system_actor(),
                    target_type="approval",
                    target_id=approval.id,
                    outcome="success",
                    run_id=approval.run_id,
                    details={"tool_call_id": approval.tool_call_id},
                ),
            )
            if resolved is None:
                continue
            expired += 1
            metrics.approvals_total.labels("expired").inc()
            if approval.kind == ApprovalKind.direct_tool_call:
                await self._bridge.cancel_pending(
                    due.tenant_id, approval.tool_call_id, "expired", system_actor()
                )
            await self._after_run_decision(resolved, marked)
        return expired

    async def cancel_for_run(self, tenant_id: str, run_id: str, actor: AuditActor | None = None) -> int:
        """Run cancelled while waiting: pending approvals become ``cancelled`` (no resume)."""
        cancelled = 0
        for approval_id in await self._store.pending_ids_for_run(tenant_id, run_id):
            approval = await self._store.get(tenant_id, approval_id)
            if approval is not None and await self._cancel(approval, actor or system_actor(), resume=False):
                cancelled += 1
        return cancelled

    async def cancel_for_tool_call(self, tenant_id: str, approval_id: str, actor: AuditActor) -> None:
        """The requester cancelled a direct call that was waiting for approval."""
        approval = await self._store.get(tenant_id, approval_id)
        if approval is not None and approval.status == ApprovalStatus.pending:
            await self._cancel(approval, actor, resume=False)

    # --- internals ------------------------------------------------------------------------
    async def _cancel(self, approval: ApprovalRecord, actor: AuditActor, *, resume: bool) -> bool:
        resolved, _ = await self._resolve(
            approval,
            status=ApprovalStatus.cancelled,
            values={},
            event=AuditEvent(
                action="approval.decided",
                actor=actor,
                target_type="approval",
                target_id=approval.id,
                outcome="success",
                reason_code="CANCELLED",
                run_id=approval.run_id,
                details={"decision": "cancelled", "tool_call_id": approval.tool_call_id},
            ),
            resume=resume,
        )
        return resolved is not None

    async def _resolve(
        self,
        approval: ApprovalRecord,
        *,
        status: ApprovalStatus,
        values: dict[str, Any],
        event: AuditEvent,
        resume: bool = True,
    ) -> tuple[ApprovalRecord | None, bool]:
        """The resolved record (``None`` if no longer pending) and whether the run is now resumable."""
        marked: builtins.list[bool] = []

        async def hook(conn: Any, record: ApprovalRecord) -> None:
            await self._audit.record(conn, record.tenant_id, event)
            if self._notifier is not None:
                await self._notifier.approval_event(conn, record, "approval.resolved")
            run_id, resumer = record.run_id, self._resumer
            if resume and run_id and resumer and await self._store.pending_for_run(conn, run_id) == 0:
                marked.append(await resumer.mark_resumable(conn, record.tenant_id, run_id))

        resolved = await self._store.resolve(
            approval.tenant_id, approval.id, status=status.value, values=values, hook=hook
        )
        return resolved, bool(marked and marked[0])

    async def _after_run_decision(self, approval: ApprovalRecord, marked: bool) -> None:
        if not marked or self._resumer is None or approval.run_id is None:
            return
        try:
            await self._resumer.enqueue_resume(approval.tenant_id, approval.run_id)
        except Exception:
            # The run is already queued in the database; orphan repair re-enqueues it (LLD 14 section 5.3).
            log.exception("approval_resume_enqueue_failed", run_id=approval.run_id)

    async def _recheck(
        self, approval: ApprovalRecord, tool: ToolSpec, args: dict[str, Any], request_id: str | None
    ) -> Decision:
        """Re-run policy for the requester with the final args; the approval step itself is skipped."""
        snapshot = approval.requested_by
        subject = PolicySubject.from_snapshot(approval.tenant_id, snapshot["user_id"], snapshot)
        is_agent = approval.kind == ApprovalKind.agent_tool_call
        caller = Caller(
            kind="agent" if is_agent else "direct",
            run_id=approval.run_id,
            session_id=snapshot.get("session_id"),
            agent_id=snapshot.get("agent_id"),
            agent_version=snapshot.get("agent_version"),
            autonomy=snapshot.get("autonomy"),
            offered=frozenset({tool.name}) if is_agent else None,
        )
        decision = await self._policy.check(
            subject,
            caller,
            tool,
            args,
            tool_call_id=approval.tool_call_id,
            confirmed=True,
            approved=True,
            request_id=request_id,
        )
        if decision.effect == "allow":
            return decision
        if decision.reason_code in ("POLICY_UNAVAILABLE", "DEPENDENCY_UNAVAILABLE"):
            raise DependencyUnavailable(decision.message)
        raise ToolForbidden(decision.message, details={"reason_code": decision.reason_code})

    @staticmethod
    def _is_approver(p: Principal) -> bool:
        return p.has_role(HubRole.APPROVER) or p.has_role(HubRole.ADMIN)

    def _may_view(self, p: Principal, approval: ApprovalRecord) -> bool:
        return self._is_approver(p) or approval.requested_by.get("user_id") == p.user_id

    async def _authorize(self, p: Principal, approval: ApprovalRecord) -> None:
        roles = {str(r) for r in p.roles}
        is_requester = approval.requested_by.get("user_id") == p.user_id
        if is_requester and approval.kind == ApprovalKind.direct_tool_call:
            settings = await self._settings.get(p.tenant_id)
            if settings.approval_mode == "approver_role_or_self":
                return
        if not roles & set(approval.approver_roles):
            raise Forbidden("You are not an approver for this tool.")
        if is_requester:
            raise Forbidden("You cannot approve your own request.")
