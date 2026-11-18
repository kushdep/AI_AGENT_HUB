"""ApprovalService: decisions, edits, races, expiry and run resume (LLD 14)."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from typing import Any

import pytest

from agent_hub.approvals.models import DecisionIn
from agent_hub.approvals.service import ApprovalService
from agent_hub.audit.models import NullAudit
from agent_hub.common.crypto import KeyRing
from agent_hub.common.errors import (
    ApprovalAlreadyDecided,
    Forbidden,
    NotFound,
    ToolArgsInvalid,
    ToolForbidden,
)
from agent_hub.common.time import utcnow
from agent_hub.common.tool_specs import ExecContext, SideEffect, ToolSource, ToolSpec, args_hash
from agent_hub.identity.principal import HubRole, Principal
from agent_hub.policy.engine import PolicyEngine
from agent_hub.policy.grant_token import GrantSigner
from agent_hub.policy.models import ApprovalPolicy, Caller, Decision, PolicySubject
from agent_hub.tools.approval_bridge import GatewayToolBridge
from agent_hub.tools.direct import DirectToolService, InvokeRequest
from agent_hub.tools.gateway import ToolGateway, call_values
from agent_hub.tools.queue import TOOLS_GROUP, TOOLS_STREAM, ToolMessage, ToolQueue
from agent_hub.tools.registry import ToolRegistry
from fakes import TENANT, FakeSettings
from fakes_tools import FakeApprovalStore, FakeGrantStore, FakeSpecStore, FakeToolCallStore


def principal(user: str, *roles: HubRole) -> Principal:
    return Principal(
        tenant_id=TENANT,
        tenant_external_id="acme",
        user_id=user,
        roles=frozenset({HubRole.USER, *roles}),
        scopes=frozenset(),
        client_app="crm",
        request_id="req_1",
        gateway_id="gw",
    )


REQUESTER = principal("alice", HubRole.TOOL_INVOKER)
APPROVER = principal("bob", HubRole.APPROVER)
OTHER_APPROVER = principal("carol", HubRole.APPROVER)


def update_tool() -> ToolSpec:
    return ToolSpec(
        name="crm.update_opportunity",
        title="Update opportunity",
        description="d",
        source=ToolSource.NATIVE,
        input_schema={
            "type": "object",
            "properties": {
                "id": {"type": "string"},
                "amount": {"type": "integer"},
                "token": {"type": "string"},
            },
            "required": ["id"],
            "additionalProperties": False,
        },
        side_effect=SideEffect.WRITE,
        requires_approval="always",
        redact_paths=["/token"],
        timeout_ms=5000,
    )


class FakeResumer:
    def __init__(self) -> None:
        self.marked: list[str] = []
        self.enqueued: list[str] = []
        self.fail_enqueue = False

    async def mark_resumable(self, conn: Any, tenant_id: str, run_id: str) -> bool:
        self.marked.append(run_id)
        return True

    async def enqueue_resume(self, tenant_id: str, run_id: str) -> None:
        if self.fail_enqueue:
            raise RuntimeError("redis down")
        self.enqueued.append(run_id)


class Env:
    def __init__(self, redis: Any, **settings: Any) -> None:
        self.signer = GrantSigner("g1:" + "k" * 32)
        self.calls = FakeToolCallStore()
        self.store = FakeApprovalStore(self.calls)
        self.queue = ToolQueue(redis, keyring=KeyRing.parse(KeyRing.generate_spec()))
        self.grants = FakeGrantStore(
            {"tool_pattern": "crm.*", "constraints": [{"path": "/amount", "op": "lte", "value": 50000}]}
        )
        self.settings = FakeSettings(**settings)
        self.audit = NullAudit()
        self.policy = PolicyEngine(
            grants=self.grants, settings=self.settings, signer=self.signer, quota=None, audit=self.audit
        )
        self.registry = ToolRegistry(FakeSpecStore(update_tool()))
        self.gateway = ToolGateway(self.calls, self.queue, audit=self.audit)
        self.resumer = FakeResumer()
        self.service = ApprovalService(
            store=self.store,
            bridge=GatewayToolBridge(self.registry, self.gateway, self.queue),
            policy=self.policy,
            settings=self.settings,
            audit=self.audit,
            resumer=self.resumer,
        )
        self.direct = DirectToolService(
            registry=self.registry,
            policy=self.policy,
            gateway=self.gateway,
            calls=self.calls,
            audit=self.audit,
            approvals=self.service,
        )

    async def request(self, args: dict[str, Any], key: str = "k1") -> str:
        result = await self.direct.invoke(
            PolicySubject.from_principal(REQUESTER),
            "crm.update_opportunity",
            InvokeRequest(args=args, mode="async"),
            idempotency_key=key,
            request_id="req_1",
        )
        assert result.status == "pending_approval" and result.approval_id
        return result.approval_id

    async def queued(self) -> list[ToolMessage]:
        entries = await self.queue.redis.xreadgroup(TOOLS_GROUP, "t", {TOOLS_STREAM: ">"}, count=10)
        return [ToolMessage.from_fields(fields, msg_id) for _, items in entries for msg_id, fields in items]

    async def agent_approval(self, run_id: str, key: str) -> str:
        tool = update_tool()
        subject = PolicySubject.from_principal(REQUESTER)
        caller = Caller(
            kind="agent",
            run_id=run_id,
            agent_id="agt_1",
            autonomy="supervised",
            offered=frozenset({tool.name}),
        )
        values = call_values(
            subject,
            caller,
            tool,
            {"id": "OPP-1", "amount": 1},
            idempotency_key=key,
            effect=SideEffect.WRITE,
            exec_context=ExecContext(),
            request_id="req_run",
            status="pending_approval",
        )
        decision = Decision(
            effect="require_approval",
            reason_code="AUTONOMY_APPROVAL",
            message="m",
            approval_policy=ApprovalPolicy(approver_roles=["hub.approver"], reason_code="AUTONOMY_APPROVAL"),
        )
        call = await self.service.request_tool_approval(
            subject,
            caller,
            tool,
            {"id": "OPP-1", "amount": 1},
            call_values=values,
            decision=decision,
            note=None,
        )
        assert call.approval_id
        return call.approval_id


@pytest.fixture
async def env(redis: Any) -> Env:
    e = Env(redis)
    await e.queue.ensure_group()
    return e


async def test_direct_approve_enqueues_original_unredacted_args(env: Env) -> None:
    args = {"id": "OPP-1", "amount": 100, "token": "s3cr3t"}
    approval_id = await env.request(args)
    approval = await env.store.get(TENANT, approval_id)
    assert approval is not None and approval.args["token"] == "[REDACTED]"
    assert approval.requested_by["roles"] == ["hub.tool_invoker", "hub.user"]

    decided = await env.service.decide(
        APPROVER, approval_id, DecisionIn(decision="approve"), request_id="req_2"
    )
    assert decided.status == "approved" and decided.decided_by == "bob"
    row = await env.calls.get(TENANT, decided.tool_call_id)
    assert row is not None and row.status == "queued" and row.deadline_at is not None
    assert row.args["token"] == "[REDACTED]"
    [msg] = await env.queued()
    claims = env.signer.verify(msg.grant_token)
    assert claims.args_hash == args_hash(args) == row.args_hash
    assert await env.queue.load_args(row.id) == args
    assert env.audit.actions().count("approval.requested") == 1 and "approval.decided" in env.audit.actions()
    assert "s3cr3t" not in json.dumps([e.model_dump() for _, e in env.audit.events])


async def test_edit_gets_a_fresh_grant_for_the_edited_args(env: Env) -> None:
    approval_id = await env.request({"id": "OPP-1", "amount": 100})
    edited = {"id": "OPP-1", "amount": 40000}
    decided = await env.service.decide(
        APPROVER, approval_id, DecisionIn(decision="edit", edited_args=edited, note="capped")
    )
    assert decided.decision == "edit" and decided.edited_args == edited
    row = await env.calls.get(TENANT, decided.tool_call_id)
    assert row is not None and row.args_hash == args_hash(edited) and row.args == edited
    [msg] = await env.queued()
    assert env.signer.verify(msg.grant_token).args_hash == args_hash(edited)
    details = next(e.details for _, e in env.audit.events if e.action == "approval.decided")
    assert "diff_hash" in details and "40000" not in json.dumps(details)


async def test_edit_that_violates_a_grant_constraint_is_403_and_stays_pending(env: Env) -> None:
    approval_id = await env.request({"id": "OPP-1", "amount": 100})
    with pytest.raises(ToolForbidden) as exc:
        await env.service.decide(
            APPROVER, approval_id, DecisionIn(decision="edit", edited_args={"id": "OPP-1", "amount": 90000})
        )
    assert exc.value.details["reason_code"] == "CONSTRAINT_VIOLATED"
    approval = await env.store.get(TENANT, approval_id)
    assert approval is not None and approval.status == "pending"
    assert await env.queued() == []


async def test_edit_with_invalid_args_is_400(env: Env) -> None:
    approval_id = await env.request({"id": "OPP-1", "amount": 1})
    with pytest.raises(ToolArgsInvalid):
        await env.service.decide(
            APPROVER, approval_id, DecisionIn(decision="edit", edited_args={"amount": "x"})
        )


async def test_reject_cancels_the_direct_call(env: Env) -> None:
    approval_id = await env.request({"id": "OPP-1", "amount": 1})
    decided = await env.service.decide(APPROVER, approval_id, DecisionIn(decision="reject", note="no"))
    row = await env.calls.get(TENANT, decided.tool_call_id)
    assert decided.status == "rejected" and row is not None and row.status == "cancelled"
    assert row.cancel_reason == "rejected"


async def test_self_approval_is_forbidden_by_default(env: Env) -> None:
    approval_id = await env.request({"id": "OPP-1", "amount": 1})
    self_approver = principal("alice", HubRole.APPROVER, HubRole.TOOL_INVOKER)
    with pytest.raises(Forbidden):
        await env.service.decide(self_approver, approval_id, DecisionIn(decision="approve"))
    with pytest.raises(NotFound):
        await env.service.decide(principal("dave"), approval_id, DecisionIn(decision="approve"))
    with pytest.raises(NotFound):
        await env.service.get(principal("dave"), approval_id)


async def test_approver_role_or_self_allows_the_requester(redis: Any) -> None:
    env = Env(redis, approval_mode="approver_role_or_self")
    await env.queue.ensure_group()
    approval_id = await env.request({"id": "OPP-1", "amount": 1})
    decided = await env.service.decide(REQUESTER, approval_id, DecisionIn(decision="approve"))
    assert decided.status == "approved"


async def test_concurrent_decisions_one_wins(env: Env) -> None:
    approval_id = await env.request({"id": "OPP-1", "amount": 1})
    results = await asyncio.gather(
        env.service.decide(APPROVER, approval_id, DecisionIn(decision="approve")),
        env.service.decide(OTHER_APPROVER, approval_id, DecisionIn(decision="reject")),
        return_exceptions=True,
    )
    errors = [r for r in results if isinstance(r, Exception)]
    assert len(errors) == 1 and isinstance(errors[0], ApprovalAlreadyDecided)
    assert len(await env.queued()) <= 1


async def test_repeating_the_same_decision_is_idempotent(env: Env) -> None:
    approval_id = await env.request({"id": "OPP-1", "amount": 1})
    first = await env.service.decide(APPROVER, approval_id, DecisionIn(decision="approve"))
    again = await env.service.decide(APPROVER, approval_id, DecisionIn(decision="approve"))
    assert again.id == first.id and again.status == "approved"
    with pytest.raises(ApprovalAlreadyDecided):
        await env.service.decide(OTHER_APPROVER, approval_id, DecisionIn(decision="approve"))
    assert len(await env.queued()) == 1


async def test_expiry_cancels_direct_calls(env: Env) -> None:
    approval_id = await env.request({"id": "OPP-1", "amount": 1})
    approval = await env.store.get(TENANT, approval_id)
    assert approval is not None
    env.store.rows[approval_id] = approval.__class__(
        **{**approval.__dict__, "expires_at": utcnow() - timedelta(seconds=1)}
    )
    with pytest.raises(ApprovalAlreadyDecided):
        await env.service.decide(APPROVER, approval_id, DecisionIn(decision="approve"))
    assert await env.service.expire_due() == 1
    row = await env.calls.get(TENANT, approval.tool_call_id)
    assert row is not None and row.status == "cancelled" and row.cancel_reason == "expired"
    assert "approval.expired" in env.audit.actions()
    assert await env.service.expire_due() == 0


async def test_parallel_agent_approvals_resume_only_after_both(env: Env) -> None:
    first = await env.agent_approval("run_1", "a1")
    second = await env.agent_approval("run_1", "a2")
    await env.service.decide(APPROVER, first, DecisionIn(decision="approve"))
    assert env.resumer.marked == [] and env.resumer.enqueued == []
    await env.service.decide(
        APPROVER, second, DecisionIn(decision="edit", edited_args={"id": "OPP-1", "amount": 10})
    )
    assert env.resumer.marked == ["run_1"] and env.resumer.enqueued == ["run_1"]
    assert await env.queued() == []
    payload = await env.service.resume_payload(TENANT, [first, second])
    assert payload[first] == {"decision": "approve", "args": None, "note": None}
    assert payload[second]["decision"] == "edit" and payload[second]["args"] == {"id": "OPP-1", "amount": 10}


async def test_agent_expiry_resumes_the_run(env: Env) -> None:
    approval_id = await env.agent_approval("run_2", "a3")
    approval = await env.store.get(TENANT, approval_id)
    assert approval is not None
    env.store.rows[approval_id] = approval.__class__(
        **{**approval.__dict__, "expires_at": utcnow() - timedelta(seconds=1)}
    )
    assert await env.service.expire_due() == 1
    assert env.resumer.enqueued == ["run_2"]
    assert (await env.service.resume_payload(TENANT, [approval_id]))[approval_id]["decision"] == "expired"


async def test_resume_enqueue_failure_is_left_to_orphan_repair(env: Env) -> None:
    approval_id = await env.agent_approval("run_3", "a4")
    env.resumer.fail_enqueue = True
    decided = await env.service.decide(APPROVER, approval_id, DecisionIn(decision="approve"))
    assert decided.status == "approved" and env.resumer.marked == ["run_3"]


async def test_cancel_for_run_does_not_resume(env: Env) -> None:
    await env.agent_approval("run_4", "a5")
    await env.agent_approval("run_4", "a6")
    assert await env.service.cancel_for_run(TENANT, "run_4") == 2
    assert env.resumer.marked == [] and env.store.pending_count("run_4") == 0


async def test_requester_cancel_of_a_pending_direct_call(env: Env) -> None:
    approval_id = await env.request({"id": "OPP-1", "amount": 1})
    approval = await env.store.get(TENANT, approval_id)
    assert approval is not None
    await env.direct.cancel(PolicySubject.from_principal(REQUESTER), approval.tool_call_id, is_admin=False)
    cancelled = await env.store.get(TENANT, approval_id)
    assert cancelled is not None and cancelled.status == "cancelled"


async def test_lists_are_scoped_for_non_approvers(env: Env) -> None:
    await env.request({"id": "OPP-1", "amount": 1})
    assert len(await env.service.list(APPROVER)) == 1
    assert len(await env.service.list(REQUESTER)) == 1
    assert await env.service.list(principal("dave")) == []


def test_edit_requires_edited_args() -> None:
    with pytest.raises(ValueError):
        DecisionIn(decision="edit")
    with pytest.raises(ValueError):
        DecisionIn(decision="approve", edited_args={})
