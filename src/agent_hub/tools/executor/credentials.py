"""ToolCredentialResolver: metadata first, decrypt on use (LLD 12 section 3.4).

The only module that decrypts tool credentials (import-linter contract).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, Protocol

from agent_hub.common.crypto import CryptoError, Encrypted, KeyRing
from agent_hub.common.tool_specs import ToolSpec
from agent_hub.store.records import CredentialMeta
from agent_hub.tools.credentials import credential_aad
from agent_hub.tools.errors import ToolFailure, credential_missing


class CiphertextSource(Protocol):
    async def get_ciphertext(self, tenant_id: str, name: str) -> tuple[bytes, CredentialMeta] | None: ...


async def decrypt_credential(
    source: CiphertextSource, keyring: KeyRing, tenant_id: str, name: str
) -> dict[str, Any]:
    row = await source.get_ciphertext(tenant_id, name)
    if row is None:
        raise credential_missing(name)
    blob, meta = row
    try:
        plain = keyring.decrypt(Encrypted(meta.kek_id, blob), aad=credential_aad(tenant_id, name))
    except CryptoError as exc:
        raise ToolFailure("TOOL_CREDENTIAL_MISSING", f"Credential {name} cannot be decrypted.") from exc
    secret: dict[str, Any] = {"kind": meta.kind, **json.loads(plain)}
    return secret


class CallCredentials:
    def __init__(
        self,
        source: CiphertextSource,
        keyring: KeyRing,
        *,
        tenant_id: str,
        spec: ToolSpec,
        described: Mapping[str, CredentialMeta],
    ) -> None:
        self._source = source
        self._keyring = keyring
        self._tenant = tenant_id
        self._spec = spec
        self._described = {k: v for k, v in described.items() if spec.allows_credential(k)}
        self._plain: dict[str, dict[str, Any]] = {}

    @property
    def described(self) -> Mapping[str, CredentialMeta]:
        return self._described

    def describe(self, name: str) -> CredentialMeta | None:
        if not self._spec.allows_credential(name):
            return None
        return self._described.get(name)

    def configured(self, prefix: str = "") -> list[str]:
        return sorted(n for n in self._described if n.startswith(prefix))

    async def get(self, name: str) -> dict[str, Any]:
        if not self._spec.allows_credential(name):
            raise credential_missing(name)
        if name not in self._plain:
            self._plain[name] = await decrypt_credential(self._source, self._keyring, self._tenant, name)
        return dict(self._plain[name])


def auth_headers(secret: Mapping[str, Any]) -> dict[str, str]:
    """HTTP headers for MCP and OpenAPI calls; OAuth2 tokens are fetched by the adapter."""
    kind = secret.get("kind")
    if kind == "api_key":
        return {str(secret.get("header") or "X-API-Key"): str(secret["value"])}
    if kind == "bearer":
        return {"Authorization": f"Bearer {secret['token']}"}
    if kind == "basic":
        import base64

        raw = f"{secret['username']}:{secret['password']}".encode()
        return {"Authorization": f"Basic {base64.b64encode(raw).decode()}"}
    return {}
