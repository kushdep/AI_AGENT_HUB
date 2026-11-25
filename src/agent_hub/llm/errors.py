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


class ModelContextExceeded(ModelBadRequest):
    """The prompt (plus requested output) does not fit the model's context window."""

    code = "MODEL_CONTEXT_EXCEEDED"


class ModelAliasNotAllowed(ModelError):
    code = "MODEL_ALIAS_NOT_ALLOWED"
    status = 400


_BUDGET_MARKERS = ("budget", "exceededbudget", "max_budget")
_CONTENT_MARKERS = ("content_policy", "content_filter", "contentpolicyviolation", "content management policy")
# OpenAI, LiteLLM, vLLM, llama.cpp / LM Studio and Ollama wordings for a prompt that is too long.
_CONTEXT_MARKERS = (
    "context length",
    "context_length",
    "context window",
    "contextwindowexceeded",
    "maximum context",
    "context size",
    "exceeds the available context",
    "prompt is too long",
)


def is_context_error(message: str) -> bool:
    lowered = message.lower()
    return any(marker in lowered for marker in _CONTEXT_MARKERS)


def is_budget_error(message: str) -> bool:
    lowered = message.lower()
    return any(marker in lowered for marker in _BUDGET_MARKERS)


def is_content_filter_error(message: str) -> bool:
    lowered = message.lower().replace(" ", "")
    return any(marker.replace(" ", "") in lowered for marker in _CONTENT_MARKERS)
