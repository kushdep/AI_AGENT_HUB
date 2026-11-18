"""ToolSpec validation, argument validation and redaction (LLD 10 section 3.1)."""

from __future__ import annotations

import copy
from typing import Any, Literal

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import SchemaError

from agent_hub.common.errors import ToolArgsInvalid, ToolSpecInvalid
from agent_hub.common.tool_specs import (
    CAPABILITY_FIELDS,
    CREDENTIAL_NAME_RE,
    CREDENTIAL_PATTERN_RE,
    MAX_NAME_LEN,
    TOOL_NAME_RE,
    ToolSource,
    ToolSpec,
)

SpecOrigin = Literal["native", "admin", "mcp", "openapi"]
MAX_SCHEMA_DEPTH = 8
MAX_PROPERTIES = 64
REDACTED = "[REDACTED]"
_CAPABILITY_DEFAULTS = {name: ToolSpec.model_fields[name].default for name in CAPABILITY_FIELDS}


def _depth(node: Any, level: int = 0) -> int:
    if isinstance(node, dict):
        return max([level, *(_depth(v, level + 1) for v in node.values())])
    if isinstance(node, list):
        return max([level, *(_depth(v, level) for v in node)])
    return level


def _remote_refs(node: Any) -> list[str]:
    found: list[str] = []
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and not ref.startswith("#"):
            found.append(ref)
        for value in node.values():
            found.extend(_remote_refs(value))
    elif isinstance(node, list):
        for value in node:
            found.extend(_remote_refs(value))
    return found


def schema_errors(schema: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if schema.get("type") != "object":
        errors.append("input_schema must have type object")
    if schema.get("additionalProperties") is not False:
        errors.append("input_schema must set additionalProperties to false")
    if len(schema.get("properties") or {}) > MAX_PROPERTIES:
        errors.append(f"input_schema has more than {MAX_PROPERTIES} properties")
    # Each nesting level of a JSON Schema is two dict levels (keyword, then subschema).
    if _depth(schema) > MAX_SCHEMA_DEPTH * 2:
        errors.append(f"input_schema is nested deeper than {MAX_SCHEMA_DEPTH} levels")
    if _remote_refs(schema):
        errors.append("input_schema must not use remote $ref")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as exc:
        errors.append(f"input_schema is not valid JSON Schema: {exc.message}")
    return errors


def name_errors(name: str) -> list[str]:
    errors = []
    if len(name) > MAX_NAME_LEN:
        errors.append(f"name is longer than {MAX_NAME_LEN} characters")
    if "__" in name:
        errors.append("name must not contain '__' (reserved for LLM names)")
    if not TOOL_NAME_RE.match(name):
        errors.append("name must be dotted lowercase, e.g. crm.get_account")
    return errors


def validate_spec(spec: ToolSpec, origin: SpecOrigin) -> ToolSpec:
    """Registration-time rules; raises ``TOOL_SPEC_INVALID`` with ``details.errors``."""
    errors = name_errors(spec.name) + schema_errors(spec.input_schema)
    if spec.output_schema is not None:
        try:
            Draft202012Validator.check_schema(spec.output_schema)
        except SchemaError as exc:
            errors.append(f"output_schema is not valid JSON Schema: {exc.message}")
    if spec.runtime == "isolated" and (origin != "native" or spec.source != ToolSource.NATIVE):
        errors.append("isolated handlers must be installed native tools")
    if origin != "native":
        changed = [f for f in CAPABILITY_FIELDS if getattr(spec, f) != _CAPABILITY_DEFAULTS[f]]
        if changed:
            errors.append(f"execution capabilities are set only by native tools: {', '.join(changed)}")
    if spec.source == ToolSource.NATIVE and origin not in ("native", "admin"):
        errors.append("source native is reserved for native tools")
    for ref in spec.credential_refs:
        if ref.endswith("*"):
            if origin != "native":
                errors.append("credential prefix patterns are allowed only for native tools")
            elif not CREDENTIAL_PATTERN_RE.match(ref):
                errors.append(f"invalid credential pattern {ref!r}")
        elif not CREDENTIAL_NAME_RE.match(ref):
            errors.append(f"invalid credential name {ref!r}")
    if origin in ("mcp", "openapi") and len(spec.credential_refs) > 1:
        errors.append("MCP and OpenAPI tools may reference at most one credential")
    if spec.sync_timeout_ms > spec.timeout_ms + 30000:
        errors.append("sync_timeout_ms is far above timeout_ms")
    if errors:
        raise ToolSpecInvalid("Tool spec is invalid.", details={"errors": errors})
    return spec


def _pointer(path: Any) -> str:
    return "/" + "/".join(str(p).replace("~", "~0").replace("/", "~1") for p in path) if path else ""


def args_errors(schema: dict[str, Any], args: Any) -> list[dict[str, str]]:
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    return [
        {"pointer": _pointer(e.absolute_path), "message": e.message}
        for e in sorted(validator.iter_errors(args), key=lambda e: list(map(str, e.absolute_path)))
    ]


def validate_args(spec: ToolSpec, args: Any) -> dict[str, Any]:
    if not isinstance(args, dict):
        raise ToolArgsInvalid("Tool arguments must be an object.", details={"errors": []})
    errors = args_errors(spec.input_schema, args)
    if errors:
        raise ToolArgsInvalid("Tool arguments failed validation.", details={"errors": errors})
    return args


def _parse_pointer(pointer: str) -> list[str]:
    if not pointer.startswith("/"):
        return []
    return [part.replace("~1", "/").replace("~0", "~") for part in pointer[1:].split("/")]


def redact(args: dict[str, Any], paths: list[str]) -> dict[str, Any]:
    """Copy of ``args`` with each JSON pointer replaced by ``[REDACTED]``; missing paths are ignored."""
    if not paths:
        return args
    out = copy.deepcopy(args)
    for pointer in paths:
        parts = _parse_pointer(pointer)
        node: Any = out
        for i, part in enumerate(parts):
            last = i == len(parts) - 1
            if isinstance(node, dict) and part in node:
                if last:
                    node[part] = REDACTED
                else:
                    node = node[part]
            elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
                if last:
                    node[int(part)] = REDACTED
                else:
                    node = node[int(part)]
            else:
                break
    return out


def resolve_pointer(args: Any, pointer: str) -> tuple[bool, Any]:
    node = args
    for part in _parse_pointer(pointer):
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            return False, None
    return True, node
