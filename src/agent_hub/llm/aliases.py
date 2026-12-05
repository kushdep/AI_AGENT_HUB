"""Hub model aliases to LiteLLM model groups, or to local model names in direct mode (LLD 06 section 3.1)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from agent_hub.common.specs import AgentSpec, TenantSettings
from agent_hub.llm.errors import ModelAliasNotAllowed


@dataclass(frozen=True)
class AliasConfig:
    name: str
    model: str
    kind: Literal["chat", "embedding"] = "chat"
    tokenizer: str = "cl100k_base"
    max_tokens: int | None = None
    temperature: float | None = None
    structured: Literal["json_schema", "tool_calling"] = "json_schema"
    # Extra request-body fields sent on every call to this alias, such as Ollama's
    # ``reasoning_effort: none`` to turn model thinking off.
    extra_body: Mapping[str, Any] = field(default_factory=dict, hash=False)
    # Direct backend only: this alias's own OpenAI-compatible endpoint (e.g. vision on a second server);
    # unset, the backend's HUB_LLM_BASE_URL.
    base_url: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.extra_body, Mapping):
            raise ValueError(f"alias {self.name}: extra_body must be a mapping")


@dataclass(frozen=True)
class ResolvedModel:
    alias: str
    model: str
    max_tokens: int | None
    temperature: float | None
    structured: str
    extra_body: Mapping[str, Any] = field(default_factory=dict, hash=False)
    base_url: str | None = None


class AliasResolver:
    def __init__(self, aliases: dict[str, AliasConfig]) -> None:
        self._aliases = aliases

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AliasResolver:
        aliases = {
            name: AliasConfig(
                name=name, **{k: v for k, v in (cfg or {}).items() if k in AliasConfig.__annotations__}
            )
            for name, cfg in (data.get("aliases") or {}).items()
        }
        return cls(aliases)

    @classmethod
    def load(cls, path: Path) -> AliasResolver:
        return cls.from_dict(yaml.safe_load(path.read_text()) or {})

    def tokenizer(self, alias: str) -> str:
        return self._aliases[alias].tokenizer

    @property
    def names(self) -> list[str]:
        return list(self._aliases)

    def models(self, aliases: list[str]) -> list[str]:
        return sorted({self._aliases[a].model for a in aliases if a in self._aliases})

    def resolve(
        self,
        alias: str,
        *,
        tenant: TenantSettings,
        spec: AgentSpec | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> ResolvedModel:
        """Merge order: alias defaults, then agent spec, then the node call."""
        if alias not in tenant.allowed_model_aliases:
            raise ModelAliasNotAllowed(f"Model alias {alias} is not allowed for this tenant.")
        if spec is not None and alias != spec.spec.model.alias and alias not in spec.spec.model.extra_aliases:
            raise ModelAliasNotAllowed(f"Model alias {alias} is not declared by the agent.")
        config = self._aliases.get(alias)
        if config is None:
            raise ModelAliasNotAllowed(f"Model alias {alias} is not configured.")
        resolved_temperature = config.temperature
        resolved_max_tokens = config.max_tokens
        if spec is not None:
            if spec.spec.model.temperature is not None:
                resolved_temperature = spec.spec.model.temperature
            if spec.spec.model.max_output_tokens is not None:
                resolved_max_tokens = spec.spec.model.max_output_tokens
        if temperature is not None:
            resolved_temperature = temperature
        if max_tokens is not None:
            resolved_max_tokens = max_tokens
        return ResolvedModel(
            alias=alias,
            model=config.model,
            max_tokens=resolved_max_tokens,
            temperature=resolved_temperature,
            structured=config.structured,
            extra_body=config.extra_body,
            base_url=config.base_url,
        )
