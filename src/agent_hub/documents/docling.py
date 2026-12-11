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

from agent_hub.documents.layout import SCREEN_MARKS, page_label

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
    picture_area: float = 0.0  # share of the page pictures cover (summed, at most 1)
    label: int | None = None  # the page's own "Page N"
    screen: bool = False  # its text shows a browser or desktop


@dataclass
class Conversion:
    status: str
    markdown: str  # with "--- page N ---" markers when the server honoured the page-break placeholder
    pages: list[PageStats] = field(default_factory=list)
    tables: int = 0
    errors: list[str] = field(default_factory=list)
    processing_time_s: float | None = None
    table_rows: list[dict[str, Any]] = field(default_factory=list)  # ``tables_as_rows`` of the JSON


def request_body(
    data: bytes,
    filename: str,
    *,
    do_ocr: bool,
    force_ocr: bool,
    ocr_lang: list[str],
    page_breaks: bool = True,
    page_range: tuple[int, int] | None = None,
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
    if page_range is not None:
        options["page_range"] = list(page_range)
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
    texts: dict[int, list[str]] = {}
    for item in document.get("texts") or []:
        text = item.get("text") or ""
        for n in _page_numbers(item):
            stats.setdefault(n, PageStats(n)).chars += len(text.strip())
            texts.setdefault(n, []).append(text)
    for n, lines in texts.items():
        stats[n].label = page_label(lines)
        stats[n].screen = any(SCREEN_MARKS.search(t) for t in lines)
    for picture in document.get("pictures") or []:
        for p in picture.get("prov") or []:
            page_no, area = p.get("page_no") if isinstance(p, dict) else None, _area(document, p)
            if isinstance(page_no, int) and area:
                page = stats.setdefault(page_no, PageStats(page_no))
                page.picture_area = round(min(1.0, page.picture_area + area), 2)
    for table in document.get("tables") or []:
        cells = ((table.get("data") or {}).get("table_cells")) or []
        chars = sum(len((c.get("text") or "").strip()) for c in cells if isinstance(c, dict))
        for n in _page_numbers(table):
            page = stats.setdefault(n, PageStats(n))
            page.tables += 1
            page.chars += chars
    return [stats[n] for n in sorted(stats)]


def _area(document: dict[str, Any], prov: Any) -> float:
    """Share of its page a ``prov`` box covers (0 when the box or the page size is missing)."""
    if not isinstance(prov, dict):
        return 0.0
    box = prov.get("bbox") or {}
    size = ((document.get("pages") or {}).get(str(prov.get("page_no"))) or {}).get("size") or {}
    try:
        width = abs(float(box["r"]) - float(box["l"]))
        height = abs(float(box["t"]) - float(box["b"]))
        return width * height / (float(size["width"]) * float(size["height"]))
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return 0.0


def tables_as_rows(document: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Every table of the DoclingDocument JSON as ``{"name", "page", "rows", "columns"}``.

    ``rows`` are the cell texts (a cell's wrapped lines joined by spaces, as Docling gives them);
    ``columns`` each column's ``[left, right]`` on the page (``bbox``), so a table that continues on the next
    page with other column breaks can be lined up with the first one by position.
    """
    out: list[dict[str, Any]] = []
    for n, table in enumerate((document or {}).get("tables") or [], 1):
        data = table.get("data") or {}
        cells = [c for c in data.get("table_cells") or [] if isinstance(c, dict)]
        width = int(data.get("num_cols") or max((c.get("end_col_offset_idx") or 0 for c in cells), default=0))
        height = int(
            data.get("num_rows") or max((c.get("end_row_offset_idx") or 0 for c in cells), default=0)
        )
        rows = [[""] * width for _ in range(height)]
        spans: list[list[float] | None] = [None] * width
        for c in cells:
            row, col = c.get("start_row_offset_idx"), c.get("start_col_offset_idx")
            if not (isinstance(row, int) and isinstance(col, int) and 0 <= row < height and 0 <= col < width):
                continue
            rows[row][col] = " ".join(str(c.get("text") or "").split())
            box = c.get("bbox") or {}
            if isinstance(box.get("l"), int | float) and isinstance(box.get("r"), int | float):
                span = spans[col]
                spans[col] = (
                    [min(span[0], box["l"]), max(span[1], box["r"])] if span else [box["l"], box["r"]]
                )
        pages = sorted(_page_numbers(table))
        out.append(
            {
                "name": f"table {n}",
                "page": pages[0] if pages else None,
                "rows": [r for r in rows if any(r)],
                "columns": [s or [] for s in spans],
            }
        )
    return out


def _with_page_markers(markdown: str, first_page: int = 1) -> str:
    if PAGE_BREAK not in markdown:
        return (
            f"--- page {first_page} ---\n{markdown.strip()}"
            if first_page > 1 and markdown.strip()
            else markdown
        )
    parts = markdown.split(PAGE_BREAK)
    return "\n\n".join(f"--- page {i} ---\n{part.strip()}" for i, part in enumerate(parts, first_page))


def merge(parts: list[Conversion], page_count: int) -> Conversion:
    """B2: the conversions of a PDF's page chunks, in page order, as one (tables renamed in order)."""
    pages = {p.n: p for part in parts for p in part.pages}
    rows = [dict(t) for part in parts for t in part.table_rows]
    for n, table in enumerate(rows, 1):
        table["name"] = f"table {n}"
    times = [p.processing_time_s for p in parts if p.processing_time_s is not None]
    return Conversion(
        status="success" if all(p.status == "success" for p in parts) else "partial_success",
        markdown="\n\n".join(p.markdown for p in parts if p.markdown),
        pages=[pages.get(n) or PageStats(n) for n in range(1, max([page_count, *pages]) + 1)],
        tables=sum(p.tables for p in parts),
        errors=[e for p in parts for e in p.errors][:10],
        processing_time_s=round(sum(times), 2) if times else None,
        table_rows=rows,
    )


def parse_response(body: Any, *, page_count: int = 0, first_page: int = 1) -> Conversion:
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
        markdown=_with_page_markers(str(document.get("md_content") or ""), first_page).strip(),
        pages=pages,
        tables=len((json_content or {}).get("tables") or []) if isinstance(json_content, dict) else 0,
        errors=errors[:10],
        processing_time_s=round(float(raw_time), 2) if isinstance(raw_time, int | float) else None,
        table_rows=tables_as_rows(json_content) if isinstance(json_content, dict) else [],
    )
