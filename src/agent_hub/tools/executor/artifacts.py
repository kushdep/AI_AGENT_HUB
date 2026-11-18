"""Document-service artifact store (LLD 12 section 4.9).

Tools never see ``doc_id`` or signed URLs. The client talks only to the configured
internal origin and refuses redirects away from it.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import timedelta
from typing import Any
from urllib.parse import urlparse, urlunparse

import httpx

from agent_hub.common.errors import ArtifactExpired, NotFound, StorageUnavailable
from agent_hub.common.time import utcnow
from agent_hub.store.records import ArtifactRecord, ToolCallRecord
from agent_hub.store.tool_repositories import ArtifactRepo
from agent_hub.tools.errors import ToolFailure

CATEGORY = "agent_hub_tool_artifact"
VISIBILITY = "private"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
READ_LIMIT_MAX = 1_048_576
LINK_TTL_S = 60


class DocServiceClient:
    """Trusted-origin HTTP client for the FITSIB document service."""

    def __init__(self, base_url: str, api_key: str, *, timeout_s: float = 30) -> None:
        self.base = base_url.rstrip("/")
        self._origin = urlparse(self.base)
        self._client = httpx.AsyncClient(
            base_url=self.base,
            timeout=httpx.Timeout(timeout_s, connect=min(10.0, timeout_s)),
            follow_redirects=False,
            trust_env=False,
            headers={"X-API-Key": api_key},
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def upload(
        self, filename: str, data: bytes, content_type: str, *, category: str = CATEGORY
    ) -> dict[str, Any]:
        try:
            response = await self._client.post(
                "/internal/documents",
                data={"category": category, "visibility": VISIBILITY},
                files={"files": (filename, data, content_type)},
            )
        except httpx.HTTPError as exc:
            raise StorageUnavailable("Document service upload failed.") from exc
        if response.status_code != 201:
            raise StorageUnavailable(
                f"Document service upload returned {response.status_code}.",
            )
        try:
            body = response.json()
        except ValueError as exc:
            raise StorageUnavailable("Document service returned invalid JSON.") from exc
        if not isinstance(body, list) or len(body) != 1 or not isinstance(body[0], dict):
            raise StorageUnavailable("Document service upload receipt was invalid.")
        return body[0]

    async def signed_url(self, doc_id: str, *, disposition: str = "attachment", ttl: int = LINK_TTL_S) -> str:
        try:
            response = await self._client.get(
                f"/internal/documents/{doc_id}/url",
                params={"disposition": disposition, "ttl": ttl},
            )
        except httpx.HTTPError as exc:
            raise StorageUnavailable("Document service link request failed.") from exc
        if response.status_code == 404:
            raise NotFound("Document not found.")
        if response.status_code != 200:
            raise StorageUnavailable(f"Document service link returned {response.status_code}.")
        try:
            payload = response.json()
        except ValueError as exc:
            raise StorageUnavailable("Document service returned invalid JSON.") from exc
        url = payload.get("url") if isinstance(payload, dict) else None
        if not isinstance(url, str) or not url:
            raise StorageUnavailable("Document service link was empty.")
        return url

    async def delete(self, doc_id: str) -> None:
        try:
            response = await self._client.delete(f"/internal/documents/{doc_id}")
        except httpx.HTTPError as exc:
            raise StorageUnavailable("Document service delete failed.") from exc
        if response.status_code not in (204, 404):
            raise StorageUnavailable(f"Document service delete returned {response.status_code}.")

    async def download(self, signed_url: str, *, max_bytes: int) -> bytes:
        rewritten = self._rewrite_to_origin(signed_url)
        try:
            response = await self._client.get(rewritten)
            if response.is_redirect:
                raise StorageUnavailable(
                    "Document service download redirected away from the internal origin."
                )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise StorageUnavailable("Document service download failed.") from exc
        data = response.content
        if len(data) > max_bytes:
            raise StorageUnavailable("Document exceeded the Hub artifact size limit.")
        return data

    def _rewrite_to_origin(self, url: str) -> str:
        parsed = urlparse(url)
        if parsed.scheme and parsed.netloc and parsed.netloc.lower() != (self._origin.netloc or "").lower():
            # Keep path/query from the signed link; always fetch via the configured internal origin.
            return urlunparse(
                (
                    self._origin.scheme or "http",
                    self._origin.netloc,
                    parsed.path,
                    parsed.params,
                    parsed.query,
                    parsed.fragment,
                )
            )
        if url.startswith("/"):
            return url
        if url.startswith(self.base):
            return url[len(self.base) :] or "/"
        return url


class CallArtifactStore:
    """Per-call ``ctx.artifacts`` bound to one tool call row."""

    def __init__(
        self,
        repo: ArtifactRepo,
        client: DocServiceClient,
        row: ToolCallRecord,
        *,
        max_bytes: int,
        retention_days: int,
    ) -> None:
        self._repo = repo
        self._client = client
        self._row = row
        self._max_bytes = max_bytes
        self._retention_days = retention_days

    async def put(self, name: str, data: bytes, content_type: str) -> str:
        if not NAME_RE.fullmatch(name):
            raise ToolFailure("TOOL_ARGS_INVALID", f"Invalid artifact name: {name}")
        if len(data) > self._max_bytes:
            raise ToolFailure(
                "TOOL_RESULT_TOO_LARGE",
                "Tool result is too large to store; narrow the request.",
                details={"size_bytes": len(data), "limit_bytes": self._max_bytes},
            )
        digest = hashlib.sha256(data).hexdigest()
        filename = f"{self._row.id}__{name}"
        record = await self._repo.insert_pending(
            self._row.tenant_id,
            {
                "tool_call_id": self._row.id,
                "run_id": self._row.run_id,
                "user_id": self._row.user_id,
                "name": name,
                "content_type": content_type,
                "size_bytes": len(data),
                "sha256": digest,
            },
        )
        doc_id: str | None = None
        try:
            receipt = await self._client.upload(filename, data, content_type)
            doc_id = str(receipt.get("id") or "")
            if (
                not doc_id
                or int(receipt.get("size_bytes", -1)) != len(data)
                or receipt.get("visibility") != VISIBILITY
                or receipt.get("category") != CATEGORY
            ):
                if doc_id:
                    await _best_effort_delete(self._client, doc_id)
                await self._repo.set_status(self._row.tenant_id, record.id, "failed")
                raise ToolFailure(
                    "TOOL_STORAGE_UNAVAILABLE",
                    "Document service upload receipt was invalid.",
                    retryable=True,
                )
            expires = utcnow() + timedelta(days=self._retention_days)
            await self._repo.set_status(
                self._row.tenant_id,
                record.id,
                "stored",
                {"doc_id": doc_id, "expires_at": expires},
            )
            return record.id
        except StorageUnavailable as exc:
            if doc_id:
                await _best_effort_delete(self._client, doc_id)
            await self._repo.set_status(self._row.tenant_id, record.id, "failed")
            raise ToolFailure("TOOL_STORAGE_UNAVAILABLE", str(exc), retryable=True) from exc

    async def read(self, artifact_id: str, offset: int = 0, limit: int | None = None) -> bytes:
        record = await self._repo.get(self._row.tenant_id, artifact_id)
        if record is None or record.tool_call_id != self._row.id:
            raise NotFound("Artifact not found.")
        return await download_artifact(
            self._repo, self._client, record, offset=offset, limit=limit, max_bytes=self._max_bytes
        )

    async def read_spill(self, artifact_id: str, *, offset: int, limit: int) -> tuple[str, str, str]:
        record = await self._repo.get(self._row.tenant_id, artifact_id)
        if record is None or record.user_id != self._row.user_id or record.name != "page.txt":
            raise NotFound("Artifact not found.")
        meta = await self._repo.get_by_name(self._row.tenant_id, record.tool_call_id, "page.meta.json")
        if meta is None or meta.status != "stored":
            raise NotFound("Artifact not found.")
        meta_body = await download_artifact(
            self._repo, self._client, meta, offset=0, limit=None, max_bytes=self._max_bytes
        )
        try:
            parsed = json.loads(meta_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StorageUnavailable("Spill metadata was invalid.") from exc
        if not isinstance(parsed, dict):
            raise StorageUnavailable("Spill metadata was invalid.")
        url = parsed.get("url")
        final_url = parsed.get("finalUrl") or url
        if not isinstance(url, str) or not isinstance(final_url, str):
            raise StorageUnavailable("Spill metadata was invalid.")
        from agent_hub.common.text import slice_utf16

        full = (
            await download_artifact(
                self._repo, self._client, record, offset=0, limit=None, max_bytes=self._max_bytes
            )
        ).decode("utf-8", errors="replace")
        return slice_utf16(full, offset, limit), url, final_url


async def _best_effort_delete(client: DocServiceClient, doc_id: str) -> None:
    try:
        await client.delete(doc_id)
    except StorageUnavailable:
        return


def artifact_store_factory(
    repo: ArtifactRepo,
    client: DocServiceClient,
    *,
    max_bytes: int,
    retention_days: int,
) -> Any:
    def factory(row: ToolCallRecord) -> CallArtifactStore:
        return CallArtifactStore(repo, client, row, max_bytes=max_bytes, retention_days=retention_days)

    return factory


async def download_artifact(
    repo: ArtifactRepo,
    client: DocServiceClient,
    record: ArtifactRecord,
    *,
    offset: int = 0,
    limit: int | None = None,
    max_bytes: int,
) -> bytes:
    if record.status == "deleted" or (
        record.expires_at is not None and record.expires_at <= utcnow() and record.status == "stored"
    ):
        raise ArtifactExpired("Artifact has expired.")
    if record.status != "stored" or not record.doc_id:
        raise NotFound("Artifact is not available.")
    if offset < 0:
        raise ToolFailure("TOOL_ARGS_INVALID", "offset must be >= 0")
    slice_limit = READ_LIMIT_MAX if limit is None else min(max(limit, 0), READ_LIMIT_MAX)
    link = await client.signed_url(record.doc_id)
    data = await client.download(link, max_bytes=max_bytes)
    full_read = offset == 0 and (len(data) == record.size_bytes or slice_limit >= record.size_bytes)
    if full_read and hashlib.sha256(data).hexdigest() != record.sha256:
        raise StorageUnavailable("Artifact checksum mismatch.")
    return data[offset : offset + slice_limit]
