"""Document-service artifact store (LLD 12 section 4.9)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx

from agent_hub.common.errors import ArtifactExpired, StorageUnavailable
from agent_hub.common.time import utcnow
from agent_hub.store.records import ArtifactRecord, ToolCallRecord
from agent_hub.tools.errors import ToolFailure
from agent_hub.tools.executor.artifacts import CallArtifactStore, DocServiceClient, download_artifact
from agent_hub.tools.executor.results import store_result
from agent_hub.tools.executor.sweeper import ArtifactSweeper


def _call(**overrides: Any) -> ToolCallRecord:
    base = {
        "id": "tcl_01jd3x6v8k2q9w4e5r6t7y8u9i",
        "tenant_id": "ten_01jd3x6v8k2q9w4e5r6t7y8u9i",
        "run_id": None,
        "session_id": None,
        "caller_kind": "direct",
        "user_id": "user-1",
        "client_app": None,
        "agent_id": None,
        "tool_name": "hub.echo",
        "tool_version": 1,
        "args": {},
        "args_hash": "a" * 64,
        "exec_context": {},
        "exec_context_hash": "b" * 64,
        "effect_class": "read",
        "idempotency_key": "k1",
        "request_id": None,
        "reason": None,
        "status": "running",
        "policy_reason": None,
        "matched_grant_id": None,
        "approval_id": None,
        "attempt": 1,
        "deadline_at": utcnow() + timedelta(seconds=30),
        "result": None,
        "result_ref": None,
        "error": None,
        "cancel_reason": None,
        "duration_ms": None,
        "created_at": utcnow(),
        "started_at": utcnow(),
        "finished_at": None,
        "updated_at": utcnow(),
    }
    base.update(overrides)
    return ToolCallRecord(**base)


def _artifact(**overrides: Any) -> ArtifactRecord:
    base = {
        "id": "art_01jd3x6v8k2q9w4e5r6t7y8u9i",
        "tenant_id": "ten_01jd3x6v8k2q9w4e5r6t7y8u9i",
        "tool_call_id": "tcl_01jd3x6v8k2q9w4e5r6t7y8u9i",
        "run_id": None,
        "user_id": "user-1",
        "name": "result.json",
        "content_type": "application/json",
        "size_bytes": 4,
        "sha256": hashlib.sha256(b"data").hexdigest(),
        "doc_id": "doc-1",
        "status": "stored",
        "expires_at": utcnow() + timedelta(days=30),
        "created_at": utcnow(),
        "updated_at": utcnow(),
    }
    base.update(overrides)
    return ArtifactRecord(**base)


@dataclass
class FakeRepo:
    pending: ArtifactRecord | None = None
    by_id: dict[str, ArtifactRecord] | None = None
    updates: list[tuple[str, str, dict[str, Any] | None]] | None = None

    def __post_init__(self) -> None:
        self.by_id = self.by_id or {}
        self.updates = self.updates or []

    async def insert_pending(self, tenant_id: str, values: dict[str, Any]) -> ArtifactRecord:
        record = _artifact(
            status="pending",
            doc_id=None,
            name=values["name"],
            content_type=values["content_type"],
            size_bytes=values["size_bytes"],
            sha256=values["sha256"],
            tool_call_id=values["tool_call_id"],
            user_id=values["user_id"],
            run_id=values.get("run_id"),
            tenant_id=tenant_id,
        )
        self.pending = record
        self.by_id[record.id] = record
        return record

    async def get(self, tenant_id: str, artifact_id: str) -> ArtifactRecord | None:
        return self.by_id.get(artifact_id)

    async def set_status(
        self, tenant_id: str, artifact_id: str, status: str, values: dict[str, Any] | None = None
    ) -> None:
        self.updates.append((artifact_id, status, values))
        current = self.by_id[artifact_id]
        data = current.__dict__.copy()
        data["status"] = status
        if values:
            data.update(values)
        self.by_id[artifact_id] = ArtifactRecord(**data)

    async def find_due(self, pending_older_than_s: int, max_rows: int = 500) -> list[Any]:
        return []


@pytest.mark.asyncio
@respx.mock
async def test_put_upload_and_validate_receipt() -> None:
    client = DocServiceClient("http://docs.internal", "secret")
    repo = FakeRepo()
    store = CallArtifactStore(repo, client, _call(), max_bytes=1024, retention_days=30)
    respx.post("http://docs.internal/internal/documents").mock(
        return_value=httpx.Response(
            201,
            json=[
                {
                    "id": "doc-9",
                    "filename": "tcl_01jd3x6v8k2q9w4e5r6t7y8u9i__result.json",
                    "content_type": "application/json",
                    "size_bytes": 4,
                    "visibility": "private",
                    "category": "agent_hub_tool_artifact",
                    "s3_key": "x",
                }
            ],
        )
    )
    art_id = await store.put("result.json", b"data", "application/json")
    assert art_id.startswith("art_")
    assert repo.updates[-1][1] == "stored"
    assert repo.updates[-1][2]["doc_id"] == "doc-9"
    await client.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_put_invalid_receipt_marks_failed() -> None:
    client = DocServiceClient("http://docs.internal", "secret")
    repo = FakeRepo()
    store = CallArtifactStore(repo, client, _call(), max_bytes=1024, retention_days=30)
    respx.post("http://docs.internal/internal/documents").mock(
        return_value=httpx.Response(
            201,
            json=[
                {
                    "id": "doc-bad",
                    "size_bytes": 99,
                    "visibility": "private",
                    "category": "agent_hub_tool_artifact",
                }
            ],
        )
    )
    respx.delete("http://docs.internal/internal/documents/doc-bad").mock(return_value=httpx.Response(204))
    with pytest.raises(ToolFailure) as exc:
        await store.put("result.json", b"data", "application/json")
    assert exc.value.code == "TOOL_STORAGE_UNAVAILABLE"
    assert repo.updates[-1][1] == "failed"
    await client.aclose()


@pytest.mark.asyncio
async def test_store_result_spills_when_artifacts_enabled() -> None:
    class _Store:
        async def put(self, name: str, data: bytes, content_type: str) -> str:
            assert name == "result.json"
            assert content_type == "application/json"
            return "art_01jd3x6v8k2q9w4e5r6t7y8u9i"

        async def read(self, artifact_id: str, offset: int = 0, limit: int | None = None) -> bytes:
            return b""

    huge = {"x": "y" * 70_000}
    stored = await store_result(huge, inline_max=65_536, artifacts=_Store(), artifact_max=8_000_000)
    assert stored.result is None
    assert stored.result_ref == "art_01jd3x6v8k2q9w4e5r6t7y8u9i"


@pytest.mark.asyncio
@respx.mock
async def test_download_rewrites_signed_link_to_origin() -> None:
    client = DocServiceClient("http://docs.internal", "secret")
    record = _artifact(size_bytes=4, sha256=hashlib.sha256(b"data").hexdigest())
    respx.get("http://docs.internal/internal/documents/doc-1/url").mock(
        return_value=httpx.Response(200, json={"url": "https://public.example/documents/doc-1/v?sig=abc"})
    )
    respx.get("http://docs.internal/documents/doc-1/v").mock(
        return_value=httpx.Response(200, content=b"data")
    )
    data = await download_artifact(FakeRepo(), client, record, max_bytes=1024)
    assert data == b"data"
    await client.aclose()


@pytest.mark.asyncio
async def test_expired_artifact() -> None:
    record = _artifact(expires_at=datetime(2000, 1, 1, tzinfo=UTC))
    with pytest.raises(ArtifactExpired):
        await download_artifact(
            FakeRepo(), DocServiceClient("http://docs.internal", "x"), record, max_bytes=10
        )


@pytest.mark.asyncio
@respx.mock
async def test_sweeper_deletes_due_stored() -> None:
    from agent_hub.store.tool_repositories import DueArtifact

    class Repo(FakeRepo):
        async def find_due(self, pending_older_than_s: int, max_rows: int = 500) -> list[DueArtifact]:
            art_id = "art_01jd3x6v8k2q9w4e5r6t7y8u9i"
            return [DueArtifact(self.by_id[art_id].tenant_id, art_id, "stored")]

    record = _artifact()
    repo = Repo(by_id={record.id: record})
    client = DocServiceClient("http://docs.internal", "secret")
    respx.delete("http://docs.internal/internal/documents/doc-1").mock(return_value=httpx.Response(204))

    class _Queue:
        async def try_lock(self, key: str, owner: str, ttl_s: int) -> bool:
            return True

    sweeper = ArtifactSweeper(_Queue(), repo, client, executor_id="ex-1")  # type: ignore[arg-type]
    stats = await sweeper.sweep_once()
    assert stats["deleted"] == 1
    assert repo.updates[-1][1] == "deleted"
    await client.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_upload_http_error_is_storage_unavailable() -> None:
    client = DocServiceClient("http://docs.internal", "secret")
    respx.post("http://docs.internal/internal/documents").mock(return_value=httpx.Response(503))
    with pytest.raises(StorageUnavailable):
        await client.upload("f.json", b"{}", "application/json")
    await client.aclose()
