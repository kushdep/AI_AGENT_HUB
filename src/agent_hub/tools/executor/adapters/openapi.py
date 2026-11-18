"""OpenAPI operations as tools: one guarded HTTP request per call (LLD 11 section 3.3)."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from agent_hub.common.jsonutil import canonical_json, sha256_hex
from agent_hub.common.tool_specs import SideEffect, ToolSpec
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure, unavailable
from agent_hub.tools.executor.adapters.http_errors import egress_errors, status_failure
from agent_hub.tools.executor.adapters.mcp import credential_headers


def build_request(spec: ToolSpec, args: dict[str, Any]) -> dict[str, Any]:
    config = spec.source_config or {}
    locations: dict[str, str] = config.get("locations") or {}
    path = str(config.get("path", ""))
    query: dict[str, Any] = {}
    headers: dict[str, str] = {}
    body: dict[str, Any] = {}
    for name, value in args.items():
        where = locations.get(name)
        if where == "path":
            path = path.replace("{" + name + "}", quote(str(value), safe=""))
        elif where == "query":
            query[name] = json.dumps(value) if isinstance(value, dict | list) else value
        elif where == "header":
            headers[name] = str(value)
        elif where == "body":
            body[name] = value
    request: dict[str, Any] = {
        "method": str(config.get("method", "GET")),
        "url": str(config.get("base_url", "")).rstrip("/") + path,
        "params": query or None,
        "headers": headers,
    }
    if config.get("body") == "property":
        request["json"] = body.get("body")
    elif config.get("body") == "merge":
        request["json"] = body
    return request


def parse_response(content_type: str, text: str) -> Any:
    if "json" in content_type:
        try:
            return json.loads(text or "null")
        except ValueError:
            pass
    return {"text": text}


class OpenApiAdapter:
    async def run(self, spec: ToolSpec, args: dict[str, Any], ctx: ToolExecContext) -> Any:
        if ctx.http is None:
            raise unavailable("Outbound HTTP is not configured.")
        request = build_request(spec, args)
        host = urlsplit(request["url"]).hostname or ""
        if not await ctx.upstream.allow(host):
            raise ToolFailure("TOOL_CIRCUIT_OPEN", f"Upstream {host} is temporarily unavailable.")
        request["headers"].update(await credential_headers(spec, ctx))
        async with ctx.http(timeout_s=max(ctx.remaining(), 0.1)) as http, egress_errors():
            try:
                response = await http.request(**request)
            except httpx.TransportError:
                await ctx.upstream.record(host, ok=False)
                raise
        body = parse_response(response.headers.get("content-type", ""), response.text)
        if response.status >= 400:
            failure = status_failure(response.status, payload={"status": response.status, "body": body})
            await ctx.upstream.record(host, ok=False, transient=failure.retryable)
            raise failure
        await ctx.upstream.record(host, ok=True)
        if spec.side_effect == SideEffect.READ and (spec.source_config or {}).get("citation_receipts"):
            receipt = sha256_hex(canonical_json({"tool": spec.name, "args": args, "body": body}))[:24]
            return {"data": body, "citation": f"[api:{spec.name}:{receipt}]"}
        return body
