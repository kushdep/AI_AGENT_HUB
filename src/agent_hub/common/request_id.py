"""Request id validation (LLD 00 section 9a)."""

from __future__ import annotations

import re
from contextvars import ContextVar
from dataclasses import dataclass

from agent_hub.common.ids import new_id

REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
REJECTED_PREVIEW_CHARS = 32

current_request_id: ContextVar[str | None] = ContextVar("current_request_id", default=None)


@dataclass(frozen=True)
class RequestIdResult:
    request_id: str
    generated: bool
    rejected_preview: str | None


def resolve_request_id(raw: str | None) -> RequestIdResult:
    """Return the effective request id; a malformed value is replaced, never trusted."""
    if raw is not None and REQUEST_ID_RE.match(raw):
        return RequestIdResult(raw, generated=False, rejected_preview=None)
    preview = None
    if raw:
        preview = "".join(ch if ch.isprintable() else "?" for ch in raw[:REJECTED_PREVIEW_CHARS])
    return RequestIdResult(new_id("req"), generated=True, rejected_preview=preview)
