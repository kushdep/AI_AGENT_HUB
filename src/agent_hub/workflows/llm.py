"""Model calls for ``llm:`` workflow steps.

The call runs as a named agent (``platform:document-extractor`` …) so the tenant's per-agent LiteLLM key,
alias allow-list and budget apply, exactly as for a run. ``output_schema`` (JSON Schema) is turned into a
Pydantic model for ``ModelClient.structured``; every declared field is required but nullable, so the model
returns every key and uses ``null`` when the document does not contain it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, Protocol

from langchain_core.messages import AnyMessage, HumanMessage, SystemMessage
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, create_model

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
    max_tokens: int | None = None  # None: the agent's max_output_tokens
    omit_nulls: bool = False  # fields may be left out of the answer (read as null)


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


def _first(limit: int) -> Any:
    def cut(value: Any) -> Any:
        return value[:limit] if isinstance(value, list) else value

    return cut


def _kind(schema: dict[str, Any]) -> str:
    kind = schema.get("type", "string")
    if isinstance(kind, list):  # e.g. ["string", "null"]
        kind = next((k for k in kind if k != "null"), "string")
    return str(kind)


def _python_type(schema: dict[str, Any], name: str, depth: int, optional: bool = False) -> Any:
    if depth > MAX_SCHEMA_DEPTH:
        raise ValidationError(f"output_schema is nested deeper than {MAX_SCHEMA_DEPTH} levels")
    if "enum" in schema:
        values = tuple(schema["enum"])
        return Literal[values] if values else str
    kind = _kind(schema)
    if kind == "object":
        return schema_model(schema, name=name, depth=depth + 1, optional=optional)
    if kind == "array":
        item = _python_type(schema.get("items") or {"type": "string"}, f"{name}Item", depth + 1, optional)
        limit = schema.get("maxItems")
        if isinstance(limit, int) and not isinstance(limit, bool) and limit >= 0:
            # maxItems goes to the model (a constrained decoder closes the array there) and a longer answer
            # is cut, not refused: a model repeating one item would otherwise fail the call (test findings
            # C1: one classify answer listed "Fuel Filter" 102 times).
            return Annotated[list[item], Field(max_length=limit), BeforeValidator(_first(limit))]  # type: ignore[valid-type]
        return list[item]  # type: ignore[valid-type]
    return _SCALARS.get(kind, str)


def schema_model(
    schema: dict[str, Any], *, name: str = "Extraction", depth: int = 0, optional: bool = False
) -> type[BaseModel]:
    """A Pydantic model for an object JSON Schema; every property is nullable and required.

    ``optional``: a value property (not an object or array) may be left out and then reads as null, so the
    model need not write each empty field; objects, arrays and the properties the schema lists in
    ``required`` stay required (a model told it may leave fields out also leaves out values the text gives,
    so the fields that matter are listed there).
    """
    properties: dict[str, Any] = schema.get("properties") or {}
    listed = set(schema.get("required") or ())
    fields: dict[str, Any] = {}
    for key, prop in properties.items():
        prop = prop if isinstance(prop, dict) else {}
        annotation = _python_type(prop, f"{name}_{key}".replace("-", "_"), depth, optional)
        keep = not optional or key in listed or _kind(prop) in ("object", "array")
        default = ... if keep else None
        fields[key] = (annotation | None, Field(default, description=prop.get("description")))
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
        params: dict[str, Any] = {} if request.max_tokens is None else {"max_tokens": request.max_tokens}
        if request.output_schema is not None:
            parsed, usage = await self._models.structured(
                ctx,
                request.model,
                messages,
                schema_model(request.output_schema, optional=request.omit_nulls),
                **params,
                **({"strict": False} if request.omit_nulls else {}),
            )
            return LlmAnswer(result=parsed.model_dump(mode="json"), usage=dict(usage))
        answer = await self._models.stream(ctx, request.model, messages, **params)
        text = answer.message.content
        if not isinstance(text, str):
            text = "".join(part.get("text", "") if isinstance(part, dict) else str(part) for part in text)
        return LlmAnswer(result=text, usage=dict(answer.usage))
