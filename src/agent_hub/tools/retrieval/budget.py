"""UTF-16 budgets and inline JSON fit (LLD 20 section 3.1)."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from agent_hub.common.text import truncate_utf16, utf8_len, utf16_len

INLINE_UTF8_BUDGET = 48 * 1024
MULTI_SOURCE_PROSE_BUDGET = 40_000
TAVILY_SEARCH_PROSE_BUDGET = 20_000
FIELD_METADATA_BUDGET = 256
METADATA_TOTAL_BUDGET = 512
SPILL_MAX_CHARS = 2_000_000


def budget_metadata_fields(
    title: str | None, warning: str | None, max_chars: int
) -> tuple[str | None, str | None, int]:
    """Reserve at most 512 UTF-16 units for title and warning before page text."""
    remaining = min(METADATA_TOTAL_BUDGET, max_chars)
    out_title = None
    if title:
        out_title = truncate_utf16(title, min(FIELD_METADATA_BUDGET, remaining))
        remaining -= utf16_len(out_title)
    out_warning = None
    if warning:
        cap = min(FIELD_METADATA_BUDGET, remaining)
        out_warning = truncate_utf16(warning, cap) if cap > 0 else None
    text_budget = max(100, max_chars - METADATA_TOTAL_BUDGET)
    if max_chars <= METADATA_TOTAL_BUDGET:
        text_budget = max(100, max_chars - (utf16_len(out_title or "") + utf16_len(out_warning or "")))
    return out_title, out_warning, text_budget


def budget_single_text(text: str, limit: int) -> tuple[str, bool, int]:
    trimmed = truncate_utf16(text, limit)
    return trimmed, utf16_len(trimmed) < utf16_len(text), utf16_len(text)


class _RowBudget:
    def __init__(self, text: str, index: int) -> None:
        self.text = text
        self.index = index
        self.length = utf16_len(text)


def allocate_multi_source(sources: list[str], total: int) -> list[tuple[str, bool, int, int]]:
    """Shortest-first prose allocation; returns (text, truncated, returned, raw)."""
    rows = [_RowBudget(s, i) for i, s in enumerate(sources)]
    order = sorted(range(len(rows)), key=lambda i: rows[i].length)
    remaining = total
    out: list[tuple[str, bool, int, int] | None] = [None] * len(rows)
    for position, idx in enumerate(order):
        share = remaining // max(1, len(order) - position)
        trimmed = truncate_utf16(rows[idx].text, share)
        used = utf16_len(trimmed)
        remaining -= used
        out[rows[idx].index] = (trimmed, used < rows[idx].length, used, rows[idx].length)
    return [item for item in out if item is not None]


ShrinkFn = Callable[[dict[str, Any], int], dict[str, Any]]


def fit_inline(payload: dict[str, Any], *, shrink: ShrinkFn) -> dict[str, Any]:
    encoded = json.dumps(payload, ensure_ascii=False).encode()
    if len(encoded) <= INLINE_UTF8_BUDGET:
        return payload
    prose_budget = MULTI_SOURCE_PROSE_BUDGET
    while prose_budget > 500:
        prose_budget = int(prose_budget * 0.75)
        candidate = shrink(payload, prose_budget)
        if utf8_len(json.dumps(candidate, ensure_ascii=False)) <= INLINE_UTF8_BUDGET:
            candidate["truncated"] = True
            return candidate
    payload["truncated"] = True
    return payload
