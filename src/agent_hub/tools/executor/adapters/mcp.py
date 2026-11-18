"""MCP tools: one session per call through the SDK connector (LLD 11 section 3.2)."""

from __future__ import annotations

from typing import Any, Protocol
from urllib.parse import urlsplit

from agent_hub.common.tool_specs import ToolSpec
from agent_hub.store.records import McpServerRecord
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure, unavailable
from agent_hub.tools.executor.credentials import auth_headers
from agent_hub.tools.sources.mcp_source import McpConnector, McpTransportError


class ServerLookup(Protocol):
    async def get(self, tenant_id: str, server_id: str) -> McpServerRecord | None: ...


async def credential_headers(spec: ToolSpec, ctx: ToolExecContext) -> dict[str, str]:
    if not spec.credential_refs or ctx.credentials is None:
        return {}
    return auth_headers(await ctx.credentials.get(spec.credential_refs[0]))


class McpAdapter:
    def __init__(self, servers: ServerLookup, connector: McpConnector) -> None:
        self._servers = servers
        self._connector = connector

    async def run(self, spec: ToolSpec, args: dict[str, Any], ctx: ToolExecContext) -> Any:
        config = spec.source_config or {}
        server = await self._servers.get(ctx.tenant_id, str(config.get("server_id", "")))
        if server is None or server.status != "active":
            raise unavailable("The MCP server for this tool is not active.")
        host = urlsplit(server.url).hostname or server.url
        if not await ctx.upstream.allow(host):
            raise ToolFailure("TOOL_CIRCUIT_OPEN", f"Upstream {host} is temporarily unavailable.")
        headers = await credential_headers(spec, ctx)
        try:
            result = await self._connector.call_tool(
                server, headers, str(config["tool_name"]), args, max(ctx.remaining(), 0.1)
            )
        except McpTransportError as exc:
            await ctx.upstream.record(host, ok=False)
            raise ToolFailure("TOOL_REMOTE_ERROR", str(exc), retryable=True) from exc
        await ctx.upstream.record(host, ok=True)
        if result.is_error:
            raise ToolFailure(
                "TOOL_REMOTE_ERROR", "The MCP tool reported an error.", payload={"content": result.content}
            )
        if result.structured is not None:
            return result.structured
        return {"content": result.content}
