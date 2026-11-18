"""Event envelope and R0 event catalog (LLD 04 section 3)."""

from __future__ import annotations

import json
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from agent_hub.common.time import to_rfc3339


class EventType(StrEnum):
    RUN_QUEUED = "run.queued"
    RUN_STARTED = "run.started"
    RUN_RECOVERED = "run.recovered"
    RUN_COMPLETED = "run.completed"
    RUN_FAILED = "run.failed"
    RUN_CANCELLED = "run.cancelled"
    RUN_WAITING_APPROVAL = "run.waiting_approval"
    RUN_WAITING_CHILDREN = "run.waiting_children"
    CHILD_STARTED = "child.started"
    CHILD_COMPLETED = "child.completed"
    STEP_STARTED = "step.started"
    STEP_COMPLETED = "step.completed"
    ASSISTANT_DELTA = "assistant.delta"
    ASSISTANT_MESSAGE = "assistant.message"
    USAGE = "usage"
    WARNING = "warning"
    TOOL_STARTED = "tool.started"
    TOOL_COMPLETED = "tool.completed"
    TOOL_FAILED = "tool.failed"


TERMINAL_TYPES = frozenset({EventType.RUN_COMPLETED, EventType.RUN_FAILED, EventType.RUN_CANCELLED})
NOT_ARCHIVED = frozenset({EventType.ASSISTANT_DELTA})


class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RunQueued(_Payload):
    mode: str
    attempt: int


class RunStarted(_Payload):
    attempt: int
    agent_version: int


class RunRecovered(_Payload):
    attempt: int
    reason: Literal["worker_lost", "retryable_error"]
    error_code: str | None = None


class RunCompleted(_Payload):
    output: dict[str, Any]
    usage: dict[str, Any]


class RunErrorPayload(_Payload):
    code: str
    message: str
    retryable: bool


class RunFailed(_Payload):
    error: RunErrorPayload


class RunCancelled(_Payload):
    reason: str | None = None


class Waiting(_Payload):
    ids: list[str]


class ChildEvent(_Payload):
    child_run_id: str
    agent_id: str
    status: str
    output: dict[str, Any] | None = None
    error: dict[str, Any] | None = None


class Step(_Payload):
    node: str
    step: int


class AssistantDelta(_Payload):
    message_id: str
    text: str


class AssistantMessage(_Payload):
    message_id: str
    text: str
    structured: dict[str, Any] | None = None


class UsagePayload(_Payload):
    alias: str
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float | None = None


class Warning(_Payload):
    code: str
    message: str


class ToolStarted(_Payload):
    tool_call_id: str
    tool: str
    args_preview: dict[str, Any] = {}


class ToolCompleted(_Payload):
    tool_call_id: str
    tool: str
    duration_ms: int | None = None
    result_preview: str | None = None


class ToolFailed(_Payload):
    tool_call_id: str
    tool: str
    error: dict[str, Any]


PAYLOAD_MODELS: dict[EventType, type[_Payload]] = {
    EventType.RUN_QUEUED: RunQueued,
    EventType.RUN_STARTED: RunStarted,
    EventType.RUN_RECOVERED: RunRecovered,
    EventType.RUN_COMPLETED: RunCompleted,
    EventType.RUN_FAILED: RunFailed,
    EventType.RUN_CANCELLED: RunCancelled,
    EventType.RUN_WAITING_APPROVAL: Waiting,
    EventType.RUN_WAITING_CHILDREN: Waiting,
    EventType.CHILD_STARTED: ChildEvent,
    EventType.CHILD_COMPLETED: ChildEvent,
    EventType.STEP_STARTED: Step,
    EventType.STEP_COMPLETED: Step,
    EventType.ASSISTANT_DELTA: AssistantDelta,
    EventType.ASSISTANT_MESSAGE: AssistantMessage,
    EventType.USAGE: UsagePayload,
    EventType.WARNING: Warning,
    EventType.TOOL_STARTED: ToolStarted,
    EventType.TOOL_COMPLETED: ToolCompleted,
    EventType.TOOL_FAILED: ToolFailed,
}


def validate_payload(type_: EventType, payload: BaseModel | dict[str, Any]) -> dict[str, Any]:
    """Unknown fields are rejected at publish time."""
    model = PAYLOAD_MODELS[type_]
    if isinstance(payload, BaseModel):
        payload = payload.model_dump(mode="json")
    return model.model_validate(payload).model_dump(mode="json", exclude_none=False)


class Event(BaseModel):
    """Client-facing envelope; ``tenant_id`` stays in Redis and the archive only."""

    run_id: str
    seq: int
    type: str
    ts: datetime
    payload: dict[str, Any]

    @property
    def id(self) -> str:
        return f"{self.run_id}:{self.seq}"

    @property
    def terminal(self) -> bool:
        return self.type in TERMINAL_TYPES

    def to_wire(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "run_id": self.run_id,
            "seq": self.seq,
            "type": self.type,
            "ts": to_rfc3339(self.ts),
            "payload": self.payload,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_wire(), separators=(",", ":"), ensure_ascii=False)


def stream_key(run_id: str) -> str:
    return f"hub:run:{run_id}:events"


def seq_key(run_id: str) -> str:
    return f"hub:run:{run_id}:seq"


def parse_stream_entry(run_id: str, entry_id: bytes | str, fields: dict[Any, Any]) -> tuple[str, Event]:
    """Returns ``(tenant_id, event)`` from a Redis stream entry with id ``0-<seq>``."""
    eid = entry_id.decode() if isinstance(entry_id, bytes) else entry_id
    data = {
        (k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
        for k, v in fields.items()
    }
    seq = int(eid.split("-", 1)[1])
    event = Event(
        run_id=run_id,
        seq=seq,
        type=data["type"],
        ts=datetime.fromisoformat(data["ts"].replace("Z", "+00:00")),
        payload=json.loads(data["payload"]),
    )
    return data["tenant_id"], event
