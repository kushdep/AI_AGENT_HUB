"""Webhook event catalog, Redis keys and retry schedule (LLD 17)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

WEBHOOKS_STREAM = "hub:webhooks"
WEBHOOKS_GROUP = "webhook-dispatchers"
WEBHOOKS_DELAYED = "hub:webhooks:delayed"
DISPATCH_LOCK = "hub:lock:webhook-maintenance"

EVENTS = frozenset(
    {
        "run.completed",
        "run.failed",
        "run.cancelled",
        "run.waiting_approval",
        "run.waiting_children",
        "approval.required",
        "approval.resolved",
        "tool_call.completed",
        "tool_call.failed",
        "webhook.test",
    }
)
RUN_EVENTS = {"succeeded": "run.completed", "failed": "run.failed", "cancelled": "run.cancelled"}
RUN_EVENTS["waiting_approval"] = "run.waiting_approval"
RUN_EVENTS["waiting_children"] = "run.waiting_children"

# Delay after failed attempts 1..6; the 7th failure is final (``dead``).
BACKOFF_S = (60, 300, 900, 3600, 21600, 86400)
MAX_ATTEMPTS = len(BACKOFF_S) + 1
JITTER = 0.1
DISABLE_AFTER_FAILURES = 50
MAX_OUTPUT_BYTES = 65536
PER_SUBSCRIPTION_CONCURRENCY = 10
STALE_PENDING_S = 30
STALE_DELIVERING_S = 60
SECRET_GRACE_S = 86400
SECRET_GRACE = SECRET_GRACE_S  # alias used by WebhookService


class WebhookFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_ids: list[str] = Field(default_factory=list, max_length=50)
    modes: list[str] = Field(default_factory=list, max_length=4)
    labels: dict[str, str] = Field(default_factory=dict, max_length=8)
    tools: list[str] = Field(default_factory=list, max_length=50)


class SubscriptionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str = Field(max_length=2048)
    events: list[str] = Field(min_length=1, max_length=len(EVENTS))
    filters: WebhookFilters = Field(default_factory=WebhookFilters)
    description: str | None = Field(default=None, max_length=500)

    @field_validator("events")
    @classmethod
    def _known(cls, value: list[str]) -> list[str]:
        unknown = sorted(set(value) - EVENTS)
        if unknown:
            raise ValueError(f"unknown events: {', '.join(unknown)}")
        return sorted(set(value))


class SubscriptionPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    events: list[str] | None = Field(default=None, min_length=1)
    filters: WebhookFilters | None = None
    enabled: bool | None = None
    description: str | None = Field(default=None, max_length=500)

    @field_validator("events")
    @classmethod
    def _known(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return SubscriptionBody._known(value)


def matches(filters: dict[str, Any], context: dict[str, Any]) -> bool:
    """Empty filter lists match everything; a label value ``*`` only requires the key."""
    agent_ids = filters.get("agent_ids") or []
    if agent_ids and context.get("agent_id") not in agent_ids:
        return False
    modes = filters.get("modes") or []
    if modes and context.get("mode") not in modes:
        return False
    tools = filters.get("tools") or []
    if tools and context.get("tool") not in tools:
        return False
    labels = context.get("labels") or {}
    for key, wanted in (filters.get("labels") or {}).items():
        if key not in labels or (wanted != "*" and labels[key] != wanted):
            return False
    return True
