"""Request bodies for the R0 API (LLD 02 section 3)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

MAX_MESSAGE_CHARS = 32_000


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _check_metadata(value: dict[str, str]) -> dict[str, str]:
    if len(value) > 16:
        raise ValueError("at most 16 metadata keys")
    for key, item in value.items():
        if len(key) > 64 or len(item) > 256:
            raise ValueError("metadata keys are at most 64 and values at most 256 characters")
    return value


class CreateSession(_Body):
    agent_id: str
    title: str | None = Field(default=None, max_length=200)
    metadata: dict[str, str] = Field(default_factory=dict)

    _metadata = field_validator("metadata")(_check_metadata)


class RunInputBody(_Body):
    message: str = Field(min_length=1)


class RunOptions(_Body):
    cancel_on_disconnect: bool = False


class CreateRun(_Body):
    input: RunInputBody
    metadata: dict[str, str] = Field(default_factory=dict)
    options: RunOptions = Field(default_factory=RunOptions)

    _metadata = field_validator("metadata")(_check_metadata)


class CreateSessionlessRun(CreateRun):
    agent_id: str


class CreateJob(_Body):
    agent_id: str
    input: RunInputBody
    session_id: str | None = None
    labels: dict[str, str] = Field(default_factory=dict, max_length=8)
    priority: Literal["normal", "low"] = "normal"
    deadline_s: int | None = Field(default=None, ge=10)
    metadata: dict[str, str] = Field(default_factory=dict)

    _metadata = field_validator("metadata")(_check_metadata)


class CancelRun(_Body):
    reason: str | None = Field(default=None, max_length=500)


class LiteLLMBudget(_Body):
    max_budget_usd: float | None = None
    budget_duration: str | None = "30d"


class CreateTenant(_Body):
    external_ref: str = Field(pattern=r"^[A-Za-z0-9._:-]{1,128}$")
    name: str = Field(min_length=1, max_length=200)
    settings: dict[str, Any] = Field(default_factory=dict)
    litellm: LiteLLMBudget = Field(default_factory=LiteLLMBudget)


class UpdateTenant(_Body):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    status: Literal["active", "suspended"] | None = None
