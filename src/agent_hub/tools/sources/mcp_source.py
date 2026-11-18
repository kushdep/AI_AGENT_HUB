"""MCP servers as a tool source (LLD 10 section 3.4).

Sync needs the server's credential, so it runs in the tool executor (the only process that decrypts
credentials); the api requests it over the tools stream.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any, Protocol

from agent_hub.common.errors import HubError
from agent_hub.common.tool_specs import SideEffect, ToolSource, ToolSpec
from agent_hub.store.records import McpServerRecord
from agent_hub.tools.spec import schema_errors

MCP_PREFIX = "mcp"
_SEGMENT_RE = re.compile(r"[^a-z0-9_]+")


@dataclass(frozen=True)
class McpToolInfo:
    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass(frozen=True)
class McpCallResult:
    is_error: bool
    content: list[dict[str, Any]]
    structured: Any = None


class McpConnector(Protocol):
    async def list_tools(self, server: McpServerRecord, headers: Mapping[str, str]) -> list[McpToolInfo]: ...
    async def call_tool(
        self,
        server: McpServerRecord,
        headers: Mapping[str, str],
        tool_name: str,
        args: dict[str, Any],
        timeout_s: float,
    ) -> McpCallResult: ...


class McpTransportError(Exception):
    """Connection or protocol failure; transient for breakers and retries."""


def hub_tool_name(server_name: str, tool_name: str) -> str | None:
    segment = _SEGMENT_RE.sub("_", tool_name.lower()).strip("_")
    segment = re.sub(r"_{2,}", "_", segment)
    if not segment or not segment[0].isalpha():
        return None
    name = f"{MCP_PREFIX}.{server_name}.{segment}"
    return name if len(name) <= 64 else None


def to_spec(server: McpServerRecord, info: McpToolInfo) -> tuple[ToolSpec | None, str | None]:
    """Spec for one upstream tool, or ``(None, reason)`` when it is skipped."""
    overrides: dict[str, Any] = dict(server.tool_overrides.get(info.name) or {})
    if overrides.get("enabled") is False:
        return None, "disabled by override"
    name = hub_tool_name(server.name, info.name)
    if name is None:
        return None, "name cannot be mapped"
    schema = dict(info.input_schema or {"type": "object", "properties": {}})
    schema.setdefault("type", "object")
    schema.setdefault("additionalProperties", False)
    errors = schema_errors(schema)
    if errors:
        return None, "; ".join(errors)
    spec = ToolSpec(
        tenant_id=server.tenant_id,
        name=name,
        title=info.name,
        description=(info.description or info.name)[:1024],
        source=ToolSource.MCP,
        input_schema=schema,
        side_effect=SideEffect(overrides.get("side_effect", "write")),
        requires_approval=overrides.get("requires_approval", "policy"),
        scopes=list(overrides.get("scopes", [])),
        credential_refs=[server.credential_ref] if server.credential_ref else [],
        source_config={"server_id": server.id, "tool_name": info.name},
        tags=["mcp", server.name],
    )
    return spec, None


@dataclass
class SyncSummary:
    added: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    deprecated: list[str] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "added": self.added,
            "updated": self.updated,
            "unchanged": self.unchanged,
            "deprecated": self.deprecated,
            "skipped": self.skipped,
        }


class TenantSpecWriter(Protocol):
    async def find(self, tenant_id: str, name: str, version: int | None = None) -> ToolSpec | None: ...
    async def upsert_tenant(
        self, tenant_id: str, spec: ToolSpec, origin: Any = ...
    ) -> tuple[ToolSpec, bool]: ...
    async def deprecate_missing(self, tenant_id: str, prefix: str, keep: set[str]) -> list[str]: ...


async def sync_server(
    registry: TenantSpecWriter,
    server: McpServerRecord,
    connector: McpConnector,
    headers: Mapping[str, str],
) -> SyncSummary:
    try:
        tools = await connector.list_tools(server, headers)
    except McpTransportError as exc:
        raise HubError(str(exc), code="MCP_SYNC_FAILED", status=502) from exc
    summary = SyncSummary()
    keep: set[str] = set()
    for info in tools:
        spec, reason = to_spec(server, info)
        if spec is None:
            summary.skipped[info.name] = reason or "skipped"
            continue
        keep.add(spec.name)
        existed = await registry.find(server.tenant_id, spec.name) is not None
        stored, changed = await registry.upsert_tenant(server.tenant_id, spec, "mcp")
        if not changed:
            summary.unchanged.append(stored.name)
        elif existed:
            summary.updated.append(stored.name)
        else:
            summary.added.append(stored.name)
    summary.deprecated = await registry.deprecate_missing(
        server.tenant_id, f"{MCP_PREFIX}.{server.name}.", keep
    )
    return summary


class SdkMcpConnector:
    """MCP Python SDK client (streamable HTTP or SSE). One session per call in R1."""

    async def _session(
        self, stack: AsyncExitStack, server: McpServerRecord, headers: Mapping[str, str]
    ) -> Any:
        from mcp import ClientSession

        try:
            if server.transport == "sse":
                from mcp.client.sse import sse_client

                read, write = await stack.enter_async_context(sse_client(server.url, headers=dict(headers)))
            else:
                from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

                client = await stack.enter_async_context(create_mcp_http_client(headers=dict(headers)))
                read, write = await stack.enter_async_context(
                    streamable_http_client(server.url, http_client=client)
                )
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
        except Exception as exc:
            raise McpTransportError(f"MCP server {server.name} is unreachable: {type(exc).__name__}") from exc
        return session

    async def list_tools(self, server: McpServerRecord, headers: Mapping[str, str]) -> list[McpToolInfo]:
        async with AsyncExitStack() as stack:
            session = await self._session(stack, server, headers)
            try:
                listed = await session.list_tools()
            except Exception as exc:
                raise McpTransportError(f"tools/list failed: {type(exc).__name__}") from exc
            return [
                McpToolInfo(
                    name=t.name,
                    description=t.description or "",
                    input_schema=dict(getattr(t, "input_schema", None) or {}),
                )
                for t in listed.tools
            ]

    async def call_tool(
        self,
        server: McpServerRecord,
        headers: Mapping[str, str],
        tool_name: str,
        args: dict[str, Any],
        timeout_s: float,
    ) -> McpCallResult:
        async with AsyncExitStack() as stack:
            session = await self._session(stack, server, headers)
            try:
                result = await session.call_tool(tool_name, args, read_timeout_seconds=timeout_s)
            except Exception as exc:
                raise McpTransportError(f"tools/call failed: {type(exc).__name__}") from exc
            content = [c.model_dump(mode="json") for c in getattr(result, "content", None) or []]
            return McpCallResult(
                is_error=bool(getattr(result, "is_error", False)),
                content=content,
                structured=getattr(result, "structured_content", None),
            )
