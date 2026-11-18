"""MCP ``tools/list`` sync (LLD 11 section 3.2).

Runs in the executor because only the executor may decrypt the server credential.
"""

from __future__ import annotations

import json
from typing import Any, Protocol

from agent_hub.common.crypto import KeyRing
from agent_hub.common.errors import HubError
from agent_hub.observability.logging import get_logger
from agent_hub.store.records import McpServerRecord
from agent_hub.tools.errors import ToolFailure
from agent_hub.tools.executor.credentials import CiphertextSource, auth_headers, decrypt_credential
from agent_hub.tools.queue import ToolMessage, ToolQueue
from agent_hub.tools.sources.mcp_source import McpConnector, TenantSpecWriter, sync_server

log = get_logger(__name__)


class McpServers(Protocol):
    async def get(self, tenant_id: str, server_id: str) -> McpServerRecord | None: ...
    async def record_sync(
        self, tenant_id: str, server_id: str, *, status: str, error: str | None
    ) -> None: ...


class McpSyncHandler:
    def __init__(
        self,
        *,
        servers: McpServers,
        registry: TenantSpecWriter,
        connector: McpConnector,
        credentials: CiphertextSource,
        keyring: KeyRing,
        queue: ToolQueue,
    ) -> None:
        self._servers = servers
        self._registry = registry
        self._connector = connector
        self._credentials = credentials
        self._keyring = keyring
        self._queue = queue

    async def sync(self, tenant_id: str, server_id: str) -> dict[str, Any]:
        server = await self._servers.get(tenant_id, server_id)
        if server is None:
            return {
                "status": "failed",
                "error": {"code": "MCP_SERVER_NOT_FOUND", "message": "Server not found."},
            }
        try:
            headers: dict[str, str] = {}
            if server.credential_ref:
                secret = await decrypt_credential(
                    self._credentials, self._keyring, tenant_id, server.credential_ref
                )
                headers = auth_headers(secret)
            summary = await sync_server(self._registry, server, self._connector, headers)
        except (HubError, ToolFailure) as exc:
            code = exc.code
            message = exc.message
            await self._servers.record_sync(tenant_id, server_id, status="failed", error=message[:500])
            return {"status": "failed", "error": {"code": code, "message": message}}
        await self._servers.record_sync(tenant_id, server_id, status="ok", error=None)
        return {"status": "succeeded", "summary": summary.as_dict()}

    async def handle(self, msg: ToolMessage) -> bool:
        try:
            server_id = str(json.loads(msg.payload or "{}")["server_id"])
        except (ValueError, KeyError):
            log.warning("bad_mcp_sync_message", msg_id=msg.msg_id)
            return True
        body = await self.sync(msg.tenant_id, server_id)
        await self._queue.publish_reply(msg.tool_call_id, body)
        return True
