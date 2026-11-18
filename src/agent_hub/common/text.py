"""UTF-16 code-unit lengths and surrogate-safe truncation (LLD 19 section 3.6).

The web tools budget prose in UTF-16 code units, as the JavaScript reference does, so a limit of
20,000 means the same thing for an English page and for a page full of emoji.
"""

from __future__ import annotations


def utf16_len(text: str) -> int:
    """Number of UTF-16 code units: characters outside the BMP count twice."""
    return len(text) + sum(1 for ch in text if ord(ch) > 0xFFFF)


def truncate_utf16(text: str, limit: int) -> str:
    """Longest prefix of ``text`` whose UTF-16 length is at most ``limit``; never splits a pair."""
    if limit <= 0:
        return ""
    if len(text) <= limit // 2 or utf16_len(text) <= limit:
        return text
    used = 0
    for index, ch in enumerate(text):
        size = 2 if ord(ch) > 0xFFFF else 1
        if used + size > limit:
            return text[:index]
        used += size
    return text


def slice_utf16(text: str, offset: int, limit: int) -> str:
    """``limit`` code units starting at code-unit ``offset``; an offset inside a pair skips it."""
    if offset <= 0:
        return truncate_utf16(text, limit)
    used = 0
    for index, ch in enumerate(text):
        if used >= offset:
            return truncate_utf16(text[index:], limit)
        used += 2 if ord(ch) > 0xFFFF else 1
    return ""


def utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))
