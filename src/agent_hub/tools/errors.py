"""Tool-level errors (LLD 12 section 8). These end a tool call as ``failed``; they are not HTTP errors."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

NON_RETRYABLE = frozenset(
    {
        "TOOL_GRANT_INVALID",
        "TOOL_CIRCUIT_OPEN",
        "TOOL_ARGS_INVALID",
        "TOOL_OUTPUT_INVALID",
        "TOOL_OUTCOME_UNKNOWN",
        "TOOL_CREDENTIAL_MISSING",
        "TOOL_CANCELLED",
        "TOOL_UNAVAILABLE",
        "TOOL_TARGET_BLOCKED",
        "TOOL_RESULT_TOO_LARGE",
        "TOOL_NOT_AVAILABLE",
    }
)
# Failures that count against circuit breakers and may be retried by the executor.
TRANSIENT = frozenset({"TOOL_TIMEOUT", "TOOL_REMOTE_ERROR", "TOOL_STORAGE_UNAVAILABLE"})


class ToolError(BaseModel):
    code: str
    message: str
    retryable: bool = False
    details: dict[str, Any] = Field(default_factory=dict)

    @property
    def transient(self) -> bool:
        return self.retryable and self.code in TRANSIENT


class ToolFailure(Exception):
    """Raised by tools and adapters. ``payload`` becomes ``tool_calls.result`` (LLD 12 section 4.6)."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        payload: Any = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable and code not in NON_RETRYABLE
        self.payload = payload
        self.details = details or {}

    def to_error(self) -> ToolError:
        return ToolError(code=self.code, message=self.message, retryable=self.retryable, details=self.details)


def unavailable(message: str, **details: Any) -> ToolFailure:
    return ToolFailure("TOOL_UNAVAILABLE", message, details=details)


def credential_missing(name: str) -> ToolFailure:
    return ToolFailure(
        "TOOL_CREDENTIAL_MISSING", f"Credential {name} is not configured.", details={"name": name}
    )
