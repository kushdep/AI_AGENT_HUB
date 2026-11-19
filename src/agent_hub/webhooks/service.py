"""Webhook subscription administration and delivery inspection (LLD 17 section 3.2)."""

from __future__ import annotations

import builtins
from datetime import timedelta
from typing import Any

from agent_hub.audit.models import AuditActor, AuditEmitter, AuditEvent
from agent_hub.common.crypto import Encrypted, KeyRing
from agent_hub.common.egress import EgressPolicy
from agent_hub.common.errors import NotFound, WebhookLimitReached
from agent_hub.common.time import to_rfc3339, utcnow
from agent_hub.identity.principal import Principal
from agent_hub.store.db import MongoDatabase as Database
from agent_hub.store.governance_repositories import WebhookStore
from agent_hub.store.records import WebhookDeliveryRecord, WebhookSubscriptionRecord
from agent_hub.tenancy.settings import TenantSettingsService
from agent_hub.webhooks.models import SECRET_GRACE_S, SubscriptionBody, SubscriptionPatch
from agent_hub.webhooks.outbox import WebhookOutbox
from agent_hub.webhooks.signing import new_secret
from agent_hub.webhooks.urls import validate_url

_BOOTSTRAP_AAD = b"webhook-bootstrap"


def subscription_view(
    row: WebhookSubscriptionRecord, *, secret: str | None = None, include_secret: bool = False
) -> dict[str, Any]:
    view: dict[str, Any] = {
        "id": row.id,
        "url": row.url,
        "description": row.description,
        "events": row.events,
        "filters": row.filters or {},
        "enabled": row.enabled,
        "disabled_reason": row.disabled_reason,
        "consecutive_failures": row.consecutive_failures,
        "created_by": row.created_by,
        "created_at": to_rfc3339(row.created_at),
        "updated_at": to_rfc3339(row.updated_at),
        "links": {
            "self": f"/v1/webhooks/{row.id}",
            "deliveries": f"/v1/webhooks/{row.id}/deliveries",
        },
    }
    if include_secret and secret is not None:
        view["secret"] = secret
    return view


def delivery_view(row: WebhookDeliveryRecord) -> dict[str, Any]:
    return {
        "id": row.id,
        "subscription_id": row.subscription_id,
        "event": row.event,
        "payload": row.payload,
        "status": row.status,
        "attempt": row.attempt,
        "next_attempt_at": to_rfc3339(row.next_attempt_at),
        "last_status_code": row.last_status_code,
        "last_error": row.last_error,
        "created_at": to_rfc3339(row.created_at),
        "delivered_at": to_rfc3339(row.delivered_at),
    }


class WebhookService:
    def __init__(
        self,
        store: WebhookStore,
        db: Database,
        settings: TenantSettingsService,
        keyring: KeyRing,
        policy: EgressPolicy,
        outbox: WebhookOutbox,
        *,
        audit: AuditEmitter | None = None,
    ) -> None:
        self._store = store
        self._db = db
        self._settings = settings
        self._keyring = keyring
        self._policy = policy
        self._outbox = outbox
        self._audit = audit

    def _seal(self, webhook_id: str, secret: str) -> tuple[bytes, str]:
        sealed = self._keyring.encrypt(secret.encode(), aad=webhook_id.encode())
        return sealed.blob, sealed.kek_id

    def _open(self, webhook_id: str, blob: bytes, kek_id: str) -> str:
        plain = self._keyring.decrypt(Encrypted(kek_id, blob), aad=webhook_id.encode())
        return plain.decode()

    def active_secrets(self, row: WebhookSubscriptionRecord) -> list[str]:
        secrets = [self._open(row.id, row.secret_enc, row.kek_id)]
        prev_ok = (
            row.secret_prev_enc is not None
            and row.secret_prev_expires_at
            and row.secret_prev_expires_at > utcnow()
        )
        if prev_ok and row.secret_prev_enc is not None:
            secrets.append(self._open(row.id, row.secret_prev_enc, row.secret_prev_kek_id or row.kek_id))
        return secrets

    async def create(
        self, principal: Principal, body: SubscriptionBody
    ) -> tuple[WebhookSubscriptionRecord, str]:
        tenant = await self._settings.get(principal.tenant_id)
        if await self._store.count(principal.tenant_id) >= tenant.max_webhooks:
            raise WebhookLimitReached("This tenant has reached its webhook subscription limit.")
        url = await validate_url(body.url, self._policy)
        secret = new_secret()
        bootstrap = self._keyring.encrypt(secret.encode(), aad=_BOOTSTRAP_AAD)
        row = await self._store.create(
            principal.tenant_id,
            {
                "url": url,
                "description": body.description,
                "events": body.events,
                "filters": body.filters.model_dump(mode="json"),
                "secret_enc": bootstrap.blob,
                "kek_id": bootstrap.kek_id,
                "enabled": True,
                "created_by": principal.user_id,
            },
        )
        blob, kek_id = self._seal(row.id, secret)
        row = await self._store.update(row.tenant_id, row.id, {"secret_enc": blob, "kek_id": kek_id}) or row
        await self._audit_event(principal, "webhook.created", row.id, success=True)
        return row, secret

    async def list(self, principal: Principal) -> list[WebhookSubscriptionRecord]:
        return await self._store.list(principal.tenant_id)

    async def get(self, principal: Principal, webhook_id: str) -> WebhookSubscriptionRecord:
        row = await self._store.get(principal.tenant_id, webhook_id)
        if row is None:
            raise NotFound("webhook", webhook_id)
        return row

    async def patch(
        self, principal: Principal, webhook_id: str, body: SubscriptionPatch
    ) -> WebhookSubscriptionRecord:
        row = await self.get(principal, webhook_id)
        values: dict[str, Any] = {"updated_at": utcnow()}
        if body.events is not None:
            values["events"] = body.events
        if body.filters is not None:
            values["filters"] = body.filters.model_dump(mode="json")
        if body.enabled is not None:
            values["enabled"] = body.enabled
            if body.enabled:
                values["disabled_reason"] = None
                values["consecutive_failures"] = 0
        if body.description is not None:
            values["description"] = body.description
        updated = await self._store.update(row.tenant_id, webhook_id, values)
        if updated is None:
            raise NotFound("webhook", webhook_id)
        return updated

    async def rotate_secret(
        self, principal: Principal, webhook_id: str
    ) -> tuple[WebhookSubscriptionRecord, str]:
        row = await self.get(principal, webhook_id)
        secret = new_secret()
        blob, kek_id = self._seal(row.id, secret)
        expires = utcnow() + timedelta(seconds=SECRET_GRACE_S)
        updated = await self._store.update(
            row.tenant_id,
            webhook_id,
            {
                "secret_prev_enc": row.secret_enc,
                "secret_prev_kek_id": row.kek_id,
                "secret_prev_expires_at": expires,
                "secret_enc": blob,
                "kek_id": kek_id,
                "updated_at": utcnow(),
            },
        )
        if updated is None:
            raise NotFound("webhook", webhook_id)
        return updated, secret

    async def delete(self, principal: Principal, webhook_id: str) -> None:
        if not await self._store.delete(principal.tenant_id, webhook_id):
            raise NotFound("webhook", webhook_id)
        await self._audit_event(principal, "webhook.deleted", webhook_id, success=True)

    async def test(self, principal: Principal, webhook_id: str) -> WebhookDeliveryRecord:
        row = await self.get(principal, webhook_id)
        async with self._db.tenant_session(principal.tenant_id) as conn:
            delivery_id = await WebhookOutbox.enqueue_subscription(conn, row, "webhook.test", {})
        await self._outbox.publish(row.tenant_id, [delivery_id])
        delivery = await self._store.get_delivery(row.tenant_id, delivery_id)
        assert delivery is not None
        return delivery

    async def list_deliveries(
        self, principal: Principal, webhook_id: str, *, status: str | None = None, limit: int = 50
    ) -> builtins.list[WebhookDeliveryRecord]:
        await self.get(principal, webhook_id)
        return await self._store.list_deliveries(principal.tenant_id, webhook_id, status=status, limit=limit)

    async def redeliver(
        self, principal: Principal, webhook_id: str, delivery_id: str
    ) -> WebhookDeliveryRecord:
        await self.get(principal, webhook_id)
        row = await self._store.get_delivery(principal.tenant_id, delivery_id)
        if row is None or row.subscription_id != webhook_id:
            raise NotFound("delivery", delivery_id)
        updated = await self._store.transition_delivery(
            principal.tenant_id,
            delivery_id,
            to="pending",
            allowed_from=["failed", "dead", "succeeded"],
            values={"attempt": 0, "next_attempt_at": None, "last_error": None, "last_status_code": None},
        )
        if updated is None:
            raise NotFound("delivery", delivery_id)
        await self._outbox.publish(principal.tenant_id, [delivery_id])
        return updated

    async def _audit_event(
        self, principal: Principal, action: str, resource_id: str, *, success: bool
    ) -> None:
        if self._audit is None:
            return
        await self._audit.emit(
            principal.tenant_id,
            AuditEvent(
                action=action,
                outcome="success" if success else "failure",
                actor=AuditActor(type="user", id=principal.user_id, client_app=principal.client_app),
                target_type="webhook",
                target_id=resource_id,
                request_id=principal.request_id,
            ),
        )
