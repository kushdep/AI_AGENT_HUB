"""Document type detection from content (magic bytes), never from the file name alone."""

from __future__ import annotations

import io
import zipfile
from typing import Literal

Kind = Literal["pdf", "docx", "xlsx", "xls", "csv", "txt", "image", "unsupported"]

CONTENT_TYPES: dict[str, str] = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "xls": "application/vnd.ms-excel",
    "csv": "text/csv",
    "txt": "text/plain",
}
IMAGE_TYPES = {
    b"\x89PNG\r\n\x1a\n": "image/png",
    b"\xff\xd8\xff": "image/jpeg",
    b"II*\x00": "image/tiff",
    b"MM\x00*": "image/tiff",
}
OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def detect(data: bytes, name: str = "") -> tuple[Kind, str]:
    """``(kind, content_type)``. ``name`` only separates CSV from plain text."""
    head = data[:16]
    if head.startswith(b"%PDF"):
        return "pdf", CONTENT_TYPES["pdf"]
    for magic, content_type in IMAGE_TYPES.items():
        if head.startswith(magic):
            return "image", content_type
    if head.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image", "image/webp"
    if head.startswith(b"PK\x03\x04"):
        try:
            names = set(zipfile.ZipFile(io.BytesIO(data)).namelist())
        except zipfile.BadZipFile:
            return "unsupported", "application/octet-stream"
        if "word/document.xml" in names:
            return "docx", CONTENT_TYPES["docx"]
        if "xl/workbook.xml" in names:
            return "xlsx", CONTENT_TYPES["xlsx"]
        return "unsupported", "application/zip"
    if head.startswith(OLE_MAGIC):
        # Legacy Office container: .xls is supported (xlrd); .doc/.ppt are not. The workbook stream's
        # directory entry is named "Workbook" (or "Book" in Excel 5) in UTF-16.
        if "Workbook".encode("utf-16-le") in data or "Book\x00".encode("utf-16-le") in data:
            return "xls", CONTENT_TYPES["xls"]
        return "unsupported", "application/x-ole-storage"
    try:
        data[:65536].decode("utf-8")
    except UnicodeDecodeError:
        return "unsupported", "application/octet-stream"
    if b"\x00" in data[:4096]:
        return "unsupported", "application/octet-stream"
    if name.lower().endswith(".csv"):
        return "csv", CONTENT_TYPES["csv"]
    return "txt", CONTENT_TYPES["txt"]
