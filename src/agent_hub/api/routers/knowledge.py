"""Tenant knowledge administration; retrieval is exposed as a governed tool."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field

from agent_hub.api.deps import get_services, require_role
from agent_hub.api.services import Services
from agent_hub.common.errors import NotFound
from agent_hub.identity.principal import HubRole, Principal

router = APIRouter(prefix="/v1/knowledge", tags=["knowledge"])


class CollectionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=120)
    dimensions: int = Field(default=1536, ge=1, le=4096)
    embedding_agent_id: str
    embedding_alias: str = "embed"


class DocumentIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=2 * 1024 * 1024)


def service(services: Services) -> Any:
    if services.knowledge is None:
        raise NotFound("knowledge service")
    return services.knowledge


@router.post("/collections", status_code=201)
async def create_collection(
    body: CollectionIn,
    principal: Principal = Depends(require_role(HubRole.ADMIN)),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    kb = service(services)
    ctx = await kb.model_context(principal.tenant_id, body.embedding_agent_id, principal.user_id)
    settings = await services.tenant_settings.get(principal.tenant_id)
    services.aliases.resolve(body.embedding_alias, tenant=settings, spec=ctx.spec)
    return await kb.store.create_collection(
        principal.tenant_id, body.name, body.dimensions, body.embedding_agent_id, body.embedding_alias
    )


@router.post("/collections/{collection_id}/documents", status_code=202)
async def upload_document(
    collection_id: str,
    body: DocumentIn,
    principal: Principal = Depends(require_role(HubRole.ADMIN)),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    row = await service(services).upload(principal.tenant_id, collection_id, body.name, body.text)
    return {k: v for k, v in row.items() if k != "doc_id"}


@router.get("/documents/{document_id}")
async def get_document(
    document_id: str,
    principal: Principal = Depends(require_role(HubRole.ADMIN)),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    row = await service(services).store.document(principal.tenant_id, document_id)
    return {k: v for k, v in row.items() if k != "doc_id"}


@router.post("/documents/{document_id}/reindex", status_code=202)
async def reindex(
    document_id: str,
    principal: Principal = Depends(require_role(HubRole.ADMIN)),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    kb = service(services)
    row = await kb.store.reindex(principal.tenant_id, document_id)
    await kb.enqueue(principal.tenant_id, row)
    return {k: v for k, v in row.items() if k != "doc_id"}


@router.delete("/documents/{document_id}")
async def delete(
    document_id: str,
    principal: Principal = Depends(require_role(HubRole.ADMIN)),
    services: Services = Depends(get_services),
) -> dict[str, Any]:
    await service(services).delete(principal.tenant_id, document_id)
    return {"id": document_id, "status": "deleted"}
