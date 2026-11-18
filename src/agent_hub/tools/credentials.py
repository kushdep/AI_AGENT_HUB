"""Tenant tool credentials: write-only storage and metadata (LLD 10 section 3.6).

Decryption lives in ``tools.executor.credentials``; nothing else may import it (import-linter).
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Annotated, Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from agent_hub.common.crypto import KeyRing
from agent_hub.common.errors import ValidationError as HubValidationError
from agent_hub.common.specs import pydantic_errors
from agent_hub.common.tool_specs import CREDENTIAL_NAME_RE
from agent_hub.store.records import CredentialMeta

CredentialKind = Literal["api_key", "bearer", "basic", "oauth2_client_credentials", "postgresql"]


class _Secret(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ApiKeySecret(_Secret):
    kind: Literal["api_key"] = "api_key"
    value: str = Field(min_length=1, max_length=4096)
    header: str = Field(default="X-API-Key", pattern=r"^[A-Za-z0-9-]{1,64}$")


class BearerSecret(_Secret):
    kind: Literal["bearer"] = "bearer"
    token: str = Field(min_length=1, max_length=8192)


class BasicSecret(_Secret):
    kind: Literal["basic"] = "basic"
    username: str = Field(min_length=1, max_length=256)
    password: str = Field(max_length=1024)


class OAuth2Secret(_Secret):
    kind: Literal["oauth2_client_credentials"] = "oauth2_client_credentials"
    token_url: str = Field(pattern=r"^https://")
    client_id: str = Field(min_length=1)
    client_secret: str = Field(min_length=1)
    scope: str | None = None


class DatabaseSecret(_Secret):
    kind: Literal["postgresql"] = "postgresql"
    database_url: str = Field(pattern=r"^postgresql(\+asyncpg)?://", max_length=4096)


Secret = Annotated[
    ApiKeySecret | BearerSecret | BasicSecret | OAuth2Secret | DatabaseSecret, Field(discriminator="kind")
]
_SECRET: TypeAdapter[Any] = TypeAdapter(Secret)


def credential_aad(tenant_id: str, name: str) -> bytes:
    return f"tool_credential:{tenant_id}:{name}".encode()


def parse_secret(kind: CredentialKind, secret: dict[str, Any]) -> dict[str, Any]:
    try:
        model = _SECRET.validate_python({**secret, "kind": kind})
    except ValidationError as exc:
        raise HubValidationError(
            "Credential secret is invalid.", details={"errors": pydantic_errors(exc)}
        ) from exc
    return dict(model.model_dump(exclude={"kind"}))


class CredentialRepo(Protocol):
    async def put(
        self, tenant_id: str, *, name: str, kind: str, ciphertext: bytes, kek_id: str, actor: str
    ) -> CredentialMeta: ...
    async def describe(
        self, tenant_id: str, names: Iterable[str] | None = None
    ) -> dict[str, CredentialMeta]: ...
    async def describe_prefix(self, tenant_id: str, prefix: str) -> dict[str, CredentialMeta]: ...
    async def delete(self, tenant_id: str, name: str) -> bool: ...


class ToolCredentialStore:
    def __init__(self, repo: CredentialRepo, keyring: KeyRing) -> None:
        self._repo = repo
        self._keyring = keyring

    async def put(
        self, tenant_id: str, name: str, kind: CredentialKind, secret: dict[str, Any], actor: str
    ) -> CredentialMeta:
        if not CREDENTIAL_NAME_RE.match(name):
            raise HubValidationError("Credential names are lowercase letters, digits and underscores.")
        clean = parse_secret(kind, secret)
        sealed = self._keyring.encrypt(json.dumps(clean).encode(), aad=credential_aad(tenant_id, name))
        return await self._repo.put(
            tenant_id, name=name, kind=kind, ciphertext=sealed.blob, kek_id=sealed.kek_id, actor=actor
        )

    async def describe(self, tenant_id: str, refs: Iterable[str]) -> dict[str, CredentialMeta]:
        """Metadata for exact names and ``prefix*`` patterns; never reads ciphertext."""
        exact = [r for r in refs if not r.endswith("*")]
        found = await self._repo.describe(tenant_id, exact) if exact else {}
        for ref in refs:
            if ref.endswith("*"):
                found.update(await self._repo.describe_prefix(tenant_id, ref[:-1]))
        return found

    async def list(self, tenant_id: str) -> dict[str, CredentialMeta]:
        return await self._repo.describe(tenant_id)

    async def delete(self, tenant_id: str, name: str) -> bool:
        return await self._repo.delete(tenant_id, name)
