"""Approvals and audit HTTP endpoints (LLD 14 section 3.2, LLD 16 section 7)."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from agent_hub.api.app import create_app
from agent_hub.api.idempotency import IdempotencyStore
from agent_hub.api.services import Services
from agent_hub.approvals.service import ApprovalService
from agent_hub.audit.models import AuditActor, AuditEvent, NullAudit
from agent_hub.audit.reader import AuditReader
from agent_hub.audit.writer import AuditWriter
from agent_hub.common.crypto import KeyRing
from agent_hub.common.pagination import CursorCodec
from agent_hub.common.settings import Settings
from agent_hub.common.tool_specs import SideEffect, ToolSource, ToolSpec
from agent_hub.events.reader import EventReader
from agent_hub.identity.authenticator import Authenticator
from agent_hub.identity.roles import RoleMapping
from agent_hub.identity.verifiers import SharedSecretVerifier
from agent_hub.policy.engine import PolicyEngine
from agent_hub.policy.grant_token import GrantSigner
from agent_hub.tenancy.resolver import CachedTenantResolver
from agent_hub.tools.approval_bridge import GatewayToolBridge
from agent_hub.tools.direct import DirectToolService
from agent_hub.tools.gateway import ToolGateway
from agent_hub.tools.queue import ToolQueue
from agent_hub.tools.registry import ToolRegistry
from fakes import TENANT, FakeEventSink, FakeSettings, tenant_record
from fakes_audit import FakeChain
from fakes_tools import FakeApprovalStore, FakeGrantStore, FakeSpecStore, FakeToolCallStore
from llm_stubs import ALIASES

TOKEN = "gateway-token"
ROLES = RoleMapping.from_dict(
    {
        "ams_roles": {
            "crm.user": ["hub.user", "hub.tool_invoker"],
            "crm.approver": ["hub.user", "hub.approver"],
            "tenant.admin": ["hub.user", "hub.admin"],
            "platform.operator": ["hub.platform_admin"],
        },
        "role_scopes": {},
    }
)


def identity(
    user: str = "alice", roles: str = "crm.user", tenant: str = "acme", **extra: str
) -> dict[str, str]:
    return {
        "authorization": f"Bearer {TOKEN}",
        "x-tenant-id": tenant,
        "x-user-id": user,
        "x-roles": roles,
        "x-client-app": "crm",
        **extra,
    }


APPROVER = identity("bob", "crm.approver")
ADMIN = identity("admin-1", "tenant.admin")


class _Tenants:
    async def get(self, tenant_id: str) -> Any:
        return tenant_record()

    async def get_by_external_ref(self, external_ref: str) -> Any:
        return tenant_record() if external_ref == "acme" else None


async def _ready() -> dict[str, bool]:
    return {}


class Env:
    def __init__(self, redis: Any) -> None:
        signer = GrantSigner("g1:" + "k" * 32)
        self.calls = FakeToolCallStore()
        self.queue = ToolQueue(redis, keyring=KeyRing.parse(KeyRing.generate_spec()))
        settings = FakeSettings()
        audit = NullAudit()
        tool = ToolSpec(
            name="crm.delete_contact",
            title="Delete contact",
            description="d",
            source=ToolSource.NATIVE,
            input_schema={
                "type": "object",
                "properties": {"id": {"type": "string"}},
                "additionalProperties": False,
            },
            side_effect=SideEffect.WRITE,
            requires_approval="always",
        )
        registry = ToolRegistry(FakeSpecStore(tool))
        policy = PolicyEngine(
            grants=FakeGrantStore({"tool_pattern": "crm.*"}),
            settings=settings,
            signer=signer,
            quota=None,
            audit=audit,
        )
        gateway = ToolGateway(self.calls, self.queue, audit=audit)
        self.approvals = ApprovalService(
            store=FakeApprovalStore(self.calls),
            bridge=GatewayToolBridge(registry, gateway, self.queue),
            policy=policy,
            settings=settings,
            audit=audit,
        )
        self.chain = FakeChain()
        self.writer = AuditWriter(self.chain.session, self.chain)
        resolver = CachedTenantResolver(_Tenants())
        self.services = Services(
            settings=Settings(),
            authenticator=Authenticator(
                SharedSecretVerifier([hashlib.sha256(TOKEN.encode()).hexdigest()], "gw"),
                ROLES,
                resolver,
                platform_tenant_ref="platform",
            ),
            runs=None,  # type: ignore[arg-type]
            run_store=None,  # type: ignore[arg-type]
            sessions=None,  # type: ignore[arg-type]
            agents=None,  # type: ignore[arg-type]
            tenants=_Tenants(),  # type: ignore[arg-type]
            tenant_resolver=resolver,
            tenant_settings=settings,  # type: ignore[arg-type]
            llm_keys=None,  # type: ignore[arg-type]
            aliases=ALIASES,
            events=EventReader(redis, FakeEventSink()),
            fanout=None,  # type: ignore[arg-type]
            cursors=CursorCodec(b"k" * 32),
            idempotency=IdempotencyStore(redis),
            readiness=_ready,
            tools=DirectToolService(
                registry=registry,
                policy=policy,
                gateway=gateway,
                calls=self.calls,
                audit=audit,
                approvals=self.approvals,
            ),
            approvals=self.approvals,
            audit_reader=AuditReader(self.chain),  # type: ignore[arg-type]
        )


@pytest.fixture
async def env(redis: Any) -> Env:
    e = Env(redis)
    await e.queue.ensure_group()
    return e


@pytest.fixture
async def client(env: Env) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_app(env.services), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://hub") as c:
        yield c


async def pending(client: httpx.AsyncClient, key: str = "k1") -> str:
    response = await client.post(
        "/v1/tools/crm.delete_contact/invoke",
        json={"args": {"id": "C-1"}, "reason": "duplicate"},
        headers={**identity(), "Idempotency-Key": key},
    )
    assert response.status_code == 202, response.text
    approval_id: str = response.json()["approval_id"]
    return approval_id


async def test_approval_listing_and_detail(client: httpx.AsyncClient) -> None:
    approval_id = await pending(client)
    listed = await client.get("/v1/approvals?status=pending", headers=APPROVER)
    assert [a["id"] for a in listed.json()["data"]] == [approval_id]
    own = await client.get("/v1/approvals", headers=identity())
    assert len(own.json()["data"]) == 1
    assert (await client.get("/v1/approvals", headers=identity("eve"))).json()["data"] == []
    detail = (await client.get(f"/v1/approvals/{approval_id}", headers=APPROVER)).json()
    assert detail["tool"]["input_schema"]["type"] == "object" and detail["request_note"] == "duplicate"
    assert detail["requested_by"] == {"user_id": "alice", "client_app": "crm", "agent_id": None}
    missing = await client.get(f"/v1/approvals/{approval_id}", headers=identity("eve"))
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "APPROVAL_NOT_FOUND"


async def test_decision_flow_and_status_codes(client: httpx.AsyncClient, env: Env) -> None:
    approval_id = await pending(client)
    path = f"/v1/approvals/{approval_id}/decision"
    self_approve = await client.post(path, json={"decision": "approve"}, headers=identity())
    assert self_approve.status_code == 403 and self_approve.json()["error"]["code"] == "FORBIDDEN"
    invalid = await client.post(path, json={"decision": "edit", "edited_args": {"id": 1}}, headers=APPROVER)
    assert invalid.status_code == 400 and invalid.json()["error"]["code"] == "TOOL_ARGS_INVALID"
    malformed = await client.post(path, json={"decision": "edit"}, headers=APPROVER)
    assert malformed.status_code == 400
    ok = await client.post(path, json={"decision": "approve"}, headers={**APPROVER, "Idempotency-Key": "d1"})
    assert ok.status_code == 200 and ok.json()["status"] == "approved"
    replay = await client.post(
        path, json={"decision": "approve"}, headers={**APPROVER, "Idempotency-Key": "d1"}
    )
    assert replay.status_code == 200 and replay.json() == ok.json()
    late = await client.post(path, json={"decision": "reject"}, headers=identity("carol", "crm.approver"))
    assert late.status_code == 409 and late.json()["error"]["code"] == "APPROVAL_ALREADY_DECIDED"
    call = await client.get(f"/v1/tool-calls/{ok.json()['tool_call_id']}", headers=identity())
    assert call.json()["status"] == "queued"


async def _seed_audit(env: Env, n: int) -> None:
    for i in range(n):
        await env.writer.emit(
            TENANT,
            AuditEvent(
                action="tool.executed" if i % 2 else "tool.denied",
                actor=AuditActor(type="user", id=f"u{i % 3}"),
                target_type="tool",
                target_id="crm.x",
                outcome="success",
                details={"args_hash": f"h{i}"},
            ),
        )


async def test_audit_query_is_admin_only_and_paginates(client: httpx.AsyncClient, env: Env) -> None:
    await _seed_audit(env, 5)
    assert (await client.get("/v1/audit", headers=identity())).status_code == 403
    first = (await client.get("/v1/audit?limit=2", headers=ADMIN)).json()
    second = (await client.get(f"/v1/audit?limit=2&cursor={first['next_cursor']}", headers=ADMIN)).json()
    assert [r["seq"] for r in first["data"]] + [r["seq"] for r in second["data"]] == [5, 4, 3, 2]
    filtered = (await client.get("/v1/audit?action=tool.denied", headers=ADMIN)).json()
    assert {r["action"] for r in filtered["data"]} == {"tool.denied"}
    wide = await client.get("/v1/audit?from=2026-01-01T00:00:00Z&to=2026-03-01T00:00:00Z", headers=ADMIN)
    assert wide.status_code == 400 and wide.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_audit_exports_need_artifacts(client: httpx.AsyncClient) -> None:
    response = await client.post("/v1/audit/exports", json={}, headers=ADMIN)
    assert response.status_code == 501 and response.json()["error"]["code"] == "ARTIFACTS_DISABLED"
