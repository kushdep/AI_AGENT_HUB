"""Model calls for ``llm:`` workflow steps.

The call runs as a named agent (``platform:document-extractor`` …) so the tenant's per-agent LiteLLM key,
alias allow-list and budget apply, exactly as for a run. ``output_schema`` (JSON Schema) is turned into a
Pydantic model for ``ModelClient.structured``; every declared field is required but nullable, so the model
returns every key and uses ``null`` when the document does not contain it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from langchain_core.messages import AnyMessage, HumanMessage, SystemMessage
from pydantic import BaseModel, ConfigDict, Field, create_model

from agent_hub.common.errors import NotFound, ValidationError
from agent_hub.common.specs import AgentSpec
from agent_hub.identity.principal import Principal
from agent_hub.llm.client import ModelCallCtx, ModelClient
from agent_hub.observability.logging import hash_user_id

MAX_SCHEMA_DEPTH = 5


@dataclass(frozen=True)
class LlmRequest:
    agent: str
    model: str
    prompt: str
    system: str | None = None
    images: list[str] = field(default_factory=list)  # data: URIs
    output_schema: dict[str, Any] | None = None


@dataclass(frozen=True)
class LlmAnswer:
    result: Any
    usage: dict[str, Any]


class LlmCaller(Protocol):
    async def call(self, principal: Principal, request: LlmRequest) -> LlmAnswer: ...


class AgentLookup(Protocol):
    async def get_enabled(self, tenant_id: str, agent_id: str) -> Any: ...


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


_SCALARS: dict[str, Any] = {"string": str, "number": float, "integer": int, "boolean": bool}


def _python_type(schema: dict[str, Any], name: str, depth: int) -> Any:
    if depth > MAX_SCHEMA_DEPTH:
        raise ValidationError(f"output_schema is nested deeper than {MAX_SCHEMA_DEPTH} levels")
    if "enum" in schema:
        values = tuple(schema["enum"])
        return Literal[values] if values else str
    kind = schema.get("type", "string")
    if isinstance(kind, list):  # e.g. ["string", "null"]
        kind = next((k for k in kind if k != "null"), "string")
    if kind == "object":
        return schema_model(schema, name=name, depth=depth + 1)
    if kind == "array":
        return list[_python_type(schema.get("items") or {"type": "string"}, f"{name}Item", depth + 1)]  # type: ignore[misc]
    return _SCALARS.get(kind, str)


def schema_model(schema: dict[str, Any], *, name: str = "Extraction", depth: int = 0) -> type[BaseModel]:
    """A Pydantic model for an object JSON Schema; every property is required and nullable."""
    properties: dict[str, Any] = schema.get("properties") or {}
    fields: dict[str, Any] = {}
    for key, prop in properties.items():
        prop = prop if isinstance(prop, dict) else {}
        annotation = _python_type(prop, f"{name}_{key}".replace("-", "_"), depth)
        fields[key] = (annotation | None, Field(..., description=prop.get("description")))
    return create_model(name, __base__=_Strict, **fields)


class ModelLlmCaller:
    def __init__(self, models: ModelClient, agents: AgentLookup) -> None:
        self._models = models
        self._agents = agents

    async def _context(self, principal: Principal, agent_id: str) -> ModelCallCtx:
        enabled = await self._agents.get_enabled(principal.tenant_id, agent_id)
        if enabled is None:
            raise NotFound("agent", agent_id)
        return ModelCallCtx(
            tenant_id=principal.tenant_id,
            agent_id=enabled.agent.id,
            run_id=None,
            request_id=principal.request_id,
            user_id_hash=hash_user_id(principal.user_id),
            trace_id=None,
            spec=AgentSpec.parse(enabled.spec),
        )

    async def call(self, principal: Principal, request: LlmRequest) -> LlmAnswer:
        ctx = await self._context(principal, request.agent)
        content: Any = request.prompt
        if request.images:
            content = [{"type": "text", "text": request.prompt}] + [
                {"type": "image_url", "image_url": {"url": uri}} for uri in request.images
            ]
        messages: list[AnyMessage] = []
        if request.system:
            messages.append(SystemMessage(request.system))
        messages.append(HumanMessage(content=content))
        if request.output_schema is not None:
            parsed, usage = await self._models.structured(
                ctx, request.model, messages, schema_model(request.output_schema)
            )
            return LlmAnswer(result=parsed.model_dump(mode="json"), usage=dict(usage))
        answer = await self._models.stream(ctx, request.model, messages)
        text = answer.message.content
        if not isinstance(text, str):
            text = "".join(part.get("text", "") if isinstance(part, dict) else str(part) for part in text)
        return LlmAnswer(result=text, usage=dict(answer.usage))
