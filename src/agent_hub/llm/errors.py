"""Model error classes and LiteLLM error classification (LLD 06 section 8)."""

from __future__ import annotations

from agent_hub.common.errors import HubError


class ModelError(HubError):
    status = 502


class ModelUnavailable(ModelError):
    code = "MODEL_UNAVAILABLE"
    retryable = True


class ModelStreamInterrupted(ModelError):
    code = "MODEL_STREAM_INTERRUPTED"
    retryable = True


class ModelRateLimited(ModelError):
    code = "MODEL_RATE_LIMITED"
    retryable = True


class LlmKeyInvalid(ModelError):
    code = "LLM_KEY_INVALID"


class BudgetExceeded(ModelError):
    code = "TENANT_BUDGET_EXCEEDED"
    status = 429


class ModelContentFiltered(ModelError):
    code = "MODEL_CONTENT_FILTERED"
    status = 400


class ModelBadRequest(ModelError):
    code = "MODEL_BAD_REQUEST"
    status = 400


class ModelAliasNotAllowed(ModelError):
    code = "MODEL_ALIAS_NOT_ALLOWED"
    status = 400


_BUDGET_MARKERS = ("budget", "exceededbudget", "max_budget")
_CONTENT_MARKERS = ("content_policy", "content_filter", "contentpolicyviolation", "content management policy")


def is_budget_error(message: str) -> bool:
    lowered = message.lower()
    return any(marker in lowered for marker in _BUDGET_MARKERS)


def is_content_filter_error(message: str) -> bool:
    lowered = message.lower().replace(" ", "")
    return any(marker.replace(" ", "") in lowered for marker in _CONTENT_MARKERS)
