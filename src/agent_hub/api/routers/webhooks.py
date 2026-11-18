"""Webhook subscription CRUD and deliveries (LLD 17 section 3.2)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse, Response

from agent_hub.api.deps import get_services, require_role
from agent_hub.api.services import Services
from agent_hub.common.errors import DependencyUnavailable
from agent_hub.common.pagination import clamp_limit
from agent_hub.identity.principal import HubRole, Principal
from agent_hub.webhooks.models import SubscriptionBody, SubscriptionPatch
from agent_hub.webhooks.service import WebhookService, delivery_view, subscription_view

router = APIRouter(prefix="/v1/webhooks", tags=["webhooks"])
admin = require_role(HubRole.ADMIN)


def webhooks(services: Services = Depends(get_services)) -> WebhookService:
    if services.webhooks is None:
        raise DependencyUnavailable("Webhooks are not configured.")
    return services.webhooks


@router.post("", status_code=201)
async def create_webhook(
    body: SubscriptionBody,
    principal: Principal = Depends(admin),
    svc: WebhookService = Depends(webhooks),
) -> JSONResponse:
    row, secret = await svc.create(principal, body)
    return JSONResponse(subscription_view(row, secret=secret, include_secret=True), status_code=201)


@router.get("")
async def list_webhooks(
    principal: Principal = Depends(admin),
    svc: WebhookService = Depends(webhooks),
) -> dict[str, Any]:
    rows = await svc.list(principal)
    return {"data": [subscription_view(r) for r in rows]}


@router.get("/{webhook_id}")
async def get_webhook(
    webhook_id: str,
    principal: Principal = Depends(admin),
    svc: WebhookService = Depends(webhooks),
) -> dict[str, Any]:
    return subscription_view(await svc.get(principal, webhook_id))


@router.patch("/{webhook_id}")
async def patch_webhook(
    webhook_id: str,
    body: SubscriptionPatch,
    principal: Principal = Depends(admin),
    svc: WebhookService = Depends(webhooks),
) -> dict[str, Any]:
    return subscription_view(await svc.patch(principal, webhook_id, body))


@router.post("/{webhook_id}/rotate-secret")
async def rotate_secret(
    webhook_id: str,
    principal: Principal = Depends(admin),
    svc: WebhookService = Depends(webhooks),
) -> JSONResponse:
    row, secret = await svc.rotate_secret(principal, webhook_id)
    return JSONResponse(subscription_view(row, secret=secret, include_secret=True))


@router.delete("/{webhook_id}", status_code=204)
async def delete_webhook(
    webhook_id: str,
    principal: Principal = Depends(admin),
    svc: WebhookService = Depends(webhooks),
) -> Response:
    await svc.delete(principal, webhook_id)
    return Response(status_code=204)


@router.post("/{webhook_id}/test")
async def test_webhook(
    webhook_id: str,
    principal: Principal = Depends(admin),
    svc: WebhookService = Depends(webhooks),
) -> dict[str, Any]:
    delivery = await svc.test(principal, webhook_id)
    return delivery_view(delivery)


@router.get("/{webhook_id}/deliveries")
async def list_deliveries(
    webhook_id: str,
    principal: Principal = Depends(admin),
    svc: WebhookService = Depends(webhooks),
    status: str | None = Query(default=None),
    limit: int | None = Query(default=None),
) -> dict[str, Any]:
    size = clamp_limit(limit)
    rows = await svc.list_deliveries(principal, webhook_id, status=status, limit=size)
    return {"data": [delivery_view(r) for r in rows]}


@router.post("/{webhook_id}/deliveries/{delivery_id}/redeliver")
async def redeliver(
    webhook_id: str,
    delivery_id: str,
    principal: Principal = Depends(admin),
    svc: WebhookService = Depends(webhooks),
) -> dict[str, Any]:
    return delivery_view(await svc.redeliver(principal, webhook_id, delivery_id))
