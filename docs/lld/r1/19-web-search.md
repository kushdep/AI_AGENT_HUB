# LLD 19: Web Search (`web.search`)

**Release:** R1 (R2 Knowledge Service reuses it). **Status:** Draft.
**HLD component:** Tool & Skill Registry (native platform tool), executed by the Tool Executor. **Patterns:** #1 Tool Use, #70 Retry with Backoff (provider fallback), #73 Circuit Breaker.
**Behavioral reference:** OpenClaw `web_search` at commit `d1c800bf95186bff669458310ba3f92e02efb8a6` (`src/agents/tools/web-search.ts`, `src/web-search/runtime.ts`, `src/agents/tools/web-search-output.ts`). Parity target: **compatible** (same arguments, output branches, fallback rules and limits, verified with hand-written fixtures), not byte-for-byte. Every difference is listed in section 11.

## 1. Purpose and scope

**In scope**
- One native platform tool, `web.search` (model wire name `web__search`), that picks a tenant-configured search provider, runs the query, and returns OpenClaw-compatible normalized output.
- Pure-search providers: Brave first, then MiniMax, Kimi, Firecrawl, Exa, Tavily, Parallel, DeepSeek, SearXNG, and DuckDuckGo (explicit opt-in only).
- Provider selection and fallback, normalization, the scoped cache, and the operator status and test APIs.

**Out of scope (gap ledger in [r1-plan](../../implementation/r1-plan.md) section 6)**
- Model-backed providers (Gemini, Grok, Perplexity, including Sonar), hosted search inside the model request, Codex, ClawRouter, Ollama, the free Parallel and Firecrawl tiers, and `qa-lab-search` (replaced by a test fake).
- Page fetching and provider-specific tools ([LLD 20](20-web-retrieval.md)).
- R2 Knowledge connector reuse (the connector must call through `ToolGateway`, never `SearchService` directly).

## 2. Responsibilities and module

```
tools/search/
  contracts.py     # SearchArgs, SearchOutput (4 branches), ProviderOutcome, ProviderDescriptor
  config.py        # SearchConfig snapshot from tenant settings web.search
  credentials.py   # SearchCredentials: describe / resolve through ctx.credentials
  registry.py      # provider descriptors (id, order, credential mode, capabilities), lazy factories
  runtime.py       # select_candidates, run_web_search (fallback loop, deadline, cancel)
  output.py        # normalize_web_search_output, UTF-16 budgeting, render_search_for_model
  cache.py         # provider cache keys on top of ctx.cache (LLD 12 section 4.8)
  service.py       # SearchService.search: config + credentials + runtime + output
  admin.py         # SearchAdminService.status / test
  providers/       # brave.py, minimax.py, kimi.py, firecrawl.py, exa.py, tavily.py,
                   # parallel.py, deepseek.py, searxng.py, duckduckgo.py
tools/native/builtin/web_search.py   # @hub_tool registration, delegates to SearchService
api/routers/search.py                # GET /v1/search/status, POST /v1/search/test
```

`tools/search` imports only `common`, `tools.spec` and the executor's context protocols. It never imports graphs, api or store. The Firecrawl and Tavily HTTP clients live in `tools/providers/` and are shared with [LLD 20](20-web-retrieval.md).

## 3. Interfaces

### 3.1 Tool descriptor

| Field | Value |
|-------|-------|
| `name` | `web.search` |
| `side_effect` | `read` |
| `scopes` | `["web:search"]` |
| `requires_approval` | `policy` (tenants can require approval for external queries through grants) |
| `timeout_ms` / `sync_timeout_ms` | 30000 / 25000 |
| `idempotent` | `true` (safe replay after a crash; a repeat may cost another provider call) |
| `retry_owner` | `tool` |
| `interruptible` | `true` |
| `credential_refs` | `["web_*"]`; tenant settings may only name credentials with the `web_` prefix (section 7.1) |
| `max_response_bytes` | 5 MiB |

### 3.2 Arguments (`SearchArgs`)

Strict Pydantic model (`extra="forbid"`, no string-to-number coercion; integral floats such as `5.0` are accepted as integers, as in JavaScript).

| Field | Type and limits | Notes |
|-------|-----------------|-------|
| `query` | string, required, non-empty after trim | The original value is echoed in output; providers receive the trimmed value. Never lower-cased |
| `count` | integer 1 to 10 | Default from `web.search.max_results` (5) |
| `country` | 2-letter code | Provider-specific |
| `language` | ISO 639-1 | Provider-specific |
| `freshness` | `day`, `week`, `month`, `year` | Provider-specific aliases handled in the adapter |
| `date_after`, `date_before` | `YYYY-MM-DD` | Real calendar dates; provider-specific combinations |
| `search_lang`, `ui_lang` | strings | Brave only |

The Perplexity-only fields of the reference schema (`domain_filter`, `max_tokens`, `max_tokens_per_page`) are not offered in R1 (section 11).

### 3.3 Output (`SearchOutput`)

Four closed branches, field names kept from the reference (camelCase inside the payload; the outer Hub API stays snake_case):

```json
{ "kind": "results", "provider": "brave", "query": "...", "count": 5, "tookMs": 412,
  "results": [ { "title": "...", "url": "https://...", "snippet": "...", "published": "2026-11-02", "siteName": "..." } ],
  "externalContent": { "untrusted": true, "source": "web_search", "wrapped": false, "provider": "brave" },
  "cached": true, "truncated": true }

{ "kind": "answer", "provider": "...", "query": "...", "content": "...",
  "citations": [ { "url": "https://...", "title": "..." } ], "externalContent": { ... } }

{ "kind": "error", "provider": "brave", "error": "provider_error", "message": "...", "docs": "https://..." }

{ "kind": "raw", "provider": "...", "data": { } }
```

`cached` and `truncated` appear only when true. `externalContent.wrapped` is `false` because Hub does not add inner envelopes; the single outer wrapper is added when the result reaches a model ([LLD 15 section 3.2](15-guardrails.md#32-tool-output-as-untrusted-data)).

### 3.4 Provider contract

```python
class ProviderDescriptor(BaseModel):
    id: str                                   # "brave"
    order: int                                # automatic selection priority (lower first)
    credential_mode: Literal["tool", "none"]  # "model" and "runtime" reserved for deferred providers
    explicit_only: bool = False               # key-free providers: never selected automatically
    capabilities: frozenset[str]              # supported SearchArgs fields beyond query/count
    pinned_hosts: tuple[str, ...]             # egress pinning (LLD 12 section 4.5)
    cache_key_fields: tuple[str, ...]         # provider-specific cache identity (section 4)

class SearchProvider(Protocol):
    descriptor: ProviderDescriptor
    async def search(self, req: ProviderRequest, http: httpx.AsyncClient,
                     credential: dict | None, deadline: float) -> ProviderOutcome: ...

class ProviderOutcome(BaseModel):
    payload: dict                              # provider-shaped dict, normalized later (section 3.6)
    error_code: str | None = None              # original provider code, e.g. "missing_brave_api_key"
    kind: Literal["ok", "missing_credential", "validation", "upstream", "unavailable"] = "ok"
```

Providers validate their own unsupported arguments and return a `validation` outcome with an `error` payload. They never silently drop a filter the caller set.

### 3.5 Selection and fallback (`runtime.run_web_search`)

1. **Config snapshot:** `SearchConfig` is read once per call from the tenant settings view. With `web.search.enabled = false` (the default) the tool fails with `TOOL_UNAVAILABLE` and no provider is contacted.
2. **Candidates:**
   - explicit route: `web.search.provider` is set, or the call carries `exec_context.provider` (admin test). Exactly one candidate;
   - automatic route: every provider configured in `web.search.providers` whose credential `describe()` reports configured (SearXNG: a `base_url`), ordered by `order` then id. Explicit-only providers (DuckDuckGo) are never added. No configured provider means `TOOL_UNAVAILABLE` with setup guidance.
3. **Loop**, checking the cancel handle and the deadline before each attempt. The provider timeout is `min(web.search.provider_timeout_ms, remaining deadline)`, converted to seconds:

| Provider outcome | Automatic route | Explicit route |
|------------------|-----------------|----------------|
| Success | Return | Return |
| Factory unavailable | Next candidate | `TOOL_UNAVAILABLE` |
| `missing_credential` (`missing_*api_key`) | Keep the first such result, try next | Return the error |
| `validation` or any other structured error | Return immediately | Return immediately |
| Raised upstream failure (HTTP, timeout, parse) | Keep the first failure, try next | Return that failure |
| Egress denial (`TOOL_TARGET_BLOCKED`) | Stop, never route around it | Stop |
| Cancel or deadline | Stop and propagate | Stop and propagate |
| Every candidate failed | Return the first recorded failure | n/a |

4. Upstream failures also feed the per-provider breaker `hub:cb:upstream:{provider_host}` ([LLD 12 section 4.3](12-tool-executor.md#43-circuit-breaker)); an open provider breaker counts as "factory unavailable".

### 3.6 Normalization (`output.normalize_web_search_output`)

Ported from the reference, in this order:
1. Snapshot the provider payload as JSON once; a non-JSON value becomes the `error` branch.
2. The host-selected provider id and the caller's original `query` are authoritative; provider echoes are ignored.
3. An `error` key wins over any results or content: `error` branch with `error: "provider_error"`, a message of at most 2,000 UTF-16 units for the code and 4,000 for the detail, and `docs` only when it is an HTTP(S) URL. Missing-credential codes get the "not configured" guidance prefix.
4. Every row is validated before slicing to ten. If any row fails (including row 11), the results branch is not used.
5. Conforming rows become `results`; otherwise a string `content` becomes `answer`; otherwise `raw`.
6. Row rules: `title` and `url` required; snippet precedence `snippet`, `description`, then the first usable string in `snippets`; URLs must be HTTP(S) and fit 2,048 UTF-16 units in both original and canonical form; `published` must match `YYYY-MM-DD` with an optional time part and be a real calendar date.
7. Pre-existing or forged `<<<EXTERNAL_UNTRUSTED_CONTENT ...>>>` envelopes and model control tokens are stripped from prose fields.
8. Content budget: 20,000 UTF-16 units of prose. Result URLs are reserved first, then prose is allocated from the shortest row to the longest, then provider order is restored. For answers, citation URLs are reserved first (at most 20 citations, scanning at most 1,000 entries). Any cut sets `truncated: true`.
9. **Inline fit** (Hub addition): if the serialized output would exceed 48 KiB of UTF-8, the prose budget is reduced and step 8 repeats, so the result always fits the executor's 64 KB inline limit ([LLD 12 section 4.6](12-tool-executor.md#46-result-handling-inline-first)). `raw` payloads that still do not fit become an `error` branch with `TOOL_RESULT_TOO_LARGE`.

Lengths use UTF-16 code units (`utf16_len`, surrogate-safe truncation in `common/text.py`), not Python code points.

### 3.7 Model projection (`render_search_for_model`)

Used by the ReAct `execute_tools` node. It fits whole rows (title, URL, then snippet) into `limits.tool_result_tokens` and drops trailing rows rather than cutting JSON, adding `"omitted": N`. The stored `tool_calls.result` keeps the full normalized output.

## 4. Data model

No new tables. State lives in:
- tenant settings `web.search` ([shared/91](../shared/91-config-and-specs.md#4-tenant-settings));
- `tool_credentials` rows named in `web.search.providers.*.credential_ref`;
- the executor's scoped cache: namespace `web.search:{provider}`, at most 100 entries per namespace, TTL `web.search.cache_ttl_minutes` (default 15), insertion-order eviction, no expiry extension on read. The executor adds tenant, user visibility scope, credential revision and settings revision to every key; the provider adds the fields in its `cache_key_fields` (for example Brave: mode, base URL, query, count, country, languages and date filters). TTL 0 bypasses both read and write. Errors are never cached.

## 5. Sequence diagrams

### 5.1 Automatic route with fallback

```mermaid
sequenceDiagram
  participant X as Executor
  participant S as SearchService
  participant C as ScopedCache
  participant B as Brave
  participant T as Tavily
  X->>S: search(args, ctx)
  S->>S: config snapshot, candidates brave then tavily
  S->>C: get web.search brave key
  C-->>S: miss
  S->>B: GET res v1 web search, X-Subscription-Token
  B-->>S: 503
  S->>S: keep first failure, check cancel and deadline
  S->>T: POST search
  T-->>S: 200 results
  S->>S: normalize, inline fit
  S->>C: set web.search tavily key
  S-->>X: results branch, provider tavily
```

### 5.2 Failure paths

| Case | Behavior |
|------|----------|
| Search disabled or nothing configured | `failed`, `TOOL_UNAVAILABLE`, payload is an `error` branch with setup guidance; zero provider calls |
| Policy deny or missing grant | Denied before execution ([LLD 11](11-policy-engine.md)); zero provider calls |
| Explicit provider lacks its key | `failed`, `TOOL_CREDENTIAL_MISSING`; no fallback to another provider or a global key |
| All providers fail | `failed`, `TOOL_REMOTE_ERROR` with the first failure's provider and payload |
| Cancel during a provider request | The HTTP task is cancelled, no further fallback, no cache write; `cancelled` ([LLD 12 section 4.7](12-tool-executor.md#47-cancellation-of-running-calls)) |
| Deadline during fallback | `TOOL_TIMEOUT`; a warm cache hit is still returned only if found before the deadline |

## 6. LangGraph

Not applicable directly. Agents reach the tool through the ReAct template ([LLD 18](18-react-agent-template.md)); the platform agent `research-assistant` offers it.

## 7. Configuration and admin API

### 7.1 Tenant settings (`web.search`)

```json
{
  "web": {
    "search": {
      "enabled": true,
      "provider": null,
      "max_results": 5,
      "provider_timeout_ms": 30000,
      "cache_ttl_minutes": 15,
      "providers": {
        "brave":  { "credential_ref": "web_brave", "mode": "web" },
        "tavily": { "credential_ref": "web_tavily" },
        "searxng": { "base_url": "https://searx.internal.example" }
      }
    }
  }
}
```

Full schema in [shared/91](../shared/91-config-and-specs.md#4-tenant-settings). Enabling search and storing a credential never grants permission; grants on `web.search` are still required.

### 7.2 Provider capability matrix (R1)

| Provider | Order | Setup | Transport | Supported extra args | Notes |
|----------|-------|-------|-----------|----------------------|-------|
| `brave` | 10 | `api_key` credential | GET `/res/v1/web/search` (mode `web`) or `/res/v1/llm/context` (mode `llm_context`), header `X-Subscription-Token` | country, language, freshness, dates, search_lang, ui_lang | LLM-context mode slices `count` locally, rejects `ui_lang` and end-only date ranges; language aliases and swapped locales as in the reference |
| `minimax` | 15 | `api_key` | POST `/v1/coding_plan/search` (global or CN base), body `{ "q": query }` | none | Slices `count` locally. Cache key includes the credential revision (reference omits it, section 11) |
| `kimi` | 40 | `api_key` | POST region-aware `/tools/search` with `text_query`, `limit` | none (country, language, freshness, dates rejected) | Search endpoint, not chat synthesis |
| `firecrawl` | 60 | `api_key` | POST `/v2/search` | none through `web.search` (rich options only in `web.firecrawl_search`) | Shared client with LLD 20 |
| `exa` | 65 | `api_key` | POST `{base}/search` | freshness, dates | Highlights, summary, text precedence as in the reference |
| `tavily` | 70 | `api_key` | POST `/search` | freshness | Normalized tool caps at 10 rows; shared client with LLD 20 |
| `parallel` | 75 | `api_key` | POST `/v1/search` | none | Strips generated session identity from cached payloads |
| `deepseek` | 80 | `api_key` | POST `https://api.deepseek.com/v1/tools/search` | none (structured filters rejected) | Query limited to 128 code points |
| `duckduckgo` | 100 | none, explicit only | GET `https://html.duckduckgo.com/html`, HTML parsing | country (region) | Never selected automatically; blocked or malformed HTML is an upstream failure |
| `searxng` | 200 | `base_url` | GET `{base}/search?format=json` | language | A private `base_url` must be in `HUB_EGRESS_ALLOW_PRIVATE`; public hosts need HTTPS |

Each adapter is ported with its own request and response fixtures. Unsupported arguments produce a `validation` outcome with a message naming the argument.

### 7.3 Admin API

| Method | Path | Role | Behavior |
|--------|------|------|----------|
| GET | `/v1/search/status` | hub.admin | Per provider: `enabled`, `configured` (from `describe()`, no decryption), `explicit_only`, `breaker_state`, and the effective route (explicit provider or the automatic order). Never sends a query |
| POST | `/v1/search/test` | hub.admin | Body `{ "provider": "brave", "query": "..." }`. Runs a normal governed `web.search` call through `PolicyEngine` and `ToolGateway` with server-authored `exec_context = { "provider": ..., "cache": "bypass" }` and a fresh idempotency key. The admin still needs a grant; admin role alone does not bypass policy. Returns the tool call (provider, latency, normalized output) |

Settings changes use the existing tenant settings API and audit (`tenant.settings_changed`); credentials use `PUT /v1/tool-credentials/{name}`. Every test run is audited as `search.tested` ([LLD 16](16-audit-log.md)).

## 8. Errors

| Search outcome | `tool_calls.status` | `error.code` | `result` |
|----------------|---------------------|--------------|----------|
| `results`, `answer`, `raw` | `succeeded` | - | normalized output |
| Not enabled, or nothing configured | `failed` | `TOOL_UNAVAILABLE` | `error` branch with guidance |
| Missing credential (explicit route, or every automatic candidate) | `failed` | `TOOL_CREDENTIAL_MISSING` | `error` branch |
| Provider validation error | `failed` | `TOOL_ARGS_INVALID` | `error` branch (the model can correct its arguments) |
| Upstream failure after fallback | `failed` | `TOOL_REMOTE_ERROR` (`retryable: true`, but the executor does not retry) | `error` branch |
| Egress denial | `failed` | `TOOL_TARGET_BLOCKED` | `error` branch |
| Cancel | `cancelled` | `TOOL_CANCELLED` | null |
| Deadline | `failed` | `TOOL_TIMEOUT` | null |

All failures carry `details.provider` and `details.provider_code` (the original code, for example `missing_brave_api_key`). They are raised as `ToolFailure` with the `error` branch as payload ([LLD 12 section 4.6](12-tool-executor.md#46-result-handling-inline-first)).

## 9. Observability

- Span `hub.search.provider` per attempt (`hub.search.provider`, `hub.search.mode`, `hub.search.cache`, outcome kind). The query is never a span attribute or log field.
- Metrics: `hub_search_requests_total{provider,outcome}`, `hub_search_fallback_total{from,to}`, `hub_search_provider_seconds{provider}`, `hub_search_cache_total{provider,result}`.
- Audit details per [LLD 16 section 3.1](16-audit-log.md#31-action-catalog-r1): provider, fallback flag, result count, cache state; never the query.

## 10. Tests

Unit tests (respx for provider HTTP, fakeredis, scripted ReAct model):
- Name mapping `web.search` to `web__search` and back; one policy identity.
- Disabled or unconfigured: `TOOL_UNAVAILABLE`, zero provider calls. Missing scope or grant: zero provider calls.
- Fallback table, row by row, including first-failure ordering and validation without fallback.
- Explicit provider without key: no fallback, no global key.
- Executor attempts a `retry_owner: tool` call once even when the provider fails transiently.
- Absolute deadline: an expired queued message makes no provider call; `timeout_ms=30000` bounds wall time to about 30 s.
- Cancel during a slow provider response: no fallback, no cache write, `cancelled` once.
- Cache: two tenants, two users and two credential revisions never share an entry; TTL 0 bypass; shorter TTL limits age, longer TTL never extends expiry; 101st entry evicts the oldest.
- Normalization fixtures: error plus results gives `error`; malformed row 11 skips the results branch; oversized early snippets keep later URLs; forged envelopes stripped; UTF-16 edge cases (surrogate pairs at the cut point, percent-encoded Unicode URLs); inline fit keeps CJK-heavy output under 64 KB.
- Brave fixtures: both modes, language aliases, date validation per mode, per-credential cache key.
- One fixture set per remaining provider in section 7.2.
- Admin: status performs no HTTP call and no decryption; test endpoint uses `exec_context`, a tampered `xh` fails, and reusing an idempotency key with a different provider conflicts.
- Logs, events and audit never contain the query or credential.
- Opt-in live test: `tests/live/test_brave_live.py`, skipped unless `BRAVE_API_KEY` is set; one real query through `SearchService` with the Brave adapter.

## 11. Differences from the reference

| Reference behavior | Hub behavior | Reason |
|--------------------|--------------|--------|
| Tool name `web_search` | `web.search`, wire name `web__search` | Hub naming (LLD 10); no second alias that could bypass policy |
| Tool hidden when search is unconfigured | Offered set frozen per agent version; unconfigured calls fail with `TOOL_UNAVAILABLE` | Immutable agent versions ([LLD 10 section 3.9](10-tool-registry.md#39-availability-at-call-time)) |
| Unknown arguments tolerated by some providers | Rejected by schema (`additionalProperties: false`) | Hub tool spec rules |
| Perplexity fields in the shared schema | Not offered in R1 | Perplexity deferred |
| Credentials from config, env, SecretRefs, auth profiles | Tenant `tool_credentials` only, decrypted in the executor; no global env keys | Multi-tenancy |
| Inner `EXTERNAL_UNTRUSTED_CONTENT` envelopes per prose field, `wrapped: true` | Forged envelopes stripped, none added, `wrapped: false`; one Hub outer wrapper | Single trust boundary ([LLD 15](15-guardrails.md)) |
| MiniMax cache key without credential identity | Credential revision always in the key | Tenant isolation |
| Process caches keyed by provider inputs | Same inputs plus tenant, user scope, credential and settings revision | Tenant isolation |
| URL handling per WHATWG | `urllib.parse` plus IDNA; differences recorded in fixtures | Python port |
| Output up to 20,000 units of prose | Same, then reduced further if needed to fit 64 KB inline | Inline-first results |
| Model-backed, hosted, Codex, ClawRouter, Ollama and free-tier providers | Not available | Deferred (r1-plan section 6) |
