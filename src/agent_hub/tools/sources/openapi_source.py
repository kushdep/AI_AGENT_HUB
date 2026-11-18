"""OpenAPI 3.x operations as tools (LLD 10 section 3.5)."""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping, Sequence
from typing import Any

from agent_hub.common.errors import ToolSpecInvalid
from agent_hub.common.tool_specs import SideEffect, ToolSource, ToolSpec

HTTP_METHODS = ("get", "put", "post", "delete", "patch", "head", "options")
_SNAKE_1 = re.compile(r"(.)([A-Z][a-z]+)")
_SNAKE_2 = re.compile(r"([a-z0-9])([A-Z])")
_INVALID = re.compile(r"[^a-z0-9_]+")
MAX_DOCUMENT_BYTES = 2 * 1024 * 1024


def snake(value: str) -> str:
    out = _SNAKE_2.sub(r"\1_\2", _SNAKE_1.sub(r"\1_\2", value)).lower()
    out = re.sub(r"_{2,}", "_", _INVALID.sub("_", out)).strip("_")
    return out


def _resolve(node: Any, document: Mapping[str, Any], seen: tuple[str, ...] = ()) -> Any:
    """Inline local ``#/...`` refs; cycles become an empty schema. Remote refs are left for validation."""
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/"):
            if ref in seen or len(seen) > 16:
                return {}
            target: Any = document
            for part in ref[2:].split("/"):
                target = (
                    target.get(part.replace("~1", "/").replace("~0", "~"), {})
                    if isinstance(target, dict)
                    else {}
                )
            return _resolve(copy.deepcopy(target), document, (*seen, ref))
        return {k: _resolve(v, document, seen) for k, v in node.items()}
    if isinstance(node, list):
        return [_resolve(v, document, seen) for v in node]
    return node


def _clean_schema(schema: Any) -> dict[str, Any]:
    if not isinstance(schema, dict):
        return {}
    drop = {
        "example",
        "examples",
        "xml",
        "externalDocs",
        "discriminator",
        "readOnly",
        "writeOnly",
        "nullable",
    }
    return {k: _clean_schema(v) if isinstance(v, dict) else v for k, v in schema.items() if k not in drop}


def operations(document: Mapping[str, Any]) -> dict[str, tuple[str, str, dict[str, Any]]]:
    found: dict[str, tuple[str, str, dict[str, Any]]] = {}
    for path, item in (document.get("paths") or {}).items():
        if not isinstance(item, dict):
            continue
        shared = item.get("parameters") or []
        for method in HTTP_METHODS:
            op = item.get(method)
            if isinstance(op, dict) and op.get("operationId"):
                merged = {**op, "parameters": [*shared, *(op.get("parameters") or [])]}
                found[str(op["operationId"])] = (method.upper(), str(path), merged)
    return found


def operation_spec(
    *,
    tenant_id: str,
    service: str,
    base_url: str,
    operation_id: str,
    method: str,
    path: str,
    op: dict[str, Any],
    document: Mapping[str, Any],
    side_effect: SideEffect | None,
    credential_ref: str | None,
) -> ToolSpec:
    properties: dict[str, Any] = {}
    required: list[str] = []
    locations: dict[str, str] = {}
    for raw in op.get("parameters") or []:
        param = _resolve(raw, document)
        location = param.get("in")
        if location not in ("path", "query", "header"):
            continue
        name = str(param["name"])
        if location == "header" and name.lower() in ("authorization", "cookie", "x-api-key"):
            continue
        properties[name] = _clean_schema(param.get("schema") or {"type": "string"})
        if param.get("description"):
            properties[name]["description"] = str(param["description"])[:300]
        locations[name] = location
        if param.get("required") or location == "path":
            required.append(name)
    body_mode = None
    content_type = None
    request_body = _resolve(op.get("requestBody") or {}, document)
    content = request_body.get("content") or {}
    if content:
        content_type = "application/json" if "application/json" in content else next(iter(content))
        body = _clean_schema(_resolve((content.get(content_type) or {}).get("schema") or {}, document))
        body_props = body.get("properties") if body.get("type") == "object" else None
        if body_props and not set(body_props) & set(properties):
            body_mode = "merge"
            properties.update(body_props)
            required.extend(body.get("required") or [])
            for name in body_props:
                locations[name] = "body"
        else:
            body_mode = "property"
            properties["body"] = body or {"type": "object"}
            locations["body"] = "body"
            if request_body.get("required"):
                required.append("body")
    schema: dict[str, Any] = {"type": "object", "properties": properties, "additionalProperties": False}
    if required:
        schema["required"] = sorted(set(required))
    effect = side_effect or (SideEffect.READ if method in ("GET", "HEAD") else SideEffect.WRITE)
    return ToolSpec(
        tenant_id=tenant_id,
        name=f"api.{service}.{snake(operation_id)}"[:64],
        title=str(op.get("summary") or operation_id)[:120],
        description=str(op.get("description") or op.get("summary") or operation_id)[:1024],
        source=ToolSource.OPENAPI,
        input_schema=schema,
        side_effect=effect,
        idempotent=method in ("GET", "HEAD", "PUT", "DELETE"),
        credential_refs=[credential_ref] if credential_ref else [],
        source_config={
            "method": method,
            "path": path,
            "base_url": base_url.rstrip("/"),
            "locations": locations,
            "body": body_mode,
            "content_type": content_type,
        },
        tags=["openapi", service],
    )


def specs_from_document(
    *,
    tenant_id: str,
    service: str,
    base_url: str,
    document: Mapping[str, Any],
    allowlist: Sequence[str],
    side_effects: Mapping[str, str] | None = None,
    credential_ref: str | None = None,
) -> list[ToolSpec]:
    version = str(document.get("openapi", ""))
    if not version.startswith("3."):
        raise ToolSpecInvalid("Only OpenAPI 3.x documents can be imported.", details={"errors": ["openapi"]})
    ops = operations(document)
    unknown = [op for op in allowlist if op not in ops]
    if unknown:
        raise ToolSpecInvalid(
            "Allowlist names unknown operations.",
            details={"errors": [f"unknown operation {u}" for u in unknown]},
        )
    specs = []
    for operation_id in allowlist:
        method, path, op = ops[operation_id]
        override = (side_effects or {}).get(operation_id)
        specs.append(
            operation_spec(
                tenant_id=tenant_id,
                service=service,
                base_url=base_url,
                operation_id=operation_id,
                method=method,
                path=path,
                op=op,
                document=document,
                side_effect=SideEffect(override) if override else None,
                credential_ref=credential_ref,
            )
        )
    return specs
