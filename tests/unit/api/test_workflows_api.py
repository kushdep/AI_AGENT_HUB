"""Direct workflow API end to end through the real DirectToolService, policy, gateway and executor."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from agent_hub.api.app import create_app
from agent_hub.common.time import utcnow
from agent_hub.store.files import StoredFile
from agent_hub.workflows.runner import WorkflowRunner
from agent_hub.workflows.spec import WorkflowSpec
from unit.api.test_tools_api import Env, identity


def workflow(name: str, steps: list[dict[str, Any]], **body: Any) -> WorkflowSpec:
    return WorkflowSpec.model_validate(
        {
            "apiVersion": "hub/v1",
            "kind": "Workflow",
            "metadata": {"name": name, "description": f"{name} workflow"},
            "spec": {"steps": steps, **body},
        }
    )


WORKFLOWS = {
    w.name: w
    for w in (
        workflow(
            "echo-chain",
            [
                {"id": "first", "tool": "hub.echo", "args": {"text": "${input.text}"}},
                {
                    "id": "second",
                    "tool": "hub.echo",
                    "depends_on": ["first"],
                    "args": {"text": "again: ${steps.first.result.echo.text}"},
                },
            ],
            input={"type": "object", "required": ["text"], "properties": {"text": {"type": "string"}}},
            output="${steps.second.result.echo.text}",
        ),
        workflow("needs-approval", [{"id": "write", "tool": "crm.approve", "args": {}}]),
        workflow("denied", [{"id": "secret", "tool": "crm.secret", "args": {}}]),
        workflow("writes", [{"id": "update", "tool": "crm.update", "args": {}}]),
        workflow(
            "doc-echo",
            [{"id": "seen", "tool": "hub.echo", "args": {"text": "${input.document.file_id}"}}],
            output={"file": "${input.document}", "note": "${input.note}"},
        ),
        workflow(
            "docs-echo",
            [{"id": "seen", "tool": "hub.echo", "args": {"text": "names: ${input.documents.*.name}"}}],
            input={
                "type": "object",
                "required": ["documents"],
                "properties": {"documents": {"type": "array", "minItems": 1, "items": {"type": "object"}}},
            },
            output={"documents": "${input.documents}", "extra": "${input.extra?}"},
        ),
        workflow(
            "docs-skip",
            [{"id": "seen", "tool": "hub.echo", "args": {"text": "names: ${input.documents.*.name}"}}],
            input={
                "type": "object",
                "required": ["documents"],
                "properties": {
                    "documents": {"type": "array", "minItems": 1, "items": {"type": "object"}},
                    "skipped_uploads": {"type": "array", "items": {"type": "object"}},
                },
            },
            output={"documents": "${input.documents}", "skipped": "${input.skipped_uploads}"},
        ),
    )
}


class MemoryFiles:
    def __init__(self) -> None:
        self.files: dict[str, tuple[str, StoredFile, bytes]] = {}

    async def put(self, tenant_id: str, name: str, content_type: str, data: bytes, **_: Any) -> StoredFile:
        stored = StoredFile(
            id=f"fil_{len(self.files)}",
            tenant_id=tenant_id,
            name=name,
            content_type=content_type,
            size=len(data),
            sha256="x",
            expires_at=utcnow(),
        )
        self.files[stored.id] = (tenant_id, stored, data)
        return stored


@pytest.fixture
async def client(redis: Any) -> AsyncIterator[httpx.AsyncClient]:
    env = Env(redis)
    await env.queue.ensure_group()
    assert env.services.tools is not None
    env.services.workflows = WorkflowRunner(WORKFLOWS, tools=env.services.tools, audit=env.audit)
    env.services.files = MemoryFiles()  # type: ignore[assignment]
    stop = asyncio.Event()
    task = asyncio.create_task(env.executor(stop))
    transport = httpx.ASGITransport(app=create_app(env.services), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://hub") as c:
        yield c
    stop.set()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def invoke(client: httpx.AsyncClient, name: str, body: dict[str, Any], **h: str) -> httpx.Response:
    return await client.post(f"/v1/workflows/{name}/invoke", json=body, headers=identity(**h))


async def test_list_and_describe(client: httpx.AsyncClient) -> None:
    listed = await client.get("/v1/workflows", headers=identity(roles="crm.viewer"))
    assert listed.status_code == 200
    assert [w["name"] for w in listed.json()["data"]] == [
        "denied",
        "doc-echo",
        "docs-echo",
        "docs-skip",
        "echo-chain",
        "needs-approval",
        "writes",
    ]
    one = await client.get("/v1/workflows/echo-chain", headers=identity())
    assert one.json()["steps"][1] == {
        "id": "second",
        "kind": "tool",
        "target": "hub.echo",
        "depends_on": ["first"],
    }
    assert one.json()["spec"]["output"] == "${steps.second.result.echo.text}"
    missing = await client.get("/v1/workflows/nope", headers=identity())
    assert missing.status_code == 404 and missing.json()["error"]["code"] == "WORKFLOW_NOT_FOUND"


async def test_invoke_runs_tools_and_returns_the_output(client: httpx.AsyncClient) -> None:
    response = await invoke(client, "echo-chain", {"input": {"text": "hi"}})
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "succeeded" and body["output"] == "again: hi"
    assert body["steps"]["first"]["tool_call_id"].startswith("tcl_")
    assert body["steps"]["second"]["result"] == {"echo": {"text": "again: hi"}}


async def test_invalid_input_is_rejected(client: httpx.AsyncClient) -> None:
    response = await invoke(client, "echo-chain", {"input": {}})
    assert response.status_code == 400 and response.json()["error"]["code"] == "VALIDATION_ERROR"


async def test_invoke_needs_tool_invoker_role(client: httpx.AsyncClient) -> None:
    assert (
        await invoke(client, "echo-chain", {"input": {"text": "x"}}, roles="crm.viewer")
    ).status_code == 403
    no_auth = await client.post("/v1/workflows/echo-chain/invoke", json={"input": {"text": "x"}})
    assert no_auth.status_code in (400, 401)


async def test_policy_denial_and_missing_idempotency_key_fail_the_step(client: httpx.AsyncClient) -> None:
    denied = (await invoke(client, "denied", {})).json()
    assert denied["status"] == "failed" and denied["steps"]["secret"]["error"]["code"] == "TOOL_FORBIDDEN"
    writes = (await invoke(client, "writes", {})).json()
    assert writes["steps"]["update"]["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"


async def test_write_step_with_idempotency_key_replays(client: httpx.AsyncClient) -> None:
    first = await invoke(client, "writes", {}, **{"Idempotency-Key": "k-1"})
    again = await invoke(client, "writes", {}, **{"Idempotency-Key": "k-1"})
    assert first.json()["status"] == "succeeded"
    assert first.json()["steps"]["update"]["tool_call_id"] == again.json()["steps"]["update"]["tool_call_id"]


async def test_approval_returns_202(client: httpx.AsyncClient) -> None:
    response = await invoke(client, "needs-approval", {}, **{"Idempotency-Key": "k-2"})
    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "waiting_approval" and body["steps"]["write"]["approval_id"]


PDF = b"%PDF-1.4\n%fake but detectable\n"


async def upload(client: httpx.AsyncClient, files: Any, data: dict[str, str] | None = None) -> httpx.Response:
    return await client.post(
        "/v1/workflows/doc-echo/invoke", files=files, data=data or {}, headers=identity()
    )


async def test_multipart_upload_stores_the_file_and_injects_a_reference(client: httpx.AsyncClient) -> None:
    big = PDF + b"x" * 200_000  # larger than the 64 KB JSON body limit, under the upload limit
    response = await upload(
        client, {"document": ("invoice.pdf", big, "application/pdf")}, {"input": '{"note": "hi"}'}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["output"] == {
        "file": {
            "file_id": "fil_0",
            "name": "invoice.pdf",
            "content_type": "application/pdf",
            "size": len(big),
            "sha256": hashlib.sha256(big).hexdigest(),
            "kind": "pdf",
            "extension": "pdf",
            "extension_mismatch": False,
        },
        "note": "hi",
    }
    assert body["steps"]["seen"]["result"] == {"echo": {"text": "fil_0"}}


async def test_multipart_rejects_unsupported_and_conflicting_parts(client: httpx.AsyncClient) -> None:
    bad = await upload(
        client, {"document": ("x.exe", b"MZ\x90\x00\x03\x00\x00\x00", "application/octet-stream")}
    )
    assert bad.status_code == 415 and bad.json()["error"]["code"] == "UNSUPPORTED_MEDIA_TYPE"
    twice = await upload(
        client, {"document": ("a.pdf", PDF, "application/pdf")}, {"input": '{"document": 1, "note": "x"}'}
    )
    assert twice.status_code == 400
    not_json = await upload(client, {"document": ("a.pdf", PDF, "application/pdf")}, {"input": "{oops"})
    assert not_json.status_code == 400


async def test_opted_in_workflow_skips_unusable_and_repeated_files(client: httpx.AsyncClient) -> None:
    exe = b"MZ\x90\x00\x03\x00\x00\x00"
    files = [
        ("documents", ("invoice.pdf", PDF, "application/pdf")),
        ("documents", ("copy.pdf", PDF, "application/pdf")),
        ("documents", ("tool.exe", exe, "application/octet-stream")),
        ("documents", ("empty.csv", b"", "text/csv")),
        ("documents", ("rows.xls", b"a\tb\n1\t2\n", "application/vnd.ms-excel")),  # TSV saved as .xls
    ]
    response = await client.post("/v1/workflows/docs-skip/invoke", files=files, headers=identity())
    assert response.status_code == 200, response.text
    output = response.json()["output"]
    assert [(d["name"], d["kind"], d["extension_mismatch"]) for d in output["documents"]] == [
        ("invoice.pdf", "pdf", False),
        ("rows.xls", "csv", True),
    ]
    assert [(s["name"], s["reason"], s["duplicate_of"]) for s in output["skipped"]] == [
        ("copy.pdf", "duplicate", "invoice.pdf"),
        ("tool.exe", "unsupported", None),
        ("empty.csv", "empty", None),
    ]
    assert output["skipped"][0]["sha256"] == hashlib.sha256(PDF).hexdigest()

    nothing = await client.post(
        "/v1/workflows/docs-skip/invoke",
        files=[("documents", ("tool.exe", exe, "application/octet-stream"))],
        headers=identity(),
    )
    assert nothing.status_code == 415 and "No usable file" in nothing.json()["error"]["message"]


async def test_several_files_under_one_part_become_a_list(client: httpx.AsyncClient) -> None:
    files = [
        ("documents", ("invoice.pdf", PDF, "application/pdf")),
        ("documents", ("job-card.pdf", PDF, "application/pdf")),
        ("extra", ("a.pdf", PDF, "application/pdf")),
        ("extra", ("b.pdf", PDF, "application/pdf")),
    ]
    response = await client.post("/v1/workflows/docs-echo/invoke", files=files, headers=identity())
    assert response.status_code == 200, response.text
    output = response.json()["output"]
    assert [d["name"] for d in output["documents"]] == ["invoice.pdf", "job-card.pdf"]
    assert [d["name"] for d in output["extra"]] == ["a.pdf", "b.pdf"]  # repeated part, no array schema
    assert response.json()["steps"]["seen"]["result"] == {
        "echo": {"text": 'names: ["invoice.pdf", "job-card.pdf"]'}
    }
    # A single file still becomes a one-item list when the property is an array.
    single = await client.post(
        "/v1/workflows/docs-echo/invoke",
        files={"documents": ("only.pdf", PDF, "application/pdf")},
        headers=identity(),
    )
    assert single.status_code == 200, single.text
    assert [d["name"] for d in single.json()["output"]["documents"]] == ["only.pdf"]


async def test_large_json_body_is_still_limited(client: httpx.AsyncClient) -> None:
    response = await invoke(client, "doc-echo", {"input": {"note": "x" * 200_000}})
    assert response.status_code == 413


async def test_unknown_workflow_is_404_before_storing_uploads(client: httpx.AsyncClient) -> None:
    response = await client.post(
        "/v1/workflows/nope/invoke", files={"document": ("a.pdf", PDF, "application/pdf")}, headers=identity()
    )
    assert response.status_code == 404
