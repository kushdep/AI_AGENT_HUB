from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass

import httpx
import jwt
import pytest
import respx
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.datastructures import Headers

from agent_hub.common.errors import (
    Forbidden,
    IdentityHeadersInvalid,
    TenantNotProvisioned,
    TenantSuspended,
    Unauthenticated,
)
from agent_hub.identity.authenticator import PLATFORM_TENANT_ID, Authenticator
from agent_hub.identity.headers import bearer_token, parse_identity_headers
from agent_hub.identity.principal import HubRole
from agent_hub.identity.roles import RoleMapping
from agent_hub.identity.verifiers import JwksVerifier, SharedSecretVerifier

TOKEN = "gateway-token"
ROLES = RoleMapping.from_dict(
    {
        "ams_roles": {
            "crm.user": ["hub.user"],
            "tenant.admin": ["hub.user", "hub.admin"],
            "platform.operator": ["hub.platform_admin"],
        },
        "role_scopes": {"hub.user": ["runs:write", "runs:read"], "hub.admin": ["tenant:admin"]},
    }
)


def headers(**overrides: str | None) -> Headers:
    values: dict[str, str | None] = {
        "authorization": f"Bearer {TOKEN}",
        "x-tenant-id": "acme",
        "x-user-id": "user-1",
        "x-roles": "crm.user",
        "x-client-app": "crm",
    }
    values.update({k.replace("_", "-"): v for k, v in overrides.items()})
    return Headers({k: v for k, v in values.items() if v is not None})


@dataclass(frozen=True)
class Ref:
    tenant_id: str
    status: str


class FakeResolver:
    def __init__(self, tenants: dict[str, Ref]) -> None:
        self.tenants = tenants

    async def resolve(self, external_id: str) -> Ref:
        if external_id not in self.tenants:
            raise TenantNotProvisioned("Tenant is not provisioned.")
        return self.tenants[external_id]


def authenticator(status: str = "active") -> Authenticator:
    verifier = SharedSecretVerifier([hashlib.sha256(TOKEN.encode()).hexdigest()], gateway_id="gw")
    return Authenticator(verifier, ROLES, FakeResolver({"acme": Ref("ten_acme", status)}))


class TestHeaders:
    def test_parses_identity(self) -> None:
        identity = parse_identity_headers(headers(x_roles="crm.user, tenant.admin ,"))
        assert identity.tenant_external_id == "acme"
        assert identity.ams_roles == ("crm.user", "tenant.admin")
        assert identity.client_app == "crm"

    @pytest.mark.parametrize(
        ("override", "header"),
        [
            ({"x_tenant_id": None}, "X-Tenant-Id"),
            ({"x_tenant_id": "bad tenant"}, "X-Tenant-Id"),
            ({"x_user_id": None}, "X-User-Id"),
            ({"x_user_id": "u" * 257}, "X-User-Id"),
            ({"x_roles": None}, "X-Roles"),
            ({"x_client_app": "Bad_App"}, "X-Client-App"),
        ],
    )
    def test_rejects_malformed(self, override: dict[str, str | None], header: str) -> None:
        with pytest.raises(IdentityHeadersInvalid) as info:
            parse_identity_headers(headers(**override))
        assert info.value.details["header"] == header

    def test_duplicate_header_rejected(self) -> None:
        raw = Headers(
            raw=[(b"x-tenant-id", b"a"), (b"x-tenant-id", b"b"), (b"x-user-id", b"u"), (b"x-roles", b"r")]
        )
        with pytest.raises(IdentityHeadersInvalid, match="Duplicate"):
            parse_identity_headers(raw)

    @pytest.mark.parametrize("value", [None, "", "Basic abc", "Bearer   "])
    def test_bearer_token_errors(self, value: str | None) -> None:
        with pytest.raises(Unauthenticated):
            bearer_token(value)


class TestRoles:
    def test_unknown_roles_ignored_and_scopes_merged(self) -> None:
        roles, scopes = ROLES.map(["tenant.admin", "unknown.role"])
        assert roles == {HubRole.USER, HubRole.ADMIN}
        assert scopes == {"runs:write", "runs:read", "tenant:admin"}


class TestSharedSecret:
    async def test_accepts_current_and_next_hash(self) -> None:
        verifier = SharedSecretVerifier(
            [hashlib.sha256(b"old").hexdigest(), hashlib.sha256(b"new").hexdigest().upper()], gateway_id="gw"
        )
        assert (await verifier.verify("old")).gateway_id == "gw"
        assert (await verifier.verify("new")).gateway_id == "gw"
        with pytest.raises(Unauthenticated):
            await verifier.verify("other")


class TestJwks:
    @pytest.fixture
    def signing(self) -> tuple[rsa.RSAPrivateKey, dict[str, object]]:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        jwk = jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key(), as_dict=True)
        jwk.update({"kid": "k1", "alg": "RS256", "use": "sig"})
        return key, {"keys": [jwk]}

    def token(self, key: rsa.RSAPrivateKey, **claims: object) -> str:
        payload = {
            "sub": "gw",
            "aud": "agent-hub",
            "iss": "https://gw",
            "exp": int(time.time()) + 60,
            **claims,
        }
        return jwt.encode(payload, key, algorithm="RS256", headers={"kid": "k1"})

    @respx.mock
    async def test_valid_token(self, signing: tuple[rsa.RSAPrivateKey, dict[str, object]]) -> None:
        key, jwks = signing
        route = respx.get("https://gw/jwks").mock(return_value=httpx.Response(200, json=jwks))
        verifier = JwksVerifier(
            "https://gw/jwks", issuer="https://gw", audience="agent-hub", allowed_subjects=["gw"]
        )
        identity = await verifier.verify(self.token(key))
        assert identity.gateway_id == "gw" and identity.token_id == "k1"
        await verifier.verify(self.token(key))
        assert route.call_count == 1  # cached

    @respx.mock
    async def test_rejects_wrong_audience_subject_and_expiry(
        self, signing: tuple[rsa.RSAPrivateKey, dict[str, object]]
    ) -> None:
        key, jwks = signing
        respx.get("https://gw/jwks").mock(return_value=httpx.Response(200, json=jwks))
        verifier = JwksVerifier(
            "https://gw/jwks", issuer="https://gw", audience="agent-hub", allowed_subjects=["gw"]
        )
        for bad in (
            self.token(key, aud="other"),
            self.token(key, sub="intruder"),
            self.token(key, exp=int(time.time()) - 3600),
            "not-a-jwt",
        ):
            with pytest.raises(Unauthenticated):
                await verifier.verify(bad)

    @respx.mock
    async def test_jwks_unavailable(self, signing: tuple[rsa.RSAPrivateKey, dict[str, object]]) -> None:
        key, _ = signing
        respx.get("https://gw/jwks").mock(side_effect=httpx.ConnectError("down"))
        verifier = JwksVerifier("https://gw/jwks", issuer=None, audience="agent-hub", allowed_subjects=[])
        with pytest.raises(Unauthenticated, match="unavailable"):
            await verifier.verify(self.token(key))


class TestAuthenticator:
    async def test_builds_principal(self) -> None:
        principal = await authenticator().authenticate(headers(x_roles="tenant.admin"), "req_1")
        assert principal.tenant_id == "ten_acme"
        assert principal.is_admin and principal.has_role(HubRole.USER)
        assert principal.request_id == "req_1" and principal.gateway_id == "gw"
        assert principal.snapshot()["client_app"] == "crm"

    async def test_bad_token(self) -> None:
        with pytest.raises(Unauthenticated):
            await authenticator().authenticate(headers(authorization="Bearer wrong"), "req_1")

    async def test_unknown_tenant(self) -> None:
        with pytest.raises(TenantNotProvisioned):
            await authenticator().authenticate(headers(x_tenant_id="other"), "req_1")

    async def test_suspended_tenant(self) -> None:
        with pytest.raises(TenantSuspended):
            await authenticator("suspended").authenticate(headers(), "req_1")

    async def test_no_mapped_role(self) -> None:
        with pytest.raises(Forbidden):
            await authenticator().authenticate(headers(x_roles="unknown"), "req_1")

    async def test_platform_admin(self) -> None:
        principal = await authenticator().authenticate(
            headers(x_tenant_id="platform", x_roles="platform.operator"), "req_1", platform=True
        )
        assert principal.tenant_id == PLATFORM_TENANT_ID

    async def test_platform_requires_platform_tenant_and_role(self) -> None:
        with pytest.raises(Forbidden):
            await authenticator().authenticate(headers(x_roles="platform.operator"), "req_1", platform=True)
        with pytest.raises(Forbidden):
            await authenticator().authenticate(headers(x_tenant_id="platform"), "req_1", platform=True)
