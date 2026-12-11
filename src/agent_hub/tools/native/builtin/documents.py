"""``doc.extract``, ``doc.ocr`` and ``doc.parse``: read uploaded documents without an LLM.

``doc.parse`` sends the file to docling-serve (``ctx.services["docling"]``) and keeps tables as Markdown;
``doc.extract`` and ``doc.ocr`` remain as fallbacks that need no extra service.

Both read the file from the tenant's file store (``ctx.files``) by ``file_id``. Full text is written back to
the file store and returned as ``text_file_id`` because tool results are capped at a few tens of KB; the
result itself carries counts, a preview and what still needs OCR.
"""

from __future__ import annotations

import asyncio
import io
import json
import posixpath
import re
import zipfile
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from agent_hub.common.egress import EgressBlocked
from agent_hub.common.tool_specs import SideEffect
from agent_hub.documents import docling, layout
from agent_hub.documents import ocr as ocr_engine
from agent_hub.documents.extract import PDFIUM_LOCK, DocumentError, extract
from agent_hub.documents.filetypes import Kind, detect
from agent_hub.tools.context import InternalService, ToolExecContext
from agent_hub.tools.errors import ToolFailure, unavailable
from agent_hub.tools.native.decorator import hub_tool

MAX_FILE_BYTES = 100 * 1024 * 1024
TEXT_TTL_S = 3600
PAGE_IMAGE_TTL_S = 3600
PREVIEW_CHARS = 2000
# B1 (vehicle-service-history accuracy-speed plan R4): pictures in a DOCX / XLSX (screenshots of DMS pages,
# whole service records pasted as images) go to the vision step as pages. Small ones are logos and icons.
MAX_OFFICE_IMAGES = 40
MIN_OFFICE_IMAGE_BYTES = 8_000
_OFFICE_IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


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


# --- doc.parse: docling-serve -----------------------------------------------------------------------
PARSE_TIMEOUT_S = 300
VISION_IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/webp"})
PAGED_KINDS = frozenset({"pdf", "image"})


class ParseArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    file_id: str = Field(min_length=3, max_length=64, description="An uploaded file's ID")
    min_page_chars: int = Field(
        default=40, ge=0, le=5000, description="Scanned pages with fewer characters read are flagged low"
    )
    do_ocr: bool = Field(default=True, description="OCR scanned pages and images")
    force_ocr: bool = Field(default=False, description="OCR every page, even with a text layer")
    ocr_lang: list[str] = Field(default_factory=list, max_length=8, description="OCR languages, e.g. ['en']")
    max_chars: int = Field(default=400_000, ge=1000, le=2_000_000, description="Cap on the stored Markdown")
    trace: bool | None = Field(default=False, description="Debug run: return why each page got its form")
    vision_forms: list[Literal["screenshot", "image", "scan"]] = Field(
        default_factory=list,
        max_length=3,
        description="Also send pages of these forms to the vision model, however much OCR read on them",
    )


class ParsedPage(BaseModel):
    n: int
    chars: int
    tables: int
    quality: Literal["ok", "low"]
    form: str = Field(
        default="digital", description="screenshot | image | scan | digital | empty (documents/layout.py)"
    )
    text_layer: int | None = Field(default=None, description="characters the PDF itself carries on the page")
    picture_area: float = Field(default=0.0, description="share of the page pictures cover")
    label: int | None = Field(default=None, description='the page\'s own "Page N"')


class ParsedSection(BaseModel):
    n: int
    form: str
    first: int
    last: int
    pages: int
    reason: str = Field(description="why a new section starts at this page")


class LowQualityParsedPage(BaseModel):
    document: str
    file_id: str
    n: int
    chars: int
    image_file_id: str


class ParseResult(BaseModel):
    document: str
    file_id: str
    kind: str
    status: str
    pages: list[ParsedPage]
    tables: int
    chars: int
    markdown_file_id: str | None
    tables_file_id: str | None = Field(
        default=None,
        description='JSON list of the tables, cell by cell: [{"name", "page", "rows", "columns"}]',
    )
    sections: list[ParsedSection] = Field(
        default_factory=list, description="runs of alike pages: one upload may hold several documents"
    )
    preview: str
    low_quality: list[LowQualityParsedPage]
    warnings: list[str]
    truncated: bool
    processing_time_s: float | None
    trace: dict[str, Any] | None = Field(
        default=None, description="Debug run only: per page why it got its form and its quality, the sections"
    )


def _page_count(data: bytes, kind: str) -> int:
    if kind == "image":
        return 1
    if kind != "pdf":
        return 0
    import pypdfium2 as pdfium

    with PDFIUM_LOCK:
        try:
            pdf = pdfium.PdfDocument(data)
        except Exception as exc:
            raise DocumentError("DOCUMENT_INVALID", f"Could not open the PDF: {exc}") from exc
        try:
            return len(pdf)
        finally:
            pdf.close()


def _text_layer(data: bytes, kind: str) -> dict[int, int]:
    """Characters of each PDF page's own text (0 on a scanned page); empty for other kinds."""
    if kind != "pdf":
        return {}
    import pypdfium2 as pdfium

    with PDFIUM_LOCK:
        try:
            pdf = pdfium.PdfDocument(data)
        except Exception:
            return {}
        try:
            out = {}
            for i in range(len(pdf)):
                text = pdf[i].get_textpage().get_text_range()
                out[i + 1] = len("".join(text.split()))
            return out
        finally:
            pdf.close()


def _png_pages(data: bytes, kind: Kind, pages: list[int]) -> list[tuple[int, bytes]]:
    rendered = []
    for n, image in ocr_engine.page_images(data, kind, pages):
        buffer = io.BytesIO()
        image.save(buffer, format="PNG", optimize=True)
        rendered.append((n, buffer.getvalue()))
    return rendered


def _office_images(data: bytes, kind: str) -> list[tuple[str, bytes]]:
    """``(content type, bytes)`` of the pictures a DOCX or XLSX shows, in the order it shows them."""
    if kind not in ("docx", "xlsx"):
        return []
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        return []
    names = set(archive.namelist())
    if kind == "docx":
        parts = ["word/document.xml"]
    else:  # one drawing per sheet, numbered
        drawings = [n for n in names if re.fullmatch(r"xl/drawings/drawing\d+\.xml", n)]
        parts = sorted(drawings, key=lambda n: int(re.sub(r"\D", "", n)))
    out: list[tuple[str, bytes]] = []
    seen: set[str] = set()
    for part in parts:
        folder, file = posixpath.split(part)
        rels_name = f"{folder}/_rels/{file}.rels"
        if part not in names or rels_name not in names:
            continue
        rels = archive.read(rels_name).decode("utf-8", "replace")
        targets = {
            m.group(1): posixpath.normpath(posixpath.join(folder, m.group(2)))
            for m in re.finditer(r'<Relationship\b[^>]*?Id="([^"]+)"[^>]*?Target="([^"]+)"', rels)
        }
        for rid in re.findall(r'r:embed="([^"]+)"', archive.read(part).decode("utf-8", "replace")):
            target = targets.get(rid)
            kind_of = _OFFICE_IMAGE_TYPES.get(posixpath.splitext(target or "")[1].lower())
            if target is None or kind_of is None or target in seen or target not in names:
                continue
            seen.add(target)
            blob = archive.read(target)
            if len(blob) >= MIN_OFFICE_IMAGE_BYTES:
                out.append((kind_of, blob))
            if len(out) >= MAX_OFFICE_IMAGES:
                return out
    return out


# B2 (vehicle-service-history accuracy-speed plan R5): a long PDF is converted in page chunks, two at a time;
# a chunk that fails is tried once more on its own, and one that still fails leaves only its pages out.
CHUNK_FROM_PAGES = 12
CHUNK_PAGES = 10
CHUNKS_AT_ONCE = 2
# B3: OCR only where a PDF page's own text layer is short (a scan, or a page that is mostly a picture).
OCR_BELOW_CHARS = 200


async def _convert(
    ctx: ToolExecContext,
    service: InternalService,
    data: bytes,
    name: str,
    args: ParseArgs,
    page_count: int,
    own_text: dict[int, int] | None = None,
) -> docling.Conversion:
    """``own_text``: a PDF's text-layer characters per page; a request whose pages all have
    ``OCR_BELOW_CHARS`` asks for no OCR (B3: OCR of a digital page costs time and reads nothing new)."""

    def ocr(first: int, last: int) -> bool:
        if not args.do_ocr or args.force_ocr or not own_text:
            return args.do_ocr
        return any(own_text.get(n, 0) < OCR_BELOW_CHARS for n in range(first, last + 1))

    url = service.base_url + service.paths.get("convert", "/v1/convert/source")
    timeout = max(5.0, min(float(PARSE_TIMEOUT_S), ctx.remaining() - 2)) if ctx.deadline else PARSE_TIMEOUT_S
    headers = {"Accept": "application/json", **service.headers}
    async with service.http(timeout_s=timeout) as http:
        if page_count <= CHUNK_FROM_PAGES:
            return await _convert_once(
                http, url, headers, data, name, args, page_count, None, ocr(1, page_count)
            )
        ranges = [(a, min(a + CHUNK_PAGES - 1, page_count)) for a in range(1, page_count + 1, CHUNK_PAGES)]
        gate = asyncio.Semaphore(CHUNKS_AT_ONCE)

        async def chunk(pages: tuple[int, int]) -> docling.Conversion | ToolFailure:
            async with gate:
                for attempt in (1, 2):
                    try:
                        return await _convert_once(
                            http, url, headers, data, name, args, 0, pages, ocr(*pages)
                        )
                    except ToolFailure as exc:
                        if attempt == 2 or not exc.retryable:
                            return exc
                raise AssertionError("unreachable")

        results = await asyncio.gather(*(chunk(r) for r in ranges))
    parts = [r for r in results if isinstance(r, docling.Conversion)]
    if not parts:
        failure = next(r for r in results if isinstance(r, ToolFailure))
        raise failure
    merged = docling.merge(parts, page_count)
    for (a, b), result in zip(ranges, results, strict=True):
        if isinstance(result, ToolFailure):
            merged.status = "partial_success"
            merged.errors.append(f"pages {a}-{b} were not converted: {result}")
    return merged


async def _convert_once(
    http: Any,
    url: str,
    headers: dict[str, str],
    data: bytes,
    name: str,
    args: ParseArgs,
    page_count: int,
    pages: tuple[int, int] | None,
    do_ocr: bool,
) -> docling.Conversion:
    for page_breaks in (True, False):
        body = docling.request_body(
            data,
            name,
            do_ocr=do_ocr,
            force_ocr=args.force_ocr,
            ocr_lang=args.ocr_lang,
            page_breaks=page_breaks,
            page_range=pages,
        )
        try:
            response = await http.post(url, json=body, headers=headers)
        except EgressBlocked as exc:
            raise ToolFailure(
                "TOOL_TARGET_BLOCKED", f"docling-serve is not reachable: {exc.reason}."
            ) from exc
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise ToolFailure(
                "TOOL_TIMEOUT", "docling-serve did not answer in time.", retryable=True
            ) from exc
        except httpx.HTTPError as exc:
            raise ToolFailure(
                "TOOL_REMOTE_ERROR",
                f"docling-serve request failed: {type(exc).__name__}.",
                retryable=True,
            ) from exc
        # Servers without the page-break option reject it; retry once without page markers.
        if response.status == 422 and page_breaks:
            continue
        break
    if response.status >= 500:
        raise ToolFailure(
            "TOOL_REMOTE_ERROR", f"docling-serve returned HTTP {response.status}.", retryable=True
        )
    if response.status >= 400:
        raise ToolFailure("PARSE_FAILED", f"docling-serve rejected the document (HTTP {response.status}).")
    try:
        return docling.parse_response(
            response.json(), page_count=page_count, first_page=pages[0] if pages else 1
        )
    except ValueError as exc:
        code = exc.code if isinstance(exc, docling.DoclingError) else "PARSE_FAILED"
        raise ToolFailure(code, str(exc)) from exc


@hub_tool(
    "doc.parse",
    title="Document parser (Docling)",
    description=(
        "Convert an uploaded PDF, DOCX, XLSX or image (scan or photo) to Markdown with tables kept as "
        "tables, using OCR for scanned pages. Stores the Markdown as a file and flags pages that were read "
        "poorly, with a page image for a vision model."
    ),
    side_effect=SideEffect.READ,
    timeout_ms=PARSE_TIMEOUT_S * 1000,
    sync_timeout_ms=28_000,
    idempotent=True,
    tags=["document", "extraction", "ocr"],
)
async def parse_document(args: ParseArgs, ctx: ToolExecContext) -> ParseResult:
    service = ctx.services.get("docling")
    if service is None:
        raise unavailable("doc.parse needs docling-serve: set HUB_DOCLING_BASE_URL on the tool executor.")
    data, stored = await _load(ctx, args.file_id)
    kind, content_type = detect(data, stored.name)
    if kind not in ("pdf", "docx", "xlsx", "image"):
        raise ToolFailure("UNSUPPORTED_TYPE", f"doc.parse reads PDF, DOCX, XLSX and images, not {kind}.")
    try:
        page_count = await asyncio.to_thread(_page_count, data, kind)
    except DocumentError as exc:
        raise ToolFailure(exc.code, str(exc)) from exc
    own_text = await asyncio.to_thread(_text_layer, data, kind)
    conversion = await _convert(ctx, service, data, stored.name, args, page_count, own_text)

    paged = kind in PAGED_KINDS
    pages = []
    page_trace: list[dict[str, Any]] = []
    for p in conversion.pages:
        # DOCX / XLSX text is the file's own; a PDF page's comes from pdfium; an image has none.
        text_layer = own_text.get(p.n, 0) if kind == "pdf" else (None if kind == "image" else p.chars)
        form = layout.page_form(
            n=p.n,
            chars=p.chars,
            text_layer=text_layer,
            picture_area=p.picture_area,
            screen=p.screen,
            label=p.label,
            min_chars=args.min_page_chars,
        )
        pages.append(
            ParsedPage(
                n=p.n,
                chars=p.chars,
                tables=p.tables,
                quality="low" if paged and p.chars < args.min_page_chars else "ok",
                form=form.form,
                text_layer=text_layer,
                picture_area=p.picture_area,
                label=p.label,
            )
        )
        page_trace.append(
            {"n": p.n, "form": form.form, "reasons": form.reasons, "screen": p.screen, "tables": p.tables}
        )
    sections = layout.sections(
        [layout.PageForm(p.n, p.form, p.label) for p in pages]  # type: ignore[arg-type]
    )
    # B7 (accuracy-speed plan R17): OCR text of a scan passes the character count yet misreads ("MBJUYMM1S"
    # for a VIN, an invoice read as the RO); pages of the forms asked for go to the vision model as well.
    low_numbers = [p.n for p in pages if p.quality == "low" or (paged and p.form in args.vision_forms)]
    if paged and not pages and len(conversion.markdown) < args.min_page_chars:
        low_numbers = list(range(1, max(page_count, 1) + 1))
    low: list[LowQualityParsedPage] = []
    if low_numbers and ctx.files is not None:
        if kind == "image" and content_type in VISION_IMAGE_TYPES:
            images = [(1, b"")]  # the upload itself goes to the vision model
        else:
            try:
                images = await asyncio.to_thread(_png_pages, data, kind, low_numbers)
            except DocumentError as exc:
                raise ToolFailure(exc.code, str(exc)) from exc
        chars = {p.n: p.chars for p in pages}
        for n, png in images:
            image_id = args.file_id
            if png:
                image = await ctx.files.put(
                    ctx.tenant_id, f"{stored.name}.page-{n}.png", "image/png", png, ttl_s=PAGE_IMAGE_TTL_S
                )
                image_id = str(image.id)
            low.append(
                LowQualityParsedPage(
                    document=stored.name,
                    file_id=args.file_id,
                    n=n,
                    chars=chars.get(n, 0),
                    image_file_id=image_id,
                )
            )
    if ctx.files is not None and (pictures := await asyncio.to_thread(_office_images, data, kind)):
        # Numbered after the text's own pages, so a transcript is added to the text, never put in its place.
        first = max((p.n for p in pages), default=0) + 1
        for n, (content_type_of, blob) in enumerate(pictures, start=first):
            suffix = content_type_of.split("/")[1]
            image = await ctx.files.put(
                ctx.tenant_id,
                f"{stored.name}.image-{n}.{suffix}",
                content_type_of,
                blob,
                ttl_s=PAGE_IMAGE_TTL_S,
            )
            low.append(
                LowQualityParsedPage(
                    document=stored.name, file_id=args.file_id, n=n, chars=0, image_file_id=str(image.id)
                )
            )

    markdown = conversion.markdown
    truncated = len(markdown) > args.max_chars
    markdown = markdown[: args.max_chars]
    header = f"# Document: {stored.name}\n\n"
    markdown_file_id = None
    if markdown and ctx.files is not None:
        saved = await ctx.files.put(
            ctx.tenant_id,
            f"{stored.name}.parse.md",
            "text/markdown; charset=utf-8",
            (header + markdown).encode(),
            ttl_s=TEXT_TTL_S,
        )
        markdown_file_id = str(saved.id)
    tables_file_id = None
    if conversion.table_rows and ctx.files is not None:
        saved = await ctx.files.put(
            ctx.tenant_id,
            f"{stored.name}.tables.json",
            "application/json",
            json.dumps(conversion.table_rows, ensure_ascii=False).encode(),
            ttl_s=TEXT_TTL_S,
        )
        tables_file_id = str(saved.id)
    ctx.report(
        kind=kind,
        pages=len(pages),
        chars=len(markdown),
        low_quality=len(low),
        status=conversion.status,
        tables=conversion.tables,
        table_rows=sum(len(t["rows"]) for t in conversion.table_rows),
        forms={f: sum(1 for p in pages if p.form == f) for f in sorted({p.form for p in pages})},
        sections=len(sections),
    )
    return ParseResult(
        document=stored.name,
        file_id=args.file_id,
        kind=kind,
        status=conversion.status,
        pages=pages,
        tables=conversion.tables,
        chars=len(markdown),
        markdown_file_id=markdown_file_id,
        tables_file_id=tables_file_id,
        sections=[ParsedSection(**vars(x)) for x in sections],
        preview=markdown[:PREVIEW_CHARS],
        low_quality=low,
        warnings=conversion.errors,
        truncated=truncated,
        processing_time_s=conversion.processing_time_s,
        trace=(
            {
                "page_count": page_count,
                "min_page_chars": args.min_page_chars,
                "pages": page_trace,
                "low_quality": low_numbers,
                "sections": [vars(x) for x in sections],
                "markdown_chars": len(conversion.markdown),
                "truncated_at": args.max_chars if truncated else None,
            }
            if args.trace
            else None
        ),
    )
