"""Cursor pagination. Cursors are base64url JSON plus an HMAC bound to the tenant."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass
from typing import Any

from agent_hub.common.errors import ValidationError

MAX_LIMIT = 200
DEFAULT_LIMIT = 50


@dataclass(frozen=True)
class Cursor:
    id: str
    ts: str | None = None


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


class CursorCodec:
    def __init__(self, signing_key: bytes) -> None:
        if not signing_key:
            raise ValueError("cursor signing key must not be empty")
        self._key = signing_key

    def _sign(self, tenant_id: str, body: bytes) -> str:
        return _b64(hmac.new(self._key, tenant_id.encode() + b"|" + body, hashlib.sha256).digest()[:16])

    def encode(self, tenant_id: str, cursor: Cursor) -> str:
        body = json.dumps({"id": cursor.id, "ts": cursor.ts}, separators=(",", ":")).encode()
        return f"{_b64(body)}.{self._sign(tenant_id, body)}"

    def decode(self, tenant_id: str, token: str) -> Cursor:
        try:
            encoded, signature = token.split(".", 1)
            body = _unb64(encoded)
        except ValueError as exc:
            raise ValidationError("Invalid cursor.") from exc
        if not hmac.compare_digest(signature, self._sign(tenant_id, body)):
            raise ValidationError("Invalid cursor.")
        data: dict[str, Any] = json.loads(body)
        return Cursor(id=str(data["id"]), ts=data.get("ts"))


def clamp_limit(limit: int | None) -> int:
    if limit is None:
        return DEFAULT_LIMIT
    if limit < 1 or limit > MAX_LIMIT:
        raise ValidationError(f"limit must be between 1 and {MAX_LIMIT}.")
    return limit
