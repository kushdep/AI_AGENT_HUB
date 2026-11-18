"""Output validation and inline-first result handling (LLD 12 section 4.6)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import jsonschema

from agent_hub.common.jsonutil import canonical_json
from agent_hub.common.tool_specs import ToolSpec
from agent_hub.tools.context import ArtifactStore
from agent_hub.tools.errors import ToolFailure

RESULT_ARTIFACT = "result.json"


@dataclass(frozen=True)
class StoredResult:
    result: Any
    result_ref: str | None
    size_bytes: int


def serialized_size(value: Any) -> int:
    return len(canonical_json(value).encode())


def validate_output(spec: ToolSpec, value: Any) -> None:
    if not spec.output_schema:
        return
    errors = sorted(
        jsonschema.Draft202012Validator(spec.output_schema).iter_errors(value), key=lambda e: e.path
    )
    if errors:
        first = errors[0]
        pointer = "/" + "/".join(str(p) for p in first.absolute_path)
        raise ToolFailure(
            "TOOL_OUTPUT_INVALID",
            "Tool output did not match its output schema.",
            details={"pointer": pointer, "message": first.message[:300]},
        )


async def store_result(
    value: Any,
    *,
    inline_max: int,
    artifacts: ArtifactStore | None,
    artifact_max: int,
) -> StoredResult:
    data = canonical_json(value).encode()
    size = len(data)
    if size <= inline_max:
        return StoredResult(value, None, size)
    if artifacts is None or size > artifact_max:
        limit = inline_max if artifacts is None else artifact_max
        raise ToolFailure(
            "TOOL_RESULT_TOO_LARGE",
            "Tool result is too large to store; narrow the request.",
            details={"size_bytes": size, "limit_bytes": limit},
        )
    ref = await artifacts.put(RESULT_ARTIFACT, data, "application/json")
    return StoredResult(None, ref, size)


def bounded_payload(payload: Any, inline_max: int) -> Any:
    """A failure payload is kept only if it fits inline; otherwise it is dropped."""
    if payload is None:
        return None
    try:
        return payload if serialized_size(payload) <= inline_max else None
    except (TypeError, ValueError):
        return None
