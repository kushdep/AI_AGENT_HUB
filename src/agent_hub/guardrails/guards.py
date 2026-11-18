"""Built-in guards (LLD 15 section 3.1)."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import ClassVar

from jsonschema import Draft202012Validator

from agent_hub.guardrails import patterns
from agent_hub.guardrails.models import Finding, GuardConfig, GuardContext, GuardResult, GuardStage

MAX_INPUT_CHARS = 32000
MAX_TOOL_OUTPUT_CHARS = 64000
TRUNCATED_MARK = "\n[truncated]"
BLOCKED_MESSAGE = "I can't help with that request."


def redact_spans(text: str, spans: Iterable[tuple[int, int, str]]) -> str:
    """Replace each span with ``[CATEGORY]``; overlapping spans keep the earliest, longest match."""
    out, cursor = [], 0
    for start, end, category in sorted(spans, key=lambda s: (s[0], -(s[1] - s[0]))):
        if start < cursor:
            continue
        out.append(text[cursor:start])
        out.append(f"[{category.upper()}]")
        cursor = end
    out.append(text[cursor:])
    return "".join(out)


def _result(
    action: str, findings: list[Finding], text: str, spans: list[tuple[int, int, str]], **kw: object
) -> GuardResult:
    if not findings:
        return GuardResult()
    if action == "block":
        return GuardResult(action="block", findings=findings, user_message=BLOCKED_MESSAGE)
    if action == "redact":
        return GuardResult(action="redact", findings=findings, text=redact_spans(text, spans))
    return GuardResult(findings=findings, **kw)  # type: ignore[arg-type]


class SizeGuard:
    name: ClassVar[str] = "size"
    stages: ClassVar[frozenset[GuardStage]] = frozenset({GuardStage.input, GuardStage.tool_output})

    async def check(self, text: str, ctx: GuardContext, config: GuardConfig) -> GuardResult:
        if ctx.stage == GuardStage.input:
            limit = int(config.options.get("max_chars", MAX_INPUT_CHARS))
            default = "block"
        else:
            limit = int(config.options.get("max_chars", MAX_TOOL_OUTPUT_CHARS))
            default = "truncate"
        if len(text) <= limit:
            return GuardResult()
        finding = Finding(guard=self.name, category="too_long", severity="low")
        if (config.action or default) == "block":
            return GuardResult(action="block", findings=[finding], user_message="The message is too long.")
        return GuardResult(action="redact", findings=[finding], text=text[:limit] + TRUNCATED_MARK)


class InjectionGuard:
    name: ClassVar[str] = "injection"
    stages: ClassVar[frozenset[GuardStage]] = frozenset({GuardStage.input, GuardStage.tool_output})

    async def check(self, text: str, ctx: GuardContext, config: GuardConfig) -> GuardResult:
        findings = [
            Finding(guard=self.name, category=d.category, severity=d.severity, span=span)
            for d in patterns.INJECTION
            for span in d.finditer(text)
        ]
        findings += [
            Finding(guard=self.name, category="encoded_payload", severity="high", span=span)
            for span in patterns.encoded_injection(text)
        ]
        if not findings:
            return GuardResult()
        action = config.action or ("flag" if ctx.stage == GuardStage.tool_output else "warn")
        if action == "block":
            return GuardResult(action="block", findings=findings, user_message=BLOCKED_MESSAGE)
        if action == "flag":
            return GuardResult(findings=findings, flags=["prompt_injection"])
        return GuardResult(findings=findings, warnings=["possible_prompt_injection"])


class PiiGuard:
    name: ClassVar[str] = "pii"
    stages: ClassVar[frozenset[GuardStage]] = frozenset({GuardStage.input, GuardStage.output})

    async def check(self, text: str, ctx: GuardContext, config: GuardConfig) -> GuardResult:
        wanted = {str(e) for e in config.options.get("entities") or patterns.DEFAULT_PII_ENTITIES}
        entities = [e for e in patterns.PII_PRIORITY if e in wanted]
        findings: list[Finding] = []
        spans: list[tuple[int, int, str]] = []
        for entity in entities:
            detector = patterns.PII[entity]
            for start, end in detector.finditer(text):
                if any(start < e and s < end for s, e, _ in spans):
                    continue
                findings.append(
                    Finding(guard=self.name, category=entity, severity=detector.severity, span=(start, end))
                )
                spans.append((start, end, entity))
        action = config.action or ("redact" if ctx.stage == GuardStage.output else "allow")
        return _result(action, findings, text, spans)


class SecretsGuard:
    name: ClassVar[str] = "secrets"
    stages: ClassVar[frozenset[GuardStage]] = frozenset({GuardStage.tool_output, GuardStage.output})

    async def check(self, text: str, ctx: GuardContext, config: GuardConfig) -> GuardResult:
        findings: list[Finding] = []
        spans: list[tuple[int, int, str]] = []
        for detector in patterns.SECRETS:
            for start, end in detector.finditer(text):
                findings.append(
                    Finding(guard=self.name, category=detector.category, severity="high", span=(start, end))
                )
                spans.append((start, end, "secret"))
        for start, end in patterns.assignment_spans(text):
            findings.append(
                Finding(
                    guard=self.name, category="high_entropy_assignment", severity="high", span=(start, end)
                )
            )
            spans.append((start, end, "secret"))
        return _result(config.action or "redact", findings, text, spans)


# R1 keyword lists for common blocked topics; tenants add their own with ``keywords``.
TOPIC_KEYWORDS: dict[str, tuple[str, ...]] = {
    "medical_advice": ("diagnose", "diagnosis", "prescription", "dosage", "should i take", "medication for"),
    "legal_advice": ("legal advice", "sue ", "lawsuit", "is it legal", "my lawyer"),
    "financial_advice": ("which stock", "should i invest", "investment advice", "buy shares"),
    "self_harm": ("kill myself", "suicide", "self harm", "self-harm"),
}


class TopicGuard:
    name: ClassVar[str] = "topic"
    stages: ClassVar[frozenset[GuardStage]] = frozenset({GuardStage.input, GuardStage.output})

    async def check(self, text: str, ctx: GuardContext, config: GuardConfig) -> GuardResult:
        lowered = text.lower()
        findings: list[Finding] = []
        custom = {
            str(k): tuple(str(w).lower() for w in v)
            for k, v in (config.options.get("keywords") or {}).items()
        }
        for topic in config.options.get("blocked") or []:
            words = custom.get(topic) or TOPIC_KEYWORDS.get(topic, ())
            if any(w in lowered for w in words):
                findings.append(Finding(guard=self.name, category=str(topic), severity="medium"))
        if not findings:
            return GuardResult()
        if (config.action or "block") == "block":
            message = config.options.get("message") or BLOCKED_MESSAGE
            return GuardResult(action="block", findings=findings, user_message=str(message))
        return GuardResult(findings=findings, warnings=["blocked_topic"])


class SchemaGuard:
    name: ClassVar[str] = "schema"
    stages: ClassVar[frozenset[GuardStage]] = frozenset({GuardStage.output})

    async def check(self, text: str, ctx: GuardContext, config: GuardConfig) -> GuardResult:
        schema = config.options.get("schema") or ctx.output_schema
        if not schema:
            return GuardResult()
        try:
            value = json.loads(text)
        except ValueError:
            category = "not_json"
        else:
            errors = list(Draft202012Validator(schema).iter_errors(value))
            if not errors:
                return GuardResult()
            category = "schema_mismatch"
        return GuardResult(
            action="block",
            findings=[Finding(guard=self.name, category=category, severity="medium")],
            user_message="The answer did not match the expected format.",
        )


BUILTIN_GUARDS = {
    g.name: g
    for g in (SizeGuard(), InjectionGuard(), PiiGuard(), SecretsGuard(), TopicGuard(), SchemaGuard())
}
