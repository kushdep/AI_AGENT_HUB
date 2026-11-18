"""Guard inputs and outputs (LLD 15 section 3)."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, ClassVar, Literal, Protocol

from pydantic import BaseModel, Field

GuardName = Literal["size", "injection", "pii", "secrets", "topic", "schema"]
Action = Literal["allow", "warn", "flag", "redact", "truncate", "block"]
# Stronger actions win when the baseline and the agent configure the same guard.
ACTION_STRENGTH: dict[str, int] = {"allow": 0, "warn": 1, "flag": 2, "truncate": 3, "redact": 3, "block": 4}


class GuardStage(StrEnum):
    input = "input"
    tool_output = "tool_output"
    output = "output"


class Finding(BaseModel):
    guard: str
    category: str
    severity: Literal["low", "medium", "high"] = "medium"
    span: tuple[int, int] | None = None

    def public(self) -> dict[str, Any]:
        """Event and audit form: never the matched text."""
        return {"guard": self.guard, "category": self.category, "severity": self.severity}


class GuardResult(BaseModel):
    action: Literal["allow", "redact", "block"] = "allow"
    findings: list[Finding] = Field(default_factory=list)
    text: str | None = None
    user_message: str | None = None
    flags: list[str] = Field(default_factory=list)  # e.g. "prompt_injection" for the tool_result wrapper
    warnings: list[str] = Field(default_factory=list)

    @property
    def blocked(self) -> bool:
        return self.action == "block"


@dataclass(frozen=True)
class GuardConfig:
    name: str
    options: dict[str, Any] = field(default_factory=dict)

    @property
    def action(self) -> str | None:
        value = self.options.get("action")
        return str(value) if value is not None else None


@dataclass(frozen=True)
class GuardContext:
    tenant_id: str
    stage: GuardStage
    user_id: str | None = None
    agent_id: str | None = None
    run_id: str | None = None
    tool_name: str | None = None
    output_schema: dict[str, Any] | None = None


class Guard(Protocol):
    name: ClassVar[str]
    stages: ClassVar[frozenset[GuardStage]]

    async def check(self, text: str, ctx: GuardContext, config: GuardConfig) -> GuardResult: ...
