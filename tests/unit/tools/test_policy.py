"""Policy engine (LLD 11)."""

from __future__ import annotations

import itertools
from datetime import timedelta
from typing import Any

import fakeredis
import pytest

from agent_hub.audit.models import NullAudit
from agent_hub.common.time import utcnow
from agent_hub.common.tool_specs import ExecContext, SideEffect, ToolSource, ToolSpec, args_hash
from agent_hub.policy.engine import PolicyEngine
from agent_hub.policy.grant_token import GrantInvalid, GrantSigner
from agent_hub.policy.grants import constraint_holds
from agent_hub.policy.models import ArgConstraint, Caller, PolicySubject
from agent_hub.policy.quotas import ToolQuota, limit_for
from fakes import TENANT, FakeSettings
from fakes_tools import FakeGrantStore

KEY = "g1:" + "k" * 32
AGENT_ID = "agt_01aaaaaaaaaaaaaaaaaaaaaaaa"


def tool(name: str = "crm.update", effect: SideEffect = SideEffect.WRITE, **values: Any) -> ToolSpec:
    return ToolSpec(
        **{
            "id": "tsp_x",
            "tenant_id": TENANT,
            "name": name,
            "title": name,
            "description": "d",
            "source": ToolSource.NATIVE,
            "input_schema": {"type": "object", "additionalProperties": False},
            "side_effect": effect,
            "scopes": ["tools:invoke"],
            **values,
        }
    )


def subject(*roles: str, scopes: tuple[str, ...] = ("tools:invoke",)) -> PolicySubject:
    return PolicySubject(
        tenant_id=TENANT,
        user_id="u1",
        roles=frozenset(roles or ("hub.user",)),
        scopes=frozenset(scopes),
        client_app="crm",
    )


def agent(
    autonomy: Any = "supervised", offered: tuple[str, ...] = ("crm.update", "crm.delete", "crm.get")
) -> Caller:
    return Caller(
        kind="agent", run_id="run_1", agent_id=AGENT_ID, autonomy=autonomy, offered=frozenset(offered)
    )


DIRECT = Caller(kind="direct")


def engine(*grants: dict[str, Any], redis: Any = None, audit: Any = None, **settings: Any) -> PolicyEngine:
    return PolicyEngine(
        grants=FakeGrantStore(*grants),
        settings=FakeSettings(**settings),
        signer=GrantSigner(KEY),
        quota=ToolQuota(redis) if redis is not None else None,
        audit=audit,
    )


async def check(
    e: PolicyEngine, t: ToolSpec, args: dict[str, Any] | None = None, caller: Caller = DIRECT, **kw: Any
) -> Any:
    return await e.check(subject(), caller, t, args or {}, tool_call_id="tcl_1", **kw)


class TestSteps:
    async def test_unavailable_and_not_offered(self) -> None:
        e = engine({})
        assert (await check(e, tool(status="disabled"))).reason_code == "TOOL_NOT_AVAILABLE"
        assert (await check(e, tool(status="deprecated"))).reason_code == "TOOL_NOT_AVAILABLE"
        assert (await check(e, tool("crm.other"), caller=agent())).reason_code == "NOT_OFFERED"
        frozen = await check(e, tool(status="deprecated", effect=SideEffect.READ), caller=agent())
        assert frozen.effect == "allow"

    async def test_missing_scope(self) -> None:
        decision = await check(engine({}), tool(scopes=["crm:write"]))
        assert decision.reason_code == "MISSING_SCOPE"

    async def test_no_grant(self) -> None:
        assert (await check(engine(), tool(effect=SideEffect.READ))).reason_code == "NO_GRANT"

    async def test_deny_overrides_allow(self) -> None:
        e = engine({"tool_pattern": "crm.*"}, {"tool_pattern": "crm.update", "effect": "deny"})
        decision = await check(e, tool())
        assert decision.effect == "deny" and decision.reason_code == "GRANT_DENY"

    async def test_constraints(self) -> None:
        e = engine(
            {"tool_pattern": "crm.update", "constraints": [{"path": "/amount", "op": "lte", "value": 50000}]},
            approval_mode_direct="none",
        )
        assert (await check(e, tool(), {"amount": 40000})).effect == "allow"
        assert (await check(e, tool(), {"amount": 60000})).reason_code == "CONSTRAINT_VIOLATED"
        assert (await check(e, tool(), {})).reason_code == "CONSTRAINT_VIOLATED"

    async def test_expired_grant_and_caller_kinds(self) -> None:
        e = engine({"expires_at": utcnow() - timedelta(minutes=1)}, {"callers": ["agent"]})
        assert (await check(e, tool(effect=SideEffect.READ))).reason_code == "NO_GRANT"

    async def test_subject_types(self) -> None:
        for grant in (
            {"subject_type": "user", "subject": "u1"},
            {"subject_type": "client_app", "subject": "crm"},
            {"subject_type": "agent", "subject": AGENT_ID},
        ):
            caller = agent() if grant["subject_type"] == "agent" else DIRECT
            decision = await check(engine(grant), tool("crm.get", SideEffect.READ), caller=caller)
            assert decision.effect == "allow", grant

    async def test_confirmation_required_for_direct_destructive(self) -> None:
        e = engine({})
        assert (await check(e, tool(effect=SideEffect.DESTRUCTIVE))).reason_code == "CONFIRMATION_REQUIRED"
        confirmed = await check(e, tool(effect=SideEffect.DESTRUCTIVE), confirmed=True)
        assert confirmed.effect == "require_approval" and confirmed.reason_code == "DESTRUCTIVE_TOOL"

    async def test_direct_write_approval_modes(self) -> None:
        assert (await check(engine({}), tool())).effect == "allow"
        assert (
            await check(engine({}, approval_mode_direct="write_and_destructive"), tool())
        ).effect == "require_approval"

    async def test_requires_approval_always_beats_never_grant(self) -> None:
        e = engine({"approval": "never"})
        decision = await check(e, tool(requires_approval="always"))
        assert decision.effect == "require_approval" and decision.reason_code == "TOOL_REQUIRES_APPROVAL"

    async def test_grant_approval_always_and_never(self) -> None:
        assert (
            await check(engine({"approval": "always"}), tool(effect=SideEffect.READ))
        ).effect == "require_approval"
        supervised_write = await check(engine({"approval": "never"}), tool(), caller=agent())
        assert supervised_write.effect == "allow"
        destructive = await check(
            engine({"approval": "never"}), tool("crm.delete", SideEffect.DESTRUCTIVE), caller=agent()
        )
        assert destructive.effect == "require_approval"

    async def test_approved_recheck_skips_approval(self) -> None:
        decision = await check(
            engine({}), tool("crm.delete", SideEffect.DESTRUCTIVE), caller=agent(), approved=True
        )
        assert decision.effect == "allow" and decision.grant_token

    async def test_approver_roles_from_spec(self) -> None:
        decision = await check(engine({}), tool(approver_roles=["crm.manager"]), caller=agent())
        assert decision.approval_policy is not None and decision.approval_policy.approver_roles == [
            "crm.manager"
        ]

    async def test_denials_audited_for_writes_only(self) -> None:
        audit = NullAudit()
        e = engine(audit=audit)
        await check(e, tool())
        await check(e, tool("crm.get", SideEffect.READ))
        assert audit.actions() == ["tool.denied"]
        assert audit.events[0][1].details["args_hash"] == args_hash({})


@pytest.mark.parametrize(
    ("autonomy", "effect", "expected"),
    [
        ("read_only", SideEffect.READ, "allow"),
        ("read_only", SideEffect.WRITE, "deny"),
        ("read_only", SideEffect.DESTRUCTIVE, "deny"),
        ("supervised", SideEffect.READ, "allow"),
        ("supervised", SideEffect.WRITE, "require_approval"),
        ("supervised", SideEffect.DESTRUCTIVE, "require_approval"),
        ("autonomous_writes", SideEffect.WRITE, "allow"),
        ("autonomous_writes", SideEffect.DESTRUCTIVE, "require_approval"),
    ],
)
async def test_autonomy_matrix(autonomy: Any, effect: SideEffect, expected: str) -> None:
    decision = await check(engine({}), tool(effect=effect), caller=agent(autonomy))
    assert decision.effect == expected


async def test_no_grant_combination_lets_agent_run_destructive_without_approval() -> None:
    options = [
        {"approval": a, "callers": c, "effect": "allow"}
        for a, c in itertools.product(["inherit", "always", "never"], [["agent"], ["agent", "direct"]])
    ]
    for combo in itertools.combinations(options, 2):
        for autonomy in ("read_only", "supervised", "autonomous_writes"):
            decision = await check(
                engine(*combo), tool("crm.delete", SideEffect.DESTRUCTIVE), caller=agent(autonomy)
            )
            assert decision.effect != "allow"


class TestQuota:
    async def test_rate_limited(self) -> None:
        redis = fakeredis.FakeAsyncRedis()
        e = engine({}, redis=redis, tool_rate_limits={"crm.*": 2})
        results = [(await check(e, tool(effect=SideEffect.READ))).effect for _ in range(3)]
        assert results == ["allow", "allow", "deny"]

    async def test_fail_modes(self) -> None:
        class Broken:
            def pipeline(self, **_: Any) -> Any:
                raise ConnectionError("down")

        e = engine({}, redis=Broken())
        read = await check(e, tool(effect=SideEffect.READ))
        assert read.effect == "allow" and read.warning == "quota_unavailable"
        assert (await check(e, tool())).reason_code == "DEPENDENCY_UNAVAILABLE"

    def test_limit_lookup(self) -> None:
        limits = {"*": 600, "web.*": 100, "web.fetch": 10}
        assert (
            limit_for(limits, "web.fetch"),
            limit_for(limits, "web.search"),
            limit_for(limits, "x.y"),
        ) == (10, 100, 600)


@pytest.mark.parametrize(
    ("op", "value", "actual", "holds"),
    [
        ("eq", "a", "a", True),
        ("neq", "a", "b", True),
        ("in", [1, 2], 2, True),
        ("not_in", [1, 2], 2, False),
        ("lte", 5, 5, True),
        ("gte", 5, 4, False),
        ("lte", 5, True, False),
        ("regex", r"OPP-\d+", "OPP-12", True),
        ("regex", r"OPP-\d+", "xOPP-12", False),
        ("max_len", 3, "abcd", False),
    ],
)
def test_constraint_ops(op: Any, value: Any, actual: Any, holds: bool) -> None:
    assert constraint_holds(ArgConstraint(path="/v", op=op, value=value), {"v": actual}) is holds


class TestGrantToken:
    def make(self, signer: GrantSigner, **overrides: Any) -> str:
        values = {
            "tenant_id": TENANT,
            "tool_call_id": "tcl_1",
            "tool": "web.search",
            "version": 1,
            "args_hash": "a" * 64,
            "exec_context_hash": ExecContext().hash(),
            "effect": "read",
            "ttl_s": 60,
        }
        return signer.sign(**{**values, **overrides})

    def test_round_trip_and_rotation(self) -> None:
        old = GrantSigner("g0:" + "o" * 32)
        token = self.make(old)
        rotated = GrantSigner(f"g1:{'n' * 32},g0:{'o' * 32}")
        claims = rotated.verify(token)
        assert claims.effect == "read" and claims.exec_context_hash == ExecContext().hash()

    def test_tampered_payload(self) -> None:
        signer = GrantSigner(KEY)
        version, _body, mac = self.make(signer).split(".")
        other_body = self.make(signer, args_hash="b" * 64).split(".")[1]
        with pytest.raises(GrantInvalid, match="signature"):
            signer.verify(f"{version}.{other_body}.{mac}")
        with pytest.raises(GrantInvalid, match="malformed"):
            signer.verify("garbage")

    def test_expired(self) -> None:
        signer = GrantSigner(KEY)
        with pytest.raises(GrantInvalid, match="expired"):
            signer.verify(self.make(signer, ttl_s=-5))

    def test_unknown_key(self) -> None:
        token = self.make(GrantSigner("g9:" + "z" * 32))
        with pytest.raises(GrantInvalid, match="signature"):
            GrantSigner(KEY).verify(token)


async def test_effect_classifier_bounds() -> None:
    def classify(t: ToolSpec, args: dict[str, Any]) -> SideEffect:
        return SideEffect(args["fx"])

    e = PolicyEngine(
        grants=FakeGrantStore({}),
        settings=FakeSettings(),
        signer=GrantSigner(KEY),
        quota=None,
        classifier=classify,
    )
    browser = tool("web.browser", SideEffect.WRITE, effect_classifier="x:y")
    read = await e.check(subject(), DIRECT, browser, {"fx": "read"}, tool_call_id="t")
    assert read.effect == "allow" and read.effect_class == SideEffect.READ
    too_high = await e.check(subject(), DIRECT, browser, {"fx": "destructive"}, tool_call_id="t")
    assert too_high.reason_code == "EFFECT_CLASS_INVALID"
    claims = GrantSigner(KEY).verify(read.grant_token or "")
    assert claims.effect == "read"


async def test_catalog_filter() -> None:
    e = engine(
        {"tool_pattern": "crm.*"},
        {"tool_pattern": "crm.secret", "effect": "deny"},
        {"tool_pattern": "web.*", "callers": ["agent"]},
    )
    tools = [
        tool("crm.update"),
        tool("crm.secret"),
        tool("web.search"),
        tool("crm.delete", SideEffect.DESTRUCTIVE),
    ]
    visible = await e.filter_catalog(subject(), tools)
    hints = {t.name: h for t, h in visible}
    assert set(hints) == {"crm.update", "crm.delete"}
    assert hints["crm.delete"].confirm_required and hints["crm.delete"].approval == "always"
    assert hints["crm.update"].approval == "never"
