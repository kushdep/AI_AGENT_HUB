"""Direct workflows: list, describe and run one in a single blocking request.

``POST /v1/workflows/{name}/invoke`` takes either JSON (``{"input": {...}}``) or ``multipart/form-data``
with an optional ``input`` part (JSON) plus file parts. Each file is checked by content, stored in the
tenant's file store, and placed in the input under its part name as ``{file_id, name, content_type, size,
kind}``; the bytes never travel through the workflow. Several files under one part name become a list, and
so does a single file whose input property is declared ``type: array`` (``documents`` uploads).
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from pydantic import ValidationError as PydanticValidationError
from starlette.datastructures import UploadFile

from agent_hub.api.deps import get_services, require_principal, require_role
from agent_hub.api.idempotency import validate_key
from agent_hub.api.services import Services
from agent_hub.common.errors import DependencyUnavailable, HubError, ValidationError
from agent_hub.documents.filetypes import detect
from agent_hub.identity.principal import HubRole, Principal
from agent_hub.workflows.runner import WorkflowRunner

router = APIRouter(prefix="/v1/workflows", tags=["workflows"])

MAX_FILES = 20
UPLOAD_TTL_S = 24 * 3600


class InvokeWorkflow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input: dict[str, Any] = Field(default_factory=dict)


class UnsupportedMediaType(HubError):
    code = "UNSUPPORTED_MEDIA_TYPE"
    status = 415


def workflow_runner(services: Services = Depends(get_services)) -> WorkflowRunner:
    if services.workflows is None:
        raise DependencyUnavailable("Workflows are not configured.")
    return services.workflows


@router.get("")
async def list_workflows(
    _: Principal = Depends(require_principal),
    workflows: WorkflowRunner = Depends(workflow_runner),
) -> dict[str, Any]:
    return {"data": [spec.summary() for spec in workflows.list()]}


@router.get("/{name}")
async def get_workflow(
    name: str,
    _: Principal = Depends(require_principal),
    workflows: WorkflowRunner = Depends(workflow_runner),
) -> dict[str, Any]:
    spec = workflows.get(name)
    return {**spec.summary(), "spec": spec.spec.model_dump(mode="json", exclude_none=True)}


async def _json_input(request: Request) -> dict[str, Any]:
    try:
        return InvokeWorkflow.model_validate(await request.json()).input
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValidationError("The request body is not valid JSON.") from exc
    except PydanticValidationError as exc:
        raise ValidationError(
            'The request body must be {"input": {...}}.', details={"errors": exc.errors(include_url=False)}
        ) from exc


def _array_fields(input_schema: dict[str, Any]) -> set[str]:
    properties = input_schema.get("properties") or {}
    return {
        name
        for name, prop in properties.items()
        if isinstance(prop, dict)
        and (prop.get("type") == "array" or (isinstance(prop.get("type"), list) and "array" in prop["type"]))
    }


async def _multipart_input(
    request: Request, principal: Principal, services: Services, input_schema: dict[str, Any]
) -> dict[str, Any]:
    if services.files is None:
        raise DependencyUnavailable("File uploads are not configured.")
    form = await request.form(max_files=MAX_FILES, max_fields=MAX_FILES + 5)
    try:
        raw = form.get("input")
        if isinstance(raw, UploadFile):
            raw = (await raw.read()).decode("utf-8")
        try:
            values = json.loads(raw) if raw else {}
        except json.JSONDecodeError as exc:
            raise ValidationError("The 'input' part is not valid JSON.") from exc
        if not isinstance(values, dict):
            raise ValidationError("The 'input' part must be a JSON object.")
        from_json = set(values)
        arrays = _array_fields(input_schema)
        uploads: dict[str, list[dict[str, Any]]] = {}
        for field, part in form.multi_items():
            if field == "input" or not isinstance(part, UploadFile):
                continue
            if field in from_json:
                raise ValidationError(f"Input field {field!r} is set twice (form part and input JSON).")
            data = await part.read()
            name = part.filename or field
            kind, content_type = detect(data, name)
            if kind == "unsupported" or not data:
                raise UnsupportedMediaType(
                    f"{name}: unsupported or empty file. "
                    "Use pdf, docx, xlsx, xls, csv, txt, png, jpeg, tiff or webp."
                )
            stored = await services.files.put(
                principal.tenant_id,
                name,
                content_type,
                data,
                ttl_s=UPLOAD_TTL_S,
                meta={"source": "workflow_upload", "user_id": principal.user_id},
            )
            uploads.setdefault(field, []).append({**stored.ref(), "kind": kind})
        for field, files in uploads.items():
            values[field] = files if field in arrays or len(files) > 1 else files[0]
        return values
    finally:
        await form.close()


@router.post("/{name}/invoke")
async def invoke_workflow(
    name: str,
    request: Request,
    principal: Principal = Depends(require_role(HubRole.TOOL_INVOKER)),
    workflows: WorkflowRunner = Depends(workflow_runner),
    services: Services = Depends(get_services),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    spec = workflows.get(name)  # 404 before reading (and storing) any upload
    if request.headers.get("content-type", "").startswith("multipart/form-data"):
        values = await _multipart_input(request, principal, services, spec.spec.input)
    else:
        values = await _json_input(request)
    result = await workflows.invoke(principal, name, values, idempotency_key=validate_key(idempotency_key))
    return JSONResponse(result.view(), status_code=202 if result.status == "waiting_approval" else 200)
