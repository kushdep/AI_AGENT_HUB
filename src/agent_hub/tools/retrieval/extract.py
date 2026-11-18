"""Readable extraction via trafilatura and markdownify (LLD 20 section 2)."""

from __future__ import annotations

import json
import re

import trafilatura
from markdownify import markdownify as html_to_markdown

from agent_hub.tools.retrieval.contracts import EXTRACT_MODE

_JSON_TYPES = frozenset({"application/json", "application/ld+json"})
_TEXT_TYPES = frozenset({"text/plain", "text/markdown"})
_HTML_RE = re.compile(r"<\s*html", re.I)


def normalize_content_type(value: str | None) -> str:
    if not value:
        return ""
    return value.split(";", 1)[0].strip().lower()


def is_html(content_type: str, body: str) -> bool:
    if "html" in content_type:
        return True
    head = body[:4096]
    return bool(_HTML_RE.search(head))


def is_supported_textual(content_type: str, body: str) -> bool:
    if not content_type or content_type.startswith("text/"):
        return True
    if content_type in _JSON_TYPES or content_type in _TEXT_TYPES:
        return True
    return is_html(content_type, body)


def is_unsupported_binary(content_type: str) -> bool:
    if not content_type:
        return False
    if content_type.startswith("image/"):
        return True
    return content_type in {"application/pdf", "application/octet-stream", "application/zip"}


def extract_main_content(
    html: str,
    *,
    extract_mode: EXTRACT_MODE,
    readability: bool,
) -> tuple[str, str | None, str]:
    """Return prose, title, extractor label."""
    if not readability:
        text = _basic_html(html, extract_mode)
        return text, _title_from_html(html), "raw"

    extracted = trafilatura.extract(
        html,
        output_format="markdown",
        include_links=True,
        include_tables=True,
        include_formatting=True,
    )
    title = _title_from_html(html)
    if not extracted:
        return "", title, "readability"
    text = markdown_to_text(extracted) if extract_mode == "text" else extracted
    return text, title, "readability"


def extract_by_content_type(
    body: str,
    content_type: str,
    *,
    extract_mode: EXTRACT_MODE,
    readability: bool,
) -> tuple[str, str | None, str]:
    ctype = normalize_content_type(content_type)
    if is_unsupported_binary(ctype) and not is_html(ctype, body):
        raise UnsupportedContentType(ctype)
    if ctype in _JSON_TYPES or (ctype.startswith("application/") and body.lstrip().startswith(("{", "["))):
        try:
            parsed = json.loads(body)
            formatted = json.dumps(parsed, indent=2, ensure_ascii=False)
            text = markdown_to_text(formatted) if extract_mode == "text" else formatted
            return text, None, "json"
        except json.JSONDecodeError:
            pass
    if ctype in _TEXT_TYPES and not is_html(ctype, body):
        text = body if extract_mode == "markdown" else markdown_to_text(body)
        return text, None, "raw"
    if is_html(ctype, body) or is_html("", body):
        return extract_main_content(body, extract_mode=extract_mode, readability=readability)
    if not ctype or ctype.startswith("text/"):
        text = body if extract_mode == "markdown" else markdown_to_text(body)
        return text, None, "raw"
    raise UnsupportedContentType(ctype)


def markdown_to_text(markdown: str) -> str:
    plain = re.sub(r"```.*?```", lambda m: m.group(0), markdown, flags=re.S)
    plain = re.sub(r"`([^`]+)`", r"\1", plain)
    plain = re.sub(r"!\[[^\]]*]\([^)]+\)", "", plain)
    plain = re.sub(r"\[([^\]]+)]\([^)]+\)", r"\1", plain)
    plain = re.sub(r"^#+\s*", "", plain, flags=re.M)
    plain = re.sub(r"[*_~]", "", plain)
    return plain.strip()


def _basic_html(html: str, extract_mode: EXTRACT_MODE) -> str:
    markdown = html_to_markdown(html, heading_style="ATX")
    return markdown if extract_mode == "markdown" else markdown_to_text(markdown)


def _title_from_html(html: str) -> str | None:
    try:
        from trafilatura.metadata import extract_metadata

        meta = extract_metadata(html)
        if meta and meta.title:
            return meta.title
    except (ImportError, AttributeError, ValueError):
        return _title_tag(html)
    return _title_tag(html)


def _title_tag(html: str) -> str | None:
    match = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
    if not match:
        return None
    return re.sub(r"\s+", " ", match.group(1)).strip() or None


class UnsupportedContentType(Exception):
    def __init__(self, content_type: str) -> None:
        super().__init__(content_type)
        self.content_type = content_type
