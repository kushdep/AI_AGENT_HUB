"""The shipped document-fields workflow calls doc.ocr and the vision model only when a document needs them."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_hub.audit.models import NullAudit
from agent_hub.policy.models import PolicySubject
from agent_hub.tools.direct import InvokeRequest
from agent_hub.tools.gateway import ToolCallResult
from agent_hub.workflows.llm import LlmAnswer, LlmRequest
from agent_hub.workflows.runner import WorkflowRunner
from agent_hub.workflows.spec import load_workflows
from fakes import principal

ROOT = Path(__file__).resolve().parents[3]
FIELDS = {"invoice_number": "INV-1"}


class Tools:
    def __init__(self, ocr_pages: list[int], low_confidence: list[dict[str, Any]]) -> None:
        self.ocr_pages, self.low_confidence = ocr_pages, low_confidence
        self.calls: list[str] = []

    async def invoke(
        self,
        subject: PolicySubject,
        name: str,
        request: InvokeRequest,
        *,
        idempotency_key: str | None,
        request_id: str | None,
    ) -> ToolCallResult:
        self.calls.append(name)
        if name == "doc.extract":
            result: dict[str, Any] = {"text_file_id": "fil_text", "ocr_pages": self.ocr_pages}
        elif name == "doc.ocr":
            assert request.args["pages"] == self.ocr_pages
            result = {"text_file_id": "fil_ocr", "low_confidence": self.low_confidence}
        else:
            raise AssertionError(name)
        return ToolCallResult(tool_call_id=f"tcl_{len(self.calls)}", status="succeeded", result=result)

    async def get_call(self, subject: PolicySubject, tool_call_id: str, *, is_admin: bool) -> Any:
        raise AssertionError("calls finish synchronously")


class Files:
    async def get(self, tenant_id: str, file_id: str) -> Any:
        return SimpleNamespace(content_type="image/png")

    async def read(self, tenant_id: str, file_id: str, *, max_bytes: int | None = None) -> bytes:
        return {"fil_text": b"Invoice No INV-1", "fil_ocr": b"OCR text"}.get(file_id, b"\x89PNG")


class Model:
    def __init__(self) -> None:
        self.requests: list[LlmRequest] = []

    async def call(self, principal: Any, request: LlmRequest) -> LlmAnswer:
        self.requests.append(request)
        return LlmAnswer(FIELDS if request.output_schema else "page text", {"llm_calls": 1})


@pytest.mark.parametrize(
    ("ocr_pages", "low_confidence", "tools_called", "vision_calls", "skipped"),
    [
        ([], [], ["doc.extract"], 0, {"ocr": "condition", "vision": "condition"}),  # XLSX, DOCX, text PDF
        ([2], [], ["doc.extract", "doc.ocr"], 0, {"vision": "condition"}),  # scan that OCR reads well
        ([2], [{"n": 2, "image_file_id": "fil_p2"}], ["doc.extract", "doc.ocr"], 1, {}),  # poorly read page
    ],
)
async def test_ocr_and_vision_run_only_when_needed(
    ocr_pages: list[int],
    low_confidence: list[dict[str, Any]],
    tools_called: list[str],
    vision_calls: int,
    skipped: dict[str, str],
) -> None:
    tools, model = Tools(ocr_pages, low_confidence), Model()
    runner = WorkflowRunner(
        load_workflows(ROOT / "config/workflows"), tools=tools, audit=NullAudit(), llm=model, files=Files()
    )
    result = await runner.invoke(
        principal(), "document-fields", {"document": {"file_id": "fil_doc"}}, idempotency_key=None
    )
    assert result.status == "succeeded", result.view()
    assert result.output == FIELDS
    assert tools.calls == tools_called
    assert sum(1 for r in model.requests if r.model == "vision") == vision_calls
    assert {k: v.skip_reason for k, v in result.steps.items() if v.status == "skipped"} == skipped
    fields = model.requests[-1]
    assert "Invoice No INV-1" in fields.prompt
    assert ("OCR text" in fields.prompt) == bool(ocr_pages)
