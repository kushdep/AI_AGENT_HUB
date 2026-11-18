"""``Idempotency-Key`` storage for endpoints without an idempotency column (LLD 00 section 8)."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from redis.asyncio import Redis

from agent_hub.common.errors import IdempotencyKeyReused, ValidationError

KEY_RE = re.compile(r"^[\x21-\x7e]{1,128}$")
TTL_S = 86_400


def validate_key(key: str | None) -> str | None:
    if key is None:
        return None
    if not KEY_RE.match(key):
        raise ValidationError("Idempotency-Key must be 1-128 printable ASCII characters.")
    return key


@dataclass(frozen=True)
class StoredResponse:
    status: int
    body: dict[str, Any]


class IdempotencyStore:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    @staticmethod
    def _key(tenant_id: str, scope: str, key: str) -> str:
        return f"hub:idem:{tenant_id}:{scope}:{key}"

    async def lookup(self, tenant_id: str, scope: str, key: str, request_hash: str) -> StoredResponse | None:
        raw = await self._redis.get(self._key(tenant_id, scope, key))
        if raw is None:
            return None
        data = json.loads(raw)
        if data["hash"] != request_hash:
            raise IdempotencyKeyReused("Idempotency-Key was used with a different request body.")
        return StoredResponse(status=int(data["status"]), body=data["body"])

    async def save(
        self, tenant_id: str, scope: str, key: str, request_hash: str, status: int, body: dict[str, Any]
    ) -> None:
        payload = json.dumps({"hash": request_hash, "status": status, "body": body}, default=str)
        await self._redis.set(self._key(tenant_id, scope, key), payload, ex=TTL_S)
