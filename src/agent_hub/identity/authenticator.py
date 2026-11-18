"""Turns a gateway request into a ``Principal`` (LLD 01 section 6.1).

``/admin/v1`` routes authenticate against the platform tenant reference
(``HUB_PLATFORM_TENANT_REF``) instead of a provisioned tenant, so the first tenant can be created.
"""

from __future__ import annotations

from collections.abc import Mapping

from agent_hub.common.errors import Forbidden, HubError, TenantSuspended
from agent_hub.identity.headers import bearer_token, parse_identity_headers
from agent_hub.identity.principal import HubRole, Principal
from agent_hub.identity.roles import RoleMapping
from agent_hub.identity.verifiers import ServiceTokenVerifier
from agent_hub.observability.metrics import auth_failures_total
from agent_hub.tenancy.resolver import TenantResolver

PLATFORM_TENANT_ID = "platform"


class Authenticator:
    def __init__(
        self,
        verifier: ServiceTokenVerifier,
        roles: RoleMapping,
        tenants: TenantResolver,
        *,
        platform_tenant_ref: str = "platform",
    ) -> None:
        self._verifier = verifier
        self._roles = roles
        self._tenants = tenants
        self._platform_ref = platform_tenant_ref

    async def authenticate(
        self, headers: Mapping[str, str], request_id: str, *, platform: bool = False
    ) -> Principal:
        try:
            gateway = await self._verifier.verify(bearer_token(headers.get("authorization")))
            identity = parse_identity_headers(headers)
            roles, scopes = self._roles.map(identity.ams_roles)
            if platform:
                if identity.tenant_external_id != self._platform_ref or HubRole.PLATFORM_ADMIN not in roles:
                    raise Forbidden("Platform administration requires the platform tenant and role.")
                tenant_id = PLATFORM_TENANT_ID
            else:
                tenant = await self._tenants.resolve(identity.tenant_external_id)
                if tenant.status != "active":
                    raise TenantSuspended("Tenant is not active.")
                tenant_id = tenant.tenant_id
            if not roles:
                raise Forbidden("No Hub role is mapped for this principal.")
        except HubError as exc:
            auth_failures_total.labels(reason=exc.code.lower()).inc()
            raise
        return Principal(
            tenant_id=tenant_id,
            tenant_external_id=identity.tenant_external_id,
            user_id=identity.user_id,
            roles=roles,
            scopes=scopes,
            client_app=identity.client_app,
            request_id=request_id,
            gateway_id=gateway.gateway_id,
        )
