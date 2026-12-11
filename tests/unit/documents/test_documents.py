"""Document type detection, extraction per format, OCR guards and the doc.extract / doc.ocr tools."""

from __future__ import annotations

import io
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import docx
import openpyxl
import pytest
from PIL import Image

from agent_hub.documents import extract as extract_module
from agent_hub.documents import ocr as ocr_engine
from agent_hub.documents.extract import DocumentError, extract
from agent_hub.documents.filetypes import detect, extension, extension_mismatch
from agent_hub.tools.context import ToolExecContext
from agent_hub.tools.errors import ToolFailure
from agent_hub.tools.native.builtin.documents import ExtractArgs, OcrArgs, extract_document, ocr_document


def text_pdf(*pages: list[str]) -> bytes:
    """A minimal PDF; an empty list makes a page with no text layer (looks scanned)."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>"]
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(len(pages)))
    objs.append(f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>")
    font = 3 + 2 * len(pages)
    for i, lines in enumerate(pages):
        content = "BT /F1 12 Tf 72 720 Td " + " ".join(f"({x}) Tj 0 -16 Td" for x in lines) + " ET"
        objs.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {4 + 2 * i} 0 R "
            f"/Resources << /Font << /F1 {font} 0 R >> >> >>"
        )
        objs.append(f"<< /Length {len(content)} >>\nstream\n{content}\nendstream")
    objs.append("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets = []
    for n, obj in enumerate(objs, 1):
        offsets.append(out.tell())
        out.write(f"{n} 0 obj\n{obj}\nendobj\n".encode())
    xref = out.tell()
    out.write(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode())
    out.write(f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode())
    return out.getvalue()


def docx_bytes() -> bytes:
    document = docx.Document()
    document.add_paragraph("Invoice No: INV-42")
    table = document.add_table(rows=2, cols=2)
    for (r, c), value in {(0, 0): "Item", (0, 1): "Qty", (1, 0): "Pen", (1, 1): "3"}.items():
        table.cell(r, c).text = value
    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


def xlsx_bytes() -> bytes:
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = "Invoice"
    sheet.append(["Total", 1200.0])
    sheet.append([None, None])
    sheet.append(["GSTIN", "29ABCDE1234F1Z5"])
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def png_bytes() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (40, 20), "white").save(buffer, format="PNG")
    return buffer.getvalue()


# --- detection -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "name", "kind"),
    [
        (text_pdf(["x"]), "a.bin", "pdf"),
        (docx_bytes(), "a.pdf", "docx"),  # content wins over the name
        (xlsx_bytes(), "a", "xlsx"),
        (png_bytes(), "a", "image"),
        (b"\xff\xd8\xff\xe0rest", "a", "image"),
        (b"a,b\n1,2\n", "rows.csv", "csv"),
        (b"hello", "notes", "txt"),
        (b"\x00\x01\x02\xff\xfe", "x", "unsupported"),
        (b"PK\x03\x04garbage", "x.zip", "unsupported"),
        # DMS "Excel" exports that are not Excel files.
        (b"RO No\tDate\nRO-1\t01/02/2024\n", "export.xls", "csv"),  # tab-separated text
        (b"<html><body><table><tr><td>RO No</td></tr></table></body></html>", "export.xls", "html"),
        ("RO No\tDate\nRO-1\t01/02/2024\n".encode("utf-16"), "export.xls", "csv"),  # UTF-16 with BOM
        (b"a;b;c\n1;2;3\n", "rows.txt", "csv"),  # a CSV by content, whatever its name
        (b"Oil changed, filter replaced\nBrakes checked\n", "notes.txt", "txt"),  # prose with a comma
        ("Caf\xe9 Motors\nService done\n".encode("cp1252"), "notes", "txt"),
        (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + "EncryptedPackage".encode("utf-16-le"), "x.xlsx", "encrypted"),
    ],
)
def test_detect(data: bytes, name: str, kind: str) -> None:
    assert detect(data, name)[0] == kind


def test_extension_mismatch() -> None:
    assert extension("Report.XLS") == "xls" and extension("README") == ""
    assert extension_mismatch("export.xls", "html") and extension_mismatch("scan.pdf", "image")
    assert not extension_mismatch("rows.txt", "csv") and not extension_mismatch("upload", "pdf")


# --- extraction ------------------------------------------------------------------------------


def test_html_and_tsv_tables() -> None:
    html = b"""<html><body><p>Export</p><table>
      <tr><th>RO No</th><th>Labour</th></tr>
      <tr><td>RO-1</td><td>Oil change<br>Filter</td></tr>
    </table><table><tr><td>second</td></tr></table></body></html>"""
    sheets = extract(html, "html").sheets
    assert [s["name"] for s in sheets] == ["table 1", "table 2"]
    assert sheets[0]["rows"] == [["RO No", "Labour"], ["RO-1", "Oil change Filter"]]
    tsv = extract(b"RO No\tKms\nRO-1\t1,200\n", "csv").sheets
    assert tsv[0]["rows"] == [["RO No", "Kms"], ["RO-1", "1,200"]]  # the comma is not a delimiter here


def test_encrypted_files_say_so() -> None:
    with pytest.raises(DocumentError) as info:
        extract(b"", "encrypted")
    assert info.value.code == "DOCUMENT_ENCRYPTED"


def test_pdf_text_and_scanned_pages() -> None:
    result = extract(text_pdf(["Invoice No INV-42", "Total 1200"], []), "pdf")
    assert result.pages[0]["text"] == "Invoice No INV-42\nTotal 1200"
    assert result.ocr_pages == [2]
    assert "--- page 1 ---" in result.text()


def test_pdf_reads_from_many_threads_at_once_do_not_crash() -> None:
    # Two threads in pdfium at once crash the process (parallel doc.parse); PDFIUM_LOCK serialises them.
    from concurrent.futures import ThreadPoolExecutor

    from agent_hub.tools.native.builtin.documents import _text_layer

    data = text_pdf(*[[f"Visit {i}", "RO 123"] for i in range(20)])
    with ThreadPoolExecutor(8) as pool:
        jobs = [pool.submit(extract, data, "pdf") for _ in range(8)]
        jobs += [pool.submit(_text_layer, data, "pdf") for _ in range(8)]
        jobs += [pool.submit(ocr_engine.page_images, data, "pdf", [1, 2]) for _ in range(8)]
        results = [job.result() for job in jobs]
    assert len(results[0].pages) == 20 and results[8][1] > 0 and len(results[16]) == 2


def test_docx_paragraphs_and_tables() -> None:
    result = extract(docx_bytes(), "docx")
    text = result.text()
    assert "Invoice No: INV-42" in text
    assert result.tables[0]["rows"] == [["Item", "Qty"], ["Pen", "3"]]
    assert "Pen | 3" in text


def test_xlsx_sheets_drop_empty_rows() -> None:
    result = extract(xlsx_bytes(), "xlsx")
    assert result.sheets == [
        {
            "name": "Invoice",
            "rows": [["Total", "1200"], ["GSTIN", "29ABCDE1234F1Z5"]],
            "rows_read": 2,
            "truncated": False,
            "hidden": False,
        }
    ]


def test_sheet_row_limit_counts_only_rows_with_data(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(extract_module, "MAX_ROWS", 3)
    workbook = openpyxl.Workbook()
    full = workbook.active
    full.title = "Visits"
    for n in range(3):
        full.append([f"RO-{n}", n])
    for _ in range(20):  # blank, formatted rows at the end of an export
        full.append([None, None])
    cut = workbook.create_sheet("Long")
    for n in range(5):
        cut.append([f"RO-{n}"])
    workbook.create_sheet("Lookup").sheet_state = "hidden"
    buffer = io.BytesIO()
    workbook.save(buffer)

    result = extract(buffer.getvalue(), "xlsx")
    by_name = {s["name"]: s for s in result.sheets}
    assert (by_name["Visits"]["rows_read"], by_name["Visits"]["truncated"]) == (3, False)
    assert (by_name["Long"]["rows_read"], by_name["Long"]["truncated"]) == (3, True)
    assert by_name["Lookup"]["hidden"] and not by_name["Visits"]["hidden"]
    assert result.truncated

    exact = extract(b"a,b\n1,2\n3,4\n", "csv")  # exactly the limit: not cut
    assert (exact.sheets[0]["rows_read"], exact.truncated) == (3, False)
    over = extract(b"a,b\n1,2\n3,4\n5,6\n", "csv")
    assert (over.sheets[0]["rows_read"], over.truncated) == (3, True)


def test_xls_dates_read_as_dates() -> None:
    xlrd = pytest.importorskip("xlrd")
    from agent_hub.documents.extract import _xls_row

    book = SimpleNamespace(datemode=0)
    cells = [
        SimpleNamespace(ctype=xlrd.XL_CELL_DATE, value=41758.0),  # 29/04/2014 in Excel's day numbers
        SimpleNamespace(ctype=xlrd.XL_CELL_NUMBER, value=19856.0),
        SimpleNamespace(ctype=xlrd.XL_CELL_TEXT, value="CHE198384"),
    ]
    assert [extract_module._cell(v) for v in _xls_row(book, cells)] == [
        "2014-04-29 00:00:00",
        "19856",
        "CHE198384",
    ]


def test_csv_and_txt() -> None:
    assert extract(b"name;amount\nPen;3\n", "csv").sheets[0]["rows"] == [["name", "amount"], ["Pen", "3"]]
    assert extract("héllo".encode(), "txt").pages[0]["text"] == "héllo"


def test_image_needs_ocr_and_bad_files_fail() -> None:
    assert extract(png_bytes(), "image").ocr_pages == [1]
    with pytest.raises(DocumentError) as unsupported:
        extract(b"x", "unsupported")
    assert unsupported.value.code == "UNSUPPORTED_TYPE"
    with pytest.raises(DocumentError) as broken:
        extract(b"%PDF-1.4 broken", "pdf")
    assert broken.value.code == "DOCUMENT_INVALID"


def test_ocr_reports_missing_tesseract(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ocr_engine, "available", lambda: False)
    with pytest.raises(DocumentError) as missing:
        ocr_engine.ocr(png_bytes(), "image", [1], lang="eng", min_confidence=60)
    assert missing.value.code == "OCR_UNAVAILABLE"


def test_page_images_render_requested_pdf_pages() -> None:
    images = ocr_engine.page_images(text_pdf(["a"], [], ["c"]), "pdf", [2, 9])
    assert [n for n, _ in images] == [2]
    assert images[0][1].size[0] > 2000  # 300 DPI render of a 612pt-wide page


@pytest.mark.skipif(not ocr_engine.available(), reason="tesseract is not installed")
def test_tesseract_reads_a_rendered_page() -> None:
    [page] = ocr_engine.ocr(text_pdf(["INVOICE NUMBER 4242"]), "pdf", [1], lang="eng", min_confidence=0)
    assert "4242" in page.text and page.confidence > 0


# --- tools -----------------------------------------------------------------------------------


@dataclass
class Stored:
    id: str
    name: str
    content_type: str


class FakeFiles:
    def __init__(self) -> None:
        self.data: dict[tuple[str, str], tuple[Stored, bytes]] = {}

    def add(self, tenant: str, name: str, data: bytes) -> str:
        file_id = f"fil_{len(self.data)}"
        self.data[(tenant, file_id)] = (Stored(file_id, name, "application/octet-stream"), data)
        return file_id

    async def get(self, tenant_id: str, file_id: str) -> Any:
        found = self.data.get((tenant_id, file_id))
        return found[0] if found else None

    async def read(self, tenant_id: str, file_id: str, *, max_bytes: int | None = None) -> bytes | None:
        found = self.data.get((tenant_id, file_id))
        return found[1] if found else None

    async def put(self, tenant_id: str, name: str, content_type: str, data: bytes, **_: Any) -> Any:
        file_id = self.add(tenant_id, name, data)
        return SimpleNamespace(id=file_id)


def context(files: FakeFiles | None) -> ToolExecContext:
    return ToolExecContext(tenant_id="t1", user_id="u1", tool_call_id="tcl_1", files=files)


async def test_extract_tool_stores_full_text_and_returns_a_summary() -> None:
    files = FakeFiles()
    file_id = files.add("t1", "invoice.pdf", text_pdf(["Invoice No INV-42", "Total 1200"], []))
    result = await extract_document(ExtractArgs(file_id=file_id), context(files))
    assert result.kind == "pdf" and result.pages == 2 and result.ocr_pages == [2]
    assert result.text_file_id is not None
    stored = await files.read("t1", result.text_file_id)
    assert stored is not None and b"Invoice No INV-42" in stored
    assert result.preview.startswith("--- page 1 ---")


async def test_extract_tool_errors() -> None:
    files = FakeFiles()
    with pytest.raises(ToolFailure) as missing:
        await extract_document(ExtractArgs(file_id="fil_nope"), context(files))
    assert missing.value.code == "FILE_NOT_FOUND"
    other = files.add("t2", "x.pdf", text_pdf(["x"]))
    with pytest.raises(ToolFailure):
        await extract_document(ExtractArgs(file_id=other), context(files))  # another tenant's file
    with pytest.raises(ToolFailure) as unconfigured:
        await extract_document(ExtractArgs(file_id="fil_0"), context(None))
    assert unconfigured.value.code == "DEPENDENCY_UNAVAILABLE"
    bad = files.add("t1", "x.bin", b"\x00\x01\x02")
    with pytest.raises(ToolFailure) as unsupported:
        await extract_document(ExtractArgs(file_id=bad), context(files))
    assert unsupported.value.code == "UNSUPPORTED_TYPE"


async def test_ocr_tool_with_no_pages_does_nothing() -> None:
    result = await ocr_document(OcrArgs(file_id="fil_any", pages=[]), context(None))
    assert result.pages == [] and result.text_file_id is None and result.low_confidence == []


async def test_ocr_tool_saves_low_confidence_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    files = FakeFiles()
    file_id = files.add("t1", "scan.png", png_bytes())

    def fake_ocr(data: bytes, kind: str, pages: list[int], *, lang: str, min_confidence: float) -> Any:
        return [ocr_engine.OcrPage(n=1, text="blurry", confidence=31.0, png=b"\x89PNG page")]

    monkeypatch.setattr(ocr_engine, "ocr", fake_ocr)
    result = await ocr_document(OcrArgs(file_id=file_id, pages=[1]), context(files))
    assert [p.n for p in result.low_confidence] == [1]
    image = await files.read("t1", result.low_confidence[0].image_file_id)
    assert image == b"\x89PNG page"
    assert result.text_file_id is not None and "blurry" in result.preview
