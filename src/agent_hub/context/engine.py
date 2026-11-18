"""Local token accounting and complete-turn context windows."""

from __future__ import annotations

import json
from functools import lru_cache
from typing import Any

import tiktoken
from langchain_core.messages import AnyMessage

from agent_hub.common.errors import HubError


@lru_cache(maxsize=8)
def encoding(name: str = "cl100k_base") -> tiktoken.Encoding:
    return tiktoken.get_encoding(name)


# shortcut: framing overhead is estimated; use gateway tokenization for exact provider request counts.
def count_tokens(value: str | AnyMessage, tokenizer: str = "cl100k_base") -> int:
    if not isinstance(value, str):
        value = json.dumps(
            {"content": value.content, "tool_calls": getattr(value, "tool_calls", None)}, ensure_ascii=False
        )
    return len(encoding(tokenizer).encode(value, disallowed_special=())) + 4


def window(messages: list[AnyMessage], budget: int, tokenizer: str = "cl100k_base") -> int:
    if not messages:
        return 0
    used = 0
    start = len(messages)
    for i in range(len(messages) - 1, -1, -1):
        used += count_tokens(messages[i], tokenizer)
        if used > budget:
            break
        # Keep a whole user turn, including every matching tool result.
        if messages[i].type == "human":
            start = i
    if start == len(messages):
        raise HubError("The latest turn exceeds the context budget.", code="CONTEXT_TOO_LARGE")
    return start


def task_brief(
    instruction: str,
    request: str,
    results: dict[str, Any],
    budget: int = 2000,
    *,
    conversation: list[dict[str, Any]] | None = None,
    summary: str = "",
) -> str:
    history = list(conversation or [])
    truncated = False
    while True:
        value = json.dumps(
            {
                "instruction": instruction,
                "request": request,
                "dependencies": results,
                "conversation": history,
                "summary": summary,
                "history_truncated": truncated,
            },
            ensure_ascii=False,
        )
        if count_tokens(value) <= budget:
            return value
        if not history:
            raise HubError("Child task brief exceeds its context budget.", code="CONTEXT_TOO_LARGE")
        history.pop(0)
        truncated = True
