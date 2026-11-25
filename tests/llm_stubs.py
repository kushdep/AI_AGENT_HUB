"""Helpers that fake LiteLLM's OpenAI-compatible streaming responses."""

from __future__ import annotations

import json
from typing import Any

import httpx

from agent_hub.llm.aliases import AliasResolver

ALIASES = AliasResolver.from_dict(
    {
        "aliases": {
            "default": {"model": "gpt-4o", "max_tokens": 4096},
            "fast": {"model": "gpt-4o-mini", "max_tokens": 2048, "temperature": 0},
            "smart": {"model": "claude-sonnet"},
        }
    }
)


def sse_chunks(
    text_parts: list[str], *, model: str = "gpt-4o", prompt: int = 7, completion: int = 3
) -> bytes:
    lines = []
    for i, part in enumerate(text_parts):
        chunk = {
            "id": "c1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": part} if i == 0 else {"content": part},
                    "finish_reason": None,
                }
            ],
        }
        lines.append(f"data: {json.dumps(chunk)}\n\n")
    final = {
        "id": "c1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    }
    usage = {
        "id": "c1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": model,
        "choices": [],
        "usage": {
            "prompt_tokens": prompt,
            "completion_tokens": completion,
            "total_tokens": prompt + completion,
        },
    }
    lines += [f"data: {json.dumps(final)}\n\n", f"data: {json.dumps(usage)}\n\n", "data: [DONE]\n\n"]
    return "".join(lines).encode()


def stream_response(text_parts: list[str], *, cost: str | None = "0.0025", **kw: Any) -> httpx.Response:
    headers = {"content-type": "text/event-stream", "x-litellm-call-id": "call-1"}
    if cost is not None:
        headers["x-litellm-response-cost"] = cost
    return httpx.Response(200, headers=headers, content=sse_chunks(text_parts, **kw))


def completion_response(
    content: str,
    *,
    model: str = "gpt-4o",
    prompt: int = 11,
    completion: int = 5,
    finish_reason: str = "stop",
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    """A non-streaming chat completion, as returned for structured-output requests."""
    return httpx.Response(
        200,
        headers=headers or {},
        json={
            "id": "c2",
            "object": "chat.completion",
            "created": 1,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": finish_reason,
                }
            ],
            "usage": {
                "prompt_tokens": prompt,
                "completion_tokens": completion,
                "total_tokens": prompt + completion,
            },
        },
    )


def error_response(
    status: int, message: str = "error", headers: dict[str, str] | None = None
) -> httpx.Response:
    return httpx.Response(
        status, headers=headers or {}, json={"error": {"message": message, "type": "x", "code": str(status)}}
    )


class StaticKeys:
    def __init__(self) -> None:
        self.secret = "sk-agent-1"
        self.dropped = 0

    async def get(self, tenant_id: str, agent_id: str) -> tuple[str, str]:
        return "key_1", self.secret

    def drop(self, tenant_id: str, agent_id: str) -> None:
        self.dropped += 1
