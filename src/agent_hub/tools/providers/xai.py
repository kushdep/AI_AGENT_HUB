"""xAI Responses client for ``web.x_search`` (OpenClaw-compatible x_search)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse

from agent_hub.common.egress import GuardedHttp, HttpResult

DEFAULT_BASE = "https://api.x.ai/v1"
DEFAULT_MODEL = "grok-4"
MAX_CONTENT_CHARS = 20_000


def exclusive_to_date(to_date: str) -> str:
    """OpenClaw's to_date is inclusive; xAI treats to_date as exclusive, so send the next UTC day."""
    next_day = datetime.strptime(to_date, "%Y-%m-%d").replace(tzinfo=UTC) + timedelta(days=1)
    return next_day.date().isoformat()


def build_x_search_tool(options: dict[str, Any]) -> dict[str, Any]:
    tool: dict[str, Any] = {"type": "x_search"}
    if options.get("allowed_x_handles"):
        tool["allowed_x_handles"] = options["allowed_x_handles"]
    if options.get("excluded_x_handles"):
        tool["excluded_x_handles"] = options["excluded_x_handles"]
    if options.get("from_date"):
        tool["from_date"] = options["from_date"]
    if options.get("to_date"):
        tool["to_date"] = exclusive_to_date(options["to_date"])
    if options.get("enable_image_understanding"):
        tool["enable_image_understanding"] = True
    if options.get("enable_video_understanding"):
        tool["enable_video_understanding"] = True
    return tool


def extract_text_and_citations(payload: dict[str, Any]) -> tuple[str, list[str]]:
    texts: list[str] = []
    citations: list[str] = []
    for item in payload.get("output") or payload.get("choices") or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "message":
            for part in item.get("content") or []:
                if isinstance(part, dict) and part.get("type") in {"output_text", "text"}:
                    text = part.get("text")
                    if isinstance(text, str):
                        texts.append(text)
                    for cite in part.get("annotations") or []:
                        if isinstance(cite, dict) and isinstance(cite.get("url"), str):
                            citations.append(cite["url"])
        message = item.get("message") if isinstance(item.get("message"), dict) else None
        if message and isinstance(message.get("content"), str):
            texts.append(message["content"])
    content = "\n".join(texts).strip()
    if len(content) > MAX_CONTENT_CHARS:
        content = content[:MAX_CONTENT_CHARS] + "…"
    # Preserve order while dropping duplicates.
    seen: set[str] = set()
    unique = []
    for url in citations:
        if url not in seen:
            seen.add(url)
            unique.append(url)
    return content, unique


class XaiClient:
    def __init__(self, api_key: str, *, base_url: str = DEFAULT_BASE) -> None:
        self._api_key = api_key
        self._base = base_url.rstrip("/")
        self._host = urlparse(self._base).hostname or "api.x.ai"

    @property
    def host(self) -> str:
        return self._host

    async def x_search(
        self,
        http: GuardedHttp,
        *,
        query: str,
        model: str,
        options: dict[str, Any],
        timeout_s: float,
    ) -> HttpResult:
        body = {
            "model": model,
            "input": [{"role": "user", "content": query}],
            "tools": [build_x_search_tool(options)],
        }
        return await http.request(
            "POST",
            f"{self._base}/responses",
            json=body,
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
            },
            timeout_s=timeout_s,
        )
