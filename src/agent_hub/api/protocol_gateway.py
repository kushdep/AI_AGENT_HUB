"""Separate partner listener. No gateway identity-header authentication is mounted here."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from mcp import types as mt
from mcp.server import Server
from sse_starlette import EventSourceResponse

from agent_hub.api.errors import install_error_handlers
from agent_hub.api.middleware import RequestContextMiddleware
from agent_hub.api.services import Services
from agent_hub.common.errors import HubError, NotFound
from agent_hub.policy.models import PolicySubject
from agent_hub.protocols.a2a import A2AService, agent_card
from agent_hub.tools.direct import InvokeRequest
from agent_hub.tools.gateway import ToolCallResult

partner_context: ContextVar[tuple[Any, dict[str, Any]] | None] = ContextVar("partner_context", default=None)


def authenticated() -> tuple[Any, dict[str, Any]]:
    value = partner_context.get()
    if value is None:
        raise HubError("Partner authentication is required.", code="UNAUTHENTICATED", status=401)
    return value


def create_protocol_app(services: Services) -> FastAPI:
    assert services.extensions is not None
    extensions = services.extensions
    a2a = A2AService(extensions.store, services.runs)

    async def list_tools(ctx: Any, params: Any) -> mt.ListToolsResult:
        p, _ = authenticated()
        if services.tools is None:
            return mt.ListToolsResult(tools=[])
        rows = await services.tools.catalog(PolicySubject.from_principal(p))
        tools = [
            mt.Tool(name=tool.name, description=tool.description, input_schema=tool.input_schema)
            for tool, _hint in rows
        ]
        if "tools:read" in p.scopes:
            tools.append(
                mt.Tool(
                    name="hub.tool_status",
                    description="Poll an owned tool call receipt.",
                    input_schema={
                        "type": "object",
                        "properties": {"id": {"type": "string"}},
                        "required": ["id"],
                        "additionalProperties": False,
                    },
                )
            )
        return mt.ListToolsResult(tools=tools)

    async def call_tool(ctx: Any, params: Any) -> mt.CallToolResult:
        p, _ = authenticated()
        if services.tools is None:
            raise HubError("Tools are unavailable.", code="TOOL_UNAVAILABLE")
        try:
            if params.name == "hub.tool_status":
                if "tools:read" not in p.scopes:
                    raise NotFound("tool", params.name)
                record = await services.tools.get_call(
                    PolicySubject.from_principal(p), params.arguments["id"], is_admin=False
                )
                result = ToolCallResult.from_record(record)
            else:
                meta = params.meta.model_dump(by_alias=True) if params.meta else {}
                result = await services.tools.invoke(
                    PolicySubject.from_principal(p),
                    params.name,
                    InvokeRequest(
                        args=params.arguments or {}, confirm=bool(meta.get("hub/confirm")), mode="async"
                    ),
                    idempotency_key=meta.get("hub/idempotencyKey"),
                    request_id=p.request_id,
                )
            data = result.model_dump(mode="json")
            return mt.CallToolResult(
                content=[mt.TextContent(type="text", text=json.dumps(data))],
                structured_content=data,
                is_error=result.status in {"failed", "cancelled"},
            )
        except HubError as exc:
            return mt.CallToolResult(content=[mt.TextContent(type="text", text=exc.message)], is_error=True)

    mcp = Server(
        "agent-hub", version=services.settings.version, on_list_tools=list_tools, on_call_tool=call_tool
    )
    mcp_app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        host="0.0.0.0",  # noqa: S104 - isolated partner listener
        max_request_body_size=services.settings.max_body_bytes,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> Any:
        for start in services.startup:
            await start()
        async with mcp_app.router.lifespan_context(mcp_app):
            try:
                yield
            finally:
                for stop in reversed(services.shutdown):
                    await stop()

    app = FastAPI(title="Agent Hub partner protocols", lifespan=lifespan)
    install_error_handlers(app)
    app.add_middleware(RequestContextMiddleware, max_body_bytes=services.settings.max_body_bytes)

    @app.middleware("http")
    async def authenticate(request: Request, call_next: Any) -> Any:
        if request.url.path in {"/healthz", "/readyz"}:
            return await call_next(request)
        try:
            p, partner = await extensions.partners.authenticate(request.headers.get("authorization", ""))
        except HubError as exc:
            return JSONResponse(
                exc.envelope(getattr(request.state, "request_id", None)), status_code=exc.status
            )
        token = partner_context.set((p, partner))
        try:
            return await call_next(request)
        finally:
            partner_context.reset(token)

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def ready() -> dict[str, Any]:
        return await services.readiness()

    @app.post("/events/{event_type}")
    async def event(event_type: str, request: Request) -> dict[str, Any]:
        p, partner = authenticated()
        body = await request.body()
        event_id = request.headers.get("x-event-id", "")
        extensions.partners.verify_webhook(
            partner,
            body,
            request.headers.get("x-event-timestamp", ""),
            event_id,
            request.headers.get("x-event-signature", ""),
        )
        try:
            payload = json.loads(body)
        except ValueError as exc:
            raise HubError("Invalid event JSON.", code="INVALID_ARGUMENTS", status=400) from exc
        if not isinstance(payload, dict):
            raise HubError("Event body must be an object.", code="INVALID_ARGUMENTS", status=400)
        receipts = await extensions.triggers.event(p.tenant_id, event_id, event_type, payload)
        return {"receipts": [r["id"] for r in receipts]}

    @app.get("/.well-known/agent-card.json")
    async def card(request: Request, agent_id: str = "platform:hub-router") -> dict[str, Any]:
        p, _ = authenticated()
        enabled = await services.agents.get_enabled(p.tenant_id, agent_id)
        if enabled is None:
            raise NotFound("agent", agent_id)
        return agent_card(enabled, str(request.base_url))

    @app.get("/a2a/{agent_id}/.well-known/agent-card.json")
    async def agent_specific_card(agent_id: str, request: Request) -> dict[str, Any]:
        return await card(request, agent_id)

    async def stream(request: Request, p: Any, partner: str, task: dict[str, Any], rpc_id: Any) -> Any:
        run = await a2a.owned(p, partner, task["id"])

        async def generate() -> Any:
            yield {"data": json.dumps({"jsonrpc": "2.0", "id": rpc_id, "result": {"task": task}})}
            if run.status in {"succeeded", "failed", "cancelled"}:
                return
            after = int(request.headers.get("last-event-id", "0").rsplit(":", 1)[-1])
            async for event in services.fanout.subscribe(p.tenant_id, run.id, after):
                updated = await a2a.get(p, partner, task["id"])
                if event.type == "run.completed" and updated.get("artifacts"):
                    yield {
                        "id": str(event.seq),
                        "data": json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": rpc_id,
                                "result": {
                                    "artifactUpdate": {
                                        "taskId": task["id"],
                                        "contextId": run.id,
                                        "artifact": updated["artifacts"][0],
                                        "append": False,
                                        "lastChunk": True,
                                    }
                                },
                            }
                        ),
                    }
                yield {
                    "id": str(event.seq),
                    "data": json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": rpc_id,
                            "result": {
                                "statusUpdate": {
                                    "taskId": task["id"],
                                    "contextId": run.id,
                                    "status": updated["status"],
                                    "final": event.terminal,
                                }
                            },
                        }
                    ),
                }
                if event.terminal:
                    return

        return EventSourceResponse(generate())

    @app.post("/a2a/{agent_id}")
    async def rpc(agent_id: str, request: Request) -> Any:
        p, partner = authenticated()
        try:
            body = await request.json()
        except ValueError:
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        if not isinstance(body, dict):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
        rpc_id = body.get("id")
        if body.get("jsonrpc") != "2.0":
            return JSONResponse(
                {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": -32600, "message": "Invalid request"}}
            )
        params = body.get("params") or {}
        method = body.get("method")
        try:
            if not isinstance(params, dict):
                raise ValueError("Parameters must be an object")
            if method in {"SendMessage", "SendStreamingMessage"}:
                task = await a2a.send(p, partner["id"], agent_id, params)
                if method == "SendStreamingMessage":
                    return await stream(request, p, partner["id"], task, rpc_id)
                result = {"task": task}
            elif method in {"GetTask", "CancelTask", "SubscribeToTask"}:
                id_ = params["id"]
                owned = await a2a.owned(p, partner["id"], id_)
                if owned.agent_id != agent_id:
                    raise NotFound("task", id_)
                result = await (
                    a2a.cancel(p, partner["id"], id_)
                    if method == "CancelTask"
                    else a2a.get(p, partner["id"], id_)
                )
                if method == "SubscribeToTask":
                    return await stream(request, p, partner["id"], result, rpc_id)
            else:
                return {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "error": {"code": -32601, "message": "Method not found"},
                }
            return {"jsonrpc": "2.0", "id": rpc_id, "result": result}
        except (ValueError, KeyError, TypeError):
            return {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "error": {"code": -32602, "message": "Invalid parameters"},
            }
        except HubError as exc:
            return {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "error": {"code": -32001 if exc.status == 404 else -32002, "message": exc.message},
            }

    app.mount("/", mcp_app)
    return app


async def run_protocol_gateway(settings: Any) -> None:
    import uvicorn

    from agent_hub.api.main import build_services
    from agent_hub.observability.health_server import HealthServer
    from agent_hub.observability.logging import configure_logging

    settings.require("protocol-gateway")
    configure_logging("protocol-gateway", settings.log_level, settings.version)
    services = build_services(settings, partner_only=True)
    health = HealthServer(settings.internal_port, services.readiness)
    await health.start()
    try:
        await uvicorn.Server(
            uvicorn.Config(
                create_protocol_app(services),
                host="0.0.0.0",  # noqa: S104 - isolated partner listener
                port=settings.partner_port,
                proxy_headers=False,
                log_config=None,
            )
        ).serve()
    finally:
        await health.stop()
