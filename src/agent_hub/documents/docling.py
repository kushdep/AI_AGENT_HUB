"""docling-serve request and response handling for ``doc.parse`` (no I/O here).

docling-serve converts PDF, DOCX, XLSX and images to Markdown with tables kept as Markdown tables, using
OCR for scanned pages. The request asks for Markdown plus the DoclingDocument JSON: the JSON's provenance
(``prov[].page_no``) gives the characters read on each page, which flags pages that were read poorly so a
workflow can send their images to a vision model.

The body follows docling-serve's ``/v1/convert/source`` API (``sources`` with base64 files). Older
servers used other paths and field names; ``HUB_DOCLING_CONVERT_PATH`` sets the path.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from typing import Any

PAGE_BREAK = "<!-- hub:page-break -->"
FAILED_STATUSES = frozenset({"failure", "skipped"})


class DoclingError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class PageStats:
    n: int
    chars: int = 0
    tables: int = 0


@dataclass
class Conversion:
    status: str
    markdown: str  # with "--- page N ---" markers when the server honoured the page-break placeholder
    pages: list[PageStats] = field(default_factory=list)
    tables: int = 0
    errors: list[str] = field(default_factory=list)
    processing_time_s: float | None = None


def request_body(
    data: bytes,
    filename: str,
    *,
    do_ocr: bool,
    force_ocr: bool,
    ocr_lang: list[str],
    page_breaks: bool = True,
) -> dict[str, Any]:
    options: dict[str, Any] = {
        "to_formats": ["md", "json"],
        "image_export_mode": "placeholder",
        "do_ocr": do_ocr,
        "force_ocr": force_ocr,
        "do_table_structure": True,
        "table_mode": "accurate",
        "abort_on_error": False,
    }
    if ocr_lang:
        options["ocr_lang"] = ocr_lang
    if page_breaks:
        options["md_page_break_placeholder"] = PAGE_BREAK
    return {
        "options": options,
        "sources": [{"kind": "file", "base64_string": base64.b64encode(data).decode(), "filename": filename}],
    }


def _page_numbers(item: dict[str, Any]) -> set[int]:
    return {
        int(p["page_no"])
        for p in item.get("prov") or []
        if isinstance(p, dict) and isinstance(p.get("page_no"), int)
    }


def page_stats(document: dict[str, Any] | None, page_count: int = 0) -> list[PageStats]:
    """Characters and tables read per page, from the DoclingDocument JSON's provenance."""
    document = document or {}
    numbers: set[int] = set(range(1, page_count + 1))
    for key in document.get("pages") or {}:
        if str(key).isdigit():
            numbers.add(int(key))
    stats = {n: PageStats(n) for n in numbers}
    for item in document.get("texts") or []:
        text = item.get("text") or ""
        for n in _page_numbers(item):
            stats.setdefault(n, PageStats(n)).chars += len(text.strip())
    for table in document.get("tables") or []:
        cells = ((table.get("data") or {}).get("table_cells")) or []
        chars = sum(len((c.get("text") or "").strip()) for c in cells if isinstance(c, dict))
        for n in _page_numbers(table):
            page = stats.setdefault(n, PageStats(n))
            page.tables += 1
            page.chars += chars
    return [stats[n] for n in sorted(stats)]


def _with_page_markers(markdown: str) -> str:
    if PAGE_BREAK not in markdown:
        return markdown
    parts = markdown.split(PAGE_BREAK)
    return "\n\n".join(f"--- page {i} ---\n{part.strip()}" for i, part in enumerate(parts, 1))


def parse_response(body: Any, *, page_count: int = 0) -> Conversion:
    if not isinstance(body, dict) or not isinstance(body.get("document"), dict):
        raise DoclingError("PARSE_FAILED", "docling-serve returned an unexpected response.")
    status = str(body.get("status") or "success")
    errors = [
        str(e.get("error_message") or e) if isinstance(e, dict) else str(e) for e in body.get("errors") or []
    ]
    if status in FAILED_STATUSES:
        raise DoclingError("PARSE_FAILED", f"docling-serve could not convert the document ({status}).")
    document = body["document"]
    json_content = document.get("json_content")
    pages = page_stats(json_content if isinstance(json_content, dict) else None, page_count)
    raw_time = body.get("processing_time")
    return Conversion(
        status=status,
        markdown=_with_page_markers(str(document.get("md_content") or "")).strip(),
        pages=pages,
        tables=len((json_content or {}).get("tables") or []) if isinstance(json_content, dict) else 0,
        errors=errors[:10],
        processing_time_s=round(float(raw_time), 2) if isinstance(raw_time, int | float) else None,
    )
