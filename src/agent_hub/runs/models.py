"""Run queue message codec and claim results (LLD 03 sections 3.2 and 3.3)."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Literal

from agent_hub.store.records import RunRecord


@dataclass(frozen=True)
class RunMessage:
    run_id: str
    tenant_id: str
    kind: Literal["start", "resume"]
    attempt: int
    enqueued_at: int
    request_id: str = ""
    approval_id: str = ""
    reason: str = ""
    traceparent: str = ""
    tracestate: str = ""
    deferrals: int = 0
    msg_id: str = field(default="", compare=False)

    def fields(self) -> dict[str, str]:
        data = asdict(self)
        data.pop("msg_id")
        return {k: str(v) for k, v in data.items() if v not in ("", None)}

    def encode(self) -> str:
        return json.dumps(self.fields(), sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_fields(cls, raw: dict[bytes | str, bytes | str], msg_id: str = "") -> RunMessage:
        data = {
            (k.decode() if isinstance(k, bytes) else k): (v.decode() if isinstance(v, bytes) else v)
            for k, v in raw.items()
        }
        return cls(
            run_id=data["run_id"],
            tenant_id=data["tenant_id"],
            kind=data.get("kind", "start"),  # type: ignore[arg-type]
            attempt=int(data.get("attempt", 1)),
            enqueued_at=int(data.get("enqueued_at", 0)),
            request_id=data.get("request_id", ""),
            approval_id=data.get("approval_id", ""),
            reason=data.get("reason", ""),
            traceparent=data.get("traceparent", ""),
            tracestate=data.get("tracestate", ""),
            deferrals=int(data.get("deferrals", 0)),
            msg_id=msg_id,
        )


@dataclass(frozen=True)
class Claimed:
    run: RunRecord


@dataclass(frozen=True)
class Duplicate:
    pass


@dataclass(frozen=True)
class NotRunnable:
    status: str


@dataclass(frozen=True)
class Deferred:
    due_ms: int


ClaimResult = Claimed | Duplicate | NotRunnable | Deferred


@dataclass(frozen=True)
class RunError:
    code: str
    message: str
    retryable: bool

    def as_dict(self) -> dict[str, object]:
        return {"code": self.code, "message": self.message, "retryable": self.retryable}
