"""FastAPI dependencies: services, principal and role checks (LLD 01 section 4.4)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import Depends, Request
from opentelemetry import trace

from agent_hub.api.services import Services
from agent_hub.common.errors import Forbidden
from agent_hub.identity.principal import HubRole, Principal, current_principal
from agent_hub.observability.logging import hash_user_id


def get_services(request: Request) -> Services:
    services: Services = request.app.state.services
    return services


async def _authenticate(request: Request, services: Services, *, platform: bool) -> Principal:
    principal = await services.authenticator.authenticate(
        request.headers, request.state.request_id, platform=platform
    )
    current_principal.set(principal)
    request.state.tenant_id = principal.tenant_id
    request.state.client_app = principal.client_app
    current = trace.get_current_span()
    current.set_attribute("hub.tenant_id", principal.tenant_id)
    current.set_attribute("hub.user_id_hash", hash_user_id(principal.user_id))
    current.set_attribute("hub.gateway_id", principal.gateway_id)
    current.set_attribute("hub.request_id", principal.request_id)
    if principal.client_app:
        current.set_attribute("hub.client_app", principal.client_app)
    return principal


async def require_principal(request: Request, services: Services = Depends(get_services)) -> Principal:
    return await _authenticate(request, services, platform=False)


async def require_platform_admin(request: Request, services: Services = Depends(get_services)) -> Principal:
    return await _authenticate(request, services, platform=True)


def require_role(*roles: HubRole) -> Callable[..., Awaitable[Principal]]:
    async def dependency(principal: Principal = Depends(require_principal)) -> Principal:
        if not principal.has_role(*roles):
            raise Forbidden("This operation requires role " + " or ".join(r.value for r in roles) + ".")
        return principal

    return dependency
