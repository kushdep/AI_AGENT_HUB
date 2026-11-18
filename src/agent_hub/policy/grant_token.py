"""Execution grant tokens (LLD 11 section 4.1).

``v1.<b64url(payload)>.<b64url(hmac_sha256(key, payload))>``. ``HUB_GRANT_SIGNING_KEY`` is
``kid:key[,kid:key...]``; the first key signs, all keys verify.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

MIN_KEY_BYTES = 32


class GrantInvalid(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(f"grant token invalid: {reason}")
        self.reason = reason


@dataclass(frozen=True)
class GrantClaims:
    tenant_id: str
    tool_call_id: str
    tool: str
    version: int
    args_hash: str
    exec_context_hash: str
    effect: str
    expires_at: int


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class GrantSigner:
    def __init__(self, spec: str, clock: Callable[[], float] = time.time) -> None:
        keys: dict[str, bytes] = {}
        order: list[str] = []
        for part in (p.strip() for p in spec.split(",")):
            if not part:
                continue
            kid, sep, key = part.partition(":")
            if not sep:
                kid, key = "k1", part
            keys[kid] = key.encode()
            order.append(kid)
        if not order:
            raise ValueError("HUB_GRANT_SIGNING_KEY is empty")
        self._keys = keys
        self._active = order[0]
        self._clock = clock

    @property
    def strong(self) -> bool:
        return all(len(k) >= MIN_KEY_BYTES for k in self._keys.values())

    def _mac(self, kid: str, body: bytes) -> bytes:
        return hmac.new(self._keys[kid], body, hashlib.sha256).digest()

    def sign(
        self,
        *,
        tenant_id: str,
        tool_call_id: str,
        tool: str,
        version: int,
        args_hash: str,
        exec_context_hash: str,
        effect: str,
        ttl_s: float,
    ) -> str:
        payload = {
            "kid": self._active,
            "tid": tenant_id,
            "tcl": tool_call_id,
            "tool": tool,
            "ver": version,
            "ah": args_hash,
            "xh": exec_context_hash,
            "fx": effect,
            "exp": int(self._clock() + ttl_s),
        }
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        return f"v1.{_b64(body)}.{_b64(self._mac(self._active, body))}"

    def verify(self, token: str) -> GrantClaims:
        try:
            version, body_b64, mac_b64 = token.split(".")
            body = _unb64(body_b64)
            mac = _unb64(mac_b64)
            payload: dict[str, Any] = json.loads(body)
        except (ValueError, TypeError) as exc:
            raise GrantInvalid("malformed") from exc
        if version != "v1":
            raise GrantInvalid("version")
        kid = payload.get("kid")
        if kid not in self._keys or not hmac.compare_digest(mac, self._mac(kid, body)):
            raise GrantInvalid("signature")
        if int(payload.get("exp", 0)) < self._clock():
            raise GrantInvalid("expired")
        return GrantClaims(
            tenant_id=payload["tid"],
            tool_call_id=payload["tcl"],
            tool=payload["tool"],
            version=int(payload["ver"]),
            args_hash=payload["ah"],
            exec_context_hash=payload["xh"],
            effect=payload["fx"],
            expires_at=int(payload["exp"]),
        )
