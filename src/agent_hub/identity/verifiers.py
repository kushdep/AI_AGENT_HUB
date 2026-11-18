"""Gateway service token verification (LLD 01 section 4.1)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import time
from typing import Any, Protocol

import httpx
import jwt

from agent_hub.common.errors import Unauthenticated
from agent_hub.identity.principal import GatewayIdentity


class ServiceTokenVerifier(Protocol):
    async def verify(self, token: str) -> GatewayIdentity: ...


class SharedSecretVerifier:
    """Compares SHA-256 of the presented token with each configured hash (current + next)."""

    def __init__(self, token_hashes: list[str], gateway_id: str) -> None:
        if not token_hashes:
            raise ValueError("at least one gateway token hash is required")
        self._hashes = [h.lower() for h in token_hashes]
        self._gateway_id = gateway_id

    async def verify(self, token: str) -> GatewayIdentity:
        presented = hashlib.sha256(token.encode()).hexdigest()
        matched = False
        for expected in self._hashes:
            matched |= hmac.compare_digest(presented, expected)
        if not matched:
            raise Unauthenticated("Gateway token is not valid.")
        return GatewayIdentity(gateway_id=self._gateway_id, token_id=presented[:12])


class JwksVerifier:
    """RS256 / ES256 JWTs from the gateway. JWKS cached 10 min, refreshed on unknown ``kid``."""

    CACHE_TTL_S = 600
    MIN_REFRESH_INTERVAL_S = 60
    LEEWAY_S = 60

    def __init__(
        self,
        jwks_url: str,
        *,
        issuer: str | None,
        audience: str,
        allowed_subjects: list[str],
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self._url = jwks_url
        self._issuer = issuer
        self._audience = audience
        self._subjects = set(allowed_subjects)
        self._http = http or httpx.AsyncClient(timeout=5)
        self._keys: dict[str, Any] = {}
        self._fetched_at = 0.0
        self._lock = asyncio.Lock()

    async def _refresh(self, force: bool) -> None:
        async with self._lock:
            age = time.monotonic() - self._fetched_at
            if self._keys and age < (self.MIN_REFRESH_INTERVAL_S if force else self.CACHE_TTL_S):
                return
            response = await self._http.get(self._url)
            response.raise_for_status()
            keyset = jwt.PyJWKSet.from_dict(response.json())
            self._keys = {k.key_id: k for k in keyset.keys if k.key_id}
            self._fetched_at = time.monotonic()

    async def verify(self, token: str) -> GatewayIdentity:
        try:
            kid = jwt.get_unverified_header(token).get("kid")
        except jwt.PyJWTError as exc:
            raise Unauthenticated("Gateway token is malformed.") from exc
        if not isinstance(kid, str):
            raise Unauthenticated("Gateway token has no key id.")
        try:
            await self._refresh(force=False)
            if kid not in self._keys:
                await self._refresh(force=True)
        except httpx.HTTPError as exc:
            raise Unauthenticated("Gateway signing keys are unavailable.") from exc
        key = self._keys.get(kid)
        if key is None:
            raise Unauthenticated("Gateway token key is unknown.")
        try:
            claims = jwt.decode(
                token,
                key.key,
                algorithms=["RS256", "ES256"],
                audience=self._audience,
                issuer=self._issuer,
                leeway=self.LEEWAY_S,
                options={"require": ["exp", "sub"]},
            )
        except jwt.PyJWTError as exc:
            raise Unauthenticated("Gateway token is not valid.") from exc
        subject = str(claims["sub"])
        if self._subjects and subject not in self._subjects:
            raise Unauthenticated("Gateway token subject is not allowed.")
        return GatewayIdentity(gateway_id=subject, token_id=kid)
