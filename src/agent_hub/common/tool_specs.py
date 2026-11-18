"""Tool Spec model (LLD 10 section 3.1, LLD 91 section 3).

Lives in ``common`` because the Policy Engine, the registry, the executor and the graphs all read it,
and ``tools`` depends on ``policy`` (LLD 00 module rules).
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from agent_hub.common.jsonutil import canonical_json, sha256_hex

TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")
TOOL_REF_RE = re.compile(r"^(?P<name>[a-z][a-z0-9_]*(\.[a-z0-9_*]+)+)(@(?P<version>[0-9]+))?$")
CREDENTIAL_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
CREDENTIAL_PATTERN_RE = re.compile(r"^[a-z][a-z0-9_]{0,61}\*$")
MAX_NAME_LEN = 64
DEFAULT_MAX_RESPONSE_BYTES = 5 * 1024 * 1024


class SideEffect(StrEnum):
    READ = "read"
    WRITE = "write"
    DESTRUCTIVE = "destructive"

    @property
    def rank(self) -> int:
        return {"read": 0, "write": 1, "destructive": 2}[self.value]


class ToolSource(StrEnum):
    NATIVE = "native"
    MCP = "mcp"
    OPENAPI = "openapi"
    PLUGIN = "plugin"


ApprovalHint = Literal["never", "policy", "always"]
CAPABILITY_FIELDS = ("retry_owner", "interruptible", "runtime", "max_response_bytes", "effect_classifier")


class ToolSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = ""
    tenant_id: str | None = None
    name: str
    version: int = 1
    title: str
    description: str = Field(max_length=1024)
    source: ToolSource
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None = None
    side_effect: SideEffect
    requires_approval: ApprovalHint = "policy"
    scopes: list[str] = Field(default_factory=list)
    timeout_ms: int = Field(default=15000, ge=100, le=300000)
    idempotent: bool = False
    sync_timeout_ms: int = Field(default=25000, ge=1000, le=28000)
    max_concurrency: int | None = Field(default=None, ge=1)
    redact_paths: list[str] = Field(default_factory=list)
    approver_roles: list[str] | None = None
    tags: list[str] = Field(default_factory=list)
    credential_refs: list[str] = Field(default_factory=list)
    source_config: dict[str, Any] = Field(default_factory=dict)
    status: Literal["active", "deprecated", "disabled"] = "active"
    retry_owner: Literal["executor", "tool"] = "executor"
    interruptible: bool = False
    runtime: Literal["in_process", "isolated"] = "in_process"
    max_response_bytes: int | None = Field(default=None, ge=1024, le=52_428_800)
    effect_classifier: str | None = None
    schema_hash: str = ""

    def hash_material(self) -> dict[str, Any]:
        """Everything that changes behavior; a different hash means a new version (LLD 10 section 3.1)."""
        return self.model_dump(
            mode="json", exclude={"id", "tenant_id", "version", "status", "schema_hash", "tags"}
        )

    def compute_schema_hash(self) -> str:
        return sha256_hex(canonical_json(self.hash_material()))

    def with_hash(self) -> ToolSpec:
        return self.model_copy(update={"schema_hash": self.compute_schema_hash()})

    @property
    def effective_max_response_bytes(self) -> int:
        return self.max_response_bytes or DEFAULT_MAX_RESPONSE_BYTES

    def allows_credential(self, name: str) -> bool:
        """Exact names, or a prefix pattern such as ``web_*`` (native tools only)."""
        for ref in self.credential_refs:
            if ref.endswith("*"):
                if name.startswith(ref[:-1]) and CREDENTIAL_NAME_RE.match(name):
                    return True
            elif ref == name:
                return True
        return False

    @property
    def ref(self) -> str:
        return f"{self.name}@{self.version}"


class ExecContext(BaseModel):
    """Server-authored execution options (LLD 12 section 3.1); never from model output or client args."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: str | None = None
    cache: Literal["use", "bypass"] = "use"

    def wire(self) -> dict[str, Any]:
        """Only non-default fields, so an empty context is ``{}``."""
        return self.model_dump(exclude_defaults=True)

    def hash(self) -> str:
        return sha256_hex(canonical_json(self.wire()))


def args_hash(args: dict[str, Any]) -> str:
    return sha256_hex(canonical_json(args))


class ToolRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    version: int | None = None

    @property
    def is_pattern(self) -> bool:
        return "*" in self.name

    @classmethod
    def parse(cls, raw: str) -> ToolRef:
        match = TOOL_REF_RE.match(raw)
        if match is None:
            raise ValueError(f"invalid tool ref {raw!r}")
        version = match.group("version")
        return cls(name=match.group("name"), version=int(version) if version else None)

    def matches(self, name: str) -> bool:
        return tool_pattern_matches(self.name, name)


def tool_pattern_matches(pattern: str, name: str) -> bool:
    """``*`` matches everything; ``crm.*`` matches ``crm.x`` and ``crm.x.y``; otherwise exact."""
    if pattern == "*":
        return True
    if pattern.endswith(".*"):
        return name.startswith(pattern[:-1])
    if "*" in pattern:
        regex = "^" + re.escape(pattern).replace(r"\*", "[a-z0-9_]*") + "$"
        return re.match(regex, name) is not None
    return pattern == name
