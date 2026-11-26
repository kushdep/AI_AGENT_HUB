"""Document type detection from content (magic bytes), never from the file name alone.

Text files are read as UTF-8, UTF-16 (with a byte-order mark) or, failing that, Windows-1252, the encodings
dealer systems export in. A text file is a CSV when its lines split into the same number of fields on one
delimiter (comma, tab, semicolon or pipe), whatever its name: DMS "Excel" exports are often tab-separated text
or an HTML table saved as ``.xls``; the latter is kind ``html``. A password-protected Office file is kind
``encrypted`` so the caller can say so instead of "unsupported".
"""

from __future__ import annotations

import codecs
import io
import re
import zipfile
from typing import Literal

Kind = Literal["pdf", "docx", "xlsx", "xls", "csv", "html", "txt", "image", "encrypted", "unsupported"]

CONTENT_TYPES: dict[str, str] = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "xls": "application/vnd.ms-excel",
    "csv": "text/csv",
    "html": "text/html",
    "txt": "text/plain",
}
# Kinds that hold no usable content for a workflow.
UNUSABLE: frozenset[str] = frozenset({"encrypted", "unsupported"})
# File extensions and the kinds their content may have. A file whose content is another kind is still read
# by its content; the mismatch is only reported.
EXTENSION_KINDS: dict[str, frozenset[str]] = {
    "pdf": frozenset({"pdf"}),
    "docx": frozenset({"docx"}),
    "xlsx": frozenset({"xlsx"}),
    "xlsm": frozenset({"xlsx"}),
    "xls": frozenset({"xls"}),
    "csv": frozenset({"csv"}),
    "tsv": frozenset({"csv"}),
    "txt": frozenset({"txt", "csv"}),
    "htm": frozenset({"html"}),
    "html": frozenset({"html"}),
    "png": frozenset({"image"}),
    "jpg": frozenset({"image"}),
    "jpeg": frozenset({"image"}),
    "tif": frozenset({"image"}),
    "tiff": frozenset({"image"}),
    "webp": frozenset({"image"}),
}
DELIMITERS = (",", "\t", ";", "|")
SNIFF_LINES = 20
SNIFF_CHARS = 65536
TABLE_TAG = re.compile(rb"<table[\s>]", re.IGNORECASE)
HTML_START = re.compile(rb"^\s*<(?:!doctype\s+html|html|head|body|table|meta|\?xml)", re.IGNORECASE)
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
        # directory entry is named "Workbook" (or "Book" in Excel 5) in UTF-16. A password-protected
        # .xlsx/.docx is also an OLE container, holding an "EncryptedPackage" stream.
        if "EncryptedPackage".encode("utf-16-le") in data:
            return "encrypted", "application/x-encrypted-office"
        if "Workbook".encode("utf-16-le") in data or "Book\x00".encode("utf-16-le") in data:
            return "xls", CONTENT_TYPES["xls"]
        return "unsupported", "application/x-ole-storage"
    text = decode_text(data[:SNIFF_CHARS])
    if text is None:
        return "unsupported", "application/octet-stream"
    sample = text.encode("utf-8", errors="replace")
    if HTML_START.match(sample) and TABLE_TAG.search(sample):
        return "html", CONTENT_TYPES["html"]
    if extension(name) in ("csv", "tsv") or delimiter(text) is not None:
        return "csv", CONTENT_TYPES["csv"]
    return "txt", CONTENT_TYPES["txt"]


def extension(name: str) -> str:
    """Lower-case extension without the dot, or ``""``."""
    base = name.rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[-1].lower() if "." in base else ""


def extension_mismatch(name: str, kind: str) -> bool:
    """True when the name's extension is a known one and the content is a kind it cannot hold."""
    allowed = EXTENSION_KINDS.get(extension(name))
    return allowed is not None and kind not in allowed


def decode_text(data: bytes) -> str | None:
    """Text from UTF-8 / UTF-16 (byte-order mark) / Windows-1252 bytes, or None when it is not text."""
    for bom, encoding in (
        (codecs.BOM_UTF8, "utf-8-sig"),
        (codecs.BOM_UTF16_LE, "utf-16"),
        (codecs.BOM_UTF16_BE, "utf-16"),
    ):
        if data.startswith(bom):
            body = data
            if encoding == "utf-16" and len(body) % 2:
                body = body[:-1]  # a sample cut mid-character
            try:
                return body.decode(encoding)
            except UnicodeDecodeError:
                return None
    if b"\x00" in data[:4096]:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        if exc.start >= len(data) - 3:  # a sample cut mid-character
            return data[: exc.start].decode("utf-8")
    text = data.decode("cp1252", errors="replace")
    controls = sum(1 for c in text if ord(c) < 32 and c not in "\t\r\n\f")
    return text if controls <= len(text) // 100 and "\ufffd" not in text else None


def delimiter(text: str) -> str | None:
    """The delimiter that splits the first lines into the same number of fields, or None.

    Needs at least two lines, and at least two fields per line for a comma (one comma in each line of prose
    is common) or one for the other delimiters.
    """
    lines = [line for line in text.splitlines()[:SNIFF_LINES] if line.strip()]
    if len(text) >= SNIFF_CHARS and len(lines) > 1:
        lines = lines[:-1]  # the last line of a sample may be cut
    if len(lines) < 2:
        return None
    for candidate in DELIMITERS:
        counts = {line.count(candidate) for line in lines}
        minimum = 2 if candidate == "," else 1
        if len(counts) == 1 and counts.pop() >= minimum:
            return candidate
    return None
