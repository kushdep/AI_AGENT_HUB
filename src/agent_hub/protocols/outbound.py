"""Outbound A2A as a governed installed tool source."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from agent_hub.tools.errors import ToolFailure, unavailable
from agent_hub.tools.executor.credentials import auth_headers


class A2AToolSource:
    async def run(self, spec: Any, args: dict[str, Any], ctx: Any) -> Any:
        url = spec.source_config.get("url")
        method = spec.source_config.get("method", "SendMessage")
        if (
            not isinstance(url, str)
            or method not in {"SendMessage", "GetTask", "CancelTask"}
            or ctx.http is None
        ):
            raise unavailable("Invalid A2A tool source configuration")
        headers = {"A2A-Version": "1.0"}
        if spec.credential_refs:
            if ctx.credentials is None:
                raise unavailable("A2A credentials are unavailable")
            headers |= auth_headers(await ctx.credentials.get(spec.credential_refs[0]))
        params = (
            {
                "message": {
                    "role": "ROLE_USER",
                    "messageId": ctx.tool_call_id,
                    "parts": [{"text": args["message"]}],
                }
            }
            if method == "SendMessage"
            else {"id": args["id"]}
        )
        http = ctx.http(pinned_hosts=(urlsplit(url).hostname or "",), max_response_bytes=65536)
        result = await http.post(
            url,
            json={"jsonrpc": "2.0", "id": ctx.tool_call_id, "method": method, "params": params},
            headers=headers,
        )
        body = result.json()
        if result.status >= 400 or not isinstance(body, dict) or body.get("error"):
            raise ToolFailure("TOOL_REMOTE_ERROR", "External A2A request failed.")
        return body["result"]
