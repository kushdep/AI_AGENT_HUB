"""Gateway identity header parsing (LLD 01 section 3)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from agent_hub.common.errors import IdentityHeadersInvalid, Unauthenticated

TENANT_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
CLIENT_APP_RE = re.compile(r"^[a-z0-9-]{1,64}$")
MAX_USER_ID = 256
MAX_ROLES = 64


@dataclass(frozen=True)
class IdentityHeaders:
    tenant_external_id: str
    user_id: str
    ams_roles: tuple[str, ...]
    client_app: str | None


def bearer_token(authorization: str | None) -> str:
    if not authorization:
        raise Unauthenticated("Missing gateway service token.")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise Unauthenticated("Malformed Authorization header.")
    return token.strip()


def _single(headers: Mapping[str, str], name: str) -> str | None:
    getlist = getattr(headers, "getlist", None)
    if getlist is not None:
        values = getlist(name)
        if len(values) > 1:
            raise IdentityHeadersInvalid(f"Duplicate {name} header.", details={"header": name})
        return values[0] if values else None
    return headers.get(name)


def parse_identity_headers(headers: Mapping[str, str], *, require_user: bool = True) -> IdentityHeaders:
    tenant = _single(headers, "x-tenant-id")
    if not tenant or not TENANT_RE.match(tenant):
        raise IdentityHeadersInvalid(
            "X-Tenant-Id is missing or malformed.", details={"header": "X-Tenant-Id"}
        )

    user = _single(headers, "x-user-id")
    if require_user and (
        not user or len(user) > MAX_USER_ID or not user.isprintable() or user.strip() != user
    ):
        raise IdentityHeadersInvalid("X-User-Id is missing or malformed.", details={"header": "X-User-Id"})

    roles_raw = _single(headers, "x-roles")
    if roles_raw is None:
        raise IdentityHeadersInvalid("X-Roles is missing.", details={"header": "X-Roles"})
    roles = tuple(r.strip() for r in roles_raw.split(",") if r.strip())
    if len(roles) > MAX_ROLES or any(not r.isprintable() or len(r) > 128 for r in roles):
        raise IdentityHeadersInvalid("X-Roles is malformed.", details={"header": "X-Roles"})

    client_app = _single(headers, "x-client-app")
    if client_app is not None and not CLIENT_APP_RE.match(client_app):
        raise IdentityHeadersInvalid("X-Client-App is malformed.", details={"header": "X-Client-App"})

    return IdentityHeaders(
        tenant_external_id=tenant, user_id=user or "", ams_roles=roles, client_app=client_app
    )
