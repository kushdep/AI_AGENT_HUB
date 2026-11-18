# LLD 20: Web Retrieval (`web.fetch`, Firecrawl and Tavily tools)

**Release:** R1. **Status:** Draft.
**HLD component:** Tool & Skill Registry (native platform tools), executed by the Tool Executor.
**Behavioral reference:** OpenClaw commit `d1c800bf95186bff669458310ba3f92e02efb8a6`: `src/agents/tools/web-fetch.ts`, `extensions/firecrawl/index.ts` and `src/firecrawl-client.ts`, `extensions/tavily/index.ts` and `src/tavily-client.ts`. Parity target: **compatible** (section 11 lists the differences).

## 1. Purpose and scope

**In scope**
- `web.fetch`: fetch one known URL and return readable text.
- `web.firecrawl_search`, `web.firecrawl_scrape`: Firecrawl search with optional page content, and Firecrawl page scraping.
- `web.tavily_search`, `web.tavily_extract`: Tavily search with depth, topic and domain controls, and batch extraction.
- Bounded inline results that always fit the executor's 64 KB limit, and (when artifacts are enabled) the `web.fetch` spill and continuation.

**Out of scope**
- Generic search and the search provider catalog ([LLD 19](19-web-search.md)).
- JavaScript rendering and interactive browsing (`web.browser`, deferred to the R3 sandbox). `web.fetch` never executes page scripts.
- Crawling (multi-page) and Firecrawl `extract` / `map` endpoints.

## 2. Responsibilities and module

```
tools/retrieval/
  contracts.py      # FetchArgs / FetchOutput and the four provider tool contracts
  fetch.py          # fetch_url: guarded GET, redirects, byte cap, timing
  decode.py         # charset resolution (BOM, header, meta) and decoding
  extract.py        # extract_main_content (readability), html_to_markdown, markdown_to_text
  budget.py         # UTF-16 budgets, shortest-first allocation, inline fit (shared by all web tools)
  cache.py          # cache keys on ctx.cache
tools/providers/
  firecrawl.py      # FirecrawlClient: search, scrape (shared with web.search's firecrawl provider)
  tavily.py         # TavilyClient: search, extract (shared with web.search's tavily provider)
tools/native/builtin/
  web_fetch.py, firecrawl_tools.py, tavily_tools.py
```

Readable-content extraction uses a maintained library, `trafilatura` (with `lxml`), not a hand-written HTML parser. Markdown conversion uses `markdownify`. Both are pinned and covered by fixtures.

## 3. Interfaces

### 3.1 Common rules for all five tools

| Rule | Value |
|------|-------|
| Side effect | `read` |
| `retry_owner` / `interruptible` / `idempotent` | `tool` / `true` / `true` |
| Output marker | `externalContent: { untrusted: true, source, wrapped: false, provider? }` ([LLD 15](15-guardrails.md#32-tool-output-as-untrusted-data)) |
| URL arguments | HTTP(S) only, no userinfo, at most 2,048 UTF-16 units. Every URL is checked by the egress policy before any request; for Firecrawl and Tavily the target URL is checked before it is forwarded, so internal hosts are never sent to a third party |
| Text budgets | UTF-16 code units; prose is truncated surrogate-safely; any cut sets `truncated: true` |
| Inline fit | After budgeting, if the serialized result exceeds 48 KiB of UTF-8, prose budgets shrink and the result is rebuilt, so it always fits the 64 KB inline limit ([LLD 12 section 4.6](12-tool-executor.md#46-result-handling-inline-first)) |
| Multi-source budget | Tools returning several sources share one prose budget of 40,000 units, allocated from the shortest source to the longest, then restored to provider order. Each trimmed source reports `contentLength`, `returnedLength` and `truncated` |
| Cache | Executor scoped cache ([LLD 12 section 4.8](12-tool-executor.md#48-scoped-cache)), one namespace per tool, 100 entries, TTL `web.<group>.cache_ttl_minutes` (default 15). Errors never cached |
| Availability | Disabled group or missing credential: `failed`, `TOOL_UNAVAILABLE` / `TOOL_CREDENTIAL_MISSING`, with setup guidance in the payload; no outbound request |

### 3.2 `web.fetch`

**Descriptor:** scope `web:fetch`; `timeout_ms` 35000; `max_response_bytes` from `web.fetch.max_response_bytes` (default 750,000, allowed 32,000 to 10,000,000); no credential (Firecrawl credential only when the fallback is enabled).

**Arguments**

| Field | Type | Notes |
|-------|------|-------|
| `url` | string, required | Section 3.1 URL rules |
| `extractMode` | `markdown` (default) or `text` | |
| `maxChars` | integer, minimum 100 | Default `web.fetch.max_chars` (20,000), capped by `web.fetch.max_chars_cap` (40,000) |
| `continuation` | object `{ ref, offset }`, optional | Hub addition. Reads further text from a previous spill (section 3.3). `ref` is an artifact id returned in `spill.ref`; `offset` in UTF-16 units |

**Processing**
1. Validate the URL; check the cache (key: final URL policy inputs, `extractMode`, `maxChars`, fallback setting).
2. Guarded GET ([LLD 12 section 4.5](12-tool-executor.md#45-egress-and-isolation-r1)): at most `web.fetch.max_redirects` (3) hops, each re-resolved and re-checked; response bytes capped; `Accept: text/html, text/markdown, text/plain, application/json;q=0.9, */*;q=0.1`; `User-Agent` from `web.fetch.user_agent` (default: the reference's desktop browser string).
3. Decode: BOM, then the `Content-Type` charset, then `<meta charset>` / `http-equiv`, then UTF-8 with replacement. Unknown or invalid declarations are ignored.
4. By content type:
   - HTML: readability extraction (`extractor: "readability"`), hidden elements (`hidden`, `aria-hidden`, `display:none`) dropped, code blocks and headings kept, then Markdown or text. With `web.fetch.readability = false`, or when readability returns nothing and `web.fetch.fallback = "firecrawl"`, the Firecrawl scrape client is used (`extractor: "firecrawl"`). Without a fallback, empty extraction fails with `no_readable_content`;
   - `text/plain`, `text/markdown`: returned as is (`extractor: "raw"`); `application/json`: pretty-printed (`extractor: "json"`);
   - anything else (PDF, images, archives, octet-stream): fails with `unsupported_content_type`.
5. HTTP status 400 or above: fails with `http_error`, carrying the status and at most 4,000 units of sanitized body text (read from at most 64,000 bytes).
6. Budget: the title and the warning get at most 256 units each, together at most 512, taken from `maxChars`; the text gets the rest. Then inline fit.
7. When the text was truncated and artifacts are enabled, the full text (at most 2,000,000 units) is stored as artifact `page.txt` and `spill` is set.

**Output**

```json
{ "url": "https://example.com/a", "finalUrl": "https://example.com/a/", "status": 200,
  "contentType": "text/html", "title": "...", "extractMode": "markdown", "extractor": "readability",
  "externalContent": { "untrusted": true, "source": "web_fetch", "wrapped": false },
  "truncated": true, "length": 20000, "rawLength": 183422,
  "spill": { "ref": "art_01jd...", "chars": 183422 },
  "fetchedAt": "2026-11-16T09:30:00Z", "tookMs": 812, "text": "...", "warning": "...", "cached": true }
```

### 3.3 Spill and continuation (artifacts enabled only)
- `spill.ref` is the Hub artifact id; the document-service id is never exposed ([LLD 12 section 4.9](12-tool-executor.md#49-artifacts-through-the-existing-document-service)). `spill.truncated: true` when the page exceeded 2,000,000 units.
- A call with `continuation` reads `maxChars` units starting at `offset` from that artifact. No new HTTP request is made. The artifact must belong to the same tenant and the same user (RLS plus a `user_id` check); otherwise the call fails with `TOOL_ARGS_INVALID` (`unknown_continuation`), so ids cannot be probed. `url` must equal the artifact's original URL.
- With artifacts disabled, `spill` is never set and `continuation` fails with `TOOL_UNAVAILABLE` (`artifacts_disabled`). The argument stays in the schema so agent versions do not change when the feature is turned on.

### 3.4 `web.firecrawl_search`

**Descriptor:** scope `web:search`; `timeout_ms` 35000; credential `web.firecrawl.credential_ref`.

| Argument | Type | Notes |
|----------|------|-------|
| `query` | string, required | |
| `count` | integer 1 to 100 | Default 5 |
| `sources`, `categories` | string arrays | For example `["web"]`, `["news"]`; `["github"]`, `["research"]` |
| `includeDomains`, `excludeDomains` | string arrays of hostnames | Mutually exclusive (`TOOL_ARGS_INVALID`) |
| `tbs` | string | For example `qdr:d`, `qdr:w`, `sbd:1` |
| `location`, `country` | strings | Geo-targeting |
| `scrapeResults` | boolean | Requests Markdown content for each row |
| `timeoutSeconds` | positive integer | Default 30, never beyond the remaining deadline |

POST `{base}/v2/search`. Rows keep the reference shape (title, URL, description or snippet, optional published date and site name, and `content` when `scrapeResults` is true). Row content shares the 40,000-unit multi-source budget.

### 3.5 `web.firecrawl_scrape`

**Descriptor:** scope `web:fetch`; `timeout_ms` 65000; `max_response_bytes` 10 MiB; credential `web.firecrawl.credential_ref`.

| Argument | Type | Notes |
|----------|------|-------|
| `url` | string, required | Checked by the egress policy before forwarding |
| `extractMode` | `markdown` (default) or `text` | |
| `maxChars` | integer, minimum 100 | Default 20,000 (reference 50,000, section 11), cap `web.fetch.max_chars_cap` |
| `onlyMainContent` | boolean | |
| `maxAgeMs` | non-negative integer | Default 172,800,000 (2 days) |
| `proxy` | `auto`, `basic`, `stealth` | |
| `storeInCache` | boolean | |
| `timeoutSeconds` | positive integer | Default 60, never beyond the remaining deadline |

POST `{base}/v2/scrape` with `formats: ["markdown"]`. Output mirrors `web.fetch` (`url`, `finalUrl`, `status`, `title`, `extractMode`, `extractor: "firecrawl"`, `text`, `truncated`, `length`, `rawLength`, metadata at most 4,000 units) with `externalContent.source = "firecrawl_scrape"`.

### 3.6 `web.tavily_search`

**Descriptor:** scope `web:search`; `timeout_ms` 35000; credential `web.tavily.credential_ref`.

| Argument | Type | Notes |
|----------|------|-------|
| `query` | string, required | |
| `search_depth` | `basic` (default) or `advanced` | |
| `topic` | `general` (default), `news`, `finance` | |
| `max_results` | integer 1 to 20 | Default 5 |
| `include_answer` | boolean | Default false |
| `time_range` | `day`, `week`, `month`, `year` | |
| `include_domains`, `exclude_domains` | string arrays | |

POST `{base}/search`. Output: `query`, `provider: "tavily"`, `results` (title, URL, content, optional score and published date), optional `answer`, `externalContent`. Prose budget 20,000 units across rows and answer, as in the reference.

### 3.7 `web.tavily_extract`

**Descriptor:** scope `web:fetch`; `timeout_ms` 65000; `max_response_bytes` 10 MiB; credential `web.tavily.credential_ref`.

| Argument | Type | Notes |
|----------|------|-------|
| `urls` | string array, 1 to 20 | Each URL checked by the egress policy; blocked URLs are not sent and appear in `failedResults` with `error: "blocked"` |
| `query` | string | Reranks chunks |
| `extract_depth` | `basic` (default) or `advanced` | |
| `chunks_per_source` | integer 1 to 5 | Requires `query` (`TOOL_ARGS_INVALID` otherwise) |
| `include_images` | boolean | |

POST `{base}/extract` (timeout 60 s). Output: `results` (`url`, `rawContent`, optional `images`), `failedResults` (`url`, bounded `error` of at most 4,000 units), `externalContent`. `rawContent` shares the 40,000-unit multi-source budget. Partial failure is a success with `failedResults`; the call fails only when every URL failed.

## 4. Data model

No new tables. Configuration in tenant settings `web.fetch`, `web.firecrawl`, `web.tavily` ([shared/91](../shared/91-config-and-specs.md#4-tenant-settings)); credentials in `tool_credentials`; spills in `tool_artifacts` (name `page.txt`). Cache namespaces: `web.fetch`, `web.firecrawl_search`, `web.firecrawl_scrape`, `web.tavily_search`, `web.tavily_extract`, each keyed by every request option plus the executor's tenant, user, credential and settings prefix.

## 5. Sequence diagrams

### 5.1 `web.fetch` with Firecrawl fallback

```mermaid
sequenceDiagram
  participant X as Executor
  participant F as FetchTool
  participant E as EgressClient
  participant P as PublicSite
  participant FC as Firecrawl
  X->>F: execute(url, markdown, maxChars 20000)
  F->>E: GET url, redirects at most 3, cap 750000 bytes
  E->>E: resolve and check every hop
  E->>P: GET
  P-->>E: 200 text/html
  E-->>F: bytes
  F->>F: decode charset, readability extraction
  F->>F: empty result and fallback firecrawl
  F->>FC: POST v2 scrape (credential pinned to api.firecrawl.dev)
  FC-->>F: markdown
  F->>F: budget, inline fit, cache
  F-->>X: output, extractor firecrawl
```

### 5.2 Failure paths

| Case | Outcome |
|------|---------|
| Private, loopback or metadata target, or a redirect to one | `failed`, `TOOL_TARGET_BLOCKED`; nothing sent to any provider |
| More than 3 redirects | `failed`, `TOOL_REMOTE_ERROR` (`too_many_redirects`) |
| Body over the byte cap | Text from the bytes read so far, `truncated: true`, warning `response_truncated` |
| Binary or unsupported content type | `failed`, `TOOL_REMOTE_ERROR` (`unsupported_content_type`) |
| Cancel during the fallback request | The fallback request is cancelled, nothing cached, `cancelled` |
| Tavily extract: some URLs fail | `succeeded` with `failedResults`; all fail: `failed`, `TOOL_REMOTE_ERROR` with the per-URL list as payload |

## 6. LangGraph

Not applicable directly. The `research-assistant` agent offers all five tools ([LLD 18](18-react-agent-template.md)); results are projected into `tool_result_tokens` by whole sources, as for search.

## 7. Configuration

```json
{
  "web": {
    "fetch": {
      "enabled": true,
      "max_chars": 20000,
      "max_chars_cap": 40000,
      "max_response_bytes": 750000,
      "max_redirects": 3,
      "timeout_ms": 30000,
      "cache_ttl_minutes": 15,
      "readability": true,
      "fallback": "none",
      "user_agent": null
    },
    "firecrawl": { "credential_ref": "web_firecrawl", "base_url": "https://api.firecrawl.dev", "cache_ttl_minutes": 15 },
    "tavily":    { "credential_ref": "web_tavily",    "base_url": "https://api.tavily.com",   "cache_ttl_minutes": 15 }
  }
}
```

- The example is a configured tenant. Every group defaults to disabled (`web.fetch.enabled: false`; Firecrawl and Tavily tools are unavailable without a `credential_ref`).
- All five tools declare `credential_refs: ["web_*"]`; `credential_ref` values must start with `web_`.
- `base_url` hosts are pinned for the credential. A self-hosted Firecrawl over HTTP is allowed only when its host is in `HUB_EGRESS_ALLOW_PRIVATE`; public hosts require HTTPS.
- The `web.search` providers `firecrawl` and `tavily` may name the same `credential_ref`.

## 8. Errors

| Condition | Status | `error.code` | `details.reason` |
|-----------|--------|--------------|------------------|
| Group disabled, or credential not set | `failed` | `TOOL_UNAVAILABLE` / `TOOL_CREDENTIAL_MISSING` | `disabled` / `missing_api_key` |
| Invalid arguments (scheme, mutually exclusive domains, chunks without query) | `failed` | `TOOL_ARGS_INVALID` | argument name |
| Target blocked by egress policy | `failed` | `TOOL_TARGET_BLOCKED` | `private_address`, `metadata`, `redirect` |
| HTTP error from the target | `failed` | `TOOL_REMOTE_ERROR` | `http_error` (with `status`) |
| No readable content, unsupported type, too many redirects | `failed` | `TOOL_REMOTE_ERROR` | `no_readable_content`, `unsupported_content_type`, `too_many_redirects` |
| Provider error (Firecrawl, Tavily) | `failed` | `TOOL_REMOTE_ERROR` | provider code |
| Continuation unknown or disabled | `failed` | `TOOL_ARGS_INVALID` / `TOOL_UNAVAILABLE` | `unknown_continuation` / `artifacts_disabled` |

Failures carry a structured payload (`ToolFailure`, [LLD 12 section 4.6](12-tool-executor.md#46-result-handling-inline-first)) with the reason and, for HTTP errors, the bounded body text.

## 9. Observability

- Spans `hub.fetch.request` (target registrable domain only, status, bytes, hops, extractor) and `hub.provider.request` (provider, endpoint, status).
- Metrics: `hub_fetch_total{extractor,outcome}`, `hub_fetch_bytes` (histogram), `hub_fetch_truncated_total{reason}`, `hub_provider_requests_total{provider,endpoint,outcome}`.
- Full URLs, page text and provider bodies are never logged or audited ([LLD 16](16-audit-log.md#31-action-catalog-r1)).

## 10. Tests

- URL rules: non-HTTP schemes, userinfo, over-long URLs; private and metadata targets; DNS rebinding between hops; a redirect chain ending in a private address; more than 3 hops.
- Charset fixtures: BOM over header, header over meta, invalid declarations, Windows-1252 and Shift_JIS pages.
- Extraction fixtures: headings, lists, code blocks, quotes, hidden text dropped; readability disabled forces the fallback; empty extraction without fallback.
- Budgets: `maxChars` minimum 100; title and warning allowance; CJK-heavy page fits 64 KB inline; multi-source shortest-first allocation keeps every URL.
- Byte cap: body over 750,000 bytes truncates with a warning; configured range 32,000 to 10,000,000 enforced.
- Cache: TTL 0, two tenants and two users isolated, credential rotation changes the key.
- Cancel during the Firecrawl fallback: no cache write, `cancelled`.
- Firecrawl: count 1 to 100, include and exclude domains together rejected, `scrapeResults` content budgeted, internal URL never forwarded to scrape.
- Tavily: `max_results` 1 to 20, chunks without query rejected, partial `failedResults`, blocked URLs listed without being sent.
- Spill (mocked document service): truncated page creates `page.txt`; continuation reads the next slice; another user's or tenant's `ref` fails with `unknown_continuation`; disabled artifacts give `artifacts_disabled`.

## 11. Differences from the reference

| Reference behavior | Hub behavior | Reason |
|--------------------|--------------|--------|
| Tool names `web_fetch`, `firecrawl_search`, `firecrawl_scrape`, `tavily_search`, `tavily_extract` | `web.fetch`, `web.firecrawl_search`, `web.firecrawl_scrape`, `web.tavily_search`, `web.tavily_extract` | Hub naming |
| Spill to a private temp file; `spill.path` | Spill to a tenant-owned artifact; `spill.ref`; `continuation` argument to read more | No shared filesystem between executor and model; artifacts optional |
| Inner `EXTERNAL_UNTRUSTED_CONTENT` envelopes, `wrapped: true` | No inner envelopes, `wrapped: false`; one Hub outer wrapper | Single trust boundary |
| `firecrawl_scrape` default `maxChars` 50,000 | 20,000, cap 40,000, inline fit | 64 KB inline results |
| Firecrawl scrape and Tavily extract accept up to 64 MiB responses | 10 MiB | Executor memory bound |
| Tavily extract and Firecrawl search content up to 20,000 units per source | One 40,000-unit budget across sources, shortest first | 64 KB inline results |
| Operator-configured request headers (`tools.web.fetch.headers`) | Not supported in R1 | Not needed; avoids header-based egress bypass |
| Firecrawl free tier and key-free scrape paths | Not available | Deferred |
| HTML parsing by the reference's extractor | `trafilatura`; output compared by fixture, not byte for byte | Python port |
