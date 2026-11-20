"""``doc.extract`` and ``doc.ocr``: read uploaded documents without an LLM.

Both read the file from the tenant's file store (``ctx.files``) by ``file_id``. Full text is written back to
the file store and returned as ``text_file_id`` because tool results are capped at a few tens of KB; the
result itself carries counts, a preview and what still needs OCR.
"""

from __future__ import annotations

import asyncio
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from agent_hub.common.tool_specs import SideEffect
from agent_hub.documents import ocr as ocr_engine
from agent_hub.documents.extract import DocumentError, extract
from agent_hub.documents.filetypes import detect
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure
from agent_hub.tools.native.decorator import hub_tool

MAX_FILE_BYTES = 50 * 1024 * 1024
TEXT_TTL_S = 3600
PAGE_IMAGE_TTL_S = 3600
PREVIEW_CHARS = 2000


class ExtractArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_id: str = Field(min_length=3, max_length=64, description="An uploaded file's ID")
    max_chars: int = Field(default=200_000, ge=1000, le=2_000_000, description="Cap on the extracted text")


class ExtractResult(BaseModel):
    kind: str
    pages: int
    tables: int
    sheets: list[str]
    chars: int
    text_file_id: str | None
    preview: str
    ocr_pages: list[int]
    truncated: bool


class OcrArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_id: str = Field(min_length=3, max_length=64)
    pages: list[int] = Field(
        default_factory=list, max_length=200, description="1-based pages; [] does nothing"
    )
    min_confidence: float = Field(
        default=60, ge=0, le=100, description="Pages below this go to the vision list"
    )
    lang: str = Field(
        default="eng", pattern=r"^[a-z_+]{3,64}$", description="Tesseract language(s), e.g. eng+hin"
    )


class OcrPageOut(BaseModel):
    n: int
    confidence: float
    chars: int


class LowConfidencePage(BaseModel):
    n: int
    confidence: float
    image_file_id: str


class OcrResult(BaseModel):
    pages: list[OcrPageOut]
    chars: int
    text_file_id: str | None
    preview: str
    low_confidence: list[LowConfidencePage]


async def _load(ctx: ToolExecContext, file_id: str) -> tuple[bytes, Any]:
    if ctx.files is None:
        raise ToolFailure("DEPENDENCY_UNAVAILABLE", "File storage is not configured on the tool executor.")
    stored = await ctx.files.get(ctx.tenant_id, file_id)
    if stored is None:
        raise ToolFailure("FILE_NOT_FOUND", f"File {file_id} was not found or has expired.")
    try:
        data = await ctx.files.read(ctx.tenant_id, file_id, max_bytes=MAX_FILE_BYTES)
    except ValueError as exc:
        raise ToolFailure("FILE_TOO_LARGE", str(exc)) from exc
    if data is None:
        raise ToolFailure("FILE_NOT_FOUND", f"File {file_id} was not found or has expired.")
    return data, stored


async def _save_text(ctx: ToolExecContext, name: str, text: str) -> str | None:
    if not text or ctx.files is None:
        return None
    stored = await ctx.files.put(
        ctx.tenant_id, name, "text/plain; charset=utf-8", text.encode(), ttl_s=TEXT_TTL_S
    )
    return str(stored.id)


@hub_tool(
    "doc.extract",
    title="Document extractor",
    description=(
        "Extract all text, tables and spreadsheet rows from an uploaded PDF, DOCX, XLSX, XLS, CSV or text "
        "file. Lists pages that have no text layer (scanned) so they can be sent to doc.ocr."
    ),
    side_effect=SideEffect.READ,
    timeout_ms=120_000,
    sync_timeout_ms=28_000,
    idempotent=True,
    tags=["document", "extraction"],
)
async def extract_document(args: ExtractArgs, ctx: ToolExecContext) -> ExtractResult:
    data, stored = await _load(ctx, args.file_id)
    kind, _ = detect(data, stored.name)
    try:
        result = await asyncio.to_thread(extract, data, kind)
    except DocumentError as exc:
        raise ToolFailure(exc.code, str(exc)) from exc
    text = result.text()
    truncated = result.truncated or len(text) > args.max_chars
    text = text[: args.max_chars]
    ctx.report(kind=kind, pages=len(result.pages), chars=len(text), ocr_pages=len(result.ocr_pages))
    return ExtractResult(
        kind=kind,
        pages=len(result.pages),
        tables=len(result.tables),
        sheets=[s["name"] for s in result.sheets],
        chars=len(text),
        text_file_id=await _save_text(ctx, f"{stored.name}.extract.txt", text),
        preview=text[:PREVIEW_CHARS],
        ocr_pages=result.ocr_pages,
        truncated=truncated,
    )


@hub_tool(
    "doc.ocr",
    title="OCR extractor",
    description=(
        "Read text from scanned PDF pages or an image with Tesseract OCR. Returns per-page confidence; "
        "pages below min_confidence are saved as images (low_confidence) for a vision-model fallback."
    ),
    side_effect=SideEffect.READ,
    timeout_ms=300_000,
    sync_timeout_ms=28_000,
    idempotent=True,
    tags=["document", "ocr"],
)
async def ocr_document(args: OcrArgs, ctx: ToolExecContext) -> OcrResult:
    if not args.pages:
        return OcrResult(pages=[], chars=0, text_file_id=None, preview="", low_confidence=[])
    data, stored = await _load(ctx, args.file_id)
    kind, _ = detect(data, stored.name)
    try:
        pages = await asyncio.to_thread(
            ocr_engine.ocr, data, kind, args.pages, lang=args.lang, min_confidence=args.min_confidence
        )
    except DocumentError as exc:
        raise ToolFailure(exc.code, str(exc)) from exc
    low: list[LowConfidencePage] = []
    for page in pages:
        if page.png is not None and ctx.files is not None:
            image = await ctx.files.put(
                ctx.tenant_id,
                f"{stored.name}.page-{page.n}.png",
                "image/png",
                page.png,
                ttl_s=PAGE_IMAGE_TTL_S,
            )
            low.append(LowConfidencePage(n=page.n, confidence=page.confidence, image_file_id=str(image.id)))
    text = "\n\n".join(f"--- page {p.n} (OCR) ---\n{p.text}" for p in pages if p.text.strip())
    ctx.report(pages=len(pages), low_confidence=len(low), chars=len(text))
    return OcrResult(
        pages=[OcrPageOut(n=p.n, confidence=p.confidence, chars=len(p.text)) for p in pages],
        chars=len(text),
        text_file_id=await _save_text(ctx, f"{stored.name}.ocr.txt", text),
        preview=text[:PREVIEW_CHARS],
        low_confidence=low,
    )
