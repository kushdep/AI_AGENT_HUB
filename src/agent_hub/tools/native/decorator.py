"""``@hub_tool``: native tool registration (LLD 10 section 3.3).

The decorator is the only source of the trusted execution capabilities (LLD 12 section 3.5).
"""

from __future__ import annotations

import inspect
import typing
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, TypeAdapter

from agent_hub.common.specs import TenantSettings
from agent_hub.common.tool_specs import SideEffect, ToolSource, ToolSpec
from agent_hub.store.records import CredentialMeta
from agent_hub.tools.context import ToolExecContext

ToolFunc = Callable[[Any, ToolExecContext], Awaitable[Any]]
EffectClassifier = Callable[[dict[str, Any]], SideEffect]
# Returns a short reason when the tool cannot run for this tenant (catalog hints, search status).
AvailabilityCheck = Callable[[TenantSettings, dict[str, CredentialMeta]], str | None]


@dataclass(frozen=True)
class NativeTool:
    spec: ToolSpec
    func: ToolFunc
    args_model: type[BaseModel]
    output_adapter: TypeAdapter[Any] | None
    effect_classifier: EffectClassifier | None = None
    availability: AvailabilityCheck | None = None


_REGISTRY: dict[str, NativeTool] = {}


def registered() -> dict[str, NativeTool]:
    return dict(_REGISTRY)


def get_native(name: str) -> NativeTool | None:
    return _REGISTRY.get(name)


def _output_schema(return_type: Any) -> tuple[dict[str, Any] | None, TypeAdapter[Any] | None]:
    if return_type in (Any, dict, None, inspect.Signature.empty) or typing.get_origin(return_type) is dict:
        return None, None
    adapter: TypeAdapter[Any] = TypeAdapter(return_type)
    return adapter.json_schema(mode="serialization"), adapter


def hub_tool(
    name: str,
    *,
    side_effect: SideEffect,
    title: str | None = None,
    description: str | None = None,
    scopes: Sequence[str] = (),
    timeout_ms: int = 15000,
    idempotent: bool = False,
    sync_timeout_ms: int = 25000,
    max_concurrency: int | None = None,
    redact_paths: Sequence[str] = (),
    approver_roles: Sequence[str] | None = None,
    tags: Sequence[str] = (),
    credential_refs: Sequence[str] = (),
    requires_approval: Literal["never", "policy", "always"] = "policy",
    retry_owner: Literal["executor", "tool"] = "executor",
    interruptible: bool = False,
    runtime: Literal["in_process", "isolated"] = "in_process",
    max_response_bytes: int | None = None,
    effect_classifier: EffectClassifier | None = None,
    availability: AvailabilityCheck | None = None,
) -> Callable[[ToolFunc], ToolFunc]:
    def register(func: ToolFunc) -> ToolFunc:
        hints = typing.get_type_hints(func)
        params = list(inspect.signature(func).parameters)
        args_model = hints.get(params[0]) if params else None
        if not (isinstance(args_model, type) and issubclass(args_model, BaseModel)):
            raise TypeError(f"{name}: the first parameter must be annotated with a Pydantic model")
        output_schema, output_adapter = _output_schema(hints.get("return", Any))
        doc = inspect.getdoc(func) or ""
        classifier_ref = (
            f"{effect_classifier.__module__}:{effect_classifier.__qualname__}" if effect_classifier else None
        )
        spec = ToolSpec(
            name=name,
            title=title or name,
            description=(description or doc or name)[:1024],
            source=ToolSource.NATIVE,
            input_schema=args_model.model_json_schema(),
            output_schema=output_schema,
            side_effect=side_effect,
            requires_approval=requires_approval,
            scopes=list(scopes),
            timeout_ms=timeout_ms,
            idempotent=idempotent,
            sync_timeout_ms=sync_timeout_ms,
            max_concurrency=max_concurrency,
            redact_paths=list(redact_paths),
            approver_roles=list(approver_roles) if approver_roles is not None else None,
            tags=list(tags),
            credential_refs=list(credential_refs),
            retry_owner=retry_owner,
            interruptible=interruptible,
            runtime=runtime,
            max_response_bytes=max_response_bytes,
            effect_classifier=classifier_ref,
        ).with_hash()
        _REGISTRY[name] = NativeTool(
            spec=spec,
            func=func,
            args_model=args_model,
            output_adapter=output_adapter,
            effect_classifier=effect_classifier,
            availability=availability,
        )
        return func

    return register
