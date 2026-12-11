"""Text, tables and sheets from PDF, DOCX, XLSX/XLS, CSV, HTML-table and text files.

CPU-bound: call in a thread.
"""

from __future__ import annotations

import csv
import io
import threading
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

from agent_hub.documents.filetypes import Kind, decode_text, delimiter

MIN_PAGE_CHARS = 20  # a PDF page with less text than this is treated as scanned (needs OCR)
MAX_ROWS = 2000  # per sheet / table
MAX_PAGES = 500
# pdfium is not thread-safe: two threads in it at once crash the process (parallel doc.parse calls).
PDFIUM_LOCK = threading.Lock()


class DocumentError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class Extraction:
    kind: str
    pages: list[dict[str, Any]] = field(default_factory=list)  # {n, text}
    tables: list[dict[str, Any]] = field(default_factory=list)  # {source, rows}
    sheets: list[dict[str, Any]] = field(default_factory=list)  # {name, rows, rows_read, truncated, hidden}
    ocr_pages: list[int] = field(default_factory=list)
    truncated: bool = False

    def text(self) -> str:
        """One plain-text rendering of everything (what the LLM reads)."""
        parts: list[str] = []
        for page in self.pages:
            if page["text"].strip():
                parts.append(f"--- page {page['n']} ---\n{page['text'].strip()}")
        for i, table in enumerate(self.tables, 1):
            parts.append(f"--- table {i} ({table['source']}) ---\n" + _rows_text(table["rows"]))
        for sheet in self.sheets:
            parts.append(f"--- sheet {sheet['name']} ---\n" + _rows_text(sheet["rows"]))
        return "\n\n".join(parts)


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).replace("\n", " ").strip()


def _rows_text(rows: list[list[str]]) -> str:
    return "\n".join(" | ".join(row) for row in rows)


def _trim_rows(rows: list[list[str]]) -> list[list[str]]:
    """Drop fully empty rows and trailing empty cells."""
    out = []
    for row in rows:
        while row and not row[-1]:
            row = row[:-1]
        if row:
            out.append(row)
    return out


def _take_rows(raw: Any) -> tuple[list[list[str]], bool]:
    """Up to ``MAX_ROWS`` non-empty rows as text cells, and whether a non-empty row was left after them.

    Empty rows do not count against the limit: exports often carry blank, formatted rows at the end, which
    would otherwise use up the limit or mark a complete sheet as cut.
    """
    rows: list[list[str]] = []
    for row in raw:
        cells = [_cell(v) for v in row]
        if not any(cells):
            continue
        if len(rows) >= MAX_ROWS:
            return rows, True
        rows.append(cells)
    return rows, False


def _sheet(name: str, rows: list[list[str]], *, truncated: bool, hidden: bool = False) -> dict[str, Any]:
    """One sheet or table: its rows plus what was read (``truncated``: rows past ``MAX_ROWS`` were left)."""
    trimmed = _trim_rows(rows)
    return {
        "name": name,
        "rows": trimmed,
        "rows_read": len(trimmed),
        "truncated": truncated,
        "hidden": hidden,
    }


def extract(data: bytes, kind: Kind) -> Extraction:
    if kind == "pdf":
        return _pdf(data)
    if kind == "docx":
        return _docx(data)
    if kind == "xlsx":
        return _xlsx(data)
    if kind == "xls":
        return _xls(data)
    if kind == "csv":
        return _csv(data)
    if kind == "html":
        return _html(data)
    if kind == "txt":
        return Extraction(kind="txt", pages=[{"n": 1, "text": _text(data)}])
    if kind == "image":
        return Extraction(kind="image", ocr_pages=[1])
    if kind == "encrypted":
        raise DocumentError(
            "DOCUMENT_ENCRYPTED",
            "The file is password-protected. Save it without a password and upload again.",
        )
    raise DocumentError(
        "UNSUPPORTED_TYPE", "This file type is not supported (pdf, docx, xlsx, xls, csv, txt, images)."
    )


def _pdf(data: bytes) -> Extraction:
    with PDFIUM_LOCK:
        return _pdf_locked(data)


def _pdf_locked(data: bytes) -> Extraction:
    import pypdfium2 as pdfium

    try:
        pdf = pdfium.PdfDocument(data)
    except pdfium.PdfiumError as exc:
        raise DocumentError("DOCUMENT_INVALID", f"Could not open the PDF: {exc}") from exc
    result = Extraction(kind="pdf")
    try:
        count = len(pdf)
        result.truncated = count > MAX_PAGES
        for index in range(min(count, MAX_PAGES)):
            page = pdf[index]
            textpage = page.get_textpage()
            text = textpage.get_text_range().replace("\r\n", "\n").replace("\r", "\n")
            textpage.close()
            page.close()
            result.pages.append({"n": index + 1, "text": text})
            if len(text.strip()) < MIN_PAGE_CHARS:
                result.ocr_pages.append(index + 1)
    finally:
        pdf.close()
    return result


def _docx(data: bytes) -> Extraction:
    import docx

    try:
        document = docx.Document(io.BytesIO(data))
    except Exception as exc:  # python-docx raises several unrelated types for corrupt files
        raise DocumentError("DOCUMENT_INVALID", f"Could not open the DOCX: {exc}") from exc
    paragraphs = [p.text for p in document.paragraphs if p.text.strip()]
    for section in document.sections:
        for part in (section.header, section.footer):
            paragraphs.extend(p.text for p in part.paragraphs if p.text.strip())
    result = Extraction(kind="docx", pages=[{"n": 1, "text": "\n".join(paragraphs)}])
    for i, table in enumerate(document.tables, 1):
        rows = [[_cell(c.text) for c in row.cells] for row in table.rows[:MAX_ROWS]]
        result.tables.append({"source": f"table {i}", "rows": _trim_rows(rows)})
        result.truncated = result.truncated or len(table.rows) > MAX_ROWS
    return result


def _xlsx(data: bytes) -> Extraction:
    import openpyxl

    try:
        workbook = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        raise DocumentError("DOCUMENT_INVALID", f"Could not open the XLSX: {exc}") from exc
    result = Extraction(kind="xlsx")
    try:
        for sheet in workbook.worksheets:
            rows, cut = _take_rows(sheet.iter_rows(values_only=True))
            result.truncated = result.truncated or cut
            hidden = getattr(sheet, "sheet_state", "visible") != "visible"
            result.sheets.append(_sheet(sheet.title, rows, truncated=cut, hidden=hidden))
    finally:
        workbook.close()
    return result


def _xls_row(book: Any, cells: list[Any]) -> list[Any]:
    """Cell values of one legacy-Excel row. Dates are stored as day numbers (41758.0): convert them to the
    datetime openpyxl gives for XLSX, so both formats read alike."""
    import xlrd

    values: list[Any] = []
    for c in cells:
        if c.ctype == xlrd.XL_CELL_DATE:
            try:
                values.append(xlrd.xldate_as_datetime(c.value, book.datemode))
                continue
            except (ValueError, OverflowError, xlrd.xldate.XLDateError):
                pass
        values.append(c.value)
    return values


def _xls(data: bytes) -> Extraction:
    import xlrd

    try:
        book = xlrd.open_workbook(file_contents=data, on_demand=True)
    except xlrd.XLRDError as exc:
        raise DocumentError("DOCUMENT_INVALID", f"Could not open the XLS: {exc}") from exc
    result = Extraction(kind="xls")
    for sheet in book.sheets():
        rows, cut = _take_rows(_xls_row(book, sheet.row(r)) for r in range(sheet.nrows))
        result.truncated = result.truncated or cut
        hidden = getattr(sheet, "visibility", 0) != 0
        result.sheets.append(_sheet(sheet.name, rows, truncated=cut, hidden=hidden))
    return result


def _text(data: bytes) -> str:
    text = decode_text(data)
    return text if text is not None else data.decode("utf-8", errors="replace")


def _csv(data: bytes) -> Extraction:
    text = _text(data)
    dialect: Any = csv.excel
    found = delimiter(text[:8192])
    if found is None:
        try:
            dialect = csv.Sniffer().sniff(text[:8192])
        except csv.Error:
            found = ","
    reader = (
        csv.reader(io.StringIO(text), dialect)
        if found is None
        else csv.reader(io.StringIO(text), delimiter=found)
    )
    rows, cut = _take_rows(reader)
    return Extraction(kind="csv", sheets=[_sheet("csv", rows, truncated=cut)], truncated=cut)


class _Tables(HTMLParser):
    """Rows of every ``<table>`` in an HTML page (what DMS "Excel" exports saved as HTML contain)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self._depth = 0
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            self._depth += 1
            if self._depth == 1:
                self.tables.append([])
        elif self._depth == 1 and tag == "tr":
            self._row = []
        elif self._depth == 1 and tag in ("td", "th") and self._row is not None:
            self._cell = []
        elif tag == "br" and self._cell is not None:
            self._cell.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag == "table":
            self._end_row()
            self._depth = max(0, self._depth - 1)
        elif self._depth == 1 and tag in ("td", "th"):
            self._end_cell()
        elif self._depth == 1 and tag == "tr":
            self._end_row()

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)

    def _end_cell(self) -> None:
        if self._cell is not None and self._row is not None:
            self._row.append(_cell(" ".join("".join(self._cell).split())))
        self._cell = None

    def _end_row(self) -> None:
        self._end_cell()
        if self._row is not None and self.tables:
            self.tables[-1].append(self._row)
        self._row = None


def _html(data: bytes) -> Extraction:
    parser = _Tables()
    parser.feed(_text(data))
    parser.close()
    result = Extraction(kind="html")
    for i, table in enumerate(parser.tables, 1):
        rows, cut = _take_rows(table)
        result.truncated = result.truncated or cut
        result.sheets.append(_sheet(f"table {i}", rows, truncated=cut))
    return result
