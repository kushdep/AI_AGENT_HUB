"""PolicyEngine.check and catalog filtering (LLD 11 section 4)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Literal, Protocol

from agent_hub.audit.models import AuditActor, AuditEmitter, AuditEvent
from agent_hub.common.cache import TTLCache
from agent_hub.common.specs import TenantSettings
from agent_hub.common.tool_specs import ExecContext, SideEffect, ToolSpec, args_hash
from agent_hub.observability.logging import get_logger
from agent_hub.policy import grants as g
from agent_hub.policy.autonomy import autonomy_rule, direct_needs_approval
from agent_hub.policy.grant_token import GrantSigner
from agent_hub.policy.models import ApprovalPolicy, Caller, CatalogHint, Decision, PolicySubject
from agent_hub.policy.quotas import ToolQuota, limit_for
from agent_hub.store.records import GrantRecord

DEFAULT_APPROVER_ROLES = ["hub.approver"]
GRANT_SLACK_S = 60
log = get_logger(__name__)

EffectClassifier = Callable[[ToolSpec, dict[str, Any]], SideEffect | None]


class GrantSource(Protocol):
    async def list_active(self, tenant_id: str) -> list[GrantRecord]: ...


class SettingsSource(Protocol):
    async def get(self, tenant_id: str) -> TenantSettings: ...


def _deny(reason: str, message: str, **extra: Any) -> Decision:
    return Decision(effect="deny", reason_code=reason, message=message, **extra)


class PolicyEngine:
    def __init__(
        self,
        *,
        grants: GrantSource,
        settings: SettingsSource,
        signer: GrantSigner,
        quota: ToolQuota | None,
        classifier: EffectClassifier | None = None,
        audit: AuditEmitter | None = None,
        grant_ttl_s: float = 30,
    ) -> None:
        self._grants = grants
        self._settings = settings
        self._signer = signer
        self._quota = quota
        self._classifier = classifier
        self._audit = audit
        self._cache: TTLCache[str, list[GrantRecord]] = TTLCache(2048, grant_ttl_s)

    def invalidate(self, tenant_id: str) -> None:
        self._cache.pop(tenant_id)

    async def _tenant_grants(self, tenant_id: str) -> list[GrantRecord]:
        cached = self._cache.get(tenant_id)
        if cached is None:
            cached = await self._grants.list_active(tenant_id)
            self._cache.put(tenant_id, cached)
        return cached

    def classify(self, tool: ToolSpec, args: dict[str, Any]) -> SideEffect:
        return classify_effect(self._classifier, tool, args)

    def issue_grant(
        self, tenant_id: str, tool_call_id: str, tool: ToolSpec, ah: str, xh: str, effect: SideEffect
    ) -> str:
        return self._signer.sign(
            tenant_id=tenant_id,
            tool_call_id=tool_call_id,
            tool=tool.name,
            version=tool.version,
            args_hash=ah,
            exec_context_hash=xh,
            effect=effect.value,
            ttl_s=tool.timeout_ms / 1000 + GRANT_SLACK_S,
        )

    async def check(
        self,
        subject: PolicySubject,
        caller: Caller,
        tool: ToolSpec,
        args: dict[str, Any],
        *,
        tool_call_id: str,
        exec_context: ExecContext | None = None,
        confirmed: bool = False,
        approved: bool = False,
        request_id: str | None = None,
    ) -> Decision:
        decision = await self._decide(
            subject, caller, tool, args, tool_call_id, exec_context or ExecContext(), confirmed, approved
        )
        if decision.effect != "allow" and self._audit is not None:
            effect = decision.effect_class or tool.side_effect
            if decision.effect == "deny" and effect != SideEffect.READ:
                await self._emit(subject, caller, tool, args, decision, tool_call_id, request_id)
        return decision

    async def _emit(
        self,
        subject: PolicySubject,
        caller: Caller,
        tool: ToolSpec,
        args: dict[str, Any],
        decision: Decision,
        tool_call_id: str,
        request_id: str | None,
    ) -> None:
        assert self._audit is not None
        actor = AuditActor(
            type="agent" if caller.kind == "agent" else "user",
            id=caller.agent_id if caller.kind == "agent" and caller.agent_id else subject.user_id,
            roles=sorted(subject.roles),
            client_app=subject.client_app,
        )
        await self._audit.emit(
            subject.tenant_id,
            AuditEvent(
                action="tool.denied",
                actor=actor,
                target_type="tool",
                target_id=tool.name,
                outcome="denied",
                reason_code=decision.reason_code,
                request_id=request_id,
                run_id=caller.run_id,
                details={
                    "tool_call_id": tool_call_id,
                    "args_hash": args_hash(args),
                    "matched_grant_id": decision.matched_grant_id,
                    "caller": caller.kind,
                },
            ),
        )

    async def _decide(
        self,
        subject: PolicySubject,
        caller: Caller,
        tool: ToolSpec,
        args: dict[str, Any],
        tool_call_id: str,
        exec_context: ExecContext,
        confirmed: bool,
        approved: bool,
    ) -> Decision:
        frozen = caller.kind == "agent" and caller.offered is not None and tool.name in caller.offered
        if tool.status == "disabled" or (tool.status == "deprecated" and not frozen):
            return _deny("TOOL_NOT_AVAILABLE", f"{tool.name} is not available.")
        if caller.kind == "agent" and (caller.offered is None or tool.name not in caller.offered):
            return _deny("NOT_OFFERED", f"{tool.name} is not offered to this agent.")
        if not set(tool.scopes) <= subject.scopes:
            missing = sorted(set(tool.scopes) - subject.scopes)
            return _deny("MISSING_SCOPE", f"Missing scope: {', '.join(missing)}.")
        try:
            effect = self.classify(tool, args)
        except ValueError:
            return _deny("EFFECT_CLASS_INVALID", "The tool reported an invalid effect class.")

        try:
            tenant_grants = await self._tenant_grants(subject.tenant_id)
            settings = await self._settings.get(subject.tenant_id)
        except Exception:
            log.exception("policy_load_failed", tenant_id=subject.tenant_id)
            return _deny("POLICY_UNAVAILABLE", "Policy could not be evaluated.", effect_class=effect)
        matching = g.applicable(tenant_grants, subject, caller, tool.name)
        outcome = g.evaluate(matching, args)
        if outcome.denied_by is not None:
            return _deny(
                "GRANT_DENY",
                "A grant denies this call.",
                matched_grant_id=outcome.denied_by.id,
                effect_class=effect,
            )
        if not outcome.allowed:
            reason = "CONSTRAINT_VIOLATED" if outcome.pattern_only else "NO_GRANT"
            message = (
                "Arguments violate the grant constraints."
                if outcome.pattern_only
                else "No grant allows this call."
            )
            return _deny(reason, message, effect_class=effect)
        matched = outcome.matched
        assert matched is not None

        if caller.kind == "direct" and effect == SideEffect.DESTRUCTIVE and not confirmed:
            return _deny(
                "CONFIRMATION_REQUIRED", "Destructive tools need confirm: true.", effect_class=effect
            )
        if caller.kind == "agent" and autonomy_rule(caller.autonomy, effect) == "deny":
            return _deny("AUTONOMY_READ_ONLY", "This agent may only use read tools.", effect_class=effect)

        warning: str | None = None
        if self._quota is not None:
            try:
                ok, _ = await self._quota.consume(
                    subject.tenant_id, tool.name, limit_for(settings.tool_rate_limits, tool.name)
                )
            except Exception:
                fail_closed = settings.quota_fail_mode == "closed" or (
                    settings.quota_fail_mode == "closed_for_writes" and effect != SideEffect.READ
                )
                if fail_closed:
                    return _deny("DEPENDENCY_UNAVAILABLE", "Quota service unavailable.", effect_class=effect)
                ok, warning = True, "quota_unavailable"
            if not ok:
                return _deny("RATE_LIMITED", "Tool quota exceeded.", effect_class=effect)

        if not approved:
            approval_reason = self._approval_reason(caller, tool, effect, outcome.allowed, settings)
            if approval_reason is not None:
                return Decision(
                    effect="require_approval",
                    reason_code=approval_reason,
                    message="This call needs approval.",
                    matched_grant_id=matched.id,
                    effect_class=effect,
                    approval_policy=ApprovalPolicy(
                        approver_roles=tool.approver_roles or DEFAULT_APPROVER_ROLES,
                        reason_code=approval_reason,
                    ),
                    warning=warning,
                )
        token = self.issue_grant(
            subject.tenant_id, tool_call_id, tool, args_hash(args), exec_context.hash(), effect
        )
        return Decision(
            effect="allow",
            reason_code="ALLOWED",
            message="Allowed.",
            matched_grant_id=matched.id,
            grant_token=token,
            effect_class=effect,
            warning=warning,
        )

    @staticmethod
    def _approval_reason(
        caller: Caller,
        tool: ToolSpec,
        effect: SideEffect,
        allows: list[GrantRecord],
        settings: TenantSettings,
    ) -> str | None:
        if tool.requires_approval == "always":
            return "TOOL_REQUIRES_APPROVAL"
        if any(a.approval == "always" for a in allows):
            return "GRANT_REQUIRES_APPROVAL"
        if caller.kind == "agent":
            needed = autonomy_rule(caller.autonomy, effect) == "approval"
            reason = "DESTRUCTIVE_TOOL" if effect == SideEffect.DESTRUCTIVE else "AUTONOMY_SUPERVISED"
        else:
            needed = direct_needs_approval(settings.approval_mode_direct, effect)
            reason = "DESTRUCTIVE_TOOL" if effect == SideEffect.DESTRUCTIVE else "DIRECT_WRITE_APPROVAL"
        if not needed:
            return None
        if effect != SideEffect.DESTRUCTIVE and any(a.approval == "never" for a in allows):
            return None
        return reason

    async def filter_catalog(
        self, subject: PolicySubject, tools: list[ToolSpec]
    ) -> list[tuple[ToolSpec, CatalogHint]]:
        """Tools with the required scopes and at least one direct-caller allow grant (LLD 13 section 3.1)."""
        caller = Caller(kind="direct")
        try:
            tenant_grants = await self._tenant_grants(subject.tenant_id)
            settings = await self._settings.get(subject.tenant_id)
        except Exception:
            log.exception("policy_load_failed", tenant_id=subject.tenant_id)
            return []
        visible = []
        for tool in tools:
            if tool.status != "active" or not set(tool.scopes) <= subject.scopes:
                continue
            matching = g.applicable(tenant_grants, subject, caller, tool.name)
            if any(m.effect == "deny" and not m.constraints for m in matching):
                continue
            allows = [m for m in matching if m.effect == "allow"]
            if not allows:
                continue
            visible.append((tool, self._hint(tool, allows, settings)))
        return visible

    @staticmethod
    def _hint(tool: ToolSpec, allows: list[GrantRecord], settings: TenantSettings) -> CatalogHint:
        destructive = tool.side_effect == SideEffect.DESTRUCTIVE
        approval: Literal["never", "conditional", "always"]
        if tool.requires_approval == "always" or all(a.approval == "always" for a in allows):
            approval = "always"
        elif direct_needs_approval(settings.approval_mode_direct, tool.side_effect):
            never = not destructive and all(a.approval == "never" for a in allows)
            approval = "never" if never else "always"
        elif any(a.approval == "always" or a.constraints for a in allows) or tool.effect_classifier:
            approval = "conditional"
        else:
            approval = "never"
        return CatalogHint(
            allowed=True,
            approval=approval,
            confirm_required=destructive,
            sync_timeout_ms=tool.sync_timeout_ms,
        )


def classify_effect(classifier: EffectClassifier | None, tool: ToolSpec, args: dict[str, Any]) -> SideEffect:
    """The call's effect class; a classifier may never exceed the declared ``side_effect``."""
    if tool.effect_classifier and classifier is not None:
        effect = classifier(tool, args)
        if effect is not None:
            if effect.rank > tool.side_effect.rank:
                raise ValueError(f"classifier for {tool.name} returned {effect} above {tool.side_effect}")
            return effect
    return tool.side_effect


def classifier_from(registry: Mapping[str, Callable[[dict[str, Any]], SideEffect]]) -> EffectClassifier:
    def classify(tool: ToolSpec, args: dict[str, Any]) -> SideEffect | None:
        func = registry.get(tool.name)
        return func(args) if func is not None else None

    return classify
