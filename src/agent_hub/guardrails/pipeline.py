"""GuardPipeline: baseline plus agent guards per stage; blocks short-circuit, redactions compose (LLD 15)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from typing import Any

from agent_hub.audit.models import AuditActor, AuditEmitter, AuditEvent
from agent_hub.common.specs import GuardrailsSpec
from agent_hub.guardrails.guards import BLOCKED_MESSAGE, BUILTIN_GUARDS
from agent_hub.guardrails.models import (
    ACTION_STRENGTH,
    Guard,
    GuardConfig,
    GuardContext,
    GuardResult,
    GuardStage,
)
from agent_hub.observability import metrics
from agent_hub.observability.logging import get_logger

log = get_logger(__name__)
GUARD_TIMEOUT_S = 0.5


def parse_guards(items: list[dict[str, Any]]) -> list[GuardConfig]:
    configs = []
    for item in items:
        ((name, options),) = item.items()
        configs.append(GuardConfig(name=name, options=dict(options or {})))
    return configs


def _stronger(a: str | None, b: str | None) -> str | None:
    if a is None or b is None:
        return a or b
    return a if ACTION_STRENGTH.get(a, 0) >= ACTION_STRENGTH.get(b, 0) else b


def merge_stage(baseline: list[GuardConfig], agent: list[GuardConfig]) -> list[GuardConfig]:
    """Baseline guards first; an agent entry for the same guard merges in and keeps the stronger action."""
    merged: dict[str, GuardConfig] = {c.name: c for c in baseline}
    order = [c.name for c in baseline]
    for config in agent:
        base = merged.get(config.name)
        if base is None:
            merged[config.name] = config
            order.append(config.name)
            continue
        options = {**base.options, **config.options}
        action = _stronger(base.action, config.action)
        if action is not None:
            options["action"] = action
        if "blocked" in base.options or "blocked" in config.options:
            options["blocked"] = sorted(
                {*base.options.get("blocked", []), *config.options.get("blocked", [])}
            )
        merged[config.name] = GuardConfig(config.name, options)
    return [merged[name] for name in order]


def baseline_violations(agent: GuardrailsSpec | None, baseline: GuardrailsSpec | None) -> list[str]:
    """Publish-time check: agents may add or tighten guards but not remove or weaken baseline guards."""
    if baseline is None:
        return []
    errors = []
    agent_spec = agent or GuardrailsSpec()
    for stage in GuardStage:
        mine = {c.name: c for c in parse_guards(getattr(agent_spec, stage.value))}
        for required in parse_guards(getattr(baseline, stage.value)):
            have = mine.get(required.name)
            if have is None:
                errors.append(f"guardrails.{stage.value} must include baseline guard '{required.name}'")
            elif ACTION_STRENGTH.get(have.action or "", 99) < ACTION_STRENGTH.get(required.action or "", 0):
                errors.append(f"guardrails.{stage.value}.{required.name} weakens the baseline action")
    if baseline.on_error == "block" and agent_spec.on_error == "allow":
        errors.append("guardrails.on_error cannot be relaxed below the baseline")
    return errors


class GuardPipeline:
    def __init__(
        self,
        agent: GuardrailsSpec | None,
        baseline: GuardrailsSpec | None = None,
        *,
        guards: Mapping[str, Guard] | None = None,
        audit: AuditEmitter | None = None,
        timeout_s: float = GUARD_TIMEOUT_S,
    ) -> None:
        agent = agent or GuardrailsSpec()
        self._stages = {
            stage: merge_stage(
                parse_guards(getattr(baseline, stage.value)) if baseline else [],
                parse_guards(getattr(agent, stage.value)),
            )
            for stage in GuardStage
        }
        self.on_error = "block" if (baseline and baseline.on_error == "block") else agent.on_error
        if guards is None:
            from agent_hub.plugins import discover

            installed = {name: factory() for name, factory in discover("guards").items()}
            if installed.keys() & BUILTIN_GUARDS.keys():
                raise ValueError("Guard plugins cannot replace built-in guards")
            guards = {**BUILTIN_GUARDS, **installed}
        self._guards: Mapping[str, Guard] = guards
        self._audit = audit
        self._timeout_s = timeout_s

    def configured(self, stage: GuardStage) -> list[GuardConfig]:
        return list(self._stages[stage])

    @property
    def can_block_output(self) -> bool:
        """Output guards that block need ``stream_mode: buffered`` (LLD 15 section 5.2)."""
        return any(
            c.name in ("topic", "schema") or c.action == "block" for c in self._stages[GuardStage.output]
        )

    async def run(self, stage: GuardStage, text: str, ctx: GuardContext) -> GuardResult:
        combined = GuardResult(text=text)
        current = text
        for config in self._stages[stage]:
            guard = self._guards.get(config.name)
            if guard is None or stage not in guard.stages:
                if self.on_error == "block":
                    return GuardResult(
                        action="block", user_message=BLOCKED_MESSAGE, warnings=["unknown_guard"]
                    )
                continue
            started = time.monotonic()
            try:
                result = await asyncio.wait_for(guard.check(current, ctx, config), self._timeout_s)
            except Exception as exc:
                metrics.guard_errors_total.inc()
                log.warning("guard_failed", guard=config.name, stage=stage.value, error=type(exc).__name__)
                combined.warnings.append(f"guard_error:{config.name}")
                if self.on_error == "block":
                    return await self._blocked(combined, ctx, config.name, BLOCKED_MESSAGE)
                continue
            finally:
                metrics.guard_seconds.labels(config.name).observe(time.monotonic() - started)
            if result.findings:
                metrics.guard_findings_total.labels(config.name, stage.value, result.action).inc(
                    len(result.findings)
                )
            combined.findings.extend(result.findings)
            combined.flags.extend(f for f in result.flags if f not in combined.flags)
            combined.warnings.extend(result.warnings)
            if result.action == "block":
                return await self._blocked(combined, ctx, config.name, result.user_message or BLOCKED_MESSAGE)
            if result.action == "redact" and result.text is not None:
                current = result.text
                combined.action = "redact"
        combined.text = current
        return combined

    async def _blocked(
        self, combined: GuardResult, ctx: GuardContext, guard: str, message: str
    ) -> GuardResult:
        combined.action = "block"
        combined.text = None
        combined.user_message = message
        if self._audit is not None:
            await self._audit.emit(
                ctx.tenant_id,
                AuditEvent(
                    action="guardrail.blocked",
                    actor=AuditActor(type="agent", id=ctx.agent_id)
                    if ctx.agent_id
                    else AuditActor(type="system", id="guardrails"),
                    target_type="run" if ctx.run_id else "guardrail",
                    target_id=ctx.run_id or guard,
                    outcome="denied",
                    reason_code=guard.upper(),
                    run_id=ctx.run_id,
                    details={
                        "stage": ctx.stage.value,
                        "guard": guard,
                        "tool": ctx.tool_name,
                        "findings": [f.public() for f in combined.findings[:20]],
                    },
                ),
            )
        return combined
