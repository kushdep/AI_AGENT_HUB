"""Charset resolution for fetched bytes (LLD 20 section 3.2 step 3)."""

from __future__ import annotations

import re
from email.message import Message

_META_CHARSET = re.compile(
    rb"""<meta[^>]+charset\s*=\s*['"]?([a-zA-Z0-9_\-]+)""",
    re.I,
)
_META_HTTP_EQUIV = re.compile(
    rb"""<meta[^>]+http-equiv\s*=\s*['"]?content-type['"]?[^>]+content\s*=\s*['"]?[^'"]*charset\s*=\s*([a-zA-Z0-9_\-]+)""",
    re.I,
)

_BOM_UTF8 = b"\xef\xbb\xbf"
_BOM_UTF16_LE = b"\xff\xfe"
_BOM_UTF16_BE = b"\xfe\xff"


def decode_body(content: bytes, content_type: str | None) -> str:
    """Decode bytes using BOM, header charset, meta tags, then UTF-8 replacement."""
    if content.startswith(_BOM_UTF8):
        return content[3:].decode("utf-8", errors="replace")
    if content.startswith(_BOM_UTF16_LE):
        return content[2:].decode("utf-16-le", errors="replace")
    if content.startswith(_BOM_UTF16_BE):
        return content[2:].decode("utf-16-be", errors="replace")

    header_charset = _charset_from_header(content_type)
    if header_charset:
        decoded = _try_decode(content, header_charset)
        if decoded is not None:
            return decoded

    sample = content[:65536]
    for pattern in (_META_CHARSET, _META_HTTP_EQUIV):
        match = pattern.search(sample)
        if match:
            meta_charset = match.group(1).decode("ascii", errors="ignore").strip()
            decoded = _try_decode(content, meta_charset)
            if decoded is not None:
                return decoded

    return content.decode("utf-8", errors="replace")


def _charset_from_header(content_type: str | None) -> str | None:
    if not content_type:
        return None
    message = Message()
    message["content-type"] = content_type
    charset = message.get_content_charset()
    if not charset:
        return None
    return charset.strip().lower()


def _try_decode(content: bytes, charset: str) -> str | None:
    name = charset.strip().lower().replace("_", "-")
    aliases = {
        "utf8": "utf-8",
        "iso-8859-1": "latin-1",
        "windows-1252": "cp1252",
        "shift-jis": "shift_jis",
        "sjis": "shift_jis",
    }
    codec = aliases.get(name, name)
    try:
        return content.decode(codec)
    except (LookupError, UnicodeDecodeError):
        return None
