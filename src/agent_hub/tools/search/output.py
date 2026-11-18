"""Normalize provider payloads and fit inline limits (LLD 19 section 3.6)."""

from __future__ import annotations

import json
import re
from datetime import date
from typing import Any
from urllib.parse import urlparse

from agent_hub.common.text import truncate_utf16, utf8_len, utf16_len
from agent_hub.tools.search.contracts import external_content_stamp

MAX_SEARCH_COUNT = 10
WEB_SEARCH_OUTPUT_MAX_UTF16 = 20_000
INLINE_UTF8_BUDGET = 48 * 1024
CITATION_MAX = 20
CITATION_SCAN = 1_000
ENVELOPE_OPEN = re.compile(
    r'^[ \t]*<<<EXTERNAL_UNTRUSTED_CONTENT id="[0-9a-f]+">>>[ \t]*\r?\n(?:Source: [^\n]*\r?\n---\r?\n)?',
    re.MULTILINE,
)
ENVELOPE_END = re.compile(
    r'^[ \t]*<<<EXTERNAL_UNTRUSTED_CONTENT id="[0-9a-f]+">>>[ \t]*\r?\n?',
    re.MULTILINE,
)
# fix: END marker
ENVELOPE_END = re.compile(
    r'^[ \t]*<<<END_EXTERNAL_UNTRUSTED_CONTENT id="[0-9a-f]+">>>[ \t]*\r?\n?',
    re.MULTILINE,
)
PUBLISHED_RE = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ][\d:.+Z-]{0,20})?$")
MISSING_CRED_RE = re.compile(r"^missing_[a-z0-9_]*api_key$", re.I)


def unwrap_web_search_text(value: str) -> str:
    return ENVELOPE_OPEN.sub("", ENVELOPE_END.sub("", value)).strip()


class _Budget:
    def __init__(self, remaining: int, truncated: bool = False) -> None:
        self.remaining = remaining
        self.truncated = truncated


def _to_http_url(value: str) -> str | None:
    if utf16_len(value) > 2_048:
        return None
    try:
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https"):
            return None
        # canonicalize via idna where possible
        host = parsed.hostname
        if not host:
            return None
        canonical = parsed.geturl()
        if utf16_len(canonical) > 2_048:
            return None
        return canonical
    except Exception:
        return None


def _budget_prose(value: str, budget: _Budget | None, *, limit: int | None = None) -> str:
    inner = unwrap_web_search_text(value)
    if not inner:
        return ""
    cap = limit if limit is not None else (budget.remaining if budget else len(inner))
    if budget is not None:
        cap = min(cap, budget.remaining)
    trimmed = truncate_utf16(inner, cap)
    if budget is not None:
        used = utf16_len(trimmed)
        budget.truncated |= used < utf16_len(inner)
        budget.remaining -= used
    return trimmed


def _consume_url(url: str, budget: _Budget) -> bool:
    size = utf16_len(url)
    if size > budget.remaining:
        budget.truncated = True
        return False
    budget.remaining -= size
    return True


def _valid_published(value: str) -> str | None:
    if not PUBLISHED_RE.match(value):
        return None
    calendar = value[:10]
    try:
        date.fromisoformat(calendar)
    except ValueError:
        return None
    return value


def _is_missing_credential(code: Any) -> bool:
    return isinstance(code, str) and bool(MISSING_CRED_RE.match(code))


def _not_configured_message(provider: str) -> str:
    return (
        f"Web search provider {provider} is not configured for this tenant. "
        "An administrator must enable web.search and store credentials."
    )


def _row_conforms(entry: Any) -> bool:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("title"), str)
        and isinstance(entry.get("url"), str)
        and _to_http_url(entry["url"]) is not None
    )


def _snapshot(result: dict[str, Any]) -> dict[str, Any] | None:
    try:
        return json.loads(json.dumps(result, default=str))
    except (TypeError, ValueError):
        return None


def normalize_web_search_output(result: dict[str, Any], *, provider: str, query: str) -> dict[str, Any]:
    snap = _snapshot(result)
    if snap is None:
        return {
            "kind": "error",
            "provider": provider,
            "error": "provider_error",
            "message": "web_search provider returned a value that could not be normalized.",
        }

    took_ms = snap.get("tookMs")
    if took_ms is not None and not isinstance(took_ms, (int, float)):
        took_ms = None
    cached = True if snap.get("cached") is True else None
    budget = _Budget(WEB_SEARCH_OUTPUT_MAX_UTF16, truncated=snap.get("truncated") is True)

    if "error" in snap:
        raw_error = snap.get("error")
        code = raw_error if isinstance(raw_error, str) else json.dumps(raw_error, default=str)[:2000]
        code = truncate_utf16(str(code), 2_000)
        raw_message = snap.get("message") if isinstance(snap.get("message"), str) else code
        detail_budget = _Budget(4_000)
        detail = _budget_prose(
            raw_message if raw_message == code else f"{code}: {raw_message}",
            detail_budget,
        )
        docs = snap.get("docs") if isinstance(snap.get("docs"), str) else None
        if docs:
            docs = _to_http_url(docs)
        message = (
            f"{_not_configured_message(provider)}\nProvider setup details:\n{detail}"
            if _is_missing_credential(raw_error)
            else detail
        )
        out: dict[str, Any] = {
            "kind": "error",
            "provider": provider,
            "error": "provider_error",
            "message": message,
        }
        if docs:
            out["docs"] = docs
        return out

    rows = snap.get("results") if isinstance(snap.get("results"), list) else None
    if rows is not None and all(_row_conforms(row) for row in rows):
        if len(rows) > MAX_SEARCH_COUNT:
            budget.truncated = True
        bounded: list[tuple[dict[str, Any], str]] = []
        for row in rows[:MAX_SEARCH_COUNT]:
            url = _to_http_url(row["url"])
            assert url is not None
            if _consume_url(url, budget):
                bounded.append((row, url))
        prepared: list[dict[str, Any]] = []
        for row, url in bounded:
            snippet = None
            if isinstance(row.get("snippet"), str):
                snippet = row["snippet"]
            elif isinstance(row.get("description"), str):
                snippet = row["description"]
            elif isinstance(row.get("snippets"), list):
                for item in row["snippets"]:
                    if isinstance(item, str) and item:
                        snippet = item
                        break
            published = row.get("published")
            pub = _valid_published(published) if isinstance(published, str) else None
            title = row["title"]
            site = row.get("siteName") if isinstance(row.get("siteName"), str) else None
            prose = utf16_len(title)
            prose += utf16_len(snippet) if snippet else 0
            prose += utf16_len(site) if site else 0
            prepared.append(
                {
                    "url": url,
                    "title": title,
                    "snippet": snippet,
                    "published": pub,
                    "siteName": site,
                    "proseChars": prose,
                    "index": len(prepared),
                }
            )
        order = sorted(range(len(prepared)), key=lambda i: prepared[i]["proseChars"])
        results: list[dict[str, Any] | None] = [None] * len(prepared)
        for position, idx in enumerate(order):
            entry = prepared[idx]
            share = budget.remaining // max(1, len(order) - position)
            row_budget = _Budget(share)
            title = _budget_prose(entry["title"], row_budget)
            site_name = _budget_prose(entry["siteName"], row_budget) if entry["siteName"] else None
            normalized: dict[str, Any] = {"title": title, "url": entry["url"]}
            if entry["snippet"] is not None:
                normalized["snippet"] = _budget_prose(entry["snippet"], row_budget)
            if entry["published"]:
                normalized["published"] = entry["published"]
            if site_name:
                normalized["siteName"] = site_name
            budget.remaining -= share - row_budget.remaining
            budget.truncated |= row_budget.truncated
            results[entry["index"]] = normalized
        final_rows = [r for r in results if r is not None]
        count = len(final_rows) if len(final_rows) != len(rows) else snap.get("count", len(final_rows))
        if not isinstance(count, int):
            count = len(final_rows)
        payload = {
            "kind": "results",
            "provider": provider,
            "query": query,
            "count": count,
            "results": final_rows,
            "externalContent": external_content_stamp(provider),
        }
        if took_ms is not None:
            payload["tookMs"] = int(took_ms)
        if cached:
            payload["cached"] = True
        if budget.truncated:
            payload["truncated"] = True
        return _inline_fit(payload, provider=provider, query=query)

    if isinstance(snap.get("content"), str):
        citations_out: list[dict[str, Any]] = []
        raw_citations = snap.get("citations")
        if isinstance(raw_citations, list):
            scanned = 0
            for entry in raw_citations:
                scanned += 1
                if scanned > CITATION_SCAN or len(citations_out) >= CITATION_MAX:
                    budget.truncated = True
                    break
                source = {"url": entry} if isinstance(entry, str) else entry
                if not isinstance(source, dict) or not isinstance(source.get("url"), str):
                    continue
                url = _to_http_url(source["url"])
                if not url or not _consume_url(url, budget):
                    continue
                citation: dict[str, Any] = {"url": url}
                if isinstance(source.get("title"), str):
                    citation["title"] = source["title"]
                citations_out.append(citation)
        content = _budget_prose(snap["content"], budget)
        for citation in citations_out:
            if isinstance(citation.get("title"), str):
                citation["title"] = _budget_prose(citation["title"], budget)
        payload = {
            "kind": "answer",
            "provider": provider,
            "query": query,
            "content": content,
            "externalContent": external_content_stamp(provider),
        }
        if citations_out:
            payload["citations"] = citations_out
        if took_ms is not None:
            payload["tookMs"] = int(took_ms)
        if cached:
            payload["cached"] = True
        if budget.truncated:
            payload["truncated"] = True
        return _inline_fit(payload, provider=provider, query=query)

    return {"kind": "raw", "provider": provider, "data": snap}


def _inline_fit(payload: dict[str, Any], *, provider: str, query: str) -> dict[str, Any]:
    encoded = json.dumps(payload, ensure_ascii=False).encode()
    if len(encoded) <= INLINE_UTF8_BUDGET:
        return payload
    prose_budget = WEB_SEARCH_OUTPUT_MAX_UTF16
    while prose_budget > 500:
        prose_budget = int(prose_budget * 0.75)
        shrunk = _shrink_payload(payload, prose_budget)
        if utf8_len(json.dumps(shrunk, ensure_ascii=False)) <= INLINE_UTF8_BUDGET:
            shrunk["truncated"] = True
            return shrunk
    if payload.get("kind") == "raw":
        return {
            "kind": "error",
            "provider": provider,
            "error": "provider_error",
            "message": "Search result exceeded the inline size limit.",
        }
    retry = normalize_web_search_output(
        {**payload, "truncated": True},
        provider=provider,
        query=query,
    )
    if utf8_len(json.dumps(retry, ensure_ascii=False)) > INLINE_UTF8_BUDGET:
        return {
            "kind": "error",
            "provider": provider,
            "error": "provider_error",
            "message": "Search result exceeded the inline size limit.",
        }
    retry["truncated"] = True
    return retry


def _shrink_payload(payload: dict[str, Any], prose_budget: int) -> dict[str, Any]:
    if payload.get("kind") != "results":
        return payload
    rows = payload.get("results", [])
    for row in rows:
        if isinstance(row.get("snippet"), str):
            row["snippet"] = truncate_utf16(row["snippet"], max(80, prose_budget // max(1, len(rows))))
    return payload


def render_search_for_model(output: dict[str, Any], *, max_tokens: int) -> dict[str, Any]:
    """Whole-row projection for ReAct tool limits (LLD 19 section 3.7)."""
    if output.get("kind") != "results":
        return output
    approx_chars = max_tokens * 4
    used = 0
    kept: list[dict[str, Any]] = []
    rows = output.get("results", [])
    for row in rows:
        piece = json.dumps(row, ensure_ascii=False)
        if used + len(piece) > approx_chars and kept:
            break
        kept.append(row)
        used += len(piece)
    omitted = len(rows) - len(kept)
    out = {**output, "results": kept, "count": len(kept)}
    if omitted:
        out["omitted"] = omitted
    return out
