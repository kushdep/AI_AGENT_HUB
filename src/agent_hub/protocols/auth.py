from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from typing import Any

from agent_hub.common.crypto import Encrypted, KeyRing
from agent_hub.common.errors import RateLimited, Unauthenticated
from agent_hub.common.ids import new_id


class PartnerAuth:
    def __init__(self, store: Any, triggers: Any, redis: Any, keyring: KeyRing) -> None:
        self.store, self.triggers, self.redis, self.keyring = store, triggers, redis, keyring

    async def create(self, tenant: str, name: str, principal_id: str, rpm: int = 60) -> dict[str, Any]:
        await self.triggers.principal(tenant, principal_id)
        id_ = new_id("par")
        secret = secrets.token_urlsafe(32)
        signing = secrets.token_urlsafe(32)
        token = f"hubp_{id_}.{secret}"
        sealed = self.keyring.encrypt(signing.encode(), aad=id_.encode())
        await self.store.insert(
            "partners",
            tenant,
            {
                "id": id_,
                "principal_id": principal_id,
                "name": name,
                "token_hash": hashlib.sha256(token.encode()).hexdigest(),
                "webhook_secret": sealed.blob,
                "kek_id": sealed.kek_id,
                "rpm": rpm,
                "enabled": True,
            },
        )
        return {"id": id_, "token": token, "webhook_signing_secret": signing}

    async def authenticate(self, authorization: str) -> tuple[Any, dict[str, Any]]:
        prefix, _, token = authorization.partition(" ")
        if prefix != "Bearer" or not token.startswith("hubp_par_") or "." not in token:
            raise Unauthenticated("A partner token is required on this listener.")
        id_ = token[5:].split(".", 1)[0]
        try:
            partner = await self.store.partner_identity(id_)
        except Exception as exc:
            raise Unauthenticated("Invalid partner token.") from exc
        if not partner["enabled"] or not hmac.compare_digest(
            partner["token_hash"], hashlib.sha256(token.encode()).hexdigest()
        ):
            raise Unauthenticated("Invalid partner token.")
        key = f"hub:partner:{id_}:rate:{int(time.time()) // 60}"
        count = await self.redis.incr(key)
        if count == 1:
            await self.redis.expire(key, 120)
        if count > partner["rpm"]:
            raise RateLimited("Partner rate limit exceeded.", retry_after_s=60)
        principal = await self.triggers.principal(partner["tenant_id"], partner["principal_id"])
        return principal, partner

    def verify_webhook(
        self,
        partner: dict[str, Any],
        body: bytes,
        timestamp: str,
        event_id: str,
        signature: str,
        *,
        now: float | None = None,
    ) -> None:
        try:
            stamp = int(timestamp)
        except ValueError as exc:
            raise Unauthenticated("Invalid webhook timestamp.") from exc
        if (
            abs((now if now is not None else time.time()) - stamp) > 300
            or not event_id
            or len(event_id) > 200
        ):
            raise Unauthenticated("Expired or invalid webhook.")
        secret = self.keyring.decrypt(
            Encrypted(partner["kek_id"], partner["webhook_secret"]), aad=partner["id"].encode()
        )
        data = timestamp.encode() + b"." + event_id.encode() + b"." + body
        expected = "sha256=" + hmac.new(secret, data, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise Unauthenticated("Invalid webhook signature.")
