"""Hub error model and the shared error codes (LLD 00 section 7)."""

from __future__ import annotations

from typing import Any


class HubError(Exception):
    """Base error. ``status`` is the HTTP status; ``retryable`` is the run-level class."""

    code: str = "INTERNAL_ERROR"
    status: int = 500
    retryable: bool = False

    def __init__(
        self,
        message: str | None = None,
        *,
        code: str | None = None,
        status: int | None = None,
        details: dict[str, Any] | None = None,
        retryable: bool | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        if code is not None:
            self.code = code
        if status is not None:
            self.status = status
        if retryable is not None:
            self.retryable = retryable
        self.message = message or self.code.replace("_", " ").capitalize()
        self.details = details or {}
        self.headers = headers or {}
        super().__init__(self.message)

    def envelope(self, request_id: str | None) -> dict[str, Any]:
        return {
            "error": {
                "code": self.code,
                "message": self.message,
                "request_id": request_id,
                "details": self.details,
            }
        }

    def as_run_error(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "retryable": self.retryable}


class ValidationError(HubError):
    code = "VALIDATION_ERROR"
    status = 400


class Unauthenticated(HubError):
    code = "UNAUTHENTICATED"
    status = 401


class IdentityHeadersInvalid(HubError):
    code = "IDENTITY_HEADERS_INVALID"
    status = 400


class TenantNotProvisioned(HubError):
    code = "TENANT_NOT_PROVISIONED"
    status = 403


class TenantSuspended(HubError):
    code = "TENANT_SUSPENDED"
    status = 403


class Forbidden(HubError):
    code = "FORBIDDEN"
    status = 403


class NotFound(HubError):
    status = 404

    def __init__(self, resource: str, resource_id: str | None = None, **kwargs: Any) -> None:
        label = resource.replace("_", " ").capitalize()
        message = f"{label} {resource_id} was not found." if resource_id else f"{label} was not found."
        super().__init__(message, code=f"{resource.upper()}_NOT_FOUND", **kwargs)


class Conflict(HubError):
    code = "CONFLICT"
    status = 409


class IdempotencyKeyReused(HubError):
    code = "IDEMPOTENCY_KEY_REUSED"
    status = 409


class InvalidStateTransition(HubError):
    code = "INVALID_STATE_TRANSITION"
    status = 422


class RateLimited(HubError):
    code = "RATE_LIMITED"
    status = 429

    def __init__(self, message: str | None = None, *, retry_after_s: int, **kwargs: Any) -> None:
        headers = {"Retry-After": str(retry_after_s)}
        super().__init__(message, headers=headers, **kwargs)
        self.retry_after_s = retry_after_s


class DependencyUnavailable(HubError):
    code = "DEPENDENCY_UNAVAILABLE"
    status = 503
    retryable = True


class LlmProvisioningFailed(HubError):
    code = "LLM_PROVISIONING_FAILED"
    status = 502


class AgentSpecInvalid(HubError):
    code = "AGENT_SPEC_INVALID"
    status = 400


class ToolSpecInvalid(HubError):
    code = "TOOL_SPEC_INVALID"
    status = 400


class ToolNameConflict(HubError):
    code = "TOOL_NAME_CONFLICT"
    status = 409


class ToolArgsInvalid(HubError):
    code = "TOOL_ARGS_INVALID"
    status = 400


class ToolForbidden(HubError):
    code = "TOOL_FORBIDDEN"
    status = 403


class ConfirmationRequired(HubError):
    code = "CONFIRMATION_REQUIRED"
    status = 409


class IdempotencyKeyRequired(HubError):
    code = "IDEMPOTENCY_KEY_REQUIRED"
    status = 428


class ApprovalAlreadyDecided(HubError):
    code = "APPROVAL_ALREADY_DECIDED"
    status = 409


class ArtifactsDisabled(HubError):
    code = "ARTIFACTS_DISABLED"
    status = 501


class ArtifactExpired(HubError):
    code = "ARTIFACT_EXPIRED"
    status = 410


class StorageUnavailable(HubError):
    code = "STORAGE_UNAVAILABLE"
    status = 503
    retryable = True


class WebhookUrlInvalid(HubError):
    code = "WEBHOOK_URL_INVALID"
    status = 400


class WebhookUrlBlocked(HubError):
    code = "WEBHOOK_URL_BLOCKED"
    status = 400


class WebhookLimitReached(HubError):
    code = "WEBHOOK_LIMIT_REACHED"
    status = 409


class McpSyncFailed(HubError):
    code = "MCP_SYNC_FAILED"
    status = 502


class InputBlocked(HubError):
    code = "INPUT_BLOCKED"
    status = 422


class GuardrailBlocked(HubError):
    code = "GUARDRAIL_BLOCKED"
    status = 400


class RunCancelled(HubError):
    """Raised inside a run when the cancel flag is observed (LLD 03 section 5.6)."""

    code = "RUN_CANCELLED"
    status = 409

    def __init__(self, reason: str | None = None) -> None:
        super().__init__("Run was cancelled.")
        self.reason = reason
