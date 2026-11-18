"""Signed HTTP delivery to subscriber endpoints (LLD 17 section 3.4)."""

from __future__ import annotations

import time
from typing import Any

from agent_hub.common.egress import EgressBlocked, GuardedHttp
from agent_hub.common.jsonutil import canonical_json
from agent_hub.observability.metrics import webhook_deliveries_total, webhook_delivery_seconds
from agent_hub.store.records import WebhookDeliveryRecord, WebhookSubscriptionRecord
from agent_hub.webhooks.service import WebhookService
from agent_hub.webhooks.signing import signature_header


class WebhookSender:
    def __init__(self, *, service: WebhookService, client: GuardedHttp, timeout_s: float) -> None:
        self._service = service
        self._client = client
        self._timeout_s = timeout_s

    async def deliver(
        self, sub: WebhookSubscriptionRecord, delivery: WebhookDeliveryRecord
    ) -> dict[str, Any]:
        body = canonical_json(delivery.payload).encode()
        timestamp = int(time.time())
        secrets = self._service.active_secrets(sub)
        headers = {
            "Content-Type": "application/json",
            "X-Hub-Event": delivery.event,
            "X-Hub-Delivery": delivery.id,
            "X-Hub-Timestamp": str(timestamp),
            "X-Hub-Signature": signature_header(secrets, timestamp, body),
        }
        data = delivery.payload.get("data") or {}
        request_id = data.get("request_id") if isinstance(data, dict) else None
        if request_id:
            headers["X-Request-Id"] = str(request_id)
        started = time.perf_counter()
        try:
            result = await self._client.post(
                sub.url, content=body, headers=headers, timeout_s=self._timeout_s
            )
        except EgressBlocked as exc:
            webhook_deliveries_total.labels(event=delivery.event, result="blocked").inc()
            return {"ok": False, "status": None, "error": "WEBHOOK_URL_BLOCKED", "detail": exc.reason}
        except Exception as exc:
            webhook_deliveries_total.labels(event=delivery.event, result="error").inc()
            return {"ok": False, "status": None, "error": "delivery_failed", "detail": str(exc)}
        finally:
            webhook_delivery_seconds.observe(time.perf_counter() - started)

        if 200 <= result.status < 300:
            webhook_deliveries_total.labels(event=delivery.event, result="success").inc()
            return {"ok": True, "status": result.status, "error": None, "detail": None}
        webhook_deliveries_total.labels(event=delivery.event, result="failed").inc()
        detail = result.text[:500] if result.text else None
        return {"ok": False, "status": result.status, "error": "http_error", "detail": detail}
