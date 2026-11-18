# R1 Implementation Plan: governed tools and the web tool suite

**Status:** Implementation nearly complete. Decisions D-030 to D-037 in the [decision log](../hld/decision-log.md). M11–M24 landed; M25 (lint/import contracts + acceptance mapping) remaining.

**Inputs**
- R1 LLDs 10 to 18 and shared LLDs 90 to 92 in this repository.
- External plans (not copied into the repo): the web search plan (`openclaw-web-search-replication-plan.md`) and the tool-suite plan (`agent-hub-tool-suite-implementation-plan.md`), both under `~/.codex/visualizations/2026/11/16/01a1e2da-0485-7733-903e-b8f053be3bb6/`. Where they disagree with this document, this document wins and section 3 records why.
- Behavioral reference: OpenClaw commit `d1c800bf95186bff669458310ba3f92e02efb8a6` (local checkout `Agentic_AI/OpenClaw/openclaw`).

## 1. Decisions

| Topic | Decision |
|-------|----------|
| Scope | All of R1 (LLDs 10 to 18) plus six web tools: `web.search`, `web.fetch`, `web.firecrawl_search`, `web.firecrawl_scrape`, `web.tavily_search`, `web.tavily_extract` |
| Not built now | `web.x_search`, `web.browser`, `research.deep`, `skills.search`, `skills.read`. They get executor hooks and gap entries only (section 6) |
| Search providers | Brave first, then pure-search APIs: Tavily, Exa, SearXNG, Firecrawl, Kimi, MiniMax, DeepSeek, Parallel, DuckDuckGo (explicit opt-in only). Model-backed (Gemini, Grok, Perplexity Sonar), hosted, Codex, ClawRouter, Ollama deferred |
| Parity level | Compatible: same arguments, the same four output branches (`error`, `results`, `answer`, `raw`), same fallback rules and documented limits, verified with hand-written fixtures. Not byte-for-byte; no JavaScript-generated fixtures |
| Verification | Unit tests (pytest, respx, fakeredis), plus one live Brave test skipped unless `BRAVE_API_KEY` is set |
| Durable files | Reuse the existing FITSIB document service. No MinIO, MongoDB or GridFS in Agent Hub. Disabled by default; the first slice stores bounded results inline in Postgres |
| Process | Plan and LLD amendments first, then review, then code. No git operations |

## 2. What exists today (verified in source)

- R0 packages only: `api`, `common`, `events`, `graphs`, `identity`, `llm`, `observability`, `runs`, `store`, `tenancy`, `worker`. There is no `tools/`, `policy/`, `approvals/`, `audit/` or `graphs/react/`.
- `TenantSettings` (`common/specs.py`) uses `extra="forbid"`, so the `web` settings block must be added to the model before any tenant can save it.
- R0 `compose.yaml` has api, worker, migrate, Postgres and Redis. No tool executor, no object store.
- The external plans state that the Hub source could not be read. That is no longer true; this plan is based on the actual code.

## 3. Analysis of the revised external plans

### 3.1 Storage: the existing document service replaces MinIO

The tool-suite plan says the document service contract was not established and must be frozen from the real service. Two production clients in sibling repositories already pin it down:

- `AMS_backend/fitsib-ams/app/core/doc_service.py`
- `LATEST_MAIN_BACKEND/fitsib_backend_latest/app/integration/doc_service/client.py`

| Operation | Request | Response |
|-----------|---------|----------|
| Upload | `POST {DOC_SERVICE_URL}/internal/documents`, multipart `files`, form `category`, `visibility` (`private` or `public`), header `X-API-Key` | `201`, JSON list of `{id, filename, content_type, size_bytes, visibility, category, s3_key}` |
| Metadata | `GET /internal/documents/{id}` | `{id, filename, content_type, size_bytes, s3_key, uploaded_by, visibility, category}` |
| Link | `GET /internal/documents/{id}/url?disposition=inline|attachment&ttl=<s>` | `{url}`: signed for private files, pointing at the public viewer route `/documents/{id}/v` |
| Delete | `DELETE /internal/documents/{id}` | `204`; `404` treated as already deleted |

Other facts from those clients: one API key per calling service, a 50 MB hard upload limit, 30 to 60 s client timeouts, and an internal base URL that differs from the public viewer host.

What this means for Agent Hub:

1. **No tenancy in the service.** Files carry only `category` and `visibility`. Hub owns isolation: a new `tool_artifacts` table with row-level security binds each file to tenant, tool call, run and owning user. A `doc_id` is never treated as authority, and is never shown to the model or returned to clients.
2. **No range reads.** Bounded continuation reads fetch the object server-side through a short-lived link (ttl 60 s) and slice in Hub. Artifact size is therefore capped by `HUB_ARTIFACT_MAX_BYTES` (default 8 MiB, enough for the 2,000,000-character fetch spill in UTF-8), well under the service's 50 MB limit.
3. **Hub never hands out service links.** Downloads go through an authorized Hub endpoint that streams the bytes. Public-host rewriting is not used. The executor and api call the configured internal origin only, and reject redirects to any other host.
4. **No retention in the service.** `tool_artifacts.expires_at` (default 30 days) is enforced by the maintenance loop, which calls `DELETE` and treats `404` as success.
5. **Orphans cannot be listed.** The service has no list or search endpoint. Hub inserts a `pending` artifact row before uploading, with a deterministic filename `{tool_call_id}__{name}`, and fills in `doc_id` from the upload receipt. A crash between the `201` and the commit leaves an unreferenced private file that nobody can read. This is recorded as a known gap, with a request to the doc-service owners for list-by-category or an idempotency key.
6. **Dedicated credentials.** Agent Hub gets its own key (`HUB_DOC_SERVICE_API_KEY_FILE`), category `agent_hub_tool_artifact`, and always `visibility=private`. The key is mounted only in the executor (upload, delete) and the api (bounded reads). The worker never holds it.
7. **Network separation.** The document service is an internal host. It is reached through a dedicated trusted-origin client, never through the tool egress client, so tools cannot fetch it by URL.
8. **Optional.** With `HUB_ARTIFACTS_ENABLED=false` (the default), startup and readiness need no doc-service settings. Large results fail with `TOOL_RESULT_TOO_LARGE`; nothing is uploaded and no reference is returned.

The lead-management `CampLeadFileSchema` (`doc_id`, `filename`, `content_type`, `size`, `storage_key`, `url`, `uploaded_at`) is reused only as vocabulary for the artifact record. Agent Hub does not call lead-management.

```mermaid
sequenceDiagram
  participant X as ToolExecutor
  participant DB as Postgres
  participant DS as DocService
  participant API as HubApi
  participant C as Client
  X->>DB: insert tool_artifacts row, status pending
  X->>DS: POST internal documents, category agent_hub_tool_artifact, private
  DS-->>X: 201 with id and size_bytes
  X->>X: verify size and sha256 against the uploaded bytes
  X->>DB: update row with doc_id, status stored, expires_at
  C->>API: GET tool-calls id artifacts name with offset and limit
  API->>DB: load artifact under tenant RLS, check caller owns the tool call
  API->>DS: GET internal documents id url, ttl 60
  API->>DS: GET signed link from the internal origin only
  API-->>C: requested byte range or text slice
```

### 3.2 Inline-first results and their limits

- Results are stored in `tool_calls.result` up to `HUB_TOOL_RESULT_INLINE_MAX_BYTES` (65,536), measured on the serialized UTF-8 JSON after output validation.
- Over the limit with artifacts disabled: the call fails with `TOOL_RESULT_TOO_LARGE`, which is not retryable. A tool may return a deliberately bounded result instead, with honest truncation metadata.
- Risk: `web.tavily_extract` (up to 20 URLs) and `web.firecrawl_search` with `scrapeResults` (up to 100 rows) exceed 64 KB on ordinary calls. LLD 20 therefore sets per-source content budgets so that default arguments fit inline. Each trimmed source reports `content_length`, `returned_length` and `truncated`.
- The normalizer's character budgets (20,000 for search and fetch) and the inline byte limit are independent checks.

### 3.3 Executor changes the tool suite needs (LLD 12)

| Gap in LLD 12 today | Change |
|---------------------|--------|
| `asyncio.timeout(spec.timeout_ms)` passes milliseconds where seconds are expected, and ignores queue wait | One absolute `deadline_ms` set at enqueue. Execution uses `asyncio.timeout(remaining_ms / 1000)`. Expired messages fail before any external work |
| Executor retries every transient failure of idempotent tools | Trusted descriptor field `retry_owner: executor or tool`. Search and the provider tools set `tool`, so their internal fallback is not multiplied |
| Running calls cannot be cancelled | Descriptor field `interruptible`. Cancel flag `hub:toolcall:{id}:cancel` plus pub/sub on `hub:toolcancel`. Reasons are `user`, `run`, `deadline` and `shutdown`. One conditional terminal update decides the outcome. Shutdown or lease loss abandons the attempt for recovery instead of recording a cancel |
| Grants cover only the args hash | Server-authored `exec_context` (provider pin, cache bypass) stored on the tool call, its hash `xh` and effect class `fx` signed into the grant, and included in the idempotency comparison |
| Every result over 64 KB goes to object storage | Inline-first as in section 3.2. Artifacts through the document service when enabled |
| One 5 MiB egress cap | Per-tool response caps (fetch default 750,000 bytes, range 32,000 to 10,000,000), DNS revalidated at every redirect hop, a configurable hop limit (default 3), and optional pinned endpoints for fixed provider hosts |
| `ToolExecContext` holds one decrypted credential | The context gains `deadline`, `cancel`, a multi-provider credential resolver (metadata, revision, decrypt on selection), a scoped cache, and `artifacts` (absent when disabled) |
| Effect class fixed per tool | Optional `effect_classifier` hook per action, needed later by browser and research. Every R1 web tool is `read` |

New error codes: `TOOL_CANCELLED`, `TOOL_UNAVAILABLE`, `TOOL_TARGET_BLOCKED`, `TOOL_RESULT_TOO_LARGE`, `TOOL_STORAGE_UNAVAILABLE`.

### 3.4 Where this plan departs from the external plans

| External plan says | This plan | Reason |
|--------------------|-----------|--------|
| Freeze the doc-service contract later | Contract frozen now from two existing clients (section 3.1) | Source is available locally |
| One scope `web:search` | Two scopes: `web:search` (`web.search`, `web.firecrawl_search`, `web.tavily_search`) and `web:fetch` (`web.fetch`, `web.firecrawl_scrape`, `web.tavily_extract`) | Fetching arbitrary URLs is a different risk from searching. Tenants can grant one without the other |
| Exact UTF-16 and WHATWG URL parity, JavaScript fixtures | `utf16_len` and surrogate-safe truncation are implemented. URLs use `urllib.parse` plus IDNA, and the difference from WHATWG is recorded | Compatible parity decision |
| Real Postgres, Redis and live provider suites | Unit tests with fakes, one opt-in live Brave test. Integration items are listed as unverified | Verification decision |
| All 19 providers, model-backed and hosted search | Pure-search providers only | Scope decision |
| One component LLD per tool family | `19-web-search.md` (search) and `20-web-retrieval.md` (fetch, Firecrawl and Tavily dedicated tools) | Matches the two external plans |

## 4. Milestones

Each milestone ends with its unit tests green, and with ruff, mypy and import-linter passing.

| # | Milestone | Main files | Exit tests |
|---|-----------|------------|------------|
| M11 | Migration `0002_r1` and repositories | `alembic/versions/0002_r1.py` with the shared/90 R1 DDL: tool_specs (capability columns, `credential_refs`), mcp_servers, openapi_imports (`document` jsonb), tool_credentials (`revision`), tool_grants, tool_calls (`exec_context`, `exec_context_hash`, `effect_class`, `deadline_at`, `cancel_reason`), tool_artifacts, approvals, audit tables, webhooks; `hub_find_due_artifacts`; `store/` repositories | Row-level security on every new table, repository behavior with fakes |
| M12 | Tool registry | `tools/spec.py`, `tools/llm_format.py`, `tools/native/loader.py` (descriptor capabilities), `tools/credentials.py` (AES-GCM, `describe`, revision), `tools/sources/{mcp,openapi}.py` | Reversible `.` and `__` mapping, capabilities included in the version hash, metadata-only `describe` |
| M13 | Policy engine | `policy/engine.py`, `policy/grants.py`, `policy/token.py` (`ah`, `xh`, `fx`), effect classifier hook | Every decision step, deny overrides allow, tampered or expired tokens |
| M14 | Tool executor and gateway | `tools/gateway.py`; `tools/executor/{main,consumer,runner,adapters/*,breaker,limits,egress,results,cache,cancel,credentials}.py`; `agent-hub tool-executor` CLI command | Duplicate delivery runs once, absolute deadline, retry owner, cancel race, abandon on shutdown, breaker, SSRF and redirect checks, `TOOL_RESULT_TOO_LARGE` |
| M15 | Direct tool API | `api/routers/tools.py`, `api/routers/tool_calls.py`, `api/routers/tool_credentials.py` | Catalog, invoke sync and async, cancel (202 for interruptible running calls, 422 otherwise), write-only credentials |
| M16 | Approvals, guardrails, audit | `approvals/`, `guardrails/`, `audit/` per LLDs 14 to 16 | Edited args are reclassified and receive a fresh grant, outer untrusted wrapper, audit records contain no query or secrets |
| M17 | Async jobs and webhooks | `jobs/`, `webhooks/` per LLD 17 | Outbox delivery, retries and signatures |
| M18 | ReAct template | `graphs/react/{template,nodes,prompts}.py`, `config/agents/research-assistant.yaml` | One ToolMessage per call in order, failed results count as errors, no late ToolMessage after cancel |
| M19 | Prove the tool path | `tools/native/builtin/echo.py` (`hub.echo`) | Echo through direct invoke and through a scripted ReAct run, with no provider involved |
| M20 | `web.search` | `tools/search/{contracts,config,credentials,registry,runtime,output,cache,service,admin}.py`, `tools/search/providers/brave.py` and then the other pure-search providers, `tools/native/builtin/web_search.py`, `api/routers/search.py` (`GET /v1/search/status`, `POST /v1/search/test`) | Applicable H cases (section 5), fallback table, scoped cache, opt-in live Brave |
| M21 | `web.fetch` inline | `tools/retrieval/{contracts,fetch,decode,extract,budget,cache}.py`, `tools/native/builtin/web_fetch.py`; `trafilatura`, `lxml`, `markdownify` | Charset precedence, hidden text and code blocks, binary and oversized content, zero TTL, cancel during fallback |
| M22 | Firecrawl and Tavily dedicated tools | `tools/providers/{firecrawl,tavily}.py` (one client each, shared with search and fetch), `tools/native/builtin/{firecrawl_tools,tavily_tools}.py` | Search with content in one call, per-URL partial failure, query and chunk validation, per-source budgets fit inline |
| M23 | Document-service artifacts (optional) | `tools/executor/artifacts.py` (trusted-origin client, upload with pending row, sha256 and size check), `tools/executor/sweeper.py` (retention), `api/routers/tool_calls.py` artifact routes, audit export upload | Upload, read and delete, two-tenant isolation, forged `doc_id` rejected, storage outage gives `TOOL_STORAGE_UNAVAILABLE`, nothing touched while disabled. Fetch continuation and `result_ref` enabled here |
| M24 | Deployment | `compose.yaml` `hub-tool-executor` service on `hub` and `egress`; `compose.artifacts.yaml` override (doc-service network and `hub_doc_service_api_key` secret); `HUB_DOC_SERVICE_URL` in `.env.example`; Makefile targets | `docker compose config` validates with and without the override |
| M25 | Final checks | All suites | Section 5 mapping complete, ruff, mypy, import-linter, including a new contract that only `tools/executor` and `api` import the doc-service client and only `tools/executor` imports credential decryption |

## 5. Test mapping

**Web search acceptance cases (H01 to H49 in the web search plan)**
- Unit-tested in M14, M18, M20 and M23: H01 to H09, H11 to H23, H25 to H28, H30 to H37, H41 to H44, H47, H48.
- Approximated: H29 with hand-written UTF-16 fixtures, and H31 (inline-limit failure in M20, document-service path in M23).
- Deferred with the gap ledger: H10, H24, H38 to H40, H45, H46, H49 (model-backed, hosted, R2 and MCP reuse, fake-IP exception).

**Suite scenarios (S01 to S25 in the tool-suite plan)**
- In scope: S01 to S04, S11 to S14, S19 to S25. S21 and S25 run against a respx-mocked document service in M23.
- Deferred: S05 to S10 and S15 to S18 (x_search, browser, skills, research).

## 6. Gap ledger

| Item | Why not now | Prerequisite |
|------|-------------|--------------|
| `web.x_search`, browser `judge` | Need a model-backed transport through LiteLLM beyond chat completions | ModelClient capability for xAI Responses |
| `web.browser` | Needs an isolated runtime that enforces network policy on every subresource | R3 sandbox |
| `research.deep` | Child async run with receipts and budgets | R2, reuses RunManager |
| `skills.search`, `skills.read` | Versioned skill catalog | R2 |
| Model-backed, hosted, Codex, ClawRouter and Ollama search | Governance and accounting for hosted actions | LLD 06 amendments |
| Doc-service orphan cleanup | Service has no list or idempotency API | Doc-service owners |
| External WORM audit anchor | Document service has no object lock | Compliance decision (LLD 16) |
| Operator fetch headers (`tools.web.fetch.headers`) | Not needed in R1 | Tenant request |
| Integration and live tests beyond Brave | Verification decision | Later qualification pass |

## 7. LLD amendments (applied)

All items below are now in the docs (marked "rev 2" in the [LLD index](../lld/README.md)). Beyond the original list, two more MinIO dependencies were removed: OpenAPI import documents now live in `openapi_imports.document`, and audit exports go through the document service (the WORM audit anchor is deferred).

1. **LLD 12:** section 3.3 table above, inline-first section 4.6, new 4.7 (cancellation), new 4.8 (scoped cache), new error codes, settings `HUB_ARTIFACTS_ENABLED`, `HUB_DOC_SERVICE_URL`, `HUB_DOC_SERVICE_API_KEY_FILE`, `HUB_ARTIFACT_MAX_BYTES`.
2. **LLD 10:** descriptor capabilities in the version hash, `ToolCredentialStore.describe`, multi-credential resolver.
3. **LLD 11:** grant claims `xh` and `fx`, reclassification after an approval edit, scopes `web:search` and `web:fetch`.
4. **LLD 13:** cancelling running interruptible calls, the shape of a failed call that carries a result, the artifact read endpoint (501 `ARTIFACTS_DISABLED` while disabled), the `TOOL_RESULT_TOO_LARGE` response.
5. **LLDs 15, 16, 18:** wrapper ownership, safe audit details, failed results and cancellation in the ReAct loop.
6. **Shared 90, 91, 92:** new columns and `tool_artifacts`, the tenant `web` settings block and role scopes, executor deployment, and the document-service connection replacing the `minio` service.
7. **New LLDs 19 and 20:** web search, and web retrieval.
8. **Decision log, HLD and LLD index:** dotted names, frozen offered tools with availability checked at call time, retry ownership, interruptible tools, execution-context hash, tenant-scoped caches, inline-first results with the document service replacing MinIO, and the deferrals above.
