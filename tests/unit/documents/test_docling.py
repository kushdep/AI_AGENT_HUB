"""doc.parse against a fake docling-serve, and the pinned client that may reach it."""

from __future__ import annotations

import base64
import json
from typing import Any

import httpx
import pytest

from agent_hub.common.egress import EgressBlocked, EgressPolicy
from agent_hub.common.settings import Settings
from agent_hub.documents.docling import PAGE_BREAK, page_stats, parse_response
from agent_hub.tools.context import InternalService, ToolExecContext
from agent_hub.tools.errors import ToolFailure
from agent_hub.tools.executor.egress import internal_service, internal_services
from agent_hub.tools.native.builtin.documents import ParseArgs, parse_document
from unit.documents.test_documents import FakeFiles, docx_bytes, png_bytes, text_pdf

DOCLING = "http://host.docker.internal:5001"


class DockerHostResolver:
    """``host.docker.internal`` resolves to a private address, as on Docker Desktop."""

    async def resolve(self, host: str, port: int) -> list[str]:
        return ["192.168.65.254"]


def docling_body(markdown: str, *, pages: int = 2, status: str = "success") -> dict[str, Any]:
    return {
        "document": {
            "filename": "x",
            "md_content": markdown,
            "json_content": {
                "pages": {str(n): {"page_no": n} for n in range(1, pages + 1)},
                "texts": [
                    {"text": "Invoice No INV-42 Example Motors Service Centre", "prov": [{"page_no": 1}]}
                ],
                "tables": [
                    {
                        "prov": [{"page_no": 1}],
                        "data": {"table_cells": [{"text": "Engine oil"}, {"text": "2600.00"}]},
                    }
                ],
            },
        },
        "status": status,
        "errors": [],
        "processing_time": 3.456,
    }


class FakeDocling:
    def __init__(self, *responses: httpx.Response) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.responses.pop(0)

    def body(self, index: int = 0) -> dict[str, Any]:
        result: dict[str, Any] = json.loads(self.requests[index].content)
        return result


def service(fake: FakeDocling, **kw: Any) -> InternalService:
    return internal_service(
        DOCLING,
        env="dev",
        max_response_bytes=1_000_000,
        headers={"X-Api-Key": "dk-1"},
        paths={"convert": "/v1/convert/source"},
        transport=httpx.MockTransport(fake.handler),
        resolver=DockerHostResolver(),
        **kw,
    )


def context(files: FakeFiles, svc: InternalService | None) -> ToolExecContext:
    return ToolExecContext(
        tenant_id="t1",
        user_id="u1",
        tool_call_id="tcl_1",
        files=files,
        services={"docling": svc} if svc else {},
    )


def test_page_stats_and_markers() -> None:
    conversion = parse_response(docling_body(f"Page one{PAGE_BREAK}Page two"), page_count=3)
    assert conversion.markdown == "--- page 1 ---\nPage one\n\n--- page 2 ---\nPage two"
    assert [(p.n, p.chars > 40, p.tables) for p in conversion.pages] == [
        (1, True, 1),
        (2, False, 0),
        (3, False, 0),
    ]
    assert conversion.processing_time_s == 3.46 and conversion.tables == 1
    assert page_stats(None) == []


async def test_pdf_is_converted_and_weak_pages_get_an_image() -> None:
    files = FakeFiles()
    file_id = files.add("t1", "invoice.pdf", text_pdf(["Invoice No INV-42"], []))
    fake = FakeDocling(httpx.Response(200, json=docling_body(f"| Item | Amount |{PAGE_BREAK}")))
    result = await parse_document(ParseArgs(file_id=file_id), context(files, service(fake)))

    request = fake.requests[0]
    assert str(request.url) == f"{DOCLING}/v1/convert/source" and request.headers["x-api-key"] == "dk-1"
    body = fake.body()
    assert body["sources"][0]["filename"] == "invoice.pdf"
    assert base64.b64decode(body["sources"][0]["base64_string"]).startswith(b"%PDF")
    assert body["options"]["to_formats"] == ["md", "json"] and body["options"]["do_ocr"] is True
    assert body["options"]["md_page_break_placeholder"] == PAGE_BREAK

    assert (result.document, result.file_id, result.kind, result.status) == (
        "invoice.pdf",
        file_id,
        "pdf",
        "success",
    )
    assert [(p.n, p.quality) for p in result.pages] == [(1, "ok"), (2, "low")]
    assert [(p.form, p.text_layer) for p in result.pages] == [("digital", 15), ("empty", 0)]
    assert [(s.first, s.last, s.form) for s in result.sections] == [(1, 2, "digital")]
    [low] = result.low_quality
    assert (low.document, low.file_id, low.n) == ("invoice.pdf", file_id, 2)
    image = await files.read("t1", low.image_file_id)
    assert image is not None and image.startswith(b"\x89PNG")
    assert result.markdown_file_id is not None
    stored = await files.read("t1", result.markdown_file_id)
    assert stored is not None and stored.decode().startswith(
        "# Document: invoice.pdf\n\n--- page 1 ---\n| Item"
    )
    assert result.processing_time_s == 3.46
    assert result.trace is None  # only a debug run says why


async def test_a_debug_run_says_why_each_page_got_its_form() -> None:
    files = FakeFiles()
    file_id = files.add("t1", "invoice.pdf", text_pdf(["Invoice No INV-42"], []))
    fake = FakeDocling(httpx.Response(200, json=docling_body(f"| Item | Amount |{PAGE_BREAK}")))
    result = await parse_document(ParseArgs(file_id=file_id, trace=True), context(files, service(fake)))
    assert result.trace is not None
    assert [(p["n"], p["form"]) for p in result.trace["pages"]] == [(1, "digital"), (2, "empty")]
    assert result.trace["pages"][0]["reasons"] == ["text layer 15 characters"]
    assert result.trace["low_quality"] == [2] and result.trace["sections"][0]["reason"] == "first page"


async def test_server_without_page_break_option_is_retried_without_it() -> None:
    files = FakeFiles()
    file_id = files.add("t1", "card.docx", docx_bytes())
    fake = FakeDocling(
        httpx.Response(422, json={"detail": "extra field"}),
        httpx.Response(200, json=docling_body("Invoice No: INV-42", pages=0)),
    )
    result = await parse_document(ParseArgs(file_id=file_id), context(files, service(fake)))
    assert "md_page_break_placeholder" not in fake.body(1)["options"]
    assert result.kind == "docx" and result.low_quality == []  # no page images for Word files


async def test_unreadable_photo_goes_to_the_vision_model_as_uploaded() -> None:
    files = FakeFiles()
    file_id = files.add("t1", "photo.png", png_bytes())
    files.data[("t1", file_id)][0].content_type = "image/png"
    empty = docling_body("", pages=1)
    empty["document"]["json_content"]["texts"] = []
    empty["document"]["json_content"]["tables"] = []
    result = await parse_document(
        ParseArgs(file_id=file_id), context(files, service(FakeDocling(httpx.Response(200, json=empty))))
    )
    assert [(p.n, p.image_file_id) for p in result.low_quality] == [(1, file_id)]
    assert result.markdown_file_id is None


@pytest.mark.parametrize(
    ("response", "code", "retryable"),
    [
        (
            httpx.Response(200, json={"document": {}, "status": "failure", "errors": []}),
            "PARSE_FAILED",
            False,
        ),
        (httpx.Response(503, text="busy"), "TOOL_REMOTE_ERROR", True),
        (httpx.Response(400, json={}), "PARSE_FAILED", False),
        (httpx.Response(200, json=["unexpected"]), "PARSE_FAILED", False),
    ],
)
async def test_docling_failures(response: httpx.Response, code: str, retryable: bool) -> None:
    files = FakeFiles()
    file_id = files.add("t1", "invoice.pdf", text_pdf(["x"]))
    with pytest.raises(ToolFailure) as info:
        await parse_document(ParseArgs(file_id=file_id), context(files, service(FakeDocling(response))))
    assert (info.value.code, info.value.retryable) == (code, retryable)


async def test_without_docling_the_tool_is_unavailable() -> None:
    files = FakeFiles()
    file_id = files.add("t1", "invoice.pdf", text_pdf(["x"]))
    with pytest.raises(ToolFailure) as info:
        await parse_document(ParseArgs(file_id=file_id), context(files, None))
    assert info.value.code == "TOOL_UNAVAILABLE"


async def test_only_doc_parse_client_may_reach_the_private_host() -> None:
    fake = FakeDocling(httpx.Response(200, json={}))
    async with service(fake).http(pinned_hosts=["example.com"]) as http:
        with pytest.raises(EgressBlocked) as pinned:
            await http.get("http://example.com/")  # the caller's pins are ignored
        assert pinned.value.reason == "pinned_host"
        assert (await http.get(f"{DOCLING}/health")).status == 200
    # The shared policy that web.fetch uses still blocks the same host.
    with pytest.raises(EgressBlocked) as blocked:
        await EgressPolicy(resolver=DockerHostResolver()).check_url(f"{DOCLING}/v1/convert/source")
    assert blocked.value.reason == "private_address"


def test_executor_builds_docling_only_when_configured() -> None:
    assert internal_services(Settings(docling_base_url=None)) == {}
    services = internal_services(Settings(docling_base_url=DOCLING + "/", docling_api_key="dk"))
    docling = services["docling"]
    assert (docling.base_url, docling.host) == (DOCLING, "host.docker.internal")
    assert docling.headers == {"X-Api-Key": "dk"} and docling.paths == {"convert": "/v1/convert/source"}
    with pytest.raises(ValueError, match="invalid internal service URL"):
        internal_service("ftp://x", env="dev", max_response_bytes=1)
