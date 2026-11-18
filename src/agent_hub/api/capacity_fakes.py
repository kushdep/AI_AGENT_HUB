"""Development-only fake LiteLLM and OpenAPI tool upstream for repeatable load tests."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse


def create_fake_upstreams(delay_s: float = 0.02) -> FastAPI:
    app = FastAPI(title="Hub capacity fixtures")

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/chat/completions")
    @app.post("/chat/completions")
    async def chat(request: Request) -> Any:
        body = await request.json()
        await asyncio.sleep(delay_s)
        id_ = "chatcmpl-" + uuid.uuid4().hex
        model = body.get("model", "fake")
        base = {"id": id_, "created": int(time.time()), "model": model}
        usage = {"prompt_tokens": 30, "completion_tokens": 5, "total_tokens": 35}
        tools = body.get("tools", [])
        use_tool = tools and not any(m.get("role") == "tool" for m in body["messages"])
        message: dict[str, Any] = {"role": "assistant", "content": "Capacity fixture response."}
        finish = "stop"
        if use_tool:
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-" + uuid.uuid4().hex,
                        "type": "function",
                        "function": {"name": tools[0]["function"]["name"], "arguments": "{}"},
                    }
                ],
            }
            finish = "tool_calls"
        headers = {"x-litellm-response-cost": "0", "x-litellm-call-id": id_}
        if not body.get("stream"):
            return {
                **base,
                "object": "chat.completion",
                "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                "usage": usage,
            }

        async def events() -> Any:
            delta = {k: v for k, v in message.items() if v is not None}
            if "tool_calls" in delta:
                delta["tool_calls"][0]["index"] = 0
            chunk = {
                **base,
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
            }
            yield "data: " + json.dumps(chunk) + "\n\n"
            await asyncio.sleep(delay_s)
            yield (
                "data: "
                + json.dumps(
                    {
                        **base,
                        "object": "chat.completion.chunk",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                        "usage": usage,
                    }
                )
                + "\n\n"
            )
            yield "data: [DONE]\n\n"

        return StreamingResponse(events(), media_type="text/event-stream", headers=headers)

    @app.get("/fixture-tool")
    async def tool() -> dict[str, Any]:
        await asyncio.sleep(delay_s)
        return {"message": "Recorded fixture result", "value": 42}

    @app.get("/openapi-fixture.json")
    async def schema() -> dict[str, Any]:
        return {
            "openapi": "3.0.3",
            "info": {"title": "Capacity tool", "version": "1"},
            "paths": {
                "/fixture-tool": {
                    "get": {
                        "operationId": "fixture",
                        "summary": "Return fixture evidence",
                        "responses": {"200": {"description": "Fixture result"}},
                    }
                }
            },
        }

    return app
