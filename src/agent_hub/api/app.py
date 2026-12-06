"""Application factories for the public API (:8080) and internal probes (:9000)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import APIRouter, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from agent_hub import __version__
from agent_hub.api.errors import hub_error_response, install_error_handlers
from agent_hub.api.middleware import RequestContextMiddleware
from agent_hub.api.routers import (
    admin,
    agents,
    approvals,
    audit,
    evaluation,
    extensions,
    format_profiles,
    jobs,
    knowledge,
    runs,
    search,
    service_history,
    sessions,
    tool_admin,
    tool_calls,
    tools,
    webhooks,
    workflows,
)
from agent_hub.api.services import Services
from agent_hub.common.errors import HubError

partner = APIRouter(prefix="/partner/v1", tags=["partner"])


@partner.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False)
async def partner_reserved(request: Request, path: str) -> JSONResponse:
    return hub_error_response(
        request, HubError("Partner API is not available yet.", code="NOT_IMPLEMENTED", status=501)
    )


def create_app(services: Services) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        for start in services.startup:
            await start()
        try:
            yield
        finally:
            for stop in reversed(services.shutdown):
                await stop()

    app = FastAPI(title="Agent Hub", version=__version__, lifespan=lifespan)
    app.state.services = services
    install_error_handlers(app)
    for router in (
        sessions.router,
        runs.router,
        jobs.router,
        extensions.router,
        evaluation.router,
        knowledge.router,
        agents.router,
        tools.router,
        tool_calls.router,
        tool_admin.router,
        format_profiles.router,
        service_history.router,
        search.router,
        approvals.router,
        audit.router,
        admin.router,
        webhooks.router,
        workflows.router,
        partner,
    ):
        app.include_router(router)
    app.add_middleware(
        RequestContextMiddleware,
        max_body_bytes=services.settings.max_body_bytes,
        max_upload_bytes=services.settings.max_upload_bytes,
    )
    if origins := [o.strip() for o in services.settings.cors_origins.split(",") if o.strip()]:
        # Added last, so it runs first: preflight OPTIONS is answered before auth or body checks.
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["*"],
            expose_headers=["Content-Disposition", "X-Request-Id"],
        )
    return app


def create_internal_app(services: Services) -> FastAPI:
    app = FastAPI(title="Agent Hub internal", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    async def healthz() -> PlainTextResponse:
        return PlainTextResponse("ok")

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        checks = await services.readiness()
        return JSONResponse({"checks": checks}, status_code=200 if all(checks.values()) else 503)

    @app.get("/metrics")
    async def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return app
